from datetime import timedelta

from unittest.mock import Mock, patch

from django.test import TestCase
from django.utils import timezone

from control_panel.models import (
    SellerPayout,
    SellerPayoutAttempt,
)
from control_panel.services.payout_initiation import (
    record_payout_submission_result,
)
from control_panel.services.azampay_payout_callbacks import (
    verify_disbursement_callback,
)
from control_panel.tests.test_seller_payout_initiation import (
    SellerPayoutInitiationTests,
)
from control_panel.models import SellerPayout

class PayoutCallbackReconciliationTests(TestCase):

    def setUp(self):
        # Reuse the existing seller/order/payment fixture.
        SellerPayoutInitiationTests.setUp(self)

        self.payout.status = SellerPayout.STATUS_PENDING
        self.payout.save(update_fields=["status"])

        self.attempt = SellerPayoutAttempt.objects.create(
            payout=self.payout,
            external_reference_id="EXX-ATTEMPT-RECON-001",
            status=SellerPayoutAttempt.STATUS_SUBMITTING,
            submitting_at=timezone.now(),
        )

        self.pg_reference = "PG-RECON-001"

    def gateway_response(self, reference=None):
        response = Mock()
        response.status_code = 200
        response.json.return_value = {
            "success": True,
            "pgReferenceId": reference or self.pg_reference,
        }
        return response

    def callback_payload(self, reference=None):
        return {
            "initiatorReferenceId": self.attempt.external_reference_id,
            "pgReferenceId": reference or self.pg_reference,
        }

    def verified_status_response(self, status="success"):
        response = Mock()
        response.status_code = 200
        response.json.return_value = {
            "success": True,
            "initiatorReferenceId": self.attempt.external_reference_id,
            "pgReferenceId": self.pg_reference,
            "amount": "1000.00",
            "operator": self.payout.channel_provider,
            "status": status,
            "fspReferenceId": "FSP-RECON-001",
        }
        return response

    def finalize_callback(self, status="success"):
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
                return_value=self.verified_status_response(status),
            ),
        ):
            return verify_disbursement_callback(
                self.callback_payload()
            )

    def test_accepted_response_then_success_callback(self):
        recorded = record_payout_submission_result(
            self.attempt.pk,
            response=self.gateway_response(),
        )

        self.assertTrue(recorded)

        result = self.finalize_callback()

        self.payout.refresh_from_db()
        self.attempt.refresh_from_db()

        self.assertEqual(result, SellerPayout.STATUS_SUCCESS)
        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_SUCCESS,
        )
        self.assertEqual(
            self.attempt.status,
            SellerPayoutAttempt.STATUS_ACCEPTED,
        )

    def test_success_callback_before_accepted_response(self):
        self.finalize_callback()

        recorded = record_payout_submission_result(
            self.attempt.pk,
            response=self.gateway_response(),
        )

        self.payout.refresh_from_db()
        self.attempt.refresh_from_db()

        self.assertTrue(recorded)
        self.assertEqual(
            self.attempt.gateway_status,
            SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS,
        )
        self.assertIsNotNone(self.attempt.verified_at)
        self.assertEqual(
            self.attempt.pg_reference_id,
            self.pg_reference,
        )
        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_SUCCESS,
        )
        self.assertEqual(
            self.attempt.status,
            SellerPayoutAttempt.STATUS_SUBMITTING,
        )
        self.assertEqual(
            self.payout.pg_reference_id,
            self.pg_reference,
        )

    def test_success_callback_before_timeout(self):
        self.finalize_callback()

        recorded = record_payout_submission_result(
            self.attempt.pk,
            response=None,
        )

        self.payout.refresh_from_db()
        self.attempt.refresh_from_db()

        self.assertTrue(recorded)
        self.assertEqual(
            self.attempt.gateway_status,
            SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS,
        )
        self.assertIsNotNone(self.attempt.verified_at)
        self.assertEqual(
            self.attempt.pg_reference_id,
            self.pg_reference,
        )
        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_SUCCESS,
        )
        self.assertEqual(
            self.attempt.status,
            SellerPayoutAttempt.STATUS_SUBMITTING,
        )
        self.assertEqual(
            self.payout.pg_reference_id,
            self.pg_reference,
        )

    def test_conflicting_gateway_reference(self):
        self.finalize_callback()

        recorded = record_payout_submission_result(
            self.attempt.pk,
            response=self.gateway_response(
                reference="PG-DIFFERENT-999"
            ),
        )

        self.payout.refresh_from_db()
        self.attempt.refresh_from_db()

        self.assertTrue(recorded)
        self.assertEqual(
            self.attempt.gateway_status,
            SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS,
        )
        self.assertIsNotNone(self.attempt.verified_at)
        self.assertEqual(
            self.attempt.pg_reference_id,
            self.pg_reference,
        )
        self.assertEqual(
            self.attempt.status,
            SellerPayoutAttempt.STATUS_SUBMITTING,
        )
        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_SUCCESS,
        )
        self.assertEqual(
            self.payout.pg_reference_id,
            self.pg_reference,
        )

    def test_duplicate_success_callback_is_ignored(self):
        first_result = self.finalize_callback()
        self.payout.refresh_from_db()
        first_completed_at = self.payout.completed_at

        second_result = self.finalize_callback()
        self.payout.refresh_from_db()

        self.assertEqual(
            first_result,
            SellerPayout.STATUS_SUCCESS,
        )
        self.assertEqual(second_result, "ignored")
        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_SUCCESS,
        )
        self.assertEqual(
            self.payout.completed_at,
            first_completed_at,
        )

    def test_unverified_callback_cannot_finalize_payout(self):
        invalid_response = self.verified_status_response()
        invalid_response.json.return_value["amount"] = "9999.00"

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
                return_value=invalid_response,
            ),
        ):
            with self.assertRaises(ValueError):
                verify_disbursement_callback(
                    self.callback_payload()
                )

        self.payout.refresh_from_db()

        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_PENDING,
        )
        self.assertIsNone(self.payout.completed_at)


    def test_callback_cannot_finalize_uninitiated_payout(self):
        """
        A payout that has never reached the submitting
        stage must not be finalized by a callback.
        """

        # Simulate a prepared payout with no transfer attempt.
        self.attempt.delete()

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
                return_value=self.verified_status_response(),
            ),
        ):
            result = verify_disbursement_callback(
                self.callback_payload()
            )

        self.payout.refresh_from_db()

        self.assertEqual(result, "ignored")
        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_PENDING,
        )
        self.assertIsNone(self.payout.completed_at)

    def test_latest_attempt_failure_does_not_fail_payout_if_older_attempt_is_unresolved(self):
        # Create an older transfer attempt whose outcome is unknown.
        older_attempt = SellerPayoutAttempt.objects.create(
            payout=self.payout,
            external_reference_id="EXX-ATTEMPT-OLDER-001",
            status=SellerPayoutAttempt.STATUS_UNKNOWN,
            submitting_at=timezone.now(),
        )

        # Make this attempt older than the attempt receiving the callback.
        SellerPayoutAttempt.objects.filter(
            pk=older_attempt.pk
        ).update(
            claimed_at=self.attempt.claimed_at - timedelta(minutes=1)
        )

        # The latest attempt independently reports failure.
        result = self.finalize_callback(status="failed")

        self.payout.refresh_from_db()
        self.attempt.refresh_from_db()
        older_attempt.refresh_from_db()

        # The failure must be recorded against the correct attempt.
        self.assertEqual(
            self.attempt.gateway_status,
            SellerPayoutAttempt.GATEWAY_STATUS_FAILED,
        )
        self.assertIsNotNone(self.attempt.verified_at)

        # The older attempt remains unresolved.
        self.assertEqual(older_attempt.gateway_status, "")
        self.assertIsNone(older_attempt.verified_at)

        # The overall payout must remain processing.
        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_PROCESSING,
        )
        self.assertIsNone(self.payout.completed_at)
        self.assertEqual(
            result,
            SellerPayout.STATUS_PROCESSING,
        )

    def _prepare_submitted_resend_callback(self):
        # Preserve the original transfer's payout-level audit metadata.
        self.original_fsp_reference = "FSP-ORIGINAL-TRANSFER-001"
        self.original_gateway_response = {
            "status": "failed",
            "pgReferenceId": "PG-ORIGINAL-TRANSFER-001",
        }
        self.original_gateway_verified_at = timezone.now()

        self.payout.pg_reference_id = "PG-ORIGINAL-TRANSFER-001"
        self.payout.fsp_reference_id = self.original_fsp_reference
        self.payout.gateway_response = self.original_gateway_response
        self.payout.gateway_verified_at = (
            self.original_gateway_verified_at
        )
        self.payout.status = SellerPayout.STATUS_FAILED
        self.payout.save(
            update_fields=[
                "pg_reference_id",
                "fsp_reference_id",
                "gateway_response",
                "gateway_verified_at",
                "status",
            ]
        )

        # The original attempt has an independently verified failure.

        self.attempt.status = SellerPayoutAttempt.STATUS_ACCEPTED
        self.attempt.pg_reference_id = "PG-ORIGINAL-TRANSFER-001"
        self.attempt.gateway_status = (
            SellerPayoutAttempt.GATEWAY_STATUS_FAILED
        )
        self.attempt.verified_at = timezone.now()
        self.attempt.completed_at = timezone.now()
        self.attempt.save(
            update_fields=[
                "status",
                "pg_reference_id",
                "gateway_status",
                "verified_at",
                "completed_at",
            ]
        )

        resend = SellerPayoutAttempt.objects.create(
            payout=self.payout,
            external_reference_id="EXX-RESEND-CALLBACK-002",
            status=SellerPayoutAttempt.STATUS_SUBMITTING,
            is_resend=True,
            submitting_at=timezone.now(),
        )

        self.attempt = resend
        self.pg_reference = "PG-RESEND-TRANSFER-002"

    def test_resend_success_preserves_original_payout_reference(self):
        self._prepare_submitted_resend_callback()

        result = self.finalize_callback(status="success")

        self.payout.refresh_from_db()
        self.attempt.refresh_from_db()

        self.assertEqual(result, SellerPayout.STATUS_SUCCESS)
        self.assertEqual(
            self.payout.pg_reference_id,
            "PG-ORIGINAL-TRANSFER-001",
        )
        self.assertEqual(
            self.attempt.pg_reference_id,
            "PG-RESEND-TRANSFER-002",
        )
        self.assertEqual(
            self.payout.fsp_reference_id,
            self.original_fsp_reference,
        )
        self.assertEqual(
            self.payout.gateway_response,
            self.original_gateway_response,
        )
        self.assertEqual(
            self.payout.gateway_verified_at,
            self.original_gateway_verified_at,
        )
        self.assertEqual(
            self.attempt.fsp_reference_id,
            "FSP-RECON-001",
        )
        self.assertEqual(
            self.attempt.gateway_response["status"],
            "success",
        )
        self.assertIsNotNone(self.attempt.verified_at)

    def test_resend_failure_preserves_original_payout_reference(self):
        self._prepare_submitted_resend_callback()

        result = self.finalize_callback(status="failed")

        self.payout.refresh_from_db()
        self.attempt.refresh_from_db()

        self.assertEqual(result, SellerPayout.STATUS_FAILED)
        self.assertEqual(
            self.payout.pg_reference_id,
            "PG-ORIGINAL-TRANSFER-001",
        )
        self.assertEqual(
            self.attempt.pg_reference_id,
            "PG-RESEND-TRANSFER-002",
        )
        self.assertEqual(
            self.payout.fsp_reference_id,
            self.original_fsp_reference,
        )
        self.assertEqual(
            self.payout.gateway_response,
            self.original_gateway_response,
        )
        self.assertEqual(
            self.payout.gateway_verified_at,
            self.original_gateway_verified_at,
        )
        self.assertEqual(
            self.attempt.fsp_reference_id,
            "FSP-RECON-001",
        )
        self.assertEqual(
            self.attempt.gateway_response["status"],
            "failed",
        )
        self.assertIsNotNone(self.attempt.verified_at)

    def test_claimed_resend_does_not_supersede_latest_submitted_callback(self):
        # The resend is newer, but has not reached AzamPay.
        resend = SellerPayoutAttempt.objects.create(
            payout=self.payout,
            external_reference_id="EXX-RESEND-CLAIMED-CALLBACK-001",
            status=SellerPayoutAttempt.STATUS_CLAIMED,
            is_resend=True,
        )

        result = self.finalize_callback(status="failed")

        self.payout.refresh_from_db()
        self.attempt.refresh_from_db()
        resend.refresh_from_db()

        self.assertEqual(
            self.attempt.gateway_status,
            SellerPayoutAttempt.GATEWAY_STATUS_FAILED,
        )
        self.assertIsNotNone(self.attempt.verified_at)

        self.assertEqual(
            resend.status,
            SellerPayoutAttempt.STATUS_CLAIMED,
        )
        self.assertEqual(resend.gateway_status, "")
        self.assertIsNone(resend.verified_at)

        # The only submitted attempt has independently failed.
        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_FAILED,
        )
        self.assertEqual(result, SellerPayout.STATUS_FAILED)
