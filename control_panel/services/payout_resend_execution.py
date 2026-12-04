import logging
import time

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from control_panel.models import (
    SellerPayout,
    SellerPayoutAttempt,
)
from control_panel.services.azampay_payouts import (
    AZAMPAY_PROVIDER_MAP,
    _validate_transfer_amount,
    generate_disbursement_checksum,
    generate_disbursement_token,
    lookup_seller_name,
    validate_name_lookup_response,
    create_mobile_money_payout,
)
from control_panel.services.payout_initiation import (
    payout_matches_verified_seller_account,
    record_name_lookup_failure,
    record_payout_submission_result,
)
from control_panel.services.payout_validation import (
    validate_payout_items,
)
from orders.models import SellerFulfillment
from users.models import SellerProfile, SellerSettings


logger = logging.getLogger(__name__)


def _execution_error(message):
    return {
        "success": False,
        "message": message,
    }


def _is_active_superuser(user):
    return bool(
        user
        and user.is_authenticated
        and user.is_active
        and user.is_superuser
    )


def _previous_attempts_are_safely_failed(attempts, current_attempt):
    """
    Every earlier attempt that may have reached AzamPay
    must have an independently verified failed outcome.
    """

    for previous in attempts:
        if previous.pk == current_attempt.pk:
            continue

        may_have_reached_provider = (
            previous.submitting_at is not None
            or previous.status in {
                SellerPayoutAttempt.STATUS_SUBMITTING,
                SellerPayoutAttempt.STATUS_ACCEPTED,
                SellerPayoutAttempt.STATUS_UNKNOWN,
            }
        )

        if may_have_reached_provider:
            if not (
                previous.verified_at is not None
                and previous.pg_reference_id
                and previous.gateway_status
                == SellerPayoutAttempt.GATEWAY_STATUS_FAILED
            ):
                return False

        elif previous.status not in {
            SellerPayoutAttempt.STATUS_CLAIMED,
            SellerPayoutAttempt.STATUS_CANCELLED,
            SellerPayoutAttempt.STATUS_REJECTED,
        }:
            return False

    return True

