
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from control_panel.models import (
    SellerPayout,
    SellerPayoutAttempt,
)
from control_panel.services.automatic_payouts import (
    prepare_automatic_payout,
)
from control_panel.services.payout_resend_requests import (
    request_payout_resend,
)
from control_panel.services.payout_resend_approval import (
    decide_payout_resend,
)
class PayoutResendExecutionTests(TestCase):

    def setUp(self):
        from control_panel.tests.test_automatic_payouts import (
            AutomaticPayoutTests,
        )

        AutomaticPayoutTests.setUp(self)

        User = get_user_model()

        self.requester = User.objects.create_superuser(
            username="resend_requester",
            email="resend-requester@example.com",
            password="TestPassword123!",
        )

        self.approver = User.objects.create_superuser(
            username="resend_approver",
            email="resend-approver@example.com",
            password="TestPassword123!",
        )

        self.other_admin = User.objects.create_superuser(
            username="resend_other_admin",
            email="resend-other@example.com",
            password="TestPassword123!",
        )

        # Prepare a real payout with its order-item reservation.
        self.payout = prepare_automatic_payout(
            self.fulfillment.pk
        )

        self.assertIsNotNone(self.payout)

        # Simulate a payout whose previous transfer was
        # independently verified as failed.
        self.payout.status = SellerPayout.STATUS_FAILED
        self.payout.failure_reason = "Verified gateway failure"
        self.payout.save(
            update_fields=["status", "failure_reason"]
        )

        self.previous_attempt = SellerPayoutAttempt.objects.create(
            payout=self.payout,
            external_reference_id="AXPREVIOUS000001",
            pg_reference_id="PG-PREVIOUS-000001",
            status=SellerPayoutAttempt.STATUS_ACCEPTED,
            gateway_status=SellerPayoutAttempt.GATEWAY_STATUS_FAILED,
            submitting_at=timezone.now(),
            verified_at=timezone.now(),
            completed_at=timezone.now(),
        )

        # Requester and approver must be different people.
        request_result = request_payout_resend(
            payout_id=self.payout.pk,
            requested_by=self.requester,
            reason="Previous transfer independently verified as failed.",
        )

        self.assertTrue(request_result["success"])

        self.resend_attempt = SellerPayoutAttempt.objects.get(
            pk=request_result["attempt_id"]
        )

        approval_result = decide_payout_resend(
            attempt_id=self.resend_attempt.pk,
            decided_by=self.approver,
            decision="approve",
            approval_notes="Independent failure verification reviewed.",
        )

        self.assertTrue(approval_result["success"])

        self.resend_attempt.refresh_from_db()

        self.assertEqual(
            self.resend_attempt.status,
            SellerPayoutAttempt.STATUS_CLAIMED,
        )

    def test_other_superuser_cannot_execute_approved_resend(self):
        from control_panel.services.payout_resend_execution import (
            execute_approved_payout_resend,
        )

        result = execute_approved_payout_resend(
            attempt_id=self.resend_attempt.pk,
            executed_by=self.other_admin,
        )

        self.assertFalse(result["success"])

        self.resend_attempt.refresh_from_db()

        self.assertEqual(
            self.resend_attempt.status,
            SellerPayoutAttempt.STATUS_CLAIMED,
        )

        self.assertIsNone(
            self.resend_attempt.resend_executed_by
        )

        self.assertIsNone(
            self.resend_attempt.resend_executed_at
        )

    def test_requester_cannot_execute_own_resend(self):
        from control_panel.services.payout_resend_execution import (
            execute_approved_payout_resend,
        )

        result = execute_approved_payout_resend(
            attempt_id=self.resend_attempt.pk,
            executed_by=self.requester,
        )

        self.assertFalse(result["success"])

        self.resend_attempt.refresh_from_db()

        self.assertEqual(
            self.resend_attempt.status,
            SellerPayoutAttempt.STATUS_CLAIMED,
        )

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
    @patch(
        "control_panel.services.payout_resend_execution.create_mobile_money_payout"
    )
    @patch(
        "control_panel.services.payout_resend_execution.lookup_seller_name"
    )
    @patch(
        "control_panel.services.payout_resend_execution.generate_disbursement_checksum"
    )
    @patch(
        "control_panel.services.payout_resend_execution.generate_disbursement_token"
    )
    def test_approved_resend_executes_once_and_records_audit(
        self,
        mock_token,
        mock_checksum,
        mock_lookup,
        mock_transfer,
    ):
        from control_panel.services.payout_resend_execution import (
            execute_approved_payout_resend,
        )

        mock_token.return_value = "fake-token"
        mock_checksum.return_value = "fake-checksum"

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
        mock_lookup.return_value = lookup_response

        transfer_response = Mock(status_code=200)
        transfer_response.json.return_value = {
            "success": True,
            "pgReferenceId": "PG-RESEND-TEST-001",
            "fspReferenceId": "FSP-RESEND-TEST-001",
            "status": "processing",
        }
        mock_transfer.return_value = transfer_response

        result = execute_approved_payout_resend(
            attempt_id=self.resend_attempt.pk,
            executed_by=self.approver,
        )

        self.assertTrue(result["success"])

        self.resend_attempt.refresh_from_db()
        self.payout.refresh_from_db()

        # The resend was submitted and its response recorded.
        self.assertEqual(
            self.resend_attempt.status,
            SellerPayoutAttempt.STATUS_ACCEPTED,
        )
        self.assertEqual(
            self.resend_attempt.pg_reference_id,
            "PG-RESEND-TEST-001",
        )
        self.assertEqual(
            self.resend_attempt.fsp_reference_id,
            "FSP-RESEND-TEST-001",
        )

        # Execution audit must identify the approving administrator.
        self.assertEqual(
            self.resend_attempt.resend_executed_by_id,
            self.approver.pk,
        )
        self.assertIsNotNone(
            self.resend_attempt.resend_executed_at
        )
        self.assertIsNotNone(
            self.resend_attempt.submitting_at
        )

        # A submitted transfer is not automatically treated as paid.
        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_FAILED,
        )

        # Both gateway operations must happen exactly once.
        mock_lookup.assert_called_once()
        mock_transfer.assert_called_once()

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
    def test_name_lookup_exception_prevents_resend_transfer(self):
        from control_panel.services.payout_resend_execution import (
            execute_approved_payout_resend,
        )

        with (
            patch(
                "control_panel.services.payout_resend_execution.generate_disbursement_checksum",
                return_value="fake-checksum",
            ) as mock_checksum,
            patch(
                "control_panel.services.payout_resend_execution.lookup_seller_name",
                side_effect=RuntimeError("Simulated NameLookup failure"),
            ) as mock_lookup,
            patch(
                "control_panel.services.payout_resend_execution.create_mobile_money_payout"
            ) as mock_transfer,
        ):
            result = execute_approved_payout_resend(
                attempt_id=self.resend_attempt.pk,
                executed_by=self.approver,
            )

        self.assertFalse(result["success"])
        mock_lookup.assert_called_once()
        mock_transfer.assert_not_called()

        self.resend_attempt.refresh_from_db()

        self.assertEqual(
            self.resend_attempt.status,
            SellerPayoutAttempt.STATUS_CLAIMED,
        )
        self.assertEqual(
            self.resend_attempt.error_message,
            "recipient_lookup_unavailable",
        )
        self.assertIsNone(self.resend_attempt.resend_executed_by)
        self.assertIsNone(self.resend_attempt.resend_executed_at)
        self.assertIsNone(self.resend_attempt.submitting_at)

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
    def test_name_lookup_recipient_mismatch_prevents_resend_transfer(self):
        from control_panel.services.payout_resend_execution import (
            execute_approved_payout_resend,
        )

        lookup_response = Mock(status_code=200)
        lookup_response.json.return_value = {
            "fname": "Wrong",
            "lname": "Recipient",
            "name": "Wrong Recipient",
            "message": "Success",
            "status": True,
            "statusCode": 200,
            "accountNumber": self.payout.phone_number,
            "bankName": self.payout.channel_provider,
        }

        with (
            patch(
                "control_panel.services.payout_resend_execution.generate_disbursement_checksum",
                return_value="fake-checksum",
            ),
            patch(
                "control_panel.services.payout_resend_execution.lookup_seller_name",
                return_value=lookup_response,
            ) as mock_lookup,
            patch(
                "control_panel.services.payout_resend_execution.create_mobile_money_payout"
            ) as mock_transfer,
        ):
            result = execute_approved_payout_resend(
                attempt_id=self.resend_attempt.pk,
                executed_by=self.approver,
            )

        self.assertFalse(result["success"])
        mock_lookup.assert_called_once()
        mock_transfer.assert_not_called()

        self.resend_attempt.refresh_from_db()

        self.assertEqual(
            self.resend_attempt.status,
            SellerPayoutAttempt.STATUS_CLAIMED,
        )
        self.assertEqual(
            self.resend_attempt.error_message,
            "recipient_verification_failed",
        )
        self.assertIsNone(self.resend_attempt.resend_executed_by)
        self.assertIsNone(self.resend_attempt.resend_executed_at)
        self.assertIsNone(self.resend_attempt.submitting_at)

    def test_submitted_resend_cannot_be_executed_twice(self):
        from control_panel.services.payout_resend_execution import (
            execute_approved_payout_resend,
        )

        self.resend_attempt.status = SellerPayoutAttempt.STATUS_ACCEPTED
        self.resend_attempt.submitting_at = timezone.now()
        self.resend_attempt.resend_executed_by = self.approver
        self.resend_attempt.resend_executed_at = timezone.now()
        self.resend_attempt.pg_reference_id = "PG-ALREADY-SUBMITTED"
        self.resend_attempt.save()

        with patch(
            "control_panel.services.payout_resend_execution.create_mobile_money_payout"
        ) as mock_transfer:
            result = execute_approved_payout_resend(
                attempt_id=self.resend_attempt.pk,
                executed_by=self.approver,
            )

        self.assertFalse(result["success"])
        mock_transfer.assert_not_called()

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
    def test_transfer_timeout_records_unknown_without_retry(self):
        from control_panel.services.payout_resend_execution import (
            execute_approved_payout_resend,
        )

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
                return_value=lookup_response,
            ),
            patch(
                "control_panel.services.payout_resend_execution.create_mobile_money_payout",
                side_effect=TimeoutError("Simulated network timeout"),
            ) as mock_transfer,
        ):
            result = execute_approved_payout_resend(
                attempt_id=self.resend_attempt.pk,
                executed_by=self.approver,
            )

        self.assertTrue(result["success"])
        mock_transfer.assert_called_once()

        self.resend_attempt.refresh_from_db()
        self.payout.refresh_from_db()

        self.assertEqual(
            self.resend_attempt.status,
            SellerPayoutAttempt.STATUS_UNKNOWN,
        )
        self.assertEqual(
            self.resend_attempt.resend_executed_by_id,
            self.approver.pk,
        )
        self.assertIsNotNone(self.resend_attempt.resend_executed_at)

        # A timeout must never be treated as proof of payment or failure.
        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_FAILED,
        )
