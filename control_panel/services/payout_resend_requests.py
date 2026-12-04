
from django.db import IntegrityError, transaction
from django.utils import timezone

from control_panel.models import (
    SellerPayout,
    SellerPayoutAttempt,
)
from control_panel.services.azampay_payouts import (
    generate_attempt_reference,
)


def request_payout_resend(*, payout_id, requested_by, reason):
    """
    Request approval for a seller payout resend.

    This function does not initiate a transfer or change
    the payout's status.
    """

    if not (
        requested_by
        and requested_by.is_authenticated
        and requested_by.is_active
        and requested_by.is_superuser
    ):
        return {
            "success": False,
            "message": "Only active superusers can request a payout resend.",
        }

    if not isinstance(reason, str) or not reason.strip():
        return {
            "success": False,
            "message": "A reason for the resend request is required.",
        }

    try:
        with transaction.atomic():
            payout = SellerPayout.objects.select_for_update().get(
                pk=payout_id
            )

            if payout.status != SellerPayout.STATUS_FAILED:
                return {
                    "success": False,
                    "message": "Only failed payouts can be resent.",
                }

            attempts = list(
                SellerPayoutAttempt.objects.select_for_update()
                .filter(payout=payout)
                .order_by("pk")
            )

            if not attempts:
                return {
                    "success": False,
                    "message": (
                        "No previous transfer attempt exists. "
                        "A resend cannot be requested."
                    ),
                }

            # An approved resend that has not reached submission
            # must also block another resend request.
            for attempt in attempts:
                if (
                    attempt.is_resend
                    and attempt.status in {
                        SellerPayoutAttempt.STATUS_AWAITING_APPROVAL,
                        SellerPayoutAttempt.STATUS_CLAIMED,
                    }
                ):
                    return {
                        "success": False,
                        "message": (
                            "An existing resend request is still "
                            "awaiting approval or submission."
                        ),
                    }

            submitted_attempts = []

            for attempt in attempts:
                may_have_reached_provider = (
                    attempt.submitting_at is not None
                    or attempt.status in {
                        SellerPayoutAttempt.STATUS_SUBMITTING,
                        SellerPayoutAttempt.STATUS_ACCEPTED,
                        SellerPayoutAttempt.STATUS_UNKNOWN,
                    }
                )

                if may_have_reached_provider:
                    submitted_attempts.append(attempt)

                elif attempt.status not in {
                    SellerPayoutAttempt.STATUS_CLAIMED,
                    SellerPayoutAttempt.STATUS_CANCELLED,
                    SellerPayoutAttempt.STATUS_REJECTED,
                }:
                    return {
                        "success": False,
                        "message": (
                            "An attempt has an unexpected state. "
                            "Manual investigation is required."
                        ),
                    }

            if not submitted_attempts:
                return {
                    "success": False,
                    "message": (
                        "No submitted transfer attempt was found "
                        "for independent verification."
                    ),
                }

            # Every transfer that may have reached AzamPay
            # must be independently verified as failed.
            for attempt in submitted_attempts:
                if not (
                    attempt.verified_at is not None
                    and attempt.pg_reference_id
                    and attempt.gateway_status
                    == SellerPayoutAttempt.GATEWAY_STATUS_FAILED
                ):
                    return {
                        "success": False,
                        "message": (
                            "Resend rejected because a previous "
                            "transfer is not independently verified "
                            "as failed."
                        ),
                    }

            now = timezone.now()

            resend_attempt = SellerPayoutAttempt.objects.create(
                payout=payout,
                external_reference_id=generate_attempt_reference(),
                status=SellerPayoutAttempt.STATUS_AWAITING_APPROVAL,
                is_resend=True,
                resend_requested_by=requested_by,
                resend_requested_at=now,
                authorization_reason=reason.strip(),
            )

            return {
                "success": True,
                "message": "Payout resend request created.",
                "attempt_id": resend_attempt.pk,
            }

    except SellerPayout.DoesNotExist:
        return {
            "success": False,
            "message": "Payout not found.",
        }

    except IntegrityError:
        return {
            "success": False,
            "message": (
                "A pending resend request already exists."
            ),
        }
