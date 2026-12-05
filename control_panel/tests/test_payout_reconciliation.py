
from decimal import Decimal
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from users.models import SellerProfile
from control_panel.models import (
    SellerPayout,
    SellerPayoutAttempt,
)
from control_panel.services.payout_reconciliation import (
    reconcile_seller_payout,
)


class PayoutReconciliationTests(TestCase):

    def setUp(self):
        User = get_user_model()

        self.user = User.objects.create_user(
            username="reconcile_seller",
            email="reconcile@example.com",
            password="TestPassword123!",
        )

        self.seller = SellerProfile.objects.create(
            user=self.user,
            business_name="Reconciliation Test Seller",
            is_verified=True,
        )

        self.payout = SellerPayout.objects.create(
            seller=self.seller,
            amount=Decimal("1000.00"),
            gross_amount=Decimal("1000.00"),
            currency="TZS",
            phone_number="255700000000",
            account_name="Test Seller",
            channel_provider="Azampesa",
            order_reference="EXX-RECON-001",
            pg_reference_id="PG-RECON-001",
            status=SellerPayout.STATUS_PROCESSING,
        )

        self.attempt = SellerPayoutAttempt.objects.create(
            payout=self.payout,
            external_reference_id="EXX-ATTEMPT-RECON-001",
            pg_reference_id="PG-RECON-001",
            status=SellerPayoutAttempt.STATUS_ACCEPTED,
            submitting_at=timezone.now(),
        )

    def gateway_response(self, status="success", **overrides):
        payload = {
            "success": True,
            "initiatorReferenceId": (
                "EXX-ATTEMPT-RECON-001"
            ),
            "pgReferenceId": "PG-RECON-001",
            "fspReferenceId": "FSP-RECON-001",
            "amount": "1000.00",
            "operator": "Azampesa",
            "status": status,
        }

        payload.update(overrides)

        response = Mock(status_code=200)
        response.json.return_value = payload

        return response

    @patch(
        "control_panel.services.payout_reconciliation."
        "query_payout_status"
    )
    @patch(
        "control_panel.services.payout_reconciliation."
        "generate_disbursement_token"
    )
    def test_successful_reconciliation(
        self,
        mock_token,
        mock_query,
    ):
        mock_token.return_value = "fake-token"
        mock_query.return_value = self.gateway_response()

        result = reconcile_seller_payout(self.payout.pk)

        self.payout.refresh_from_db()
        self.attempt.refresh_from_db()

        self.assertTrue(result["success"])

        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_SUCCESS,
        )
        self.assertIsNotNone(self.payout.completed_at)
        self.assertIsNotNone(self.payout.gateway_verified_at)

        self.assertEqual(
            self.attempt.gateway_status,
            SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS,
        )
        self.assertIsNotNone(self.attempt.verified_at)
        self.assertEqual(
            self.attempt.pg_reference_id,
            "PG-RECON-001",
        )

        mock_query.assert_called_once_with(
            token="fake-token",
            pg_reference_id="PG-RECON-001",
            bank_name="Azampesa",
        )

    @patch(
        "control_panel.services.payout_reconciliation."
        "query_payout_status"
    )
    @patch(
        "control_panel.services.payout_reconciliation."
        "generate_disbursement_token"
    )
    def test_failed_transaction_reconciliation(
        self,
        mock_token,
        mock_query,
    ):
        mock_token.return_value = "fake-token"
        mock_query.return_value = self.gateway_response(
            status="failed"
        )

        result = reconcile_seller_payout(self.payout.pk)

        self.payout.refresh_from_db()
        self.attempt.refresh_from_db()

        self.assertTrue(result["success"])

        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_FAILED,
        )
        self.assertIsNotNone(self.payout.completed_at)

        self.assertEqual(
            self.attempt.gateway_status,
            SellerPayoutAttempt.GATEWAY_STATUS_FAILED,
        )
        self.assertIsNotNone(self.attempt.verified_at)

    @patch(
        "control_panel.services.payout_reconciliation."
        "query_payout_status"
    )
    @patch(
        "control_panel.services.payout_reconciliation."
        "generate_disbursement_token"
    )
    def test_failed_transaction_reconciles_with_operator_mismatch(
        self,
        mock_token,
        mock_query,
    ):
        self.payout.channel_provider = "Halotel"
        self.payout.save(update_fields=["channel_provider"])

        mock_token.return_value = "fake-token"
        mock_query.return_value = self.gateway_response(
            status="failure",
            operator="Azampesa",
        )

        result = reconcile_seller_payout(self.payout.pk)

        self.payout.refresh_from_db()
        self.attempt.refresh_from_db()

        self.assertTrue(result["success"])
        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_FAILED,
        )
        self.assertIsNotNone(self.payout.completed_at)
        self.assertEqual(
            self.attempt.gateway_status,
            SellerPayoutAttempt.GATEWAY_STATUS_FAILED,
        )
        self.assertIsNotNone(self.attempt.verified_at)

    @patch(
        "control_panel.services.payout_reconciliation."
        "query_payout_status"
    )
    @patch(
        "control_panel.services.payout_reconciliation."
        "generate_disbursement_token"
    )
    def test_successful_transaction_accepts_azampay_operator(
        self,
        mock_token,
        mock_query,
    ):
        self.payout.channel_provider = "Halotel"
        self.payout.save(update_fields=["channel_provider"])

        mock_token.return_value = "fake-token"
        mock_query.return_value = self.gateway_response(
            status="success",
            operator="Azampesa",
        )

        result = reconcile_seller_payout(self.payout.pk)

        self.payout.refresh_from_db()
        self.attempt.refresh_from_db()

        self.assertTrue(result["success"])
        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_SUCCESS,
        )
        self.assertIsNotNone(self.payout.gateway_verified_at)
        self.assertEqual(
            self.attempt.gateway_status,
            SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS,
        )
        self.assertIsNotNone(self.attempt.verified_at)

        mock_query.assert_called_once_with(
            token="fake-token",
            pg_reference_id="PG-RECON-001",
            bank_name="Halotel",
        )

    @patch(
        "control_panel.services.payout_reconciliation."
        "query_payout_status"
    )
    @patch(
        "control_panel.services.payout_reconciliation."
        "generate_disbursement_token"
    )
    def test_successful_transaction_rejects_unknown_operator(
        self,
        mock_token,
        mock_query,
    ):
        self.payout.channel_provider = "Halotel"
        self.payout.save(update_fields=["channel_provider"])

        mock_token.return_value = "fake-token"
        mock_query.return_value = self.gateway_response(
            status="success",
            operator="unknown_operator",
        )

        result = reconcile_seller_payout(self.payout.pk)

        self.payout.refresh_from_db()
        self.attempt.refresh_from_db()

        self.assertFalse(result["success"])
        self.assertIn("Provider mismatch", result["message"])
        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_PROCESSING,
        )
        self.assertIsNone(self.payout.gateway_verified_at)
        self.assertEqual(self.attempt.gateway_status, "")
        self.assertIsNone(self.attempt.verified_at)

    @patch(
        "control_panel.services.payout_reconciliation."
        "query_payout_status"
    )
    @patch(
        "control_panel.services.payout_reconciliation."
        "generate_disbursement_token"
    )
    def test_pending_transaction_remains_processing(
        self,
        mock_token,
        mock_query,
    ):
        mock_token.return_value = "fake-token"
        mock_query.return_value = self.gateway_response(
            status="pending"
        )

        result = reconcile_seller_payout(self.payout.pk)

        self.payout.refresh_from_db()
        self.attempt.refresh_from_db()

        self.assertTrue(result["success"])

        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_PROCESSING,
        )
        self.assertIsNone(self.payout.completed_at)
        self.assertIsNotNone(self.payout.gateway_verified_at)

        self.assertEqual(
            self.attempt.gateway_status,
            SellerPayoutAttempt.GATEWAY_STATUS_PENDING,
        )
        self.assertIsNotNone(self.attempt.verified_at)

    @patch(
        "control_panel.services.payout_reconciliation."
        "query_payout_status"
    )
    @patch(
        "control_panel.services.payout_reconciliation."
        "generate_disbursement_token"
    )
    def test_amount_mismatch_does_not_change_payout(
        self,
        mock_token,
        mock_query,
    ):
        mock_token.return_value = "fake-token"
        mock_query.return_value = self.gateway_response(
            amount="500.00"
        )

        result = reconcile_seller_payout(self.payout.pk)

        self.payout.refresh_from_db()
        self.attempt.refresh_from_db()

        self.assertFalse(result["success"])

        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_PROCESSING,
        )
        self.assertIsNone(self.payout.gateway_verified_at)

        self.assertEqual(
            self.attempt.gateway_status,
            "",
        )
        self.assertIsNone(self.attempt.verified_at)

    @patch(
        "control_panel.services.payout_reconciliation."
        "query_payout_status"
    )
    @patch(
        "control_panel.services.payout_reconciliation."
        "generate_disbursement_token"
    )
    def test_missing_gateway_reference_requires_manual_review(
        self,
        mock_token,
        mock_query,
    ):
        self.attempt.pg_reference_id = None
        self.attempt.save(update_fields=["pg_reference_id"])

        result = reconcile_seller_payout(self.payout.pk)

        self.assertFalse(result["success"])
        self.assertIn(
            "manual reconciliation",
            result["message"].lower(),
        )

        mock_token.assert_not_called()
        mock_query.assert_not_called()

    @patch(
        "control_panel.services.payout_reconciliation."
        "query_payout_status"
    )
    @patch(
        "control_panel.services.payout_reconciliation."
        "generate_disbursement_token"
    )
    def test_missing_attempt_requires_manual_review(
        self,
        mock_token,
        mock_query,
    ):
        self.attempt.delete()

        result = reconcile_seller_payout(self.payout.pk)

        self.assertFalse(result["success"])
        self.assertIn(
            "attempt",
            result["message"].lower(),
        )

        mock_token.assert_not_called()
        mock_query.assert_not_called()

    @patch(
        "control_panel.services.payout_reconciliation."
        "query_payout_status"
    )
    @patch(
        "control_panel.services.payout_reconciliation."
        "generate_disbursement_token"
    )
    def test_already_verified_attempt_is_not_reconciled_again(
        self,
        mock_token,
        mock_query,
    ):
        self.attempt.gateway_status = (
            SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS
        )
        self.attempt.verified_at = timezone.now()
        self.attempt.save(
            update_fields=[
                "gateway_status",
                "verified_at",
            ]
        )

        result = reconcile_seller_payout(self.payout.pk)

        self.attempt.refresh_from_db()

        self.assertFalse(result["success"])

        self.assertEqual(
            self.attempt.gateway_status,
            SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS,
        )

        mock_token.assert_not_called()
        mock_query.assert_not_called()

    @patch(
        "control_panel.services.payout_reconciliation."
        "query_payout_status"
    )
    @patch(
        "control_panel.services.payout_reconciliation."
        "generate_disbursement_token"
    )
    def test_duplicate_reconciliation_does_not_requery(
        self,
        mock_token,
        mock_query,
    ):
        mock_token.return_value = "fake-token"
        mock_query.return_value = self.gateway_response()

        first_result = reconcile_seller_payout(self.payout.pk)

        self.payout.refresh_from_db()
        original_completed_at = self.payout.completed_at

        second_result = reconcile_seller_payout(self.payout.pk)

        self.payout.refresh_from_db()

        self.assertTrue(first_result["success"])
        self.assertFalse(second_result["success"])

        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_SUCCESS,
        )
        self.assertEqual(
            self.payout.completed_at,
            original_completed_at,
        )

        mock_query.assert_called_once()

    @patch(
        "control_panel.services.payout_reconciliation."
        "query_payout_status"
    )
    @patch(
        "control_panel.services.payout_reconciliation."
        "generate_disbursement_token"
    )
    def test_unsubmitted_awaiting_resend_does_not_block_failed_status(
        self,
        mock_token,
        mock_query,
    ):
        mock_token.return_value = "fake-token"
        mock_query.return_value = self.gateway_response(
            status="failed"
        )

        SellerPayoutAttempt.objects.create(
            payout=self.payout,
            external_reference_id="EXX-RESEND-AWAITING-001",
            status=SellerPayoutAttempt.STATUS_AWAITING_APPROVAL,
            is_resend=True,
        )

        result = reconcile_seller_payout(self.payout.pk)

        self.payout.refresh_from_db()

        self.assertTrue(result["success"])
        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_FAILED,
        )

    @patch(
        "control_panel.services.payout_reconciliation."
        "query_payout_status"
    )
    @patch(
        "control_panel.services.payout_reconciliation."
        "generate_disbursement_token"
    )
    def test_unsubmitted_claimed_resend_does_not_block_failed_status(
        self,
        mock_token,
        mock_query,
    ):
        mock_token.return_value = "fake-token"
        mock_query.return_value = self.gateway_response(
            status="failed"
        )

        SellerPayoutAttempt.objects.create(
            payout=self.payout,
            external_reference_id="EXX-RESEND-CLAIMED-001",
            status=SellerPayoutAttempt.STATUS_CLAIMED,
            is_resend=True,
        )

        result = reconcile_seller_payout(self.payout.pk)

        self.payout.refresh_from_db()

        self.assertTrue(result["success"])
        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_FAILED,
        )

    def _prepare_submitted_resend_reconciliation(self):
        # Preserve the original transfer's payout-level audit metadata.
        self.original_fsp_reference = "FSP-ORIGINAL-RECON-001"
        self.original_gateway_response = {
            "status": "failed",
            "pgReferenceId": "PG-RECON-001",
        }
        self.original_gateway_verified_at = timezone.now()

        self.payout.status = SellerPayout.STATUS_FAILED
        self.payout.fsp_reference_id = self.original_fsp_reference
        self.payout.gateway_response = self.original_gateway_response
        self.payout.gateway_verified_at = (
            self.original_gateway_verified_at
        )
        self.payout.save(
            update_fields=[
                "status",
                "fsp_reference_id",
                "gateway_response",
                "gateway_verified_at",
            ]
        )

        # The original attempt has an independently verified failure.
        self.attempt.gateway_status = (
            SellerPayoutAttempt.GATEWAY_STATUS_FAILED
        )
        self.attempt.verified_at = timezone.now()
        self.attempt.completed_at = timezone.now()
        self.attempt.save(
            update_fields=[
                "gateway_status",
                "verified_at",
                "completed_at",
            ]
        )

        # This resend has reached the provider and has its own reference.
        resend = SellerPayoutAttempt.objects.create(
            payout=self.payout,
            external_reference_id="EXX-RESEND-RECON-002",
            pg_reference_id="PG-RESEND-RECON-002",
            status=SellerPayoutAttempt.STATUS_ACCEPTED,
            is_resend=True,
            claimed_at=timezone.now(),
            submitting_at=timezone.now(),
        )
        self.attempt = resend

    @patch(
        "control_panel.services.payout_reconciliation."
        "query_payout_status"
    )
    @patch(
        "control_panel.services.payout_reconciliation."
        "generate_disbursement_token"
    )
    def test_successful_resend_preserves_original_payout_metadata(
        self,
        mock_token,
        mock_query,
    ):
        self._prepare_submitted_resend_reconciliation()

        mock_token.return_value = "fake-token"
        mock_query.return_value = self.gateway_response(
            status="success",
            initiatorReferenceId="EXX-RESEND-RECON-002",
            pgReferenceId="PG-RESEND-RECON-002",
            fspReferenceId="FSP-RESEND-RECON-002",
        )

        result = reconcile_seller_payout(self.payout.pk)

        self.payout.refresh_from_db()
        self.attempt.refresh_from_db()

        self.assertTrue(result["success"])
        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_SUCCESS,
        )

        # Payout-level metadata must still describe the original transfer.
        self.assertEqual(
            self.payout.pg_reference_id,
            "PG-RECON-001",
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

        # The resend's own attempt record must describe the new transfer.
        self.assertEqual(
            self.attempt.pg_reference_id,
            "PG-RESEND-RECON-002",
        )
        self.assertEqual(
            self.attempt.fsp_reference_id,
            "FSP-RESEND-RECON-002",
        )
        self.assertEqual(
            self.attempt.gateway_status,
            SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS,
        )
        self.assertEqual(
            self.attempt.gateway_response["status"],
            "success",
        )
        self.assertIsNotNone(self.attempt.verified_at)

    @patch(
        "control_panel.services.payout_reconciliation."
        "query_payout_status"
    )
    @patch(
        "control_panel.services.payout_reconciliation."
        "generate_disbursement_token"
    )
    def test_failed_resend_preserves_original_payout_metadata(
        self,
        mock_token,
        mock_query,
    ):
        self._prepare_submitted_resend_reconciliation()

        mock_token.return_value = "fake-token"
        mock_query.return_value = self.gateway_response(
            status="failed",
            initiatorReferenceId="EXX-RESEND-RECON-002",
            pgReferenceId="PG-RESEND-RECON-002",
            fspReferenceId="FSP-RESEND-RECON-002",
        )

        result = reconcile_seller_payout(self.payout.pk)

        self.payout.refresh_from_db()
        self.attempt.refresh_from_db()

        self.assertTrue(result["success"])
        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_FAILED,
        )

        # Payout-level metadata must still describe the original transfer.
        self.assertEqual(
            self.payout.pg_reference_id,
            "PG-RECON-001",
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

        # The resend's own attempt record must describe the new transfer.
        self.assertEqual(
            self.attempt.pg_reference_id,
            "PG-RESEND-RECON-002",
        )
        self.assertEqual(
            self.attempt.fsp_reference_id,
            "FSP-RESEND-RECON-002",
        )
        self.assertEqual(
            self.attempt.gateway_status,
            SellerPayoutAttempt.GATEWAY_STATUS_FAILED,
        )
        self.assertEqual(
            self.attempt.gateway_response["status"],
            "failed",
        )
        self.assertIsNotNone(self.attempt.verified_at)
