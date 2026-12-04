
import logging
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

from control_panel.models import (
    SellerPayout,
    SellerPayoutAttempt,
)

from control_panel.services.azampay_payouts import (
    generate_disbursement_token,
    query_payout_status,
)


logger = logging.getLogger(__name__)


# Transfer attempt states that indicate the request
# may already have been sent to AzamPay.
SUBMITTED_ATTEMPT_STATUSES = (
    SellerPayoutAttempt.STATUS_SUBMITTING,
    SellerPayoutAttempt.STATUS_ACCEPTED,
    SellerPayoutAttempt.STATUS_UNKNOWN,
)


def verify_disbursement_callback(payload):
    """
    Verify an AzamPay disbursement callback.

    Security rules:
    1. The payout must exist.
    2. The payout must be pending or processing.
    3. A submitted transfer attempt must exist.
    4. Gateway references must match.
    5. AzamPay must independently confirm the transaction.
    6. Amount, provider and references must match.
    7. Database state must be rechecked under locks.
    8. Finalized payouts must not be finalized twice.

    This function never initiates or retries transfers.
    """

    reference = payload["initiatorReferenceId"]
    pg_reference = payload["pgReferenceId"]

    # --------------------------------------------------
    # --------------------------------------------------
    # STEP 1: Resolve the exact transfer attempt
    # --------------------------------------------------

    try:
        attempt = SellerPayoutAttempt.objects.select_related(
            "payout"
        ).get(
            external_reference_id=reference,
        )
    except SellerPayoutAttempt.DoesNotExist:
        logger.warning(
            "Ignoring AzamPay callback for unknown transfer attempt: "
            "reference=%s",
            reference,
        )
        return "ignored"

    payout = attempt.payout

    # A repeated callback for an already verified terminal
    # result must not trigger another gateway query or
    # overwrite the original verification timestamps.
    if (
        attempt.verified_at is not None
        and attempt.gateway_status in (
            SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS,
            SellerPayoutAttempt.GATEWAY_STATUS_FAILED,
        )
    ):
        logger.info(
            "Ignoring duplicate callback for verified attempt=%s",
            attempt.pk,
        )
        return "ignored"



    # Ignore callbacks for payouts that cannot currently
    # be updated or reconciled.
    if payout.status not in (
        SellerPayout.STATUS_PENDING,
        SellerPayout.STATUS_PROCESSING,
        SellerPayout.STATUS_FAILED,
    ):
        return "ignored"

    # --------------------------------------------------
    # STEP 2: Validate the exact submitted attempt
    # --------------------------------------------------

    if (
        attempt.status not in SUBMITTED_ATTEMPT_STATUSES
        or attempt.submitting_at is None
    ):
        logger.warning(
            "Ignoring AzamPay callback without a "
            "submitted transfer attempt: attempt=%s",
            attempt.pk,
        )
        return "ignored"


    # --------------------------------------------------
    # STEP 3: Check gateway reference
    # --------------------------------------------------

    if (
        attempt.pg_reference_id
        and attempt.pg_reference_id != pg_reference
    ):
        raise ValueError("AzamPay reference mismatch")

    # The provider must be the actual destination
    # provider recorded during payout preparation.
    bank_name = payout.channel_provider

    if not bank_name:
        raise ValueError("Missing payout provider")

    # --------------------------------------------------
    # STEP 4: Authenticate with AzamPay
    # --------------------------------------------------

    token = generate_disbursement_token()

    if not token:
        raise RuntimeError(
            "Unable to authenticate with AzamPay"
        )

    # --------------------------------------------------
    # STEP 5: Query the actual gateway status
    # --------------------------------------------------

    response = query_payout_status(
        token=token,
        pg_reference_id=pg_reference,
        bank_name=bank_name,
    )

    if response is None or response.status_code != 200:
        raise RuntimeError(
            "AzamPay status query failed"
        )

    result = response.json()

    if not isinstance(result, dict):
        raise ValueError(
            "Invalid AzamPay status response"
        )

    if result.get("success") is not True:
        raise RuntimeError(
            "AzamPay status query unsuccessful"
        )

    # --------------------------------------------------
    # STEP 6: Verify transaction identity
    # --------------------------------------------------

    if result.get("initiatorReferenceId") != reference:
        raise ValueError(
            "External reference mismatch"
        )

    if result.get("pgReferenceId") != pg_reference:
        raise ValueError(
            "Gateway reference mismatch"
        )

    # --------------------------------------------------
    # STEP 7: Verify amount
    # --------------------------------------------------

    try:
        verified_amount = Decimal(
            str(result["amount"])
        )

    except (
        KeyError,
        InvalidOperation,
        TypeError,
        ValueError,
    ):
        raise ValueError(
            "Invalid verified amount"
        )

    if not verified_amount.is_finite():
        raise ValueError(
            "Non-finite verified amount"
        )

    if verified_amount != payout.amount:
        raise ValueError(
            "Payout amount mismatch"
        )

    # --------------------------------------------------
    # STEP 8: Verify payment provider
    # --------------------------------------------------

    verified_operator = str(
        result.get("operator", "")
    ).lower()

    if verified_operator != bank_name.lower():
        raise ValueError(
            "Payment provider mismatch"
        )

    # --------------------------------------------------
    # STEP 9: Verify transaction status
    # --------------------------------------------------

    verified_status = str(
        result.get("status", "")
    ).lower()

    if verified_status not in (
        "success",
        "failed",
        "failure",
        "pending",
        "processing",
    ):
        raise ValueError(
            "Unexpected payout status"
        )


    # --------------------------------------------------
    # STEP 10: Lock payout and exact attempt
    # --------------------------------------------------

    with transaction.atomic():

        locked_payout = (
            SellerPayout.objects
            .select_for_update()
            .get(pk=payout.pk)
        )

        locked_attempt = (
            SellerPayoutAttempt.objects
            .select_for_update()
            .get(pk=attempt.pk)
        )

        # Ensure the callback still identifies the exact
        # same attempt and payout.
        if (
            locked_attempt.payout_id != locked_payout.pk
            or locked_attempt.external_reference_id != reference
        ):
            logger.warning(
                "AzamPay callback attempt identity changed: "
                "payout=%s attempt=%s",
                locked_payout.pk,
                locked_attempt.pk,
            )
            return "ignored"

        if (
            locked_attempt.status
            not in SUBMITTED_ATTEMPT_STATUSES
            or locked_attempt.submitting_at is None
        ):
            return "ignored"

        # Recheck terminal verification while holding the
        # database lock. Another callback may have completed
        # this attempt after our initial pre-lock check.
        if (
            locked_attempt.verified_at is not None
            and locked_attempt.gateway_status in (
                SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS,
                SellerPayoutAttempt.GATEWAY_STATUS_FAILED,
            )
        ):
            logger.info(
                "Ignoring concurrent callback for already "
                "verified attempt=%s",
                locked_attempt.pk,
            )
            return "ignored"

        # --------------------------------------------------
        # STEP 11: Recheck attempt gateway reference
        # --------------------------------------------------

        if (
            locked_attempt.pg_reference_id
            and locked_attempt.pg_reference_id != pg_reference
        ):
            raise ValueError(
                "Attempt gateway reference changed"
            )

        # --------------------------------------------------
        # STEP 12: Recheck payout details
        # --------------------------------------------------

        if (
            locked_payout.amount != verified_amount
            or not locked_payout.channel_provider
            or locked_payout.channel_provider.lower()
            != bank_name.lower()
        ):
            raise ValueError(
                "Payout details changed"
            )

        # --------------------------------------------------
        # STEP 13: Record the independently verified result
        # on the exact transfer attempt
        # --------------------------------------------------

        now = timezone.now()

        normalized_gateway_status = (
            SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS
            if verified_status == "success"
            else SellerPayoutAttempt.GATEWAY_STATUS_FAILED
            if verified_status in ("failed", "failure")
            else SellerPayoutAttempt.GATEWAY_STATUS_PROCESSING
            if verified_status == "processing"
            else SellerPayoutAttempt.GATEWAY_STATUS_PENDING
        )

        locked_attempt.pg_reference_id = pg_reference

        locked_attempt.fsp_reference_id = (
            result.get("fspReferenceId") or ""
        )

        locked_attempt.gateway_status = (
            normalized_gateway_status
        )

        locked_attempt.gateway_response = result

        locked_attempt.verified_at = now

        if normalized_gateway_status in (
            SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS,
            SellerPayoutAttempt.GATEWAY_STATUS_FAILED,
        ):
            locked_attempt.completed_at = now

        locked_attempt.save()

        # --------------------------------------------------
        # STEP 14: Determine whether this is the controlling
        # attempt for the overall payout
        # --------------------------------------------------

        latest_attempt = (
            SellerPayoutAttempt.objects
            .filter(
                payout=locked_payout,
                status__in=SUBMITTED_ATTEMPT_STATUSES,
                submitting_at__isnull=False,
            )
            .order_by("-claimed_at", "-pk")
            .first()
        )

        is_latest_attempt = (
            latest_attempt is not None
            and latest_attempt.pk == locked_attempt.pk
        )

        # A confirmed success is financially significant.
        # Never discard it merely because another attempt
        # exists. Also, never downgrade a payout that is
        # already confirmed successful.
        if (
            locked_payout.status
            == SellerPayout.STATUS_SUCCESS
        ):
            logger.info(
                "Verified attempt recorded without changing "
                "already successful payout=%s attempt=%s",
                locked_payout.pk,
                locked_attempt.pk,
            )
            return "ignored"

        if (
            locked_payout.status
            in (
                SellerPayout.STATUS_REVERSED,
                SellerPayout.STATUS_REFUNDED,
            )
        ):
            return "ignored"

        # An independently confirmed transfer success
        # takes precedence over an older failure or
        # a newer attempt.
        if normalized_gateway_status == (
            SellerPayoutAttempt.GATEWAY_STATUS_SUCCESS
        ):

            locked_payout.status = (
                SellerPayout.STATUS_SUCCESS
            )

            # Preserve the original payout-level PG reference.
            # Resend attempts keep their own reference on the attempt.
            if not locked_payout.pg_reference_id:
                locked_payout.pg_reference_id = pg_reference

            # Preserve original payout metadata during resends.
            if not locked_attempt.is_resend:
                locked_payout.fsp_reference_id = (
                    result.get("fspReferenceId") or ""
                )

                locked_payout.gateway_response = result

                locked_payout.gateway_verified_at = now

            locked_payout.completed_at = now

            locked_payout.save()

        elif is_latest_attempt:

            # Only the latest attempt may control the
            # payout's non-success status.

            # Preserve the original payout-level PG reference.
            # Resend attempts keep their own reference on the attempt.
            if not locked_payout.pg_reference_id:
                locked_payout.pg_reference_id = pg_reference

            # Preserve original payout metadata during resends.
            if not locked_attempt.is_resend:
                locked_payout.fsp_reference_id = (
                    result.get("fspReferenceId") or ""
                )

                locked_payout.gateway_response = result

                locked_payout.gateway_verified_at = now

            # A payout can be declared failed only when every
            # transfer attempt has an independently verified failure.
            all_attempts = list(
                SellerPayoutAttempt.objects
                .filter(
                    payout=locked_payout,
                    status__in=SUBMITTED_ATTEMPT_STATUSES,
                    submitting_at__isnull=False,
                )
                .only("gateway_status", "verified_at")
            )

            all_attempts_failed = bool(all_attempts) and all(
                item.gateway_status
                == SellerPayoutAttempt.GATEWAY_STATUS_FAILED
                and item.verified_at is not None
                for item in all_attempts
            )

            if (
                normalized_gateway_status
                == SellerPayoutAttempt.GATEWAY_STATUS_FAILED
                and all_attempts_failed
            ):

                locked_payout.status = (
                    SellerPayout.STATUS_FAILED
                )

                locked_payout.completed_at = now

            else:

                locked_payout.status = (
                    SellerPayout.STATUS_PROCESSING
                )

                locked_payout.completed_at = None

            locked_payout.save()

        else:

            logger.warning(
                "Verified stale payout attempt recorded "
                "without changing payout status: "
                "payout=%s attempt=%s",
                locked_payout.pk,
                locked_attempt.pk,
            )

        logger.info(
            "AzamPay payout callback verified: "
            "payout=%s attempt=%s gateway_status=%s "
            "pg_reference=%s",
            locked_payout.pk,
            locked_attempt.pk,
            normalized_gateway_status,
            pg_reference,
        )

        return locked_payout.status
