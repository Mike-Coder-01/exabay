from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from control_panel.models import SellerPayout
from orders.models import Order, OrderItem, Payment, SellerFulfillment
from users.models import SellerProfile, SellerSettings


class SellerPayoutPreviewTests(TestCase):

    def setUp(self):
        User = get_user_model()

        self.admin = User.objects.create_superuser(
            username="preview_test_admin",
            email="preview-admin@example.com",
            password="TestPassword123!",
        )

        self.seller_user = User.objects.create_user(
            username="preview_test_seller",
            email="preview-seller@example.com",
            password="TestPassword123!",
        )

        self.buyer = User.objects.create_user(
            username="preview_test_buyer",
            email="preview-buyer@example.com",
            password="TestPassword123!",
        )

        self.seller = SellerProfile.objects.create(
            user=self.seller_user,
            business_name="Preview Test Seller",
            located_region="DSM",
            is_verified=True,
        )

        self.seller_settings = SellerSettings.objects.create(
            seller=self.seller,
            mobile_money_provider=SellerSettings.MOBILE_PROVIDER_MPESA,
            payout_phone_number="255700000000",
            payout_account_name="Preview Test Seller",
            payout_account_verified=True,
            payout_verified_at=timezone.now(),
        )

        self.product = self._create_product()

        self.order = Order.objects.create(
            user=self.buyer,
            total_amount=Decimal("1100.00"),
            status="paid",
        )

        Payment.objects.create(
            order=self.order,
            amount=Decimal("1100.00"),
            method="mobile_money",
            status="paid",
            transaction_id="PREVIEW-PAYMENT-001",
        )

        self.fulfillment = SellerFulfillment.objects.create(
            order=self.order,
            seller=self.seller,
            shipped_at=timezone.now() - timedelta(hours=61),
            release_at=timezone.now() - timedelta(hours=1),
        )

        self.item = OrderItem.objects.create(
            order=self.order,
            product=self.product,
            quantity=1,
            price=Decimal("1100.00"),
            seller_price=Decimal("1000.00"),
            fulfillment=self.fulfillment,
        )

        self.url = reverse(
            "control_panel:preview_seller_payout",
            args=[self.seller.pk],
        )

        self.client.force_login(self.admin)

    def _create_product(self):
        from products.models import Product

        return Product.objects.create(
            seller=self.seller,
            name="Preview Test Smartphone",
            description="Product for payout preview tests",
            seller_price=Decimal("1000.00"),
            price=Decimal("1100.00"),
            stock=5,
        )

    def test_valid_preview_is_saved_without_gateway_requests(self):
        with (
            patch("control_panel.views.lookup_seller_name") as mock_lookup,
            patch("control_panel.views.create_mobile_money_payout") as mock_transfer,
        ):
            response = self.client.post(self.url)

        self.assertEqual(response.status_code, 302)

        payout = SellerPayout.objects.get(
            seller=self.seller,
            status=SellerPayout.STATUS_PREVIEWED,
        )

        self.assertEqual(payout.amount, Decimal("1000.00"))
        self.assertEqual(payout.gross_amount, Decimal("1100.00"))
        self.assertEqual(payout.commission_amount, Decimal("100.00"))
        self.assertEqual(payout.channel_provider, "Vodacom")
        self.assertEqual(payout.currency, "TZS")

        self.assertEqual(
            payout.preview_response,
            {
                "provider": "AzamPay",
                "bankName": "Vodacom",
                "previewOnly": True,
                "gatewayFeeConfirmed": False,
            },
        )

        self.assertEqual(payout.clickpesa_fee, Decimal("0.00"))
        self.assertEqual(
            list(payout.order_items.values_list("pk", flat=True)),
            [self.item.pk],
        )

        self.assertIn(
            f"preview={payout.pk}",
            response.url,
        )

        mock_lookup.assert_not_called()
        mock_transfer.assert_not_called()

    def test_unsupported_provider_does_not_create_preview(self):
        self.seller_settings.mobile_money_provider = (
            SellerSettings.MOBILE_PROVIDER_OTHER
        )
        self.seller_settings.save()

        response = self.client.post(self.url)

        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            SellerPayout.objects.filter(seller=self.seller).exists()
        )

    def test_seller_amount_change_during_preview_is_rejected(self):
        from control_panel.views import seller_payable_items

        real_helper = seller_payable_items
        calls = 0

        def change_seller_amount(seller):
            nonlocal calls
            calls += 1

            if calls == 2:
                OrderItem.objects.filter(pk=self.item.pk).update(
                    seller_price=Decimal("900.00")
                )

            return real_helper(seller)

        with patch(
            "control_panel.views.seller_payable_items",
            side_effect=change_seller_amount,
        ):
            response = self.client.post(self.url)

        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            SellerPayout.objects.filter(seller=self.seller).exists()
        )

    def test_gross_amount_change_during_preview_is_rejected(self):
        from control_panel.views import seller_payable_items

        real_helper = seller_payable_items
        calls = 0

        def change_gross_amount(seller):
            nonlocal calls
            calls += 1

            if calls == 2:
                OrderItem.objects.filter(pk=self.item.pk).update(
                    price=Decimal("1200.00")
                )

            return real_helper(seller)

        with patch(
            "control_panel.views.seller_payable_items",
            side_effect=change_gross_amount,
        ):
            response = self.client.post(self.url)

        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            SellerPayout.objects.filter(seller=self.seller).exists()
        )