def execute_approved_payout_resend(*, attempt_id, executed_by):
    """
    Execute one approved resend after fresh recipient verification.

    The actual transfer is permitted only after a separate,
    atomic validation and authorization step.
    """

    if not _is_active_superuser(executed_by):
        return _execution_error(
            "Only active superusers can execute a payout resend."
        )

    try:
        attempt = (
            SellerPayoutAttempt.objects
            .select_related("payout", "payout__seller")
            .get(pk=attempt_id)
        )
    except SellerPayoutAttempt.DoesNotExist:
        return _execution_error("Resend attempt not found.")

    payout = attempt.payout

    if not attempt.is_resend:
        return _execution_error("This is not a resend attempt.")

    if attempt.status != SellerPayoutAttempt.STATUS_CLAIMED:
        return _execution_error(
            "Only an approved, claimed resend can be executed."
        )

    if (
        attempt.resend_approved_by_id != executed_by.pk
        or attempt.resend_approved_at is None
    ):
        return _execution_error(
            "Only the administrator who approved this resend can execute it."
        )

    if attempt.resend_requested_by_id == executed_by.pk:
        return _execution_error(
            "The requester cannot execute their own resend."
        )

    if (
        attempt.resend_executed_by_id is not None
        or attempt.resend_executed_at is not None
    ):
        return _execution_error(
            "This resend has already been executed."
        )

    if payout.status != SellerPayout.STATUS_FAILED:
        return _execution_error(
            "The payout is no longer in the failed state."
        )

    if not str(attempt.external_reference_id or "").strip():
        return _execution_error(
            "The resend attempt has no external reference."
        )

    previous_attempts = list(
        SellerPayoutAttempt.objects
        .filter(payout_id=payout.pk)
        .order_by("pk")
    )

    if not _previous_attempts_are_safely_failed(
        previous_attempts,
        attempt,
    ):
        return _execution_error(
            "A previous transfer is not independently verified as failed."
        )

    if not payout.seller.is_verified:
        return _execution_error("The seller is not verified.")

    if not payout_matches_verified_seller_account(payout):
        return _execution_error(
            "The payout destination does not match the seller's "
            "currently verified account."
        )

    validation_error = validate_payout_items(
        payout,
        require_reservations=True,
    )

    if validation_error:
        return _execution_error(validation_error)

    if attempt.error_message and attempt.error_message not in {
        "recipient_verification_failed",
        "recipient_lookup_unavailable",
    }:
        return _execution_error(
            "The resend has an unresolved execution error."
        )

    verified_details = {
        "phone_number": payout.phone_number,
        "channel_provider": payout.channel_provider,
        "account_name": payout.account_name,
        "amount": payout.amount,
        "currency": payout.currency,
        "order_reference": payout.order_reference,
        "external_reference_id": attempt.external_reference_id,
    }

    try:
        source = settings.AZAMPAY_DISBURSEMENT_SOURCE
        token = generate_disbursement_token()

        validated_amount = _validate_transfer_amount(
            payout.amount
        )

        epoch_date = int(time.time())

        checksum = generate_disbursement_checksum(
            source_account=source["accountNumber"],
            destination_account=payout.phone_number,
            currency=payout.currency,
            amount=str(int(validated_amount)),
            epoch_date=epoch_date,
            external_reference_id=attempt.external_reference_id,
            public_key_pem=settings.AZAMPAY_DISBURSEMENT_PUBLIC_KEY,
        )

        lookup_response = lookup_seller_name(
            token=token,
            bank_name=payout.channel_provider,
            account_number=payout.phone_number,
            checksum=checksum,
        )

        name_verified = validate_name_lookup_response(
            response=lookup_response,
            expected_account_number=payout.phone_number,
            expected_bank_name=payout.channel_provider,
            expected_account_name=payout.account_name,
        )

    except Exception:
        logger.exception(
            "Recipient verification failed during resend execution. "
            "attempt_id=%s",
            attempt.pk,
        )

        record_name_lookup_failure(
            attempt.pk,
            "recipient_lookup_unavailable",
        )

        return _execution_error(
            "Recipient verification is unavailable. No transfer was submitted."
        )

    if not name_verified:
        record_name_lookup_failure(
            attempt.pk,
            "recipient_verification_failed",
        )

        return _execution_error(
            "Recipient details could not be verified. No transfer was submitted."
        )


    # Revalidate everything under locks immediately before submission.
    try:
        with transaction.atomic():

            attempt_info = (
                SellerPayoutAttempt.objects
                .only("id", "payout_id")
                .get(pk=attempt_id)
            )

            payout_info = (
                SellerPayout.objects
                .only("id", "seller_id")
                .get(pk=attempt_info.payout_id)
            )

            # 1. Lock seller.
            seller = SellerProfile.objects.select_for_update().get(
                pk=payout_info.seller_id
            )

            # 2. Lock seller settings.
            list(
                SellerSettings.objects
                .select_for_update()
                .filter(seller_id=seller.pk)
            )

            # 3. Lock payout.
            locked_payout = (
                SellerPayout.objects
                .select_for_update()
                .select_related("seller")
                .get(pk=payout_info.pk)
            )

            # 4. Lock all relevant fulfillments in stable order.
            fulfillment_ids = sorted(
                set(
                    locked_payout.order_items
                    .exclude(fulfillment_id__isnull=True)
                    .values_list("fulfillment_id", flat=True)
                )
            )

            list(
                SellerFulfillment.objects
                .select_for_update()
                .filter(pk__in=fulfillment_ids)
                .order_by("pk")
            )

            # 5. Lock all attempts in stable order.
            locked_attempts = list(
                SellerPayoutAttempt.objects
                .select_for_update()
                .filter(payout=locked_payout)
                .order_by("pk")
            )

            locked_attempt = next(
                (
                    item for item in locked_attempts
                    if item.pk == attempt_id
                ),
                None,
            )

            if locked_attempt is None:
                return _execution_error("Resend attempt not found.")

            # Recheck the administrator's current database permissions.
            User = get_user_model()
            actor_permissions = (
                User.objects
                .filter(pk=executed_by.pk)
                .values("is_active", "is_superuser")
                .first()
            )

            if not actor_permissions or not (
                actor_permissions["is_active"]
                and actor_permissions["is_superuser"]
            ):
                return _execution_error(
                    "The executing administrator is no longer authorized."
                )

            if not locked_attempt.is_resend:
                return _execution_error("This is not a resend attempt.")

            if locked_attempt.status != SellerPayoutAttempt.STATUS_CLAIMED:
                return _execution_error(
                    "The resend is no longer awaiting execution."
                )

            if (
                locked_attempt.resend_approved_by_id != executed_by.pk
                or locked_attempt.resend_approved_at is None
            ):
                return _execution_error(
                    "The executing administrator is not the recorded approver."
                )

            if locked_attempt.resend_requested_by_id == executed_by.pk:
                return _execution_error(
                    "The requester cannot execute their own resend."
                )

            if (
                locked_attempt.resend_executed_by_id is not None
                or locked_attempt.resend_executed_at is not None
            ):
                return _execution_error(
                    "This resend has already been executed."
                )

            if locked_payout.status != SellerPayout.STATUS_FAILED:
                return _execution_error(
                    "The payout is no longer in the failed state."
                )

            if not seller.is_verified:
                return _execution_error("The seller is not verified.")

            if not str(
                locked_attempt.external_reference_id or ""
            ).strip():
                return _execution_error(
                    "The resend attempt has no external reference."
                )

            # No second active resend may proceed concurrently.
            for other in locked_attempts:
                if other.pk == locked_attempt.pk or not other.is_resend:
                    continue

                if other.status in {
                    SellerPayoutAttempt.STATUS_AWAITING_APPROVAL,
                    SellerPayoutAttempt.STATUS_CLAIMED,
                    SellerPayoutAttempt.STATUS_SUBMITTING,
                }:
                    return _execution_error(
                        "Another resend attempt is still active."
                    )

            if not _previous_attempts_are_safely_failed(
                locked_attempts,
                locked_attempt,
            ):
                return _execution_error(
                    "A previous transfer is not independently verified as failed."
                )

            if not payout_matches_verified_seller_account(locked_payout):
                return _execution_error(
                    "The payout destination no longer matches "
                    "the seller's verified account."
                )

            current_details = {
                "phone_number": locked_payout.phone_number,
                "channel_provider": locked_payout.channel_provider,
                "account_name": locked_payout.account_name,
                "amount": locked_payout.amount,
                "currency": locked_payout.currency,
                "order_reference": locked_payout.order_reference,
                "external_reference_id": locked_attempt.external_reference_id,
            }

            if current_details != verified_details:
                return _execution_error(
                    "Payout or recipient details changed after NameLookup."
                )

            validation_error = validate_payout_items(
                locked_payout,
                require_reservations=True,
            )

            if validation_error:
                return _execution_error(validation_error)

            if locked_attempt.error_message and locked_attempt.error_message not in {
                "recipient_verification_failed",
                "recipient_lookup_unavailable",
            }:
                return _execution_error(
                    "The resend has an unresolved execution error."
                )

            # Clear an earlier NameLookup failure only now that
            # a fresh lookup succeeded and all checks passed.
            locked_attempt.error_message = ""
            locked_attempt.status = SellerPayoutAttempt.STATUS_SUBMITTING
            locked_attempt.submitting_at = timezone.now()
            locked_attempt.resend_executed_by = executed_by
            locked_attempt.resend_executed_at = timezone.now()

            locked_attempt.save(
                update_fields=[
                    "error_message",
                    "status",
                    "submitting_at",
                    "resend_executed_by",
                    "resend_executed_at",
                ]
            )

    except SellerPayoutAttempt.DoesNotExist:
        return _execution_error("Resend attempt not found.")

    except SellerPayout.DoesNotExist:
        return _execution_error("Payout not found.")


    # Submit exactly one transfer, using this resend's unique reference.
    try:
        response = create_mobile_money_payout(
            token,
            verified_details["amount"],
            attempt.external_reference_id,
            verified_details["phone_number"],
            source=source,
            destination_name=verified_details["account_name"],
            bank_name=verified_details["channel_provider"],
            transfer_type="MobileMoney",
            checksum=checksum,
            date_in_epoch=epoch_date,
        )

    except Exception:
        logger.exception(
            "AzamPay resend submission raised an exception. "
            "attempt_id=%s",
            attempt.pk,
        )
        response = None

    # Record the result against this specific attempt.
    result_recorded = record_payout_submission_result(
        attempt.pk,
        response=response,
    )

    if not result_recorded:
        return _execution_error(
            "The submission result could not be recorded. "
            "Do not retry; investigate and reconcile this attempt."
        )

    return {
        "success": True,
        "message": (
            "The resend submission was attempted. Check its recorded "
            "gateway status and reconcile it before treating it as paid."
        ),
        "attempt_id": attempt.pk,
    }
