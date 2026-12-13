
from decimal import Decimal
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from users.models import SellerProfile
from control_panel.services.buyer_refund_callback_rate_limit import (
    allow_buyer_refund_callback,
)
from products.models import Category, Product
from orders.models import (
    Order,
    OrderItem,
    Payment,
    SellerFulfillment,
    FulfillmentDispute,
    BuyerRefund,
    BuyerRefundRecoveryAudit,
)
from control_panel.services.buyer_refunds import (
    calculate_buyer_refund,
    process_buyer_refund,
)
from control_panel.services.azampay_buyer_refund_callbacks import (
    verify_buyer_refund_callback,
)

User = get_user_model()


TEST_AZAMPAY_SETTINGS = {
    "AZAMPAY_DISBURSEMENT_SOURCE": {
        "countryCode": "TZ",
        "fullName": "Exxabay Test Wallet",
        "bankName": "Azampesa",
        "accountNumber": "TEST-WALLET-001",
        "currency": "TZS",
    },
    "AZAMPAY_DISBURSEMENT_PUBLIC_KEY": "TEST-PUBLIC-KEY",
}


class BuyerRefundServiceTests(TestCase):
    def test_generated_external_reference_is_30_characters(self):
        generator = BuyerRefund._meta.get_field("external_reference_id").default
        reference = generator()
        self.assertEqual(len(reference), 30)
        self.assertTrue(reference.startswith("BR"))
        self.assertNotEqual(reference, generator())



    def setUp(self):
        self.admin = User.objects.create_superuser(
            username="buyer_refund_admin",
            email="buyer_refund_admin@example.com",
            password="TestPassword123!",
        )

        self.buyer = User.objects.create_user(
            username="buyer_refund_buyer",
            email="buyer_refund_buyer@example.com",
            password="TestPassword123!",
        )

        self.seller_user = User.objects.create_user(
            username="buyer_refund_seller",
            email="buyer_refund_seller@example.com",
            password="TestPassword123!",
        )

        self.seller = SellerProfile.objects.create(
            user=self.seller_user,
            business_name="Buyer Refund Test Seller",
            is_verified=True,
        )

        self.category = Category.objects.create(
            name="Buyer Refund Test Category",
        )

        self.product = Product.objects.create(
            seller=self.seller,
            category=self.category,
            name="Buyer Refund Test Product",
            description="Product used for buyer refund tests.",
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
            transaction_id="BUYER-REFUND-TEST-001",
        )

        self.fulfillment = SellerFulfillment.objects.create(
            order=self.order,
            seller=self.seller,
            dispute_status=SellerFulfillment.DISPUTE_REFUND,
        )

        OrderItem.objects.create(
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
            resolution_outcome=FulfillmentDispute.RESOLUTION_REFUND,
            resolution_notes="Refund approved after evidence review.",
            resolved_by=self.admin,
            resolved_at=timezone.now(),
        )

        self.refund = BuyerRefund.objects.create(
            dispute=self.dispute,
            phone_number="0712345678",
            network="mpesa",
            approved_amount=Decimal("55000.00"),
            fee_amount=Decimal("550.00"),
            net_amount=Decimal("54450.00"),
        )

    def successful_lookup_recipient(self):
        return {
            "account_name": "Test Buyer",
        }

    def successful_transfer_response(self):
        response = Mock(status_code=200)
        response.json.return_value = {
            "success": True,
            "pgReferenceId": "PG-BUYER-REFUND-001",
            "fspReferenceId": "FSP-BUYER-REFUND-001",
            "status": "processing",
        }
        return response

    # --------------------------------------------------
    # REFUND CALCULATION TESTS
    # --------------------------------------------------

    def test_refund_fee_and_net_amount_are_calculated_correctly(self):
        amount, fee, net = calculate_buyer_refund(
            Decimal("100000.00")
        )

        self.assertEqual(amount, Decimal("100000.00"))
        self.assertEqual(fee, Decimal("1000"))
        self.assertEqual(net, Decimal("99000.00"))

    def test_small_refund_fee_can_round_to_zero(self):
        amount, fee, net = calculate_buyer_refund(
            Decimal("1.00")
        )

        self.assertEqual(amount, Decimal("1.00"))
        self.assertEqual(fee, Decimal("0"))
        self.assertEqual(net, Decimal("1.00"))

    # --------------------------------------------------
    # REFUND SERVICE TESTS
    # --------------------------------------------------

    @override_settings(**TEST_AZAMPAY_SETTINGS)
    def test_name_lookup_failure_keeps_refund_approved(self):
        with (
            patch(
                "control_panel.services.buyer_refunds.generate_disbursement_token",
                return_value="fake-token",
            ),
            patch(
                "control_panel.services.buyer_refunds.generate_disbursement_checksum",
                return_value="fake-checksum",
            ),
            patch(
                "control_panel.services.buyer_refunds.lookup_seller_name",
                side_effect=RuntimeError("Simulated NameLookup failure"),
            ) as mock_lookup,
            patch(
                "control_panel.services.buyer_refunds.create_mobile_money_payout"
            ) as mock_transfer,
        ):
            result = process_buyer_refund(
                self.refund.pk,
                self.admin,
            )

        self.assertFalse(result)
        mock_lookup.assert_called_once()
        mock_transfer.assert_not_called()

        self.refund.refresh_from_db()

        self.assertEqual(self.refund.status, "approved")
        self.assertIsNone(self.refund.processed_by)
        self.assertIsNone(self.refund.processed_at)

    @override_settings(**TEST_AZAMPAY_SETTINGS)
    def test_recipient_verification_failure_prevents_transfer(self):
        with (
            patch(
                "control_panel.services.buyer_refunds.generate_disbursement_token",
                return_value="fake-token",
            ),
            patch(
                "control_panel.services.buyer_refunds.generate_disbursement_checksum",
                return_value="fake-checksum",
            ),
            patch(
                "control_panel.services.buyer_refunds.lookup_seller_name",
                return_value=Mock(status_code=200),
            ),
            patch(
                "control_panel.services.buyer_refunds.validate_payout_account_lookup",
                return_value=None,
            ),
            patch(
                "control_panel.services.buyer_refunds.create_mobile_money_payout"
            ) as mock_transfer,
        ):
            result = process_buyer_refund(
                self.refund.pk,
                self.admin,
            )

        self.assertFalse(result)
        mock_transfer.assert_not_called()

        self.refund.refresh_from_db()

        self.assertEqual(self.refund.status, "approved")
        self.assertIsNone(self.refund.processed_at)

    @override_settings(**TEST_AZAMPAY_SETTINGS)
    def test_successful_submission_records_processing_not_refunded(self):
        with (
            patch(
                "control_panel.services.buyer_refunds.generate_disbursement_token",
                return_value="fake-token",
            ),
            patch(
                "control_panel.services.buyer_refunds.generate_disbursement_checksum",
                return_value="fake-checksum",
            ),
            patch(
                "control_panel.services.buyer_refunds.lookup_seller_name",
                return_value=Mock(status_code=200),
            ) as mock_lookup,
            patch(
                "control_panel.services.buyer_refunds.validate_payout_account_lookup",
                return_value=self.successful_lookup_recipient(),
            ),
            patch(
                "control_panel.services.buyer_refunds.create_mobile_money_payout",
                return_value=self.successful_transfer_response(),
            ) as mock_transfer,
        ):
            result = process_buyer_refund(
                self.refund.pk,
                self.admin,
            )

        self.assertTrue(result)
        mock_lookup.assert_called_once()
        mock_transfer.assert_called_once()

        self.refund.refresh_from_db()

        self.assertEqual(self.refund.status, "processing")
        self.assertEqual(
            self.refund.provider_reference_id,
            "PG-BUYER-REFUND-001",
        )
        self.assertEqual(self.refund.provider_status, "accepted")
        self.assertEqual(self.refund.recipient_name, "Test Buyer")
        self.assertEqual(self.refund.processed_by, self.admin)
        self.assertIsNotNone(self.refund.processed_at)
        self.assertTrue(self.refund.gateway_response)
        self.assertNotEqual(self.refund.status, "refunded")

    @override_settings(**TEST_AZAMPAY_SETTINGS)
    def test_transfer_exception_records_unknown_and_cannot_be_retried(self):
        with (
            patch(
                "control_panel.services.buyer_refunds.generate_disbursement_token",
                return_value="fake-token",
            ),
            patch(
                "control_panel.services.buyer_refunds.generate_disbursement_checksum",
                return_value="fake-checksum",
            ),
            patch(
                "control_panel.services.buyer_refunds.lookup_seller_name",
                return_value=Mock(status_code=200),
            ),
            patch(
                "control_panel.services.buyer_refunds.validate_payout_account_lookup",
                return_value=self.successful_lookup_recipient(),
            ),
            patch(
                "control_panel.services.buyer_refunds.create_mobile_money_payout",
                side_effect=RuntimeError("Simulated transfer timeout"),
            ) as mock_transfer,
        ):
            first_result = process_buyer_refund(
                self.refund.pk,
                self.admin,
            )

            second_result = process_buyer_refund(
                self.refund.pk,
                self.admin,
            )

        self.assertFalse(first_result)
        self.assertFalse(second_result)
        mock_transfer.assert_called_once()

        self.refund.refresh_from_db()

        self.assertEqual(self.refund.status, "unknown")
        self.assertEqual(self.refund.provider_status, "unknown")
        self.assertEqual(self.refund.processed_by, self.admin)
        self.assertIsNotNone(self.refund.processed_at)

    @override_settings(**TEST_AZAMPAY_SETTINGS)
    def test_changed_refund_details_during_lookup_prevent_transfer(self):
        def change_refund_phone(*args, **kwargs):
            BuyerRefund.objects.filter(pk=self.refund.pk).update(
                phone_number="0711111111"
            )
            return Mock(status_code=200)

        with (
            patch(
                "control_panel.services.buyer_refunds.generate_disbursement_token",
                return_value="fake-token",
            ),
            patch(
                "control_panel.services.buyer_refunds.generate_disbursement_checksum",
                return_value="fake-checksum",
            ),
            patch(
                "control_panel.services.buyer_refunds.lookup_seller_name",
                side_effect=change_refund_phone,
            ),
            patch(
                "control_panel.services.buyer_refunds.validate_payout_account_lookup",
                return_value=self.successful_lookup_recipient(),
            ),
            patch(
                "control_panel.services.buyer_refunds.create_mobile_money_payout"
            ) as mock_transfer,
        ):
            result = process_buyer_refund(
                self.refund.pk,
                self.admin,
            )

        self.assertFalse(result)
        mock_transfer.assert_not_called()

        self.refund.refresh_from_db()

        self.assertEqual(self.refund.status, "approved")
        self.assertEqual(self.refund.phone_number, "0711111111")
        self.assertIsNone(self.refund.processed_at)

    @override_settings(**TEST_AZAMPAY_SETTINGS)
    def test_token_failure_keeps_refund_approved(self):
        with (
            patch(
                "control_panel.services.buyer_refunds.generate_disbursement_token",
                return_value=None,
            ),
            patch(
                "control_panel.services.buyer_refunds.create_mobile_money_payout"
            ) as mock_transfer,
        ):
            result = process_buyer_refund(
                self.refund.pk,
                self.admin,
            )

        self.assertFalse(result)
        mock_transfer.assert_not_called()

        self.refund.refresh_from_db()
        self.assertEqual(self.refund.status, "approved")
        self.assertIsNone(self.refund.processed_at)

    @override_settings(**TEST_AZAMPAY_SETTINGS)
    def test_gateway_response_without_reference_becomes_unknown(self):
        response = Mock(status_code=200)
        response.json.return_value = {
            "success": True,
            "status": "processing",
        }

        with (
            patch(
                "control_panel.services.buyer_refunds.generate_disbursement_token",
                return_value="fake-token",
            ),
            patch(
                "control_panel.services.buyer_refunds.generate_disbursement_checksum",
                return_value="fake-checksum",
            ),
            patch(
                "control_panel.services.buyer_refunds.lookup_seller_name",
                return_value=Mock(status_code=200),
            ),
            patch(
                "control_panel.services.buyer_refunds.validate_payout_account_lookup",
                return_value=self.successful_lookup_recipient(),
            ),
            patch(
                "control_panel.services.buyer_refunds.create_mobile_money_payout",
                return_value=response,
            ) as mock_transfer,
        ):
            result = process_buyer_refund(
                self.refund.pk,
                self.admin,
            )

        self.assertFalse(result)
        mock_transfer.assert_called_once()

        self.refund.refresh_from_db()
        self.assertEqual(self.refund.status, "unknown")
        self.assertEqual(self.refund.provider_status, "unknown")
        self.assertEqual(
            self.refund.gateway_response["success"],
            True,
        )

    @override_settings(**TEST_AZAMPAY_SETTINGS)
    def test_gateway_rejection_becomes_failed(self):
        response = Mock(status_code=400)
        response.json.return_value = {
            "success": False,
            "message": "Transfer rejected",
        }

        with (
            patch(
                "control_panel.services.buyer_refunds.generate_disbursement_token",
                return_value="fake-token",
            ),
            patch(
                "control_panel.services.buyer_refunds.generate_disbursement_checksum",
                return_value="fake-checksum",
            ),
            patch(
                "control_panel.services.buyer_refunds.lookup_seller_name",
                return_value=Mock(status_code=200),
            ),
            patch(
                "control_panel.services.buyer_refunds.validate_payout_account_lookup",
                return_value=self.successful_lookup_recipient(),
            ),
            patch(
                "control_panel.services.buyer_refunds.create_mobile_money_payout",
                return_value=response,
            ),
        ):
            result = process_buyer_refund(
                self.refund.pk,
                self.admin,
            )

        self.assertFalse(result)

        self.refund.refresh_from_db()
        self.assertEqual(self.refund.status, "failed")
        self.assertEqual(self.refund.provider_status, "failed")
        self.assertEqual(
            self.refund.gateway_response["message"],
            "Transfer rejected",
        )

    @override_settings(**TEST_AZAMPAY_SETTINGS)
    def test_amount_mismatch_prevents_transfer(self):
        BuyerRefund.objects.filter(pk=self.refund.pk).update(
            net_amount=Decimal("50000.00")
        )

        with (
            patch(
                "control_panel.services.buyer_refunds.generate_disbursement_token"
            ) as mock_token,
            patch(
                "control_panel.services.buyer_refunds.create_mobile_money_payout"
            ) as mock_transfer,
        ):
            result = process_buyer_refund(
                self.refund.pk,
                self.admin,
            )

        self.assertFalse(result)
        mock_token.assert_not_called()
        mock_transfer.assert_not_called()

        self.refund.refresh_from_db()
        self.assertEqual(self.refund.status, "approved")


    # --------------------------------------------------
    # VERIFIED BUYER REFUND RECOVERY TESTS
    # --------------------------------------------------

    def test_verified_azampay_reference_rejection_can_be_recovered(self):
        old_reference = self.refund.external_reference_id
        rejection = {
            "status": None,
            "message": (
                "The field ExternalReferenceId must be a string "
                "with a maximum length of 30."
            ),
            "success": False,
            "statusCode": 400,
            "pgReferenceId": None,
        }

        BuyerRefund.objects.filter(pk=self.refund.pk).update(
            status="unknown",
            provider_status="unknown",
            gateway_response=rejection,
        )

        self.client.force_login(self.admin)

        with patch(
            "control_panel.services.buyer_refunds.create_mobile_money_payout"
        ) as mock_transfer:
            response = self.client.post(
                reverse(
                    "control_panel:recover_buyer_refund",
                    args=[self.refund.pk],
                )
            )

        self.assertEqual(response.status_code, 302)
        mock_transfer.assert_not_called()

        self.refund.refresh_from_db()
        audit = BuyerRefundRecoveryAudit.objects.get(refund=self.refund)

        self.assertEqual(self.refund.status, "failed")
        self.assertEqual(self.refund.provider_status, "failed")
        self.assertEqual(len(self.refund.external_reference_id), 30)
        self.assertTrue(self.refund.external_reference_id.startswith("BR"))
        self.assertNotEqual(self.refund.external_reference_id, old_reference)

        self.assertEqual(audit.previous_external_reference, old_reference)
        self.assertEqual(audit.original_gateway_response, rejection)
        self.assertEqual(audit.recovered_by, self.admin)

    def test_recovery_rejects_different_gateway_error(self):
        BuyerRefund.objects.filter(pk=self.refund.pk).update(
            status="unknown",
            gateway_response={
                "success": False,
                "statusCode": 400,
                "message": "Transfer rejected",
                "pgReferenceId": None,
            },
        )
        old_reference = self.refund.external_reference_id
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse(
                "control_panel:recover_buyer_refund",
                args=[self.refund.pk],
            )
        )

        self.assertEqual(response.status_code, 302)
        self.refund.refresh_from_db()
        self.assertEqual(self.refund.status, "unknown")
        self.assertEqual(self.refund.external_reference_id, old_reference)
        self.assertFalse(
            BuyerRefundRecoveryAudit.objects.filter(
                refund=self.refund
            ).exists()
        )

    def test_recovery_rejects_refund_with_provider_reference(self):
        BuyerRefund.objects.filter(pk=self.refund.pk).update(
            status="unknown",
            provider_reference_id="PG-EXISTING-REFERENCE",
            gateway_response={
                "success": False,
                "statusCode": 400,
                "message": (
                    "The field ExternalReferenceId must be a string "
                    "with a maximum length of 30."
                ),
                "pgReferenceId": None,
            },
        )
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse(
                "control_panel:recover_buyer_refund",
                args=[self.refund.pk],
            )
        )

        self.assertEqual(response.status_code, 302)
        self.refund.refresh_from_db()
        self.assertEqual(self.refund.status, "unknown")
        self.assertFalse(
            BuyerRefundRecoveryAudit.objects.filter(
                refund=self.refund
            ).exists()
        )

    def test_ordinary_failed_refund_cannot_be_retried(self):
        self.refund.status = "failed"
        self.refund.save(update_fields=["status"])

        with patch(
            "control_panel.services.buyer_refunds.create_mobile_money_payout"
        ) as mock_transfer:
            result = process_buyer_refund(self.refund.pk, self.admin)

        self.assertFalse(result)
        mock_transfer.assert_not_called()

        self.refund.refresh_from_db()
        self.assertEqual(self.refund.status, "failed")
        self.assertFalse(
            BuyerRefundRecoveryAudit.objects.filter(
                refund=self.refund
            ).exists()
        )

    # --------------------------------------------------
    # BUYER REFUND VIEW TESTS
    # --------------------------------------------------

    def test_admin_can_open_buyer_refund_page(self):
        self.refund.delete()
        self.client.force_login(self.admin)

        response = self.client.get(
            reverse(
                "control_panel:create_buyer_refund",
                args=[self.dispute.pk],
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["eligible_amount"],
            Decimal("55000.00"),
        )
        self.assertIsNotNone(response.context["form"])

    def test_admin_can_create_buyer_refund(self):
        self.refund.delete()
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse(
                "control_panel:create_buyer_refund",
                args=[self.dispute.pk],
            ),
            {
                "phone_number": "0712345678",
                "network": "mpesa",
                "approved_amount": "50000",
            },
        )

        self.assertRedirects(
            response,
            reverse(
                "control_panel:create_buyer_refund",
                args=[self.dispute.pk],
            ),
        )

        refund = BuyerRefund.objects.get(dispute=self.dispute)

        self.assertEqual(refund.phone_number, "0712345678")
        self.assertEqual(refund.network, "mpesa")
        self.assertEqual(refund.approved_amount, Decimal("50000"))
        self.assertEqual(refund.fee_amount, Decimal("500"))
        self.assertEqual(refund.net_amount, Decimal("49500"))
        self.assertEqual(refund.status, "approved")

    def test_refund_above_eligible_amount_is_rejected(self):
        self.refund.delete()
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse(
                "control_panel:create_buyer_refund",
                args=[self.dispute.pk],
            ),
            {
                "phone_number": "0712345678",
                "network": "mpesa",
                "approved_amount": "60000",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            BuyerRefund.objects.filter(dispute=self.dispute).exists()
        )

    def test_refund_cannot_be_created_for_ineligible_dispute(self):
        self.refund.delete()
        self.fulfillment.dispute_status = "open"
        self.fulfillment.save(update_fields=["dispute_status"])

        self.client.force_login(self.admin)

        response = self.client.post(
            reverse(
                "control_panel:create_buyer_refund",
                args=[self.dispute.pk],
            ),
            {
                "phone_number": "0712345678",
                "network": "mpesa",
                "approved_amount": "50000",
            },
        )

        self.assertRedirects(
            response,
            reverse(
                "control_panel:review_fulfillment_dispute",
                args=[self.dispute.pk],
            ),
        )

        self.assertFalse(
            BuyerRefund.objects.filter(dispute=self.dispute).exists()
        )

    def test_existing_refund_is_not_duplicated(self):
        self.client.force_login(self.admin)

        response = self.client.get(
            reverse(
                "control_panel:create_buyer_refund",
                args=[self.dispute.pk],
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            BuyerRefund.objects.filter(dispute=self.dispute).count(),
            1,
        )
        self.assertEqual(response.context["refund"], self.refund)

    @override_settings(**TEST_AZAMPAY_SETTINGS)
    def test_verified_success_callback_marks_refund_refunded(self):
        self.refund.status = "processing"
        self.refund.save(update_fields=["status"])

        payload = {
            "initiatorReferenceId": str(self.refund.external_reference_id),
            "pgReferenceId": "PG-BUYER-REFUND-001",
            "operator": "Vodacom",
        }

        verified_response = Mock(status_code=200)
        verified_response.json.return_value = {
            "success": True,
            "initiatorReferenceId": str(self.refund.external_reference_id),
            "pgReferenceId": "PG-BUYER-REFUND-001",
            "amount": "54450.00",
            "operator": "Vodacom",
            "status": "success",
            "fspReferenceId": "FSP-BUYER-REFUND-001",
        }

        with (
            patch(
                "control_panel.services.azampay_buyer_refund_callbacks.generate_disbursement_token",
                return_value="fake-token",
            ),
            patch(
                "control_panel.services.azampay_buyer_refund_callbacks.query_payout_status",
                return_value=verified_response,
            ) as mock_query,
        ):
            result = verify_buyer_refund_callback(payload)

        self.assertEqual(result, "refunded")
        mock_query.assert_called_once()

        self.refund.refresh_from_db()

        self.assertEqual(self.refund.status, "refunded")
        self.assertEqual(
            self.refund.provider_reference_id,
            "PG-BUYER-REFUND-001",
        )
        self.assertEqual(self.refund.provider_status, "success")
        self.assertEqual(
            self.refund.gateway_response["fspReferenceId"],
            "FSP-BUYER-REFUND-001",
        )

    @override_settings(**TEST_AZAMPAY_SETTINGS)
    def test_callback_amount_mismatch_does_not_refund_buyer(self):
        self.refund.status = "processing"
        self.refund.save(update_fields=["status"])

        payload = {
            "initiatorReferenceId": str(
                self.refund.external_reference_id
            ),
            "pgReferenceId": "PG-BUYER-REFUND-001",
            "operator": "Vodacom",
        }

        verified_response = Mock(status_code=200)
        verified_response.json.return_value = {
            "success": True,
            "initiatorReferenceId": str(
                self.refund.external_reference_id
            ),
            "pgReferenceId": "PG-BUYER-REFUND-001",
            "amount": "50000.00",
            "operator": "Vodacom",
            "status": "success",
        }

        with (
            patch(
                "control_panel.services.azampay_buyer_refund_callbacks.generate_disbursement_token",
                return_value="fake-token",
            ),
            patch(
                "control_panel.services.azampay_buyer_refund_callbacks.query_payout_status",
                return_value=verified_response,
            ),
        ):
            with self.assertRaises(ValueError):
                verify_buyer_refund_callback(payload)

        self.refund.refresh_from_db()

        self.assertEqual(self.refund.status, "processing")
        self.assertNotEqual(self.refund.provider_status, "success")


    @override_settings(**TEST_AZAMPAY_SETTINGS)
    def test_verified_failure_callback_marks_refund_failed(self):
        self.refund.status = "processing"
        self.refund.save(update_fields=["status"])

        payload = {
            "initiatorReferenceId": str(
                self.refund.external_reference_id
            ),
            "pgReferenceId": "PG-BUYER-REFUND-001",
            "operator": "Vodacom",
        }

        verified_response = Mock(status_code=200)
        verified_response.json.return_value = {
            "success": True,
            "initiatorReferenceId": str(
                self.refund.external_reference_id
            ),
            "pgReferenceId": "PG-BUYER-REFUND-001",
            "amount": "54450.00",
            "operator": "Vodacom",
            "status": "failed",
        }

        with (
            patch(
                "control_panel.services.azampay_buyer_refund_callbacks.generate_disbursement_token",
                return_value="fake-token",
            ),
            patch(
                "control_panel.services.azampay_buyer_refund_callbacks.query_payout_status",
                return_value=verified_response,
            ),
        ):
            result = verify_buyer_refund_callback(payload)

        self.assertEqual(result, "failed")

        self.refund.refresh_from_db()

        self.assertEqual(self.refund.status, "failed")
        self.assertEqual(self.refund.provider_status, "failed")

    @override_settings(**TEST_AZAMPAY_SETTINGS)
    def test_duplicate_callback_for_refunded_buyer_is_ignored(self):
        self.refund.status = "refunded"
        self.refund.save(update_fields=["status"])

        payload = {
            "initiatorReferenceId": str(
                self.refund.external_reference_id
            ),
            "pgReferenceId": "PG-BUYER-REFUND-001",
            "operator": "Vodacom",
        }

        with patch(
            "control_panel.services.azampay_buyer_refund_callbacks.query_payout_status"
        ) as mock_query:
            result = verify_buyer_refund_callback(payload)

        self.assertEqual(result, "ignored")
        mock_query.assert_not_called()

        self.refund.refresh_from_db()
        self.assertEqual(self.refund.status, "refunded")

    def test_callback_operator_mismatch_is_rejected(self):
        self.refund.status = "processing"
        self.refund.save(update_fields=["status"])

        payload = {
            "initiatorReferenceId": str(
                self.refund.external_reference_id
            ),
            "pgReferenceId": "PG-BUYER-REFUND-001",
            "operator": "Airtel",
        }

        with patch(
            "control_panel.services.azampay_buyer_refund_callbacks.query_payout_status"
        ) as mock_query:
            with self.assertRaises(ValueError):
                verify_buyer_refund_callback(payload)

        mock_query.assert_not_called()

        self.refund.refresh_from_db()
        self.assertEqual(self.refund.status, "processing")

    def test_callback_provider_reference_mismatch_is_rejected(self):
        self.refund.status = "processing"
        self.refund.provider_reference_id = "PG-ORIGINAL-001"
        self.refund.save(
            update_fields=["status", "provider_reference_id"]
        )

        payload = {
            "initiatorReferenceId": str(
                self.refund.external_reference_id
            ),
            "pgReferenceId": "PG-DIFFERENT-002",
            "operator": "Vodacom",
        }

        with patch(
            "control_panel.services.azampay_buyer_refund_callbacks.query_payout_status"
        ) as mock_query:
            with self.assertRaises(ValueError):
                verify_buyer_refund_callback(payload)

        mock_query.assert_not_called()

        self.refund.refresh_from_db()
        self.assertEqual(self.refund.status, "processing")
        self.assertEqual(
            self.refund.provider_reference_id,
            "PG-ORIGINAL-001",
        )

        # --------------------------------------------------
    # BUYER REFUND CALLBACK VIEW TESTS
    # --------------------------------------------------

    def test_buyer_refund_callback_view_returns_verified_status(self):
        payload = {
            "initiatorReferenceId": str(
                self.refund.external_reference_id
            ),
            "pgReferenceId": "PG-BUYER-REFUND-001",
            "operator": "Vodacom",
        }

        with patch(
            "control_panel.views.verify_buyer_refund_callback",
            return_value="refunded",
        ) as mock_verify:
            response = self.client.post(
                reverse("control_panel:azampay_buyer_refund_callback"),
                data=payload,
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "refunded")
        mock_verify.assert_called_once()

    def test_buyer_refund_callback_rejects_invalid_json(self):
        response = self.client.post(
            reverse("control_panel:azampay_buyer_refund_callback"),
            data="{invalid-json",
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)

    def test_buyer_refund_callback_rejects_non_object_json(self):
        response = self.client.post(
            reverse("control_panel:azampay_buyer_refund_callback"),
            data='"not-an-object"',
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)

    def test_buyer_refund_callback_rejects_missing_identifiers(self):
        response = self.client.post(
            reverse("control_panel:azampay_buyer_refund_callback"),
            data={"initiatorReferenceId": "REF-001"},
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)

    def test_buyer_refund_callback_rejects_invalid_amount(self):
        payload = {
            "initiatorReferenceId": str(
                self.refund.external_reference_id
            ),
            "pgReferenceId": "PG-BUYER-REFUND-001",
            "operator": "Vodacom",
            "amount": "-100",
        }

        with patch(
            "control_panel.views.verify_buyer_refund_callback"
        ) as mock_verify:
            response = self.client.post(
                reverse("control_panel:azampay_buyer_refund_callback"),
                data=payload,
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 400)
        mock_verify.assert_not_called()

    def test_buyer_refund_callback_returns_400_on_verification_mismatch(self):
        payload = {
            "initiatorReferenceId": str(
                self.refund.external_reference_id
            ),
            "pgReferenceId": "PG-BUYER-REFUND-001",
            "operator": "Vodacom",
        }

        with patch(
            "control_panel.views.verify_buyer_refund_callback",
            side_effect=ValueError("Amount mismatch"),
        ):
            response = self.client.post(
                reverse("control_panel:azampay_buyer_refund_callback"),
                data=payload,
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 400)

    def test_buyer_refund_callback_returns_503_on_gateway_error(self):
        payload = {
            "initiatorReferenceId": str(
                self.refund.external_reference_id
            ),
            "pgReferenceId": "PG-BUYER-REFUND-001",
            "operator": "Vodacom",
        }

        with patch(
            "control_panel.views.verify_buyer_refund_callback",
            side_effect=RuntimeError("Gateway unavailable"),
        ):
            response = self.client.post(
                reverse("control_panel:azampay_buyer_refund_callback"),
                data=payload,
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 503)

    def test_buyer_refund_callback_rejects_oversized_payload(self):
        with patch("control_panel.views.MAX_CALLBACK_BYTES", 10):
            response = self.client.post(
                reverse("control_panel:azampay_buyer_refund_callback"),
                data='{"payload":"this is too large"}',
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 413)


    def test_callback_rejects_amount_changed_during_gateway_query(self):
        self.refund.status = "processing"
        self.refund.save(update_fields=["status"])

        payload = {
            "initiatorReferenceId": str(self.refund.external_reference_id),
            "pgReferenceId": "PG-BUYER-REFUND-001",
            "operator": "Vodacom",
        }

        verified_response = Mock(status_code=200)
        verified_response.json.return_value = {
            "success": True,
            "initiatorReferenceId": str(self.refund.external_reference_id),
            "pgReferenceId": "PG-BUYER-REFUND-001",
            "amount": "54450.00",
            "operator": "Vodacom",
            "status": "success",
        }

        def change_amount(*args, **kwargs):
            BuyerRefund.objects.filter(pk=self.refund.pk).update(
                net_amount=Decimal("50000.00")
            )
            return verified_response

        with (
            patch(
                "control_panel.services.azampay_buyer_refund_callbacks.generate_disbursement_token",
                return_value="fake-token",
            ),
            patch(
                "control_panel.services.azampay_buyer_refund_callbacks.query_payout_status",
                side_effect=change_amount,
            ),
        ):
            with self.assertRaises(ValueError):
                verify_buyer_refund_callback(payload)

        self.refund.refresh_from_db()
        self.assertEqual(self.refund.status, "processing")
        self.assertEqual(self.refund.net_amount, Decimal("50000.00"))

    def test_callback_rejects_network_changed_during_gateway_query(self):
        self.refund.status = "processing"
        self.refund.save(update_fields=["status"])

        payload = {
            "initiatorReferenceId": str(self.refund.external_reference_id),
            "pgReferenceId": "PG-BUYER-REFUND-001",
            "operator": "Vodacom",
        }

        verified_response = Mock(status_code=200)
        verified_response.json.return_value = {
            "success": True,
            "initiatorReferenceId": str(self.refund.external_reference_id),
            "pgReferenceId": "PG-BUYER-REFUND-001",
            "amount": "54450.00",
            "operator": "Vodacom",
            "status": "success",
        }

        def change_network(*args, **kwargs):
            BuyerRefund.objects.filter(pk=self.refund.pk).update(
                network="airtel_money"
            )
            return verified_response

        with (
            patch(
                "control_panel.services.azampay_buyer_refund_callbacks.generate_disbursement_token",
                return_value="fake-token",
            ),
            patch(
                "control_panel.services.azampay_buyer_refund_callbacks.query_payout_status",
                side_effect=change_network,
            ),
        ):
            with self.assertRaises(ValueError):
                verify_buyer_refund_callback(payload)

        self.refund.refresh_from_db()
        self.assertEqual(self.refund.status, "processing")
        self.assertEqual(self.refund.network, "airtel_money")

    @override_settings(**TEST_AZAMPAY_SETTINGS)
    def test_recovered_refund_authorization_is_consumed_only_once(self):
        from orders.models import BuyerRefundRecoveryAudit

        self.refund.status = "failed"
        self.refund.gateway_response = {}
        self.refund.save(update_fields=["status", "gateway_response"])

        audit = BuyerRefundRecoveryAudit.objects.create(
            refund=self.refund,
            previous_external_reference="OLD-REFERENCE",
            original_gateway_response={
                "success": False,
                "statusCode": 400,
            },
            recovered_by=self.admin,
        )

        rejected_response = Mock(status_code=400)
        rejected_response.json.return_value = {
            "success": False,
            "message": "Transfer rejected",
        }

        with (
            patch(
                "control_panel.services.buyer_refunds.generate_disbursement_token",
                return_value="fake-token",
            ),
            patch(
                "control_panel.services.buyer_refunds.generate_disbursement_checksum",
                return_value="fake-checksum",
            ),
            patch(
                "control_panel.services.buyer_refunds.lookup_seller_name",
                return_value=Mock(status_code=200),
            ),
            patch(
                "control_panel.services.buyer_refunds.validate_payout_account_lookup",
                return_value=self.successful_lookup_recipient(),
            ),
            patch(
                "control_panel.services.buyer_refunds.create_mobile_money_payout",
                return_value=rejected_response,
            ) as mock_transfer,
        ):
            first_result = process_buyer_refund(self.refund.pk, self.admin)
            second_result = process_buyer_refund(self.refund.pk, self.admin)

        self.assertFalse(first_result)
        self.assertFalse(second_result)
        mock_transfer.assert_called_once()

        audit.refresh_from_db()
        self.refund.refresh_from_db()

        self.assertIsNotNone(audit.consumed_at)
        self.assertEqual(self.refund.status, "failed")

class BuyerRefundCallbackRateLimitTests(TestCase):

    def test_allows_ten_requests_and_blocks_eleventh(self):
        request = Mock()
        request.META = {"REMOTE_ADDR": "192.0.2.10"}

        for request_number in range(10):
            with self.subTest(request_number=request_number + 1):
                self.assertTrue(
                    allow_buyer_refund_callback(request)
                )

        self.assertFalse(
            allow_buyer_refund_callback(request)
        )

    @patch(
        "control_panel.views.allow_buyer_refund_callback",
        return_value=False,
    )
    def test_callback_view_returns_429_when_rate_limited(
        self,
        mock_rate_limit,
    ):
        response = self.client.post(
            reverse("control_panel:azampay_buyer_refund_callback"),
            data="{}",
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 429)
        mock_rate_limit.assert_called_once()
