import logging
import time
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from orders.models import BuyerRefund, BuyerRefundRecoveryAudit
from control_panel.services.azampay_payouts import (
    generate_disbursement_token,
    generate_disbursement_checksum,
    lookup_seller_name,
    validate_payout_account_lookup,
    create_mobile_money_payout,
    _validate_transfer_amount,
    AZAMPAY_PROVIDER_MAP,
)

logger = logging.getLogger(__name__)


def calculate_buyer_refund(approved_amount):
    amount = _validate_transfer_amount(approved_amount)

    fee = (amount * Decimal("0.01")).quantize(
        Decimal("1"),
        rounding=ROUND_HALF_UP,
    )

    net = amount - fee

    if net <= 0:
        raise ValueError("Refund amount is too small after fees.")

    return amount, fee, net


def process_buyer_refund(refund_id, admin_user):
    """
    Submit one approved buyer refund.

    Preflight failures leave the refund approved because no transfer
    has been attempted. Once claimed as submitting, the refund must
    never be automatically retried.
    """

    try:
        refund = BuyerRefund.objects.get(pk=refund_id)

        is_recovered_refund = (
            refund.status == "failed"
            and BuyerRefundRecoveryAudit.objects.filter(
                refund_id=refund.pk,
                consumed_at__isnull=True,
            ).exists()
        )

        if refund.status != "approved" and not is_recovered_refund:
            raise ValueError(
                "Only approved or specifically recovered refunds "
                "can be submitted."
            )

        # Capture the details used for preflight. They are checked
        # again under lock immediately before the transfer claim.
        snapshot = {
            "phone_number": refund.phone_number,
            "network": refund.network,
            "approved_amount": refund.approved_amount,
            "fee_amount": refund.fee_amount,
            "net_amount": refund.net_amount,
            "external_reference_id": refund.external_reference_id,
        }

        bank_name = AZAMPAY_PROVIDER_MAP.get(refund.network)

        if not bank_name:
            raise ValueError("Unsupported refund network.")

        amount, fee, net = calculate_buyer_refund(
            refund.approved_amount
        )

        if (
            amount != refund.approved_amount
            or fee != refund.fee_amount
            or net != refund.net_amount
        ):
            raise ValueError("Refund amounts failed validation.")

        token = generate_disbursement_token()

        if not token:
            raise ValueError("AzamPay authentication failed.")

        source = settings.AZAMPAY_DISBURSEMENT_SOURCE
        epoch_date = int(time.time())

        checksum = generate_disbursement_checksum(
            source_account=source["accountNumber"],
            destination_account=refund.phone_number,
            currency="TZS",
            amount=str(int(net)),
            epoch_date=epoch_date,
            external_reference_id=str(
                refund.external_reference_id
            ),
            public_key_pem=settings.AZAMPAY_DISBURSEMENT_PUBLIC_KEY,
        )

        lookup_response = lookup_seller_name(
            token=token,
            bank_name=bank_name,
            account_number=refund.phone_number,
            checksum=checksum,
        )

        recipient = validate_payout_account_lookup(
            response=lookup_response,
            expected_account_number=refund.phone_number,
            expected_bank_name=bank_name,
        )

        if (
            not recipient
            or not recipient.get("account_name")
            or not recipient["account_name"].strip()
        ):
            raise ValueError(
                "Buyer mobile-money account verification failed."
            )

    except Exception as exc:
        # No transfer call has happened. Keep the refund approved
        # so an administrator can correct details or retry safely.
        logger.warning(
            "Buyer refund preflight failed for refund %s: %s",
            refund_id,
            exc,
        )
        return False

    # Atomically claim the refund. Only one request can move it
    # from approved to submitting and proceed to the transfer call.
    try:
        with transaction.atomic():
            locked_refund = (
                BuyerRefund.objects
                .select_for_update()
                .get(pk=refund_id)
            )

            recovery_audit = None

            if locked_refund.status == "failed":
                recovery_audit = (
                    BuyerRefundRecoveryAudit.objects
                    .select_for_update()
                    .filter(
                        refund_id=locked_refund.pk,
                        consumed_at__isnull=True,
                    )
                    .first()
                )

            is_recovered_refund = recovery_audit is not None

            if (
                locked_refund.status != "approved"
                and not is_recovered_refund
            ):
                return False

            current_values = {
                "phone_number": locked_refund.phone_number,
                "network": locked_refund.network,
                "approved_amount": locked_refund.approved_amount,
                "fee_amount": locked_refund.fee_amount,
                "net_amount": locked_refund.net_amount,
                "external_reference_id": (
                    locked_refund.external_reference_id
                ),
            }

            if current_values != snapshot:
                logger.warning(
                    "Buyer refund details changed during preflight: %s",
                    refund_id,
                )
                return False

            if recovery_audit is not None:
                recovery_audit.consumed_at = timezone.now()
                recovery_audit.save(update_fields=["consumed_at"])

            locked_refund.status = "submitting"
            locked_refund.processed_by = admin_user
            locked_refund.processed_at = timezone.now()
            locked_refund.recipient_name = (
                recipient["account_name"].strip()
            )
            locked_refund.save(update_fields=[
                "status",
                "processed_by",
                "processed_at",
                "recipient_name",
                "updated_at",
            ])

            # Copy the locked values used by the transfer.
            phone_number = locked_refund.phone_number
            external_reference_id = (
                locked_refund.external_reference_id
            )
            net_amount = locked_refund.net_amount

    except Exception:
        logger.exception(
            "Could not claim buyer refund for submission: %s",
            refund_id,
        )
        return False

    # The refund is now submitting. Any interruption or exception
    # from this point requires reconciliation, never automatic retry.
    try:
        response = create_mobile_money_payout(
            token=token,
            amount=str(int(net_amount)),
            order_reference=str(external_reference_id),
            phone_number=phone_number,
            source=source,
            destination_name=recipient["account_name"].strip(),
            bank_name=bank_name,
            transfer_type="MobileMoney",
            checksum=checksum,
            date_in_epoch=epoch_date,
        )

    except Exception:
        logger.exception(
            "Buyer refund transfer outcome is unknown: %s",
            refund_id,
        )

        BuyerRefund.objects.filter(
            pk=refund_id,
            status="submitting",
        ).update(
            status="unknown",
            provider_status="unknown",
            updated_at=timezone.now(),
        )
        return False

    payload = {}

    if response is not None:
        try:
            parsed = response.json()
            if isinstance(parsed, dict):
                payload = parsed
        except (ValueError, TypeError):
            pass

    accepted = (
        response is not None
        and response.status_code in (200, 201)
        and payload.get("success") is True
        and isinstance(payload.get("pgReferenceId"), str)
        and bool(payload.get("pgReferenceId").strip())
    )

    with transaction.atomic():
        locked_refund = (
            BuyerRefund.objects
            .select_for_update()
            .get(pk=refund_id)
        )

        # Do not overwrite a state changed by another process.
        if locked_refund.status != "submitting":
            logger.error(
                "Buyer refund state changed during transfer submission: %s",
                refund_id,
            )
            return False

        locked_refund.gateway_response = payload

        if accepted:
            locked_refund.status = "processing"
            locked_refund.provider_reference_id = (
                payload["pgReferenceId"].strip()
            )
            locked_refund.provider_status = "accepted"

        elif (
            response is not None
            and 400 <= response.status_code < 500
            and payload.get("success") is False
        ):
            # Explicit client-side rejection: the provider did not
            # accept the transfer request.
            locked_refund.status = "failed"
            locked_refund.provider_status = "failed"

        else:
            # Ambiguous responses must not be automatically retried.
            locked_refund.status = "unknown"
            locked_refund.provider_status = "unknown"

        locked_refund.save(update_fields=[
            "status",
            "provider_reference_id",
            "provider_status",
            "gateway_response",
            "updated_at",
        ])

    return accepted
