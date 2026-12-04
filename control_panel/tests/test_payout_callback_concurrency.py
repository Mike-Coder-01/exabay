import queue
import threading

from unittest.mock import Mock, patch

from django.db import close_old_connections, connection
from django.test import TransactionTestCase
from django.utils import timezone
from unittest import skipUnless

from control_panel.models import (
    SellerPayout,
    SellerPayoutAttempt,
)
from control_panel.services.azampay_payout_callbacks import (
    verify_disbursement_callback,
)


@skipUnless(
    connection.vendor == "postgresql",
    "This test requires PostgreSQL row-level locking.",
)
class PostgreSQLCallbackConcurrencyTests(TransactionTestCase):

    def setUp(self):
        # Reuse the established seller, order and payout fixtures.
        # Import locally to avoid duplicate test discovery.
        from control_panel.tests.test_seller_payout_initiation import (
            SellerPayoutInitiationTests,
        )

        SellerPayoutInitiationTests.setUp(self)

        self.payout.status = SellerPayout.STATUS_PROCESSING
        self.payout.save(update_fields=["status"])

        self.external_reference = "EXX-CALLBACK-RACE-001"
        self.pg_reference = "PG-CALLBACK-RACE-001"

        self.attempt = SellerPayoutAttempt.objects.create(
            payout=self.payout,
            external_reference_id=self.external_reference,
            status=SellerPayoutAttempt.STATUS_SUBMITTING,
            submitting_at=timezone.now(),
        )

        self.payload = {
            "initiatorReferenceId": self.external_reference,
            "pgReferenceId": self.pg_reference,
        }

    def test_two_concurrent_success_callbacks_finalize_once(self):
        """
        Both callbacks pass gateway verification before either
        can finalize the attempt.

        PostgreSQL must serialize their database finalization:
        one callback succeeds and the other is ignored.
        """

        barrier = threading.Barrier(2, timeout=15)
        outcomes = queue.Queue()

        def gateway_status_query(**kwargs):
            # Hold both callbacks here until both have completed
            # their independent gateway-status query.
            barrier.wait()

            response = Mock()
            response.status_code = 200
            response.json.return_value = {
                "success": True,
                "initiatorReferenceId": self.external_reference,
                "pgReferenceId": self.pg_reference,
                "amount": "1000.00",
                "operator": self.payout.channel_provider,
                "status": "success",
                "fspReferenceId": "FSP-CALLBACK-RACE-001",
            }
            return response

        def run_callback():
            # Each thread must use its own database connection.
            close_old_connections()

            try:
                result = verify_disbursement_callback(
                    self.payload
                )
                outcomes.put(("result", result))

            except Exception as exc:
                outcomes.put(("error", repr(exc)))

            finally:
                close_old_connections()

        threads = [
            threading.Thread(
                target=run_callback,
                name=f"payout-callback-{number}",
            )
            for number in range(2)
        ]

        with (
            patch(
                "control_panel.services."
                "azampay_payout_callbacks."
                "generate_disbursement_token",
                return_value="fake-token",
            ),
            patch(
                "control_panel.services."
                "azampay_payout_callbacks."
                "query_payout_status",
                side_effect=gateway_status_query,
            ) as mocked_query,
        ):
            for thread in threads:
                thread.start()

            for thread in threads:
                thread.join(timeout=20)

        for thread in threads:
            self.assertFalse(
                thread.is_alive(),
                f"{thread.name} did not finish.",
            )

        results = []

        for _ in range(2):
            try:
                outcome_type, value = outcomes.get(timeout=2)
            except queue.Empty:
                self.fail("A callback thread did not return a result.")

            if outcome_type == "error":
                self.fail(f"Callback thread raised an exception: {value}")

            results.append(value)

        # Both callbacks reached the gateway query.
        self.assertEqual(mocked_query.call_count, 2)

        # Exactly one callback finalizes; the other sees the
        # already-verified terminal attempt and is ignored.
        self.assertCountEqual(
            results,
            [
                SellerPayout.STATUS_SUCCESS,
                "ignored",
            ],
        )

        self.payout.refresh_from_db()
        self.attempt.refresh_from_db()

        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_SUCCESS,
        )
        self.assertIsNotNone(self.payout.completed_at)

        self.assertEqual(
            self.attempt.gateway_status,
            SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS,
        )
        self.assertIsNotNone(self.attempt.verified_at)
        self.assertEqual(
            self.attempt.pg_reference_id,
            self.pg_reference,
        )
