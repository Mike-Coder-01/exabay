from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, Client
from django.urls import reverse
from django.utils import timezone

from users.models import SellerProfile

from control_panel.models import (
    SellerPayout,
    SellerPayoutAttempt,
)


User = get_user_model()


class PayoutResendViewTests(TestCase):

    def setUp(self):
        self.requester = User.objects.create_superuser(
            username="resend_view_requester",
            email="requester@example.com",
            password="TestPassword123!",
        )

        self.approver = User.objects.create_superuser(
            username="resend_view_approver",
            email="approver@example.com",
            password="TestPassword123!",
        )

        self.regular_user = User.objects.create_user(
            username="resend_view_regular",
            email="regular@example.com",
            password="TestPassword123!",
        )

        seller_user = User.objects.create_user(
            username="resend_view_seller",
            email="seller@example.com",
            password="TestPassword123!",
        )

        seller = SellerProfile.objects.create(
            user=seller_user,
            business_name="Resend View Test Seller",
            is_verified=True,
        )

        self.payout = SellerPayout.objects.create(
            seller=seller,
            gross_amount=Decimal("55000.00"),
            commission_amount=Decimal("5000.00"),
            amount=Decimal("50000.00"),
            currency="TZS",
            phone_number="255700000000",
            account_name="Resend View Test Seller",
            channel_provider="Vodacom",
            order_reference="EXX-RESEND-VIEW-001",
            status=SellerPayout.STATUS_FAILED,
        )

        now = timezone.now()

        self.old_attempt = SellerPayoutAttempt.objects.create(
            payout=self.payout,
            external_reference_id="AX-RESEND-VIEW-OLD",
            pg_reference_id="PG-RESEND-VIEW-OLD",
            status=SellerPayoutAttempt.STATUS_ACCEPTED,
            submitting_at=now,
            completed_at=now,
            verified_at=now,
            gateway_status=SellerPayoutAttempt.GATEWAY_STATUS_FAILED,
        )

        self.request_url = reverse(
            "control_panel:request_seller_payout_resend",
            args=[self.payout.pk],
        )

        self.resend_attempt = self.create_resend_request()

        self.decide_url = reverse(
            "control_panel:decide_seller_payout_resend",
            args=[self.resend_attempt.pk],
        )

        self.execute_url = reverse(
            "control_panel:execute_seller_payout_resend",
            args=[self.resend_attempt.pk],
        )

    def create_resend_request(self):
        from control_panel.services.payout_resend_requests import (
            request_payout_resend,
        )

        result = request_payout_resend(
            payout_id=self.payout.pk,
            requested_by=self.requester,
            reason="Previous transfer independently confirmed failed.",
        )

        self.assertTrue(result["success"])

        return SellerPayoutAttempt.objects.get(
            pk=result["attempt_id"]
        )

    def test_regular_user_cannot_request_resend(self):
        self.client.force_login(self.regular_user)

        response = self.client.post(
            self.request_url,
            {"reason": "Request another transfer after failure."},
        )

        self.assertNotEqual(response.status_code, 200)

        self.assertFalse(
            SellerPayoutAttempt.objects.filter(
                payout=self.payout,
                is_resend=True,
            ).count() > 1
        )

    def test_superuser_can_request_resend(self):
        self.resend_attempt.delete()
        self.client.force_login(self.approver)

        response = self.client.post(
            self.request_url,
            {"reason": "Previous transfer independently confirmed failed."},
        )

        self.assertEqual(response.status_code, 302)

        self.assertEqual(
            SellerPayoutAttempt.objects.filter(
                payout=self.payout,
                is_resend=True,
            ).count(),
            1,
        )

    def test_requester_cannot_approve_own_resend(self):
        self.client.force_login(self.requester)

        response = self.client.post(
            self.decide_url,
            {
                "decision": "approve",
                "approval_notes": "Attempted self-approval.",
            },
        )

        self.assertEqual(response.status_code, 302)

        self.resend_attempt.refresh_from_db()

        self.assertEqual(
            self.resend_attempt.status,
            SellerPayoutAttempt.STATUS_AWAITING_APPROVAL,
        )

        self.assertIsNone(
            self.resend_attempt.resend_approved_by_id
        )

    def test_different_superuser_can_approve_resend(self):
        self.client.force_login(self.approver)

        response = self.client.post(
            self.decide_url,
            {
                "decision": "approve",
                "approval_notes": "Previous transfer failure independently verified.",
            },
        )

        self.assertEqual(response.status_code, 302)

        self.resend_attempt.refresh_from_db()

        self.assertEqual(
            self.resend_attempt.status,
            SellerPayoutAttempt.STATUS_CLAIMED,
        )

        self.assertEqual(
            self.resend_attempt.resend_approved_by,
            self.approver,
        )

    def test_regular_user_cannot_approve_resend(self):
        self.client.force_login(self.regular_user)

        response = self.client.post(
            self.decide_url,
            {
                "decision": "approve",
                "approval_notes": "Unauthorized approval attempt.",
            },
        )

        self.assertNotEqual(response.status_code, 200)

        self.resend_attempt.refresh_from_db()

        self.assertEqual(
            self.resend_attempt.status,
            SellerPayoutAttempt.STATUS_AWAITING_APPROVAL,
        )

    def test_regular_user_cannot_execute_resend(self):
        self.client.force_login(self.regular_user)

        response = self.client.post(self.execute_url)

        self.assertNotEqual(response.status_code, 200)

        self.assertEqual(
            self.resend_attempt.status,
            SellerPayoutAttempt.STATUS_AWAITING_APPROVAL,
        )

    @patch(
        "control_panel.views.execute_approved_payout_resend"
    )
    def test_execution_view_calls_service_for_authorized_post(
        self,
        mock_execute,
    ):
        self.client.force_login(self.approver)

        self.resend_attempt.status = SellerPayoutAttempt.STATUS_CLAIMED
        self.resend_attempt.resend_approved_by = self.approver
        self.resend_attempt.resend_approved_at = timezone.now()
        self.resend_attempt.save()

        mock_execute.return_value = {
            "success": True,
            "message": "Test execution accepted.",
        }

        response = self.client.post(self.execute_url)

        self.assertEqual(response.status_code, 302)

        mock_execute.assert_called_once_with(
            attempt_id=self.resend_attempt.pk,
            executed_by=self.approver,
        )

    def test_csrf_protection(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.approver)

        response = client.post(
            self.request_url,
            {"reason": "Previous transfer independently confirmed failed."},
        )

        self.assertEqual(response.status_code, 403)
