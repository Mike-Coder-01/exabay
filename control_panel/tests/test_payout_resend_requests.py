
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from users.models import SellerProfile
from control_panel.models import (
    SellerPayout,
    SellerPayoutAttempt,
)

from control_panel.services.payout_resend_requests import (
    request_payout_resend,
)

class PayoutResendRequestTests(TestCase):

    def setUp(self):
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

        self.regular_user = User.objects.create_user(
            username="resend_regular",
            email="resend-regular@example.com",
            password="TestPassword123!",
        )

        seller_user = User.objects.create_user(
            username="resend_test_seller",
            email="resend-seller@example.com",
            password="TestPassword123!",
        )

        self.seller = SellerProfile.objects.create(
            user=seller_user,
            business_name="Resend Test Seller",
            is_verified=True,
        )

        self.payout = SellerPayout.objects.create(
            seller=self.seller,
            gross_amount=Decimal("55000.00"),
            commission_amount=Decimal("5000.00"),
            amount=Decimal("50000.00"),
            currency="TZS",
            phone_number="255700000000",
            account_name="Resend Test Seller",
            channel_provider="Vodacom",
            order_reference="EXX-RESEND-001",
            status=SellerPayout.STATUS_FAILED,
        )


    def test_unresolved_previous_attempt_blocks_resend(self):
        now = timezone.now()

        SellerPayoutAttempt.objects.create(
            payout=self.payout,
            external_reference_id="AX-RESEND-UNKNOWN-001",
            status=SellerPayoutAttempt.STATUS_UNKNOWN,
            submitting_at=now,
            gateway_status=(
                SellerPayoutAttempt.GATEWAY_STATUS_PENDING
            ),
        )

        result = request_payout_resend(
            payout_id=self.payout.pk,
            requested_by=self.requester,
            reason="Requesting another transfer.",
        )

        self.assertFalse(result["success"])
        self.assertFalse(
            SellerPayoutAttempt.objects.filter(
                payout=self.payout,
                is_resend=True,
            ).exists()
        )


    def create_failed_attempt(self, reference="AX-RESEND-OLD-001"):
        now = timezone.now()

        return SellerPayoutAttempt.objects.create(
            payout=self.payout,
            external_reference_id=reference,
            pg_reference_id=f"PG-{reference}",
            status=SellerPayoutAttempt.STATUS_ACCEPTED,
            submitting_at=now,
            completed_at=now,
            gateway_status=(
                SellerPayoutAttempt.GATEWAY_STATUS_FAILED
            ),
            verified_at=now,
            gateway_response={"status": "failed"},
        )


    def test_superuser_can_request_resend_after_verified_failure(self):
        self.create_failed_attempt()

        result = request_payout_resend(
            payout_id=self.payout.pk,
            requested_by=self.requester,
            reason="AzamPay confirmed the previous transfer failed.",
        )

        self.assertTrue(result["success"])

        attempt = SellerPayoutAttempt.objects.get(
            payout=self.payout,
            is_resend=True,
        )

        self.assertEqual(
            attempt.status,
            SellerPayoutAttempt.STATUS_AWAITING_APPROVAL,
        )
        self.assertEqual(attempt.resend_requested_by, self.requester)
        self.assertEqual(
            attempt.authorization_reason,
            "AzamPay confirmed the previous transfer failed.",
        )

        self.payout.refresh_from_db()
        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_FAILED,
        )


    def test_successful_previous_attempt_blocks_resend(self):
        now = timezone.now()

        SellerPayoutAttempt.objects.create(
            payout=self.payout,
            external_reference_id="AX-RESEND-SUCCESS-001",
            pg_reference_id="PG-RESEND-SUCCESS-001",
            status=SellerPayoutAttempt.STATUS_ACCEPTED,
            submitting_at=now,
            completed_at=now,
            gateway_status=(
                SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS
            ),
            verified_at=now,
            gateway_response={"status": "success"},
        )

        result = request_payout_resend(
            payout_id=self.payout.pk,
            requested_by=self.requester,
            reason="Requesting another transfer.",
        )

        self.assertFalse(result["success"])
        self.assertFalse(
            SellerPayoutAttempt.objects.filter(
                payout=self.payout,
                is_resend=True,
            ).exists()
        )


    def test_resend_rejected_when_no_previous_attempt_exists(self):
        result = request_payout_resend(
            payout_id=self.payout.pk,
            requested_by=self.requester,
            reason="Requesting another transfer.",
        )

        self.assertFalse(result["success"])
        self.assertFalse(
            SellerPayoutAttempt.objects.filter(
                payout=self.payout,
                is_resend=True,
            ).exists()
        )


    def test_regular_user_cannot_request_resend(self):
        self.create_failed_attempt()

        result = request_payout_resend(
            payout_id=self.payout.pk,
            requested_by=self.regular_user,
            reason="Requesting another transfer.",
        )

        self.assertFalse(result["success"])
        self.assertFalse(
            SellerPayoutAttempt.objects.filter(
                payout=self.payout,
                is_resend=True,
            ).exists()
        )


    def test_duplicate_pending_resend_request_is_rejected(self):
        self.create_failed_attempt()

        first = request_payout_resend(
            payout_id=self.payout.pk,
            requested_by=self.requester,
            reason="First resend request.",
        )

        second = request_payout_resend(
            payout_id=self.payout.pk,
            requested_by=self.requester,
            reason="Second resend request.",
        )

        self.assertTrue(first["success"])
        self.assertFalse(second["success"])

        self.assertEqual(
            SellerPayoutAttempt.objects.filter(
                payout=self.payout,
                is_resend=True,
            ).count(),
            1,
        )


    def test_failed_gateway_status_without_verification_blocks_resend(self):
        now = timezone.now()

        SellerPayoutAttempt.objects.create(
            payout=self.payout,
            external_reference_id="AX-RESEND-UNVERIFIED-001",
            status=SellerPayoutAttempt.STATUS_ACCEPTED,
            submitting_at=now,
            gateway_status=(
                SellerPayoutAttempt.GATEWAY_STATUS_FAILED
            ),
            verified_at=None,
        )

        result = request_payout_resend(
            payout_id=self.payout.pk,
            requested_by=self.requester,
            reason="Requesting another transfer.",
        )

        self.assertFalse(result["success"])
        self.assertFalse(
            SellerPayoutAttempt.objects.filter(
                payout=self.payout,
                is_resend=True,
            ).exists()
        )
