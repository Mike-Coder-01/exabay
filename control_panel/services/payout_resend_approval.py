from django.db import transaction
from django.utils import timezone

from control_panel.models import (
    SellerPayout,
    SellerPayoutAttempt,
)


def decide_payout_resend(
    *,
    attempt_id,
    decided_by,
    decision,
    approval_notes,
):
    """
    Approve or reject a previously requested payout resend.
    Approval only moves the attempt to CLAIMED.
    Rejection closes the request.
    Neither action submits a transfer.
    """

    if not (
        decided_by
        and decided_by.is_authenticated
        and decided_by.is_active
        and decided_by.is_superuser
    ):
        return {
            "success": False,
            "message": "Only active superusers can decide a resend request.",
        }

    if decision not in {"approve", "reject"}:
        return {
            "success": False,
            "message": "Invalid resend decision.",
        }

    if not isinstance(approval_notes, str) or not approval_notes.strip():
        return {
            "success": False,
            "message": "Decision notes are required.",
        }

    attempt_reference = (
        SellerPayoutAttempt.objects
        .filter(pk=attempt_id)
        .values("payout_id")
        .first()
    )

    if not attempt_reference:
        return {
            "success": False,
            "message": "Resend attempt not found.",
        }

    try:
        with transaction.atomic():
            payout = (
                SellerPayout.objects
                .select_for_update()
                .get(pk=attempt_reference["payout_id"])
            )

            attempts = list(
                SellerPayoutAttempt.objects
                .select_for_update()
                .filter(payout=payout)
                .order_by("pk")
            )

            resend_attempt = next(
                (item for item in attempts if item.pk == attempt_id),
                None,
            )

            if resend_attempt is None:
                return {
                    "success": False,
                    "message": "Resend attempt not found.",
                }

            if not resend_attempt.is_resend:
                return {
                    "success": False,
                    "message": "This is not a resend attempt.",
                }

            if (
                resend_attempt.status
                != SellerPayoutAttempt.STATUS_AWAITING_APPROVAL
            ):
                return {
                    "success": False,
                    "message": (
                        "This resend request is no longer awaiting approval."
                    ),
                }

            if resend_attempt.resend_requested_by_id == decided_by.pk:
                return {
                    "success": False,
                    "message": "You cannot decide your own resend request.",
                }

            if payout.status != SellerPayout.STATUS_FAILED:
                return {
                    "success": False,
                    "message": (
                        "Payout is no longer failed. "
                        "A resend decision is not permitted."
                    ),
                }

            # Another resend must not already be awaiting approval
            # or approved and waiting for submission.
            for attempt in attempts:
                if attempt.pk == resend_attempt.pk:
                    continue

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
                            "Another resend request is awaiting approval "
                            "or submission."
                        ),
                    }

            now = timezone.now()

            if decision == "reject":
                resend_attempt.status = SellerPayoutAttempt.STATUS_REJECTED
                resend_attempt.resend_rejected_by = decided_by
                resend_attempt.resend_rejected_at = now
                resend_attempt.resend_rejection_reason = approval_notes.strip()

                resend_attempt.save(update_fields=[
                    "status",
                    "resend_rejected_by",
                    "resend_rejected_at",
                    "resend_rejection_reason",
                ])

                return {
                    "success": True,
                    "message": "Payout resend request rejected.",
                    "attempt_id": resend_attempt.pk,
                }

            # Approval requires independent failure verification
            # for every previous attempt that may have reached AzamPay.
            submitted_attempts = []

            for attempt in attempts:
                if attempt.pk == resend_attempt.pk:
                    continue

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
                            "An earlier attempt has an unexpected state. "
                            "Manual investigation is required."
                        ),
                    }

            if not submitted_attempts:
                return {
                    "success": False,
                    "message": "No previous submitted transfer was found.",
                }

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
                            "Resend approval rejected because a previous "
                            "transfer is not independently verified as failed."
                        ),
                    }

            resend_attempt.status = SellerPayoutAttempt.STATUS_CLAIMED
            resend_attempt.resend_approved_by = decided_by
            resend_attempt.resend_approved_at = now
            resend_attempt.resend_approval_notes = approval_notes.strip()

            resend_attempt.save(update_fields=[
                "status",
                "resend_approved_by",
                "resend_approved_at",
                "resend_approval_notes",
            ])

            return {
                "success": True,
                "message": "Payout resend approved.",
                "attempt_id": resend_attempt.pk,
            }

    except SellerPayout.DoesNotExist:
        return {
            "success": False,
            "message": "Payout not found.",
        }