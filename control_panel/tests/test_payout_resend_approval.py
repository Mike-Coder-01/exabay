
from decimal import Decimal
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.test import TestCase
from users.models import SellerProfile
from control_panel.models import (
    SellerPayout,
    SellerPayoutAttempt,
)
from control_panel.services.payout_resend_requests import (
    request_payout_resend,
)
from control_panel.services.payout_resend_approval import (
    decide_payout_resend,
)

class PayoutResendApprovalTests(TestCase):

    def setUp(self):
        User = get_user_model()

        self.requester = User.objects.create_superuser(
            username="resend_approval_requester",
            email="resend-requester-approval@example.com",
            password="TestPassword123!",
        )

        self.approver = User.objects.create_superuser(
            username="resend_approval_approver",
            email="resend-approver-approval@example.com",
            password="TestPassword123!",
        )

        self.regular_user = User.objects.create_user(
            username="resend_approval_regular",
            email="resend-regular-approval@example.com",
            password="TestPassword123!",
        )

        seller_user = User.objects.create_user(
            username="resend_approval_seller",
            email="resend-seller-approval@example.com",
            password="TestPassword123!",
        )

        seller = SellerProfile.objects.create(
            user=seller_user,
            business_name="Resend Approval Test Seller",
            is_verified=True,
        )

        self.payout = SellerPayout.objects.create(
            seller=seller,
            gross_amount=Decimal("55000.00"),
            commission_amount=Decimal("5000.00"),
            amount=Decimal("50000.00"),
            currency="TZS",
            phone_number="255700000000",
            account_name="Resend Approval Test Seller",
            channel_provider="Vodacom",
            order_reference="EXX-RESEND-APPROVAL-001",
            status=SellerPayout.STATUS_FAILED,
        )

        now = timezone.now()
        self.old_attempt = SellerPayoutAttempt.objects.create(
            payout=self.payout,
            external_reference_id="AX-RESEND-APPROVAL-OLD",
            pg_reference_id="PG-RESEND-APPROVAL-OLD",
            status=SellerPayoutAttempt.STATUS_ACCEPTED,
            submitting_at=now,
            verified_at=now,
            gateway_status=SellerPayoutAttempt.GATEWAY_STATUS_FAILED,
        )

        result = request_payout_resend(
            payout_id=self.payout.pk,
            requested_by=self.requester,
            reason="Previous transfer independently confirmed failed.",
        )

        self.assertTrue(result["success"])

        self.resend_attempt = SellerPayoutAttempt.objects.get(
            pk=result["attempt_id"]
        )

    def test_different_superuser_can_approve_resend(self):
        result = decide_payout_resend(
            attempt_id=self.resend_attempt.pk,
            decided_by=self.approver,
            decision="approve",
            approval_notes=(
                "Previous transfer failure was independently verified."
            ),
        )

        self.assertTrue(result["success"])

        self.resend_attempt.refresh_from_db()
        self.payout.refresh_from_db()

        self.assertEqual(
            self.resend_attempt.status,
            SellerPayoutAttempt.STATUS_CLAIMED,
        )

        self.assertEqual(
            self.resend_attempt.resend_approval_notes,
            "Previous transfer failure was independently verified.",
        )

        self.assertEqual(
            self.resend_attempt.resend_approved_by,
            self.approver,
        )

        self.assertIsNotNone(
            self.resend_attempt.resend_approved_at
        )

        self.assertEqual(
            self.payout.status,
            SellerPayout.STATUS_FAILED,
        )

        self.assertEqual(
            self.old_attempt.gateway_status,
            SellerPayoutAttempt.GATEWAY_STATUS_FAILED,
        )


    def test_requester_cannot_approve_own_resend(self):
        result = decide_payout_resend(
            attempt_id=self.resend_attempt.pk,
            decided_by=self.requester,
            decision="approve",
            approval_notes="Attempted self-approval.",
        )

        self.assertFalse(result["success"])

        self.resend_attempt.refresh_from_db()

        self.assertEqual(
            self.resend_attempt.status,
            SellerPayoutAttempt.STATUS_AWAITING_APPROVAL,
        )

        self.assertIsNone(self.resend_attempt.resend_approved_by_id)


    def test_regular_user_cannot_approve_resend(self):
        result = decide_payout_resend(
            attempt_id=self.resend_attempt.pk,
            decided_by=self.regular_user,
            decision="approve",
            approval_notes="Unauthorized approval attempt.",
        )

        self.assertFalse(result["success"])

        self.resend_attempt.refresh_from_db()

        self.assertEqual(
            self.resend_attempt.status,
            SellerPayoutAttempt.STATUS_AWAITING_APPROVAL,
        )


    def test_resend_cannot_be_approved_twice(self):
        first_result = decide_payout_resend(
            attempt_id=self.resend_attempt.pk,
            decided_by=self.approver,
            decision="approve",
            approval_notes="First approval.",
        )

        second_result = decide_payout_resend(
            attempt_id=self.resend_attempt.pk,
            decided_by=self.approver,
            decision="approve",
            approval_notes="Second approval attempt.",
        )

        self.assertTrue(first_result["success"])
        self.assertFalse(second_result["success"])

        self.resend_attempt.refresh_from_db()

        self.assertEqual(
            self.resend_attempt.status,
            SellerPayoutAttempt.STATUS_CLAIMED,
        )

        self.assertEqual(
            self.resend_attempt.resend_approved_by,
            self.approver,
        )

    def test_unresolved_previous_attempt_blocks_approval(self):
        now = timezone.now()

        SellerPayoutAttempt.objects.create(
            payout=self.payout,
            external_reference_id="AX-RESEND-UNRESOLVED",
            pg_reference_id="PG-RESEND-UNRESOLVED",
            status=SellerPayoutAttempt.STATUS_UNKNOWN,
            submitting_at=now,
            gateway_status=SellerPayoutAttempt.GATEWAY_STATUS_PENDING,
        )

        result = decide_payout_resend(
            attempt_id=self.resend_attempt.pk,
            decided_by=self.approver,
            decision="approve",
            approval_notes="Attempted approval with unresolved transfer.",
        )

        self.assertFalse(result["success"])

        self.resend_attempt.refresh_from_db()

        self.assertEqual(
            self.resend_attempt.status,
            SellerPayoutAttempt.STATUS_AWAITING_APPROVAL,
        )

    def test_successful_previous_attempt_blocks_approval(self):
        now = timezone.now()

        SellerPayoutAttempt.objects.create(
            payout=self.payout,
            external_reference_id="AX-RESEND-SUCCESS",
            pg_reference_id="PG-RESEND-SUCCESS",
            status=SellerPayoutAttempt.STATUS_ACCEPTED,
            submitting_at=now,
            verified_at=now,
            gateway_status=SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS,
        )

        result = decide_payout_resend(
            attempt_id=self.resend_attempt.pk,
            decided_by=self.approver,
            decision="approve",
            approval_notes="Attempted approval after successful transfer.",
        )

        self.assertFalse(result["success"])

        self.resend_attempt.refresh_from_db()

        self.assertEqual(
            self.resend_attempt.status,
            SellerPayoutAttempt.STATUS_AWAITING_APPROVAL,
        )

    def test_different_superuser_can_reject_resend(self):
        reason = "Evidence is insufficient for another transfer."

        result = decide_payout_resend(
            attempt_id=self.resend_attempt.pk,
            decided_by=self.approver,
            decision="reject",
            approval_notes=reason,
        )

        self.assertTrue(result["success"])

        self.resend_attempt.refresh_from_db()
        self.payout.refresh_from_db()

        self.assertEqual(
            self.resend_attempt.status,
            SellerPayoutAttempt.STATUS_REJECTED,
        )
        self.assertEqual(
            self.resend_attempt.resend_rejected_by,
            self.approver,
        )
        self.assertIsNotNone(self.resend_attempt.resend_rejected_at)
        self.assertEqual(
            self.resend_attempt.resend_rejection_reason,
            reason,
        )
        self.assertEqual(self.payout.status, SellerPayout.STATUS_FAILED)
        self.assertIsNone(self.resend_attempt.submitting_at)


    def test_requester_cannot_reject_own_resend(self):
        result = decide_payout_resend(
            attempt_id=self.resend_attempt.pk,
            decided_by=self.requester,
            decision="reject",
            approval_notes="Attempted self-rejection.",
        )

        self.assertFalse(result["success"])

        self.resend_attempt.refresh_from_db()

        self.assertEqual(
            self.resend_attempt.status,
            SellerPayoutAttempt.STATUS_AWAITING_APPROVAL,
        )
        self.assertIsNone(self.resend_attempt.resend_rejected_by_id)


    def test_rejected_resend_allows_new_request(self):
        rejection = decide_payout_resend(
            attempt_id=self.resend_attempt.pk,
            decided_by=self.approver,
            decision="reject",
            approval_notes="First request rejected.",
        )

        self.assertTrue(rejection["success"])

        new_request = request_payout_resend(
            payout_id=self.payout.pk,
            requested_by=self.approver,
            reason="Submitting a new request with additional review.",
        )

        self.assertTrue(new_request["success"])

        new_attempt = SellerPayoutAttempt.objects.get(
            pk=new_request["attempt_id"]
        )

        self.assertNotEqual(new_attempt.pk, self.resend_attempt.pk)
        self.assertEqual(
            new_attempt.status,
            SellerPayoutAttempt.STATUS_AWAITING_APPROVAL,
        )
        self.assertTrue(new_attempt.is_resend)
