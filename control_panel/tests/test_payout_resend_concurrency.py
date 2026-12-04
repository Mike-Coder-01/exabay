import queue
import threading

from unittest.mock import Mock, patch
from unittest import skipUnless

from django.db import close_old_connections, connection
from django.test import TransactionTestCase, override_settings

from control_panel.models import SellerPayout, SellerPayoutAttempt


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row-level locking.")
@override_settings(
    AZAMPAY_DISBURSEMENT_SOURCE={
        "countryCode": "TZ",
        "fullName": "Exxabay Test Wallet",
        "bankName": "Azampesa",
        "accountNumber": "TEST-WALLET-001",
        "currency": "TZS",
    },
    AZAMPAY_DISBURSEMENT_PUBLIC_KEY="TEST-PUBLIC-KEY",
)
class PostgreSQLResendConcurrencyTests(TransactionTestCase):

    def setUp(self):
        from control_panel.tests.test_payout_resend_execution import (
            PayoutResendExecutionTests,
        )
        PayoutResendExecutionTests.setUp(self)

    def test_two_concurrent_executions_submit_only_one_transfer(self):
        from control_panel.services.payout_resend_execution import (
            execute_approved_payout_resend,
        )

        barrier = threading.Barrier(2, timeout=20)
        outcomes = queue.Queue()

        lookup_response = Mock(status_code=200)
        lookup_response.json.return_value = {
            "fname": "Test",
            "lname": "Seller",
            "name": self.payout.account_name,
            "message": "Success",
            "status": True,
            "statusCode": 200,
            "accountNumber": self.payout.phone_number,
            "bankName": self.payout.channel_provider,
        }

        transfer_response = Mock(status_code=200)
        transfer_response.json.return_value = {
            "success": True,
            "pgReferenceId": "PG-RESEND-RACE-001",
            "fspReferenceId": "FSP-RESEND-RACE-001",
            "status": "processing",
        }

        def concurrent_lookup(**kwargs):
            barrier.wait()
            return lookup_response

        def run_execution():
            close_old_connections()
            try:
                result = execute_approved_payout_resend(
                    attempt_id=self.resend_attempt.pk,
                    executed_by=self.approver,
                )
                outcomes.put(("result", result))
            except Exception as exc:
                outcomes.put(("error", repr(exc)))
            finally:
                close_old_connections()

        threads = [
            threading.Thread(
                target=run_execution,
                name=f"payout-resend-{number}",
            )
            for number in range(2)
        ]

        with (
            patch(
                "control_panel.services.payout_resend_execution.generate_disbursement_token",
                return_value="fake-token",
            ),
            patch(
                "control_panel.services.payout_resend_execution.generate_disbursement_checksum",
                return_value="fake-checksum",
            ),
            patch(
                "control_panel.services.payout_resend_execution.lookup_seller_name",
                side_effect=concurrent_lookup,
            ) as mocked_lookup,
            patch(
                "control_panel.services.payout_resend_execution.create_mobile_money_payout",
                return_value=transfer_response,
            ) as mocked_transfer,
        ):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)

        for thread in threads:
            self.assertFalse(thread.is_alive(), f"{thread.name} did not finish.")

        results = []
        for _ in range(2):
            try:
                outcome_type, value = outcomes.get(timeout=3)
            except queue.Empty:
                self.fail("An execution thread did not return a result.")
            if outcome_type == "error":
                self.fail(f"Execution thread raised an exception: {value}")
            results.append(value)

        self.assertEqual(mocked_lookup.call_count, 2)
        mocked_transfer.assert_called_once()

        self.resend_attempt.refresh_from_db()
        self.payout.refresh_from_db()

        self.assertEqual(
            self.resend_attempt.status,
            SellerPayoutAttempt.STATUS_ACCEPTED,
        )
        self.assertEqual(
            self.resend_attempt.resend_executed_by_id,
            self.approver.pk,
        )
        self.assertIsNotNone(self.resend_attempt.resend_executed_at)
        self.assertEqual(self.payout.status, SellerPayout.STATUS_FAILED)
