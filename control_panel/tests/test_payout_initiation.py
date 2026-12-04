
from unittest.mock import Mock, patch
from users.models import SellerSettings
from django.test import override_settings
from django.utils import timezone
from decimal import Decimal
from control_panel.models import (
    SellerPayout,
    SellerPayoutAttempt,
    SellerPayoutReservation,
)
from control_panel.services.automatic_payouts import (
    prepare_automatic_payout,
)
from control_panel.services.payout_initiation import (
    claim_payout_for_initiation,
    claim_reserved_manual_payout,
    mark_payout_submitting,
    record_payout_submission_result,
    submit_claimed_payout,
)
from control_panel.tests.test_automatic_payouts import (
    AutomaticPayoutTests,
)
from orders.models import SellerFulfillment
from users.models import SellerSettings

class PayoutInitiationTests(AutomaticPayoutTests):
    """
    Test payout claiming, submission states, and
    duplicate-transfer prevention.

    Reuses fixtures from AutomaticPayoutTests.
    """

    def create_claimed_payout(self):
        """Prepare and claim an eligible seller payout."""
        payout = prepare_automatic_payout(self.fulfillment.pk)

        self.assertIsNotNone(payout)

        attempt = claim_payout_for_initiation(payout.pk)

        self.assertIsNotNone(attempt)

        return payout, attempt

    @staticmethod
    def successful_lookup_response(payout):
        response = Mock(status_code=200)
        response.json.return_value = {
            "fname": "Test",
            "lname": "Seller",
            "name": payout.account_name,
            "message": "Success",
            "status": True,
            "statusCode": 200,
            "accountNumber": payout.phone_number,
            "bankName": payout.channel_provider,
        }
        return response

    def create_reserved_manual_payout(self):
        payout = SellerPayout.objects.create(
            seller=self.seller,
            amount=Decimal("1000.00"),
            gross_amount=Decimal("1100.00"),
            commission_amount=Decimal("100.00"),
            currency="TZS",
            phone_number="255700000000",
            account_name="Test Seller",
            channel_provider="Vodacom",
            order_reference="MANUAL-TEST-001",
            status=SellerPayout.STATUS_PENDING,
            is_automatic=False,
        )

        payout.order_items.add(self.item)

        SellerPayoutReservation.objects.create(
            payout=payout,
            order_item=self.item,
        )

        return payout

    # ---------------------------------------------------------
    # 1. PAYOUT CLAIMING
    # ---------------------------------------------------------
    def test_verified_account_can_claim_manual_payout(self):
        payout = self.create_reserved_manual_payout()

        attempt = claim_reserved_manual_payout(payout.pk)

        self.assertIsNotNone(attempt)
        self.assertEqual(
            attempt.status,
            SellerPayoutAttempt.STATUS_CLAIMED,
        )
        self.assertEqual(
            attempt.payout_id,
            payout.pk,
        )
        self.assertEqual(
            SellerPayoutAttempt.objects.count(),
            1,
        )

    def test_unverified_account_cannot_claim_manual_payout(self):
        payout = self.create_reserved_manual_payout()

        settings_obj = SellerSettings.objects.get(
            seller=self.seller
        )
        settings_obj.payout_account_verified = False
        settings_obj.save(
            update_fields=["payout_account_verified"]
        )

        attempt = claim_reserved_manual_payout(payout.pk)

        self.assertIsNone(attempt)
        self.assertFalse(
            SellerPayoutAttempt.objects.filter(
                payout=payout,
            ).exists()
        )

    def test_failed_attempt_blocks_new_manual_claim(self):
        payout = self.create_reserved_manual_payout()

        SellerPayoutAttempt.objects.create(
            payout=payout,
            external_reference_id="EXX-MANUAL-FAILED-001",
            pg_reference_id="PG-MANUAL-FAILED-001",
            status=SellerPayoutAttempt.STATUS_ACCEPTED,
            gateway_status=SellerPayoutAttempt.GATEWAY_STATUS_FAILED,
        )

        attempt = claim_reserved_manual_payout(payout.pk)

        self.assertIsNone(attempt)
        self.assertEqual(
            SellerPayoutAttempt.objects.filter(payout=payout).count(),
            1,
        )

    def test_eligible_payout_can_be_claimed(self):
        payout, attempt = self.create_claimed_payout()

        self.assertEqual(attempt.payout_id, payout.pk)
        self.assertEqual(
            attempt.status,
            SellerPayoutAttempt.STATUS_CLAIMED,
        )
        self.assertEqual(
            SellerPayoutAttempt.objects.count(),
            1,
        )

    def test_unverified_account_cannot_claim_payout(self):
        payout = prepare_automatic_payout(self.fulfillment.pk)

        settings_obj = SellerSettings.objects.get(
            seller=self.seller
        )
        settings_obj.payout_account_verified = False
        settings_obj.save(
            update_fields=["payout_account_verified"]
        )

        attempt = claim_payout_for_initiation(payout.pk)

        self.assertIsNone(attempt)
        self.assertFalse(
            SellerPayoutAttempt.objects.filter(
                payout=payout,
            ).exists()
        )

    def test_same_payout_cannot_be_claimed_twice(self):
        payout, first = self.create_claimed_payout()

        second = claim_payout_for_initiation(payout.pk)

        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(
            SellerPayoutAttempt.objects.count(),
            1,
        )

    def test_payout_without_reservation_is_rejected(self):
        payout = prepare_automatic_payout(self.fulfillment.pk)

        SellerPayoutReservation.objects.filter(
            payout=payout,
        ).delete()

        attempt = claim_payout_for_initiation(payout.pk)

        self.assertIsNone(attempt)
        self.assertFalse(
            SellerPayoutAttempt.objects.filter(
                payout=payout,
            ).exists()
        )

    def test_ineligible_fulfillment_is_rejected(self):
        payout = prepare_automatic_payout(self.fulfillment.pk)

        self.fulfillment.dispute_status = (
            SellerFulfillment.DISPUTE_OPEN
        )
        self.fulfillment.save(
            update_fields=["dispute_status"]
        )

        attempt = claim_payout_for_initiation(payout.pk)

        self.assertIsNone(attempt)
        self.assertEqual(
            SellerPayoutAttempt.objects.count(),
            0,
        )

    def test_existing_attempt_blocks_new_claim(self):
        payout = prepare_automatic_payout(self.fulfillment.pk)

        SellerPayoutAttempt.objects.create(
            payout=payout,
            status=SellerPayoutAttempt.STATUS_UNKNOWN,
        )

        attempt = claim_payout_for_initiation(payout.pk)

        self.assertIsNone(attempt)
        self.assertEqual(
            SellerPayoutAttempt.objects.count(),
            1,
        )

    def test_verified_failed_attempt_blocks_new_automatic_claim(self):
        payout = prepare_automatic_payout(self.fulfillment.pk)

        SellerPayoutAttempt.objects.create(
            payout=payout,
            external_reference_id="EXX-FAILED-ATTEMPT-001",
            pg_reference_id="PG-FAILED-ATTEMPT-001",
            status=SellerPayoutAttempt.STATUS_ACCEPTED,
            gateway_status=SellerPayoutAttempt.GATEWAY_STATUS_FAILED,
            verified_at=None,
        )

        attempt = claim_payout_for_initiation(payout.pk)

        self.assertIsNone(attempt)
        self.assertEqual(
            SellerPayoutAttempt.objects.filter(payout=payout).count(),
            1,
        )


    @patch(
        "control_panel.services.azampay_payouts."
        "create_mobile_money_payout"
    )
    def test_claim_does_not_send_money(self, mock_transfer):
        self.create_claimed_payout()

        mock_transfer.assert_not_called()

    # ---------------------------------------------------------
    # 2. SUBMISSION STATE TRANSITIONS
    # ---------------------------------------------------------

    def test_claimed_payout_can_be_marked_submitting(self):
        _, attempt = self.create_claimed_payout()

        result = mark_payout_submitting(attempt.pk)

        attempt.refresh_from_db()

        self.assertTrue(result)
        self.assertEqual(
            attempt.status,
            SellerPayoutAttempt.STATUS_SUBMITTING,
        )
        self.assertIsNotNone(attempt.submitting_at)

    def test_submitting_payout_cannot_be_marked_again(self):
        _, attempt = self.create_claimed_payout()

        first = mark_payout_submitting(attempt.pk)
        second = mark_payout_submitting(attempt.pk)

        self.assertTrue(first)
        self.assertFalse(second)

    def test_resend_attempt_cannot_be_marked_submitting(self):
        _, attempt = self.create_claimed_payout()

        attempt.is_resend = True
        attempt.save(update_fields=["is_resend"])

        result = mark_payout_submitting(attempt.pk)

        attempt.refresh_from_db()

        self.assertFalse(result)
        self.assertEqual(
            attempt.status,
            SellerPayoutAttempt.STATUS_CLAIMED,
        )
        self.assertIsNone(attempt.submitting_at)

    def test_resend_attempt_cannot_use_ordinary_submission(self):
        _, attempt = self.create_claimed_payout()

        attempt.is_resend = True
        attempt.save(update_fields=["is_resend"])

        with override_settings(
            AZAMPAY_AUTOMATIC_DISBURSEMENTS_ENABLED=True
        ):
            with (
                patch(
                    "control_panel.services.payout_initiation."
                    "generate_disbursement_token"
                ) as mock_token,
                patch(
                    "control_panel.services.payout_initiation."
                    "generate_disbursement_checksum"
                ) as mock_checksum,
                patch(
                    "control_panel.services.payout_initiation."
                    "lookup_seller_name"
                ) as mock_lookup,
                patch(
                    "control_panel.services.payout_initiation."
                    "create_mobile_money_payout"
                ) as mock_transfer,
            ):
                result = submit_claimed_payout(
                    attempt.pk,
                    explicit_manual_authorization=True,
                )

        attempt.refresh_from_db()

        self.assertFalse(result)
        self.assertEqual(
            attempt.status,
            SellerPayoutAttempt.STATUS_CLAIMED,
        )
        mock_token.assert_not_called()
        mock_checksum.assert_not_called()
        mock_lookup.assert_not_called()
        mock_transfer.assert_not_called()


    # ---------------------------------------------------------
    # 3. AZAMPAY SUBMISSION RESULTS
    # ---------------------------------------------------------

    def test_accepted_submission_records_gateway_reference(self):
        payout, attempt = self.create_claimed_payout()

        self.assertTrue(mark_payout_submitting(attempt.pk))

        response = Mock(status_code=200)
        response.json.return_value = {
            "success": True,
            "pgReferenceId": "PG-AUTO-001",
            "status": "processing",
        }

        result = record_payout_submission_result(
            attempt.pk,
            response=response,
        )

        payout.refresh_from_db()
        attempt.refresh_from_db()

        self.assertTrue(result)
        self.assertEqual(
            attempt.status,
            SellerPayoutAttempt.STATUS_ACCEPTED,
        )
        self.assertEqual(
            payout.pg_reference_id,
            "PG-AUTO-001",
        )
        self.assertEqual(
            payout.status,
            SellerPayout.STATUS_PROCESSING,
        )

    def test_timeout_records_unknown_outcome(self):
        payout, attempt = self.create_claimed_payout()

        self.assertTrue(mark_payout_submitting(attempt.pk))

        result = record_payout_submission_result(
            attempt.pk,
            response=None,
        )

        payout.refresh_from_db()
        attempt.refresh_from_db()

        self.assertTrue(result)
        self.assertEqual(
            attempt.status,
            SellerPayoutAttempt.STATUS_UNKNOWN,
        )
        self.assertEqual(
            payout.status,
            SellerPayout.STATUS_PENDING,
        )

    def test_late_submission_response_cannot_overwrite_callback_success(self):
        payout, attempt = self.create_claimed_payout()

        self.assertTrue(mark_payout_submitting(attempt.pk))

        verified_at = timezone.now()
        callback_response = {
            "success": True,
            "status": "success",
            "source": "independent_callback_verification",
        }

        attempt.gateway_status = SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS
        attempt.gateway_response = callback_response
        attempt.verified_at = verified_at
        attempt.pg_reference_id = "PG-CALLBACK-SUCCESS-001"
        attempt.fsp_reference_id = "FSP-CALLBACK-SUCCESS-001"
        attempt.save(update_fields=[
            "gateway_status",
            "gateway_response",
            "verified_at",
            "pg_reference_id",
            "fsp_reference_id",
        ])

        payout.status = SellerPayout.STATUS_SUCCESS
        payout.save(update_fields=["status"])

        late_response = Mock(status_code=200)
        late_response.json.return_value = {
            "success": True,
            "pgReferenceId": "PG-LATE-SUBMISSION-001",
            "status": "processing",
        }

        result = record_payout_submission_result(
            attempt.pk,
            response=late_response,
        )

        attempt.refresh_from_db()
        payout.refresh_from_db()

        self.assertTrue(result)
        self.assertEqual(
            attempt.status,
            SellerPayoutAttempt.STATUS_SUBMITTING,
        )
        self.assertEqual(
            attempt.gateway_status,
            SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS,
        )
        self.assertEqual(attempt.gateway_response, callback_response)
        self.assertEqual(
            attempt.pg_reference_id,
            "PG-CALLBACK-SUCCESS-001",
        )
        self.assertEqual(
            attempt.fsp_reference_id,
            "FSP-CALLBACK-SUCCESS-001",
        )
        self.assertEqual(attempt.verified_at, verified_at)
        self.assertEqual(payout.status, SellerPayout.STATUS_SUCCESS)

    def test_late_timeout_cannot_overwrite_callback_failure(self):
        payout, attempt = self.create_claimed_payout()

        self.assertTrue(mark_payout_submitting(attempt.pk))

        verified_at = timezone.now()
        callback_response = {
            "success": True,
            "status": "failed",
            "source": "independent_callback_verification",
        }

        attempt.gateway_status = SellerPayoutAttempt.GATEWAY_STATUS_FAILED
        attempt.gateway_response = callback_response
        attempt.verified_at = verified_at
        attempt.pg_reference_id = "PG-CALLBACK-FAILED-001"
        attempt.fsp_reference_id = "FSP-CALLBACK-FAILED-001"
        attempt.save(update_fields=[
            "gateway_status",
            "gateway_response",
            "verified_at",
            "pg_reference_id",
            "fsp_reference_id",
        ])

        payout.status = SellerPayout.STATUS_FAILED
        payout.save(update_fields=["status"])

        result = record_payout_submission_result(
            attempt.pk,
            response=None,
        )

        attempt.refresh_from_db()
        payout.refresh_from_db()

        self.assertTrue(result)
        self.assertEqual(
            attempt.status,
            SellerPayoutAttempt.STATUS_SUBMITTING,
        )
        self.assertEqual(
            attempt.gateway_status,
            SellerPayoutAttempt.GATEWAY_STATUS_FAILED,
        )
        self.assertEqual(attempt.gateway_response, callback_response)
        self.assertEqual(
            attempt.pg_reference_id,
            "PG-CALLBACK-FAILED-001",
        )
        self.assertEqual(
            attempt.fsp_reference_id,
            "FSP-CALLBACK-FAILED-001",
        )
        self.assertEqual(attempt.verified_at, verified_at)
        self.assertEqual(payout.status, SellerPayout.STATUS_FAILED)

    def test_accepted_resend_preserves_original_payout_metadata(self):
        payout, attempt = self.create_claimed_payout()

        original_verified_at = timezone.now()
        original_gateway_response = {
            "success": True,
            "status": "failed",
            "source": "original_verified_attempt",
        }
        original_failure_reason = (
            "Original attempt independently verified failed."
        )

        payout.status = SellerPayout.STATUS_FAILED
        payout.pg_reference_id = "PG-ORIGINAL-001"
        payout.fsp_reference_id = "FSP-ORIGINAL-001"
        payout.gateway_response = original_gateway_response
        payout.gateway_verified_at = original_verified_at
        payout.failure_reason = original_failure_reason
        payout.initiated_at = original_verified_at
        payout.completed_at = original_verified_at
        payout.save()

        attempt.is_resend = True
        attempt.status = SellerPayoutAttempt.STATUS_SUBMITTING
        attempt.submitting_at = timezone.now()
        attempt.save(update_fields=[
            "is_resend",
            "status",
            "submitting_at",
        ])

        resend_response = Mock(status_code=200)
        resend_response.json.return_value = {
            "success": True,
            "pgReferenceId": "PG-RESEND-001",
            "fspReferenceId": "FSP-RESEND-001",
            "status": "processing",
        }

        result = record_payout_submission_result(
            attempt.pk,
            response=resend_response,
        )

        payout.refresh_from_db()
        attempt.refresh_from_db()

        self.assertTrue(result)
        self.assertEqual(
            attempt.status,
            SellerPayoutAttempt.STATUS_ACCEPTED,
        )
        self.assertEqual(
            attempt.pg_reference_id,
            "PG-RESEND-001",
        )
        self.assertEqual(
            attempt.fsp_reference_id,
            "FSP-RESEND-001",
        )

        self.assertEqual(payout.status, SellerPayout.STATUS_FAILED)
        self.assertEqual(
            payout.pg_reference_id,
            "PG-ORIGINAL-001",
        )
        self.assertEqual(
            payout.fsp_reference_id,
            "FSP-ORIGINAL-001",
        )
        self.assertEqual(
            payout.gateway_response,
            original_gateway_response,
        )
        self.assertEqual(
            payout.gateway_verified_at,
            original_verified_at,
        )
        self.assertEqual(
            payout.failure_reason,
            original_failure_reason,
        )
        self.assertEqual(
            payout.initiated_at,
            original_verified_at,
        )
        self.assertEqual(
            payout.completed_at,
            original_verified_at,
        )

    def test_submission_result_cannot_be_recorded_twice(self):
        _, attempt = self.create_claimed_payout()

        self.assertTrue(mark_payout_submitting(attempt.pk))

        first = record_payout_submission_result(
            attempt.pk,
            response=None,
        )
        second = record_payout_submission_result(
            attempt.pk,
            response=None,
        )

        self.assertTrue(first)
        self.assertFalse(second)

    # ---------------------------------------------------------
    # 4. AUTOMATIC DISBURSEMENT FEATURE FLAG
    # ---------------------------------------------------------

    @override_settings(
        AZAMPAY_AUTOMATIC_DISBURSEMENTS_ENABLED=False
    )
    @patch(
        "control_panel.services.payout_initiation."
        "create_mobile_money_payout"
    )
    def test_disabled_feature_cannot_submit(self, mock_transfer):
        _, attempt = self.create_claimed_payout()

        result = submit_claimed_payout(attempt.pk)

        attempt.refresh_from_db()

        self.assertFalse(result)
        self.assertEqual(
            attempt.status,
            SellerPayoutAttempt.STATUS_CLAIMED,
        )
        mock_transfer.assert_not_called()

    @override_settings(
        AZAMPAY_AUTOMATIC_DISBURSEMENTS_ENABLED=False,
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
        "control_panel.services.payout_initiation."
        "lookup_seller_name"
    )
    @patch(
        "control_panel.services.payout_initiation."
        "create_mobile_money_payout"
    )
    @patch(
        "control_panel.services.payout_initiation."
        "generate_disbursement_checksum"
    )
    @patch(
        "control_panel.services.payout_initiation."
        "generate_disbursement_token"
    )
    def test_manual_authorization_bypasses_global_flag(
        self,
        mock_token,
        mock_checksum,
        mock_transfer,
        mock_lookup,
    ):
        payout, attempt = self.create_claimed_payout()

        mock_token.return_value = "fake-token"
        mock_checksum.return_value = "fake-checksum"
        mock_lookup.return_value = self.successful_lookup_response(payout)

        response = Mock(status_code=200)
        response.json.return_value = {
            "success": True,
            "pgReferenceId": "PG-MANUAL-TEST-001",
            "status": "processing",
        }
        mock_transfer.return_value = response

        result = submit_claimed_payout(
            attempt.pk,
            explicit_manual_authorization=True,
        )

        payout.refresh_from_db()
        attempt.refresh_from_db()

        self.assertTrue(result)
        self.assertEqual(
            attempt.status,
            SellerPayoutAttempt.STATUS_ACCEPTED,
        )
        self.assertEqual(
            payout.status,
            SellerPayout.STATUS_PROCESSING,
        )
        self.assertEqual(
            payout.pg_reference_id,
            "PG-MANUAL-TEST-001",
        )
        mock_lookup.assert_called_once()
        mock_transfer.assert_called_once()

    
    @override_settings(
        AZAMPAY_AUTOMATIC_DISBURSEMENTS_ENABLED=True,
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
        "control_panel.services.payout_initiation."
        "lookup_seller_name"
    )
    @patch(
        "control_panel.services.payout_initiation."
        "create_mobile_money_payout"
    )
    @patch(
        "control_panel.services.payout_initiation."
        "generate_disbursement_checksum"
    )
    @patch(
        "control_panel.services.payout_initiation."
        "generate_disbursement_token"
    )
    def test_successful_automatic_submission(
        self,
        mock_token,
        mock_checksum,
        mock_transfer,
        mock_lookup,
    ):
        payout, attempt = self.create_claimed_payout()

        mock_token.return_value = "fake-token"
        mock_checksum.return_value = "fake-checksum"
        mock_lookup.return_value = self.successful_lookup_response(payout)

        response = Mock(status_code=200)
        response.json.return_value = {
            "success": True,
            "pgReferenceId": "PG-AUTO-SUBMIT-001",
            "status": "processing",
        }
        mock_transfer.return_value = response

        result = submit_claimed_payout(attempt.pk)

        payout.refresh_from_db()
        attempt.refresh_from_db()

        self.assertTrue(result)
        self.assertEqual(
            attempt.status,
            SellerPayoutAttempt.STATUS_ACCEPTED,
        )
        self.assertEqual(
            payout.status,
            SellerPayout.STATUS_PROCESSING,
        )
        self.assertEqual(
            payout.pg_reference_id,
            "PG-AUTO-SUBMIT-001",
        )

        mock_lookup.assert_called_once_with(
            token="fake-token",
            bank_name=payout.channel_provider,
            account_number=payout.phone_number,
            checksum="fake-checksum",
        )
        mock_transfer.assert_called_once()

        self.assertEqual(
            mock_transfer.call_args.kwargs["amount"],
            payout.amount,
        )
        self.assertEqual(
            mock_transfer.call_args.kwargs["order_reference"],
            attempt.external_reference_id,
        )
        self.assertEqual(
            mock_transfer.call_args.kwargs["phone_number"],
            payout.phone_number,
        )


    
    @override_settings(
        AZAMPAY_AUTOMATIC_DISBURSEMENTS_ENABLED=True
    )
    @patch(
        "control_panel.services.payout_initiation."
        "lookup_seller_name"
    )
    @patch(
        "control_panel.services.payout_initiation."
        "create_mobile_money_payout"
    )
    @patch(
        "control_panel.services.payout_initiation."
        "generate_disbursement_checksum"
    )
    @patch(
        "control_panel.services.payout_initiation."
        "generate_disbursement_token"
    )
    def test_submission_timeout_does_not_retry(
        self,
        mock_token,
        mock_checksum,
        mock_transfer,
        mock_lookup,
    ):
        payout, attempt = self.create_claimed_payout()

        mock_token.return_value = "fake-token"
        mock_checksum.return_value = "fake-checksum"
        mock_lookup.return_value = self.successful_lookup_response(payout)
        mock_transfer.return_value = None

        first = submit_claimed_payout(attempt.pk)
        second = submit_claimed_payout(attempt.pk)

        attempt.refresh_from_db()
        payout.refresh_from_db()

        self.assertTrue(first)
        self.assertFalse(second)

        self.assertEqual(
            attempt.status,
            SellerPayoutAttempt.STATUS_UNKNOWN,
        )
        self.assertEqual(
            payout.status,
            SellerPayout.STATUS_PENDING,
        )

        mock_lookup.assert_called_once()
        mock_transfer.assert_called_once()


    @override_settings(
        AZAMPAY_AUTOMATIC_DISBURSEMENTS_ENABLED=True
    )
    @patch(
        "control_panel.services.payout_initiation."
        "create_mobile_money_payout"
    )
    @patch(
        "control_panel.services.payout_initiation."
        "generate_disbursement_token"
    )
    def test_authentication_failure_does_not_submit(
        self,
        mock_token,
        mock_transfer,
    ):
        _, attempt = self.create_claimed_payout()

        mock_token.return_value = None

        result = submit_claimed_payout(attempt.pk)

        attempt.refresh_from_db()

        self.assertFalse(result)
        self.assertEqual(
            attempt.status,
            SellerPayoutAttempt.STATUS_CLAIMED,
        )

        mock_transfer.assert_not_called()


    @override_settings(AZAMPAY_AUTOMATIC_DISBURSEMENTS_ENABLED=True)
    @patch("control_panel.services.payout_initiation.lookup_seller_name")
    @patch("control_panel.services.payout_initiation.create_mobile_money_payout")
    @patch("control_panel.services.payout_initiation.generate_disbursement_checksum")
    @patch("control_panel.services.payout_initiation.generate_disbursement_token")
    def test_name_lookup_account_mismatch_blocks_transfer(
        self, mock_token, mock_checksum, mock_transfer, mock_lookup
    ):
        payout, attempt = self.create_claimed_payout()
        mock_token.return_value = "fake-token"
        mock_checksum.return_value = "fake-checksum"
        response = self.successful_lookup_response(payout)
        response.json.return_value["accountNumber"] = (
            "255711111111"
            if payout.phone_number != "255711111111"
            else "255722222222"
        )
        mock_lookup.return_value = response

        self.assertFalse(submit_claimed_payout(attempt.pk))
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, SellerPayoutAttempt.STATUS_CLAIMED)
        self.assertEqual(attempt.error_message, "recipient_verification_failed")
        mock_transfer.assert_not_called()
        self.assertFalse(mark_payout_submitting(attempt.pk))

    @override_settings(AZAMPAY_AUTOMATIC_DISBURSEMENTS_ENABLED=True)
    @patch("control_panel.services.payout_initiation.lookup_seller_name")
    @patch("control_panel.services.payout_initiation.create_mobile_money_payout")
    @patch("control_panel.services.payout_initiation.generate_disbursement_checksum")
    @patch("control_panel.services.payout_initiation.generate_disbursement_token")
    def test_name_lookup_exception_blocks_transfer(
        self, mock_token, mock_checksum, mock_transfer, mock_lookup
    ):
        _, attempt = self.create_claimed_payout()
        mock_token.return_value = "fake-token"
        mock_checksum.return_value = "fake-checksum"
        mock_lookup.side_effect = TimeoutError("Lookup timed out")

        self.assertFalse(submit_claimed_payout(attempt.pk))
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, SellerPayoutAttempt.STATUS_CLAIMED)
        self.assertEqual(attempt.error_message, "recipient_lookup_unavailable")
        mock_transfer.assert_not_called()
        self.assertFalse(mark_payout_submitting(attempt.pk))

    @override_settings(AZAMPAY_AUTOMATIC_DISBURSEMENTS_ENABLED=True)
    @patch("control_panel.services.payout_initiation.lookup_seller_name")
    @patch("control_panel.services.payout_initiation.create_mobile_money_payout")
    @patch("control_panel.services.payout_initiation.generate_disbursement_checksum")
    @patch("control_panel.services.payout_initiation.generate_disbursement_token")
    def test_blocked_attempt_does_not_repeat_lookup(
        self, mock_token, mock_checksum, mock_transfer, mock_lookup
    ):
        _, attempt = self.create_claimed_payout()
        attempt.error_message = "recipient_verification_failed"
        attempt.save(update_fields=["error_message"])

        self.assertFalse(submit_claimed_payout(attempt.pk))
        mock_token.assert_not_called()
        mock_checksum.assert_not_called()
        mock_lookup.assert_not_called()
        mock_transfer.assert_not_called()

    def test_dispute_opened_after_claim_blocks_submission(self):
        payout, attempt = self.create_claimed_payout()

        # Buyer opens a dispute after the payout was claimed.
        self.fulfillment.dispute_status = (
            SellerFulfillment.DISPUTE_OPEN
        )
        self.fulfillment.save(
            update_fields=["dispute_status"]
        )

        result = mark_payout_submitting(attempt.pk)

        attempt.refresh_from_db()
        payout.refresh_from_db()

        self.assertFalse(result)
        self.assertEqual(
            attempt.status,
            SellerPayoutAttempt.STATUS_CLAIMED,
        )
        self.assertEqual(
            payout.status,
            SellerPayout.STATUS_PENDING,
        )

    
    @override_settings(
        AZAMPAY_AUTOMATIC_DISBURSEMENTS_ENABLED=True,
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
        "control_panel.services.payout_initiation."
        "create_mobile_money_payout"
    )
    @patch(
        "control_panel.services.payout_initiation."
        "lookup_seller_name"
    )
    @patch(
        "control_panel.services.payout_initiation."
        "generate_disbursement_checksum"
    )
    @patch(
        "control_panel.services.payout_initiation."
        "generate_disbursement_token"
    )
    def test_account_changed_during_lookup_blocks_transfer(
        self,
        mock_token,
        mock_checksum,
        mock_lookup,
        mock_transfer,
    ):
        payout, attempt = self.create_claimed_payout()

        mock_token.return_value = "fake-token"
        mock_checksum.return_value = "fake-checksum"

        original_phone = payout.phone_number

        def lookup_and_change_account(**kwargs):
            # Simulate a concurrent account update
            # while NameLookup is in progress.
            SellerPayout.objects.filter(pk=payout.pk).update(
                phone_number=(
                    "255711111111"
                    if original_phone != "255711111111"
                    else "255722222222"
                )
            )

            response = Mock(status_code=200)
            response.json.return_value = {
                "name": payout.account_name,
                "status": True,
                "statusCode": 200,
                "accountNumber": original_phone,
                "bankName": payout.channel_provider,
            }
            return response

        mock_lookup.side_effect = lookup_and_change_account

        result = submit_claimed_payout(attempt.pk)

        attempt.refresh_from_db()

        self.assertFalse(result)
        self.assertEqual(
            attempt.status,
            SellerPayoutAttempt.STATUS_CLAIMED,
        )

        mock_transfer.assert_not_called()

    
    
    @override_settings(
        AZAMPAY_AUTOMATIC_DISBURSEMENTS_ENABLED=True,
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
        "control_panel.services.payout_initiation."
        "create_mobile_money_payout"
    )
    @patch(
        "control_panel.services.payout_initiation."
        "lookup_seller_name"
    )
    @patch(
        "control_panel.services.payout_initiation."
        "generate_disbursement_checksum"
    )
    @patch(
        "control_panel.services.payout_initiation."
        "generate_disbursement_token"
    )
    def test_feature_disabled_after_lookup_blocks_submission(
        self,
        mock_token,
        mock_checksum,
        mock_lookup,
        mock_transfer,
    ):
        from django.conf import settings

        payout, attempt = self.create_claimed_payout()

        mock_token.return_value = "fake-token"
        mock_checksum.return_value = "fake-checksum"

        lookup_response = self.successful_lookup_response(payout)

        def disable_after_lookup(*args, **kwargs):
            settings.AZAMPAY_AUTOMATIC_DISBURSEMENTS_ENABLED = False
            return lookup_response

        mock_lookup.side_effect = disable_after_lookup

        result = submit_claimed_payout(attempt.pk)

        payout.refresh_from_db()
        attempt.refresh_from_db()

        self.assertFalse(result)

        self.assertEqual(
            attempt.status,
            SellerPayoutAttempt.STATUS_CLAIMED,
        )

        self.assertEqual(
            payout.status,
            SellerPayout.STATUS_PENDING,
        )

        self.assertIsNone(attempt.submitting_at)
        self.assertIsNone(attempt.completed_at)

        mock_lookup.assert_called_once()
        mock_transfer.assert_not_called()

    def test_unverified_account_after_claim_blocks_submission(self):
        payout, attempt = self.create_claimed_payout()

        # Revoke the seller's payout account verification.
        settings_obj = SellerSettings.objects.get(
            seller=self.seller
        )
        settings_obj.payout_account_verified = False
        settings_obj.save(
            update_fields=["payout_account_verified"]
        )

        # Try to move the payout from CLAIMED to SUBMITTING.
        result = mark_payout_submitting(attempt.pk)

        attempt.refresh_from_db()
        payout.refresh_from_db()

        self.assertFalse(result)

        self.assertEqual(
            attempt.status,
            SellerPayoutAttempt.STATUS_CLAIMED,
        )

        self.assertEqual(
            payout.status,
            SellerPayout.STATUS_PENDING,
        )
        