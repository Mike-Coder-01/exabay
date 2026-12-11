from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from users.models import SellerProfile
from products.models import Category, Product
from orders.models import (
    Order,
    OrderItem,
    Payment,
    SellerFulfillment,
    FulfillmentDispute,
)


User = get_user_model()


class FulfillmentDisputeViewTests(TestCase):

    def setUp(self):
        self.admin = User.objects.create_superuser(
            username="dispute_admin",
            email="dispute_admin@example.com",
            password="TestPassword123!",
        )

        self.normal_user = User.objects.create_user(
            username="dispute_normal",
            email="normal@example.com",
            password="TestPassword123!",
        )

        self.buyer = User.objects.create_user(
            username="dispute_buyer",
            email="buyer@example.com",
            password="TestPassword123!",
        )

        self.seller_user = User.objects.create_user(
            username="dispute_seller",
            email="seller@example.com",
            password="TestPassword123!",
        )

        self.seller = SellerProfile.objects.create(
            user=self.seller_user,
            business_name="Dispute Test Seller",
            is_verified=True,
        )

        self.category = Category.objects.create(
            name="Dispute Test Category",
        )

        self.product = Product.objects.create(
            seller=self.seller,
            category=self.category,
            name="Dispute Test Product",
            description="Product used for dispute tests.",
            seller_price="50000.00",
            price="55000.00",
            stock=10,
        )

        self.order = Order.objects.create(
            user=self.buyer,
            total_amount="55000.00",
            status="paid",
        )

        Payment.objects.create(
            order=self.order,
            amount="55000.00",
            method="mobile_money",
            status="paid",
            transaction_id="DISPUTE-TEST-001",
        )

        self.fulfillment = SellerFulfillment.objects.create(
            order=self.order,
            seller=self.seller,
            dispute_status=SellerFulfillment.DISPUTE_OPEN,
        )

        self.order_item = OrderItem.objects.create(
            order=self.order,
            product=self.product,
            quantity=1,
            price="55000.00",
            seller_price="50000.00",
            fulfillment=self.fulfillment,
        )

        self.dispute = FulfillmentDispute.objects.create(
            fulfillment=self.fulfillment,
            reason="The delivered product was damaged.",
        )

        self.url = reverse(
            "control_panel:review_fulfillment_dispute",
            args=[self.dispute.pk],
        )

    def decision_payload(self, decision):
        return {
            "decision": decision,
            "resolution_notes": (
                "The evidence was reviewed and this decision "
                "is based on the submitted complaint."
            ),
        }

    def test_superuser_can_open_dispute_review_page(self):
        self.client.force_login(self.admin)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            "The delivered product was damaged.",
        )

    def test_normal_user_cannot_open_dispute_review_page(self):
        self.client.force_login(self.normal_user)

        response = self.client.get(self.url)

        self.assertNotEqual(response.status_code, 200)

    def test_release_decision_is_recorded_by_single_superuser(self):
        self.client.force_login(self.admin)

        with patch(
            "control_panel.views._queue_dispute_resolution_sms"
        ) as queue_sms:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    self.url,
                    self.decision_payload(
                        FulfillmentDispute.RESOLUTION_RELEASE
                    ),
                )

        self.assertEqual(response.status_code, 302)

        self.dispute.refresh_from_db()
        self.fulfillment.refresh_from_db()

        self.assertEqual(
            self.dispute.resolution_outcome,
            FulfillmentDispute.RESOLUTION_RELEASE,
        )
        self.assertEqual(self.dispute.resolved_by, self.admin)
        self.assertIsNotNone(self.dispute.resolved_at)
        self.assertTrue(self.dispute.resolution_notes)
        self.assertEqual(
            self.fulfillment.dispute_status,
            SellerFulfillment.DISPUTE_RELEASE,
        )

        queue_sms.assert_called_once_with(
            self.fulfillment.pk,
            FulfillmentDispute.RESOLUTION_RELEASE,
        )

    def test_refund_approval_is_recorded_without_claiming_refund_paid(self):
        self.client.force_login(self.admin)

        with patch(
            "control_panel.views._queue_dispute_resolution_sms"
        ) as queue_sms:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    self.url,
                    self.decision_payload(
                        FulfillmentDispute.RESOLUTION_REFUND
                    ),
                )

        self.assertEqual(response.status_code, 302)

        self.dispute.refresh_from_db()
        self.fulfillment.refresh_from_db()

        self.assertEqual(
            self.dispute.resolution_outcome,
            FulfillmentDispute.RESOLUTION_REFUND,
        )
        self.assertEqual(self.dispute.resolved_by, self.admin)
        self.assertIsNotNone(self.dispute.resolved_at)
        self.assertEqual(
            self.fulfillment.dispute_status,
            SellerFulfillment.DISPUTE_REFUND,
        )

        # Approval records the decision only.
        # It must not mark a refund as already paid.
        queue_sms.assert_called_once_with(
            self.fulfillment.pk,
            FulfillmentDispute.RESOLUTION_REFUND,
        )

    def test_decision_notes_are_mandatory(self):
        self.client.force_login(self.admin)

        response = self.client.post(
            self.url,
            {
                "decision": FulfillmentDispute.RESOLUTION_RELEASE,
                "resolution_notes": "",
            },
        )

        self.assertEqual(response.status_code, 200)

        self.dispute.refresh_from_db()
        self.fulfillment.refresh_from_db()

        self.assertEqual(self.dispute.resolution_outcome, "")
        self.assertIsNone(self.dispute.resolved_at)
        self.assertEqual(
            self.fulfillment.dispute_status,
            SellerFulfillment.DISPUTE_OPEN,
        )

    def test_short_decision_notes_are_rejected(self):
        self.client.force_login(self.admin)

        response = self.client.post(
            self.url,
            {
                "decision": FulfillmentDispute.RESOLUTION_RELEASE,
                "resolution_notes": "Too short",
            },
        )

        self.assertEqual(response.status_code, 200)

        self.dispute.refresh_from_db()

        self.assertEqual(self.dispute.resolution_outcome, "")
        self.assertIsNone(self.dispute.resolved_at)

    def test_duplicate_decision_is_blocked(self):
        self.client.force_login(self.admin)

        first_response = self.client.post(
            self.url,
            self.decision_payload(
                FulfillmentDispute.RESOLUTION_RELEASE
            ),
        )

        self.dispute.refresh_from_db()
        original_resolved_at = self.dispute.resolved_at

        second_response = self.client.post(
            self.url,
            self.decision_payload(
                FulfillmentDispute.RESOLUTION_REFUND
            ),
        )

        self.dispute.refresh_from_db()
        self.fulfillment.refresh_from_db()

        self.assertEqual(first_response.status_code, 302)
        self.assertEqual(second_response.status_code, 302)

        self.assertEqual(
            self.dispute.resolution_outcome,
            FulfillmentDispute.RESOLUTION_RELEASE,
        )
        self.assertEqual(
            self.dispute.resolved_at,
            original_resolved_at,
        )
        self.assertEqual(
            self.fulfillment.dispute_status,
            SellerFulfillment.DISPUTE_RELEASE,
        )
