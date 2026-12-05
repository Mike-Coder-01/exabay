
import logging
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

from control_panel.models import SellerPayout, SellerPayoutAttempt
from control_panel.services.azampay_payouts import (
    generate_disbursement_token,
    query_payout_status,
)


logger = logging.getLogger(__name__)


SUBMITTED_ATTEMPT_STATUSES = (
    SellerPayoutAttempt.STATUS_SUBMITTING,
    SellerPayoutAttempt.STATUS_ACCEPTED,
    SellerPayoutAttempt.STATUS_UNKNOWN,
)

TERMINAL_GATEWAY_STATUSES = (
    SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS,
    SellerPayoutAttempt.GATEWAY_STATUS_FAILED,
)


def reconcile_seller_payout(payout_id):
    """
    Verify the latest eligible transfer attempt using AzamPay.

    This function never initiates a new transfer.

    Each attempt is verified using its own external reference and
    gateway reference. A verified terminal attempt cannot be overwritten.
    """

    try:
        payout = SellerPayout.objects.get(pk=payout_id)
    except SellerPayout.DoesNotExist:
        return {
            "success": False,
            "message": "Payout not found.",
        }

    if payout.status in (
        SellerPayout.STATUS_SUCCESS,
        SellerPayout.STATUS_REVERSED,
        SellerPayout.STATUS_REFUNDED,
    ):
        return {
            "success": False,
            "message": "Payout already has a final status.",
        }

    # Find the newest attempt that reached the submission stage.
    attempt = (
        SellerPayoutAttempt.objects
        .filter(
            payout_id=payout_id,
            status__in=SUBMITTED_ATTEMPT_STATUSES,
            submitting_at__isnull=False,
        )
        .order_by("-claimed_at", "-pk")
        .first()
    )

    if attempt is None:
        return {
            "success": False,
            "message": (
                "No submitted transfer attempt was found. "
                "Manual investigation is required."
            ),
        }

    if not attempt.external_reference_id:
        return {
            "success": False,
            "message": (
                "Attempt reference is missing. "
                "Manual investigation is required."
            ),
        }

    if not attempt.pg_reference_id:
        return {
            "success": False,
            "message": (
                "Attempt gateway reference is missing. "
                "Manual reconciliation is required. "
                "Do not retry this transfer."
            ),
        }

    # A terminal result for this exact attempt must never be overwritten.
    if (
        attempt.gateway_status in TERMINAL_GATEWAY_STATUSES
        and attempt.verified_at is not None
    ):
        return {
            "success": False,
            "message": "This transfer attempt already has a verified final result.",
        }

    if not payout.channel_provider:
        return {
            "success": False,
            "message": "Payout provider is missing.",
        }

    # Keep the identity used for the external query.
    attempt_id = attempt.pk
    external_reference_id = attempt.external_reference_id
    pg_reference_id = attempt.pg_reference_id
    expected_amount = payout.amount
    expected_provider = payout.channel_provider

    token = generate_disbursement_token()

    if not token:
        return {
            "success": False,
            "message": "AzamPay authentication failed.",
        }

    try:
        response = query_payout_status(
            token=token,
            pg_reference_id=pg_reference_id,
            bank_name=expected_provider,
        )

        if response is None or response.status_code != 200:
            raise RuntimeError("Status query failed")

        verified = response.json()

        if not isinstance(verified, dict):
            raise ValueError("Invalid gateway response")

        if verified.get("success") is not True:
            raise ValueError("Transaction not verified")

        if (
            verified.get("initiatorReferenceId")
            != external_reference_id
        ):
            raise ValueError("Attempt reference mismatch")

        if verified.get("pgReferenceId") != pg_reference_id:
            raise ValueError("Gateway reference mismatch")

        gateway_status = str(
            verified.get("status", "")
        ).strip().lower()

        operator = str(
            verified.get("operator", "")
        ).strip().casefold()

        expected_operator = expected_provider.strip().casefold()

        # AzamPay may return its gateway operator identifier
        # independently of the destination mobile network.
        azampay_gateway_operators = {"azampesa"}

        provider_matches = (
            operator == expected_operator
            or operator in azampay_gateway_operators
        )

        if not provider_matches and gateway_status not in (
            "failed",
            "failure",
        ):
            raise ValueError("Provider mismatch")

        verified_amount = Decimal(str(verified.get("amount")))

        if (
            not verified_amount.is_finite()
            or verified_amount <= 0
            or verified_amount != expected_amount
        ):
            raise ValueError("Payout amount mismatch")

        status_mapping = {
            "success": SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS,
            "failed": SellerPayoutAttempt.GATEWAY_STATUS_FAILED,
            "failure": SellerPayoutAttempt.GATEWAY_STATUS_FAILED,
            "pending": SellerPayoutAttempt.GATEWAY_STATUS_PENDING,
            "processing": SellerPayoutAttempt.GATEWAY_STATUS_PROCESSING,
        }

        if gateway_status not in status_mapping:
            raise ValueError("Unknown gateway status")

        new_gateway_status = status_mapping[gateway_status]

    except (
        ValueError,
        InvalidOperation,
        TypeError,
        RuntimeError,
    ) as exc:
        return {
            "success": False,
            "message": str(exc),
        }

    except Exception:
        logger.exception(
            "AzamPay reconciliation query failed for payout %s, attempt %s",
            payout_id,
            attempt_id,
        )
        return {
            "success": False,
            "message": "AzamPay verification unavailable.",
        }

    with transaction.atomic():
        # Keep lock order consistent: payout first, then attempt.
        locked_payout = (
            SellerPayout.objects
            .select_for_update()
            .get(pk=payout_id)
        )

        try:
            locked_attempt = (
                SellerPayoutAttempt.objects
                .select_for_update()
                .get(pk=attempt_id, payout=locked_payout)
            )
        except SellerPayoutAttempt.DoesNotExist:
            return {
                "success": False,
                "message": "Transfer attempt no longer exists.",
            }

        # A callback or another reconciliation may have finalized the payout.
        if locked_payout.status in (
            SellerPayout.STATUS_SUCCESS,
            SellerPayout.STATUS_REVERSED,
            SellerPayout.STATUS_REFUNDED,
        ):
            return {
                "success": False,
                "message": "Payout already has a final status.",
            }

        # Verify that the attempt identity has not changed during the query.
        if (
            locked_attempt.external_reference_id != external_reference_id
            or locked_attempt.pg_reference_id != pg_reference_id
            or locked_attempt.payout_id != payout_id
        ):
            return {
                "success": False,
                "message": "Transfer attempt details changed.",
            }

        if (
            locked_attempt.status not in SUBMITTED_ATTEMPT_STATUSES
            or locked_attempt.submitting_at is None
        ):
            return {
                "success": False,
                "message": "Transfer attempt is no longer eligible for reconciliation.",
            }

        # Another process may have verified this attempt while we queried.
        if (
            locked_attempt.gateway_status in TERMINAL_GATEWAY_STATUSES
            and locked_attempt.verified_at is not None
        ):
            return {
                "success": False,
                "message": "Transfer attempt already has a verified final result.",
            }

        # Recheck the payout identity and amount before applying the result.
        if (
            locked_payout.amount != expected_amount
            or locked_payout.channel_provider != expected_provider
        ):
            return {
                "success": False,
                "message": "Payout details changed during reconciliation.",
            }

        now = timezone.now()

        locked_attempt.gateway_status = new_gateway_status
        locked_attempt.gateway_response = verified
        locked_attempt.verified_at = now
        locked_attempt.fsp_reference_id = str(
            verified.get("fspReferenceId") or ""
        )

        if new_gateway_status in TERMINAL_GATEWAY_STATUSES:
            locked_attempt.completed_at = now

        locked_attempt.save(
            update_fields=[
                "gateway_status",
                "gateway_response",
                "verified_at",
                "fsp_reference_id",
                "completed_at",
            ]
        )

        # Examine every attempt before changing the overall payout status.
        all_attempts = list(
            SellerPayoutAttempt.objects
            .filter(
                payout=locked_payout,
                status__in=SUBMITTED_ATTEMPT_STATUSES,
                submitting_at__isnull=False,
            )
            .order_by("-claimed_at", "-pk")
        )

        successful_attempts = [
            item for item in all_attempts
            if (
                item.gateway_status
                == SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS
                and item.verified_at is not None
            )
        ]

        if successful_attempts:
            # Any independently verified successful transfer means the
            # payout has been paid. Never downgrade it because another
            # attempt reports failure or remains uncertain.
            locked_payout.status = SellerPayout.STATUS_SUCCESS
            # Preserve original payout metadata during resends.
            if not locked_attempt.is_resend:
                locked_payout.gateway_response = verified
                locked_payout.gateway_verified_at = now
            locked_payout.failure_reason = ""

            if locked_payout.completed_at is None:
                locked_payout.completed_at = now

            if len(successful_attempts) > 1:
                logger.critical(
                    "POSSIBLE DUPLICATE SELLER TRANSFER: payout=%s "
                    "has %s independently successful attempts. "
                    "Investigate provider disbursements immediately.",
                    locked_payout.pk,
                    len(successful_attempts),
                )

        else:
            latest_attempt = all_attempts[0] if all_attempts else None

            if latest_attempt is None:
                return {
                    "success": False,
                    "message": "No transfer attempts remain for this payout.",
                }

            all_attempts_failed = all(
                item.gateway_status
                == SellerPayoutAttempt.GATEWAY_STATUS_FAILED
                and item.verified_at is not None
                for item in all_attempts
            )

            if (
                latest_attempt.gateway_status
                == SellerPayoutAttempt.GATEWAY_STATUS_FAILED
                and latest_attempt.verified_at is not None
                and all_attempts_failed
            ):
                locked_payout.status = SellerPayout.STATUS_FAILED
                locked_payout.failure_reason = (
                    "All transfer attempts have independently verified failure."
                )
                locked_payout.completed_at = now

            else:
                # Any unresolved, pending, processing, claimed, or unknown
                # attempt prevents us from declaring the overall payout failed.
                locked_payout.status = SellerPayout.STATUS_PROCESSING
                locked_payout.failure_reason = ""
                locked_payout.completed_at = None

            # Preserve original payout metadata during resends.
            if not locked_attempt.is_resend:
                locked_payout.gateway_response = verified
                locked_payout.gateway_verified_at = now

        locked_payout.save(
            update_fields=[
                "status",
                "gateway_response",
                "gateway_verified_at",
                "failure_reason",
                "completed_at",
                "updated_at",
            ]
        )

        return {
            "success": True,
            "message": "Transfer attempt reconciled successfully.",
            "status": locked_payout.status,
            "attempt_status": locked_attempt.gateway_status,
        }
