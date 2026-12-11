
import logging
from decimal import Decimal, InvalidOperation

from django.db import transaction

from orders.models import BuyerRefund
from control_panel.services.azampay_payouts import (
    AZAMPAY_PROVIDER_MAP,
    generate_disbursement_token,
    query_payout_status,
)

logger = logging.getLogger(__name__)

REFUND_CALLBACK_STATES = (
    "submitting",
    "processing",
    "unknown",
)


def verify_buyer_refund_callback(payload):
    """
    Independently verify an AzamPay buyer-refund transaction.

    Never initiates or retries a transfer.
    """

    reference = payload.get("initiatorReferenceId")
    pg_reference = payload.get("pgReferenceId")
    callback_operator = payload.get("operator")

    if not all(
        isinstance(value, str) and value.strip()
        for value in (reference, pg_reference, callback_operator)
    ):
        raise ValueError("Missing transaction identifiers.")

    reference = reference.strip()
    pg_reference = pg_reference.strip()
    callback_operator = callback_operator.strip()

    try:
        refund = BuyerRefund.objects.get(
            external_reference_id=reference,
        )
    except BuyerRefund.DoesNotExist:
        logger.warning(
            "Unknown buyer refund callback reference=%s",
            reference,
        )
        return "ignored"

    expected_reference = refund.external_reference_id
    expected_network = refund.network
    expected_amount = refund.net_amount

    bank_name = AZAMPAY_PROVIDER_MAP.get(expected_network)

    if not bank_name:
        raise ValueError("Unsupported buyer refund network.")

    if callback_operator.lower() != bank_name.lower():
        raise ValueError("Callback operator mismatch.")

    if refund.status not in REFUND_CALLBACK_STATES:
        return "ignored"

    if (
        refund.provider_reference_id
        and refund.provider_reference_id != pg_reference
    ):
        raise ValueError("Provider reference mismatch.")

    token = generate_disbursement_token()

    if not token:
        raise RuntimeError("AzamPay authentication failed.")

    response = query_payout_status(
        token=token,
        pg_reference_id=pg_reference,
        bank_name=bank_name,
    )

    if response is None or response.status_code != 200:
        raise RuntimeError("AzamPay status query failed.")

    try:
        result = response.json()
    except (ValueError, TypeError):
        raise ValueError("Invalid AzamPay status response.")

    if not isinstance(result, dict):
        raise ValueError("Invalid AzamPay status response.")

    if result.get("success") is not True:
        raise RuntimeError("AzamPay status query unsuccessful.")

    if result.get("initiatorReferenceId") != reference:
        raise ValueError("Initiator reference mismatch.")

    if result.get("pgReferenceId") != pg_reference:
        raise ValueError("Provider reference mismatch.")

    try:
        verified_amount = Decimal(str(result["amount"]))
    except (KeyError, InvalidOperation, TypeError, ValueError):
        raise ValueError("Invalid verified transaction amount.")

    if (
        not verified_amount.is_finite()
        or verified_amount != expected_amount
    ):
        raise ValueError("Buyer refund amount mismatch.")

    verified_operator = str(
        result.get("operator", "")
    ).strip()

    if verified_operator.lower() != bank_name.lower():
        raise ValueError("Verified operator mismatch.")

    verified_status = str(
        result.get("status", "")
    ).strip().lower()

    if verified_status not in (
        "success",
        "failed",
        "failure",
        "pending",
        "processing",
    ):
        raise ValueError("Unexpected provider transaction status.")

    with transaction.atomic():
        locked_refund = (
            BuyerRefund.objects
            .select_for_update()
            .get(pk=refund.pk)
        )

        if locked_refund.status not in REFUND_CALLBACK_STATES:
            return "ignored"

        if (
            locked_refund.external_reference_id != expected_reference
            or locked_refund.network != expected_network
            or locked_refund.net_amount != expected_amount
        ):
            raise ValueError("Buyer refund details changed.")

        if (
            locked_refund.provider_reference_id
            and locked_refund.provider_reference_id != pg_reference
        ):
            raise ValueError("Provider reference changed.")

        locked_refund.provider_reference_id = pg_reference
        locked_refund.provider_status = verified_status
        locked_refund.gateway_response = result

        if verified_status == "success":
            locked_refund.status = "refunded"
        elif verified_status in ("failed", "failure"):
            locked_refund.status = "failed"

        locked_refund.save(update_fields=[
            "provider_reference_id",
            "provider_status",
            "gateway_response",
            "status",
            "updated_at",
        ])

        final_status = locked_refund.status

    return final_status