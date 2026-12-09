
import logging
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from notifications.models import Notification
from notifications.providers.sms import send_sms


logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5

RETRY_DELAYS = {
    1: 1,
    2: 5,
    3: 15,
    4: 60,
}

# Must be longer than the NextSMS connection/read timeout.
STALE_PROCESSING_MINUTES = 5


def recover_stale_notifications():
    """
    Move notifications abandoned in processing to unknown.

    Never automatically resend these notifications because the
    provider may already have accepted the SMS.
    """

    cutoff = timezone.now() - timedelta(
        minutes=STALE_PROCESSING_MINUTES
    )

    recovered = 0

    with transaction.atomic():
        stale_notifications = list(
            Notification.objects
            .select_for_update(skip_locked=True)
            .filter(
                status=Notification.STATUS_PROCESSING,
            )
            .filter(
                Q(locked_at__lte=cutoff)
                | Q(locked_at__isnull=True)
            )
            .order_by("created_at")
        )

        for notification in stale_notifications:
            notification.status = Notification.STATUS_UNKNOWN
            notification.locked_at = None
            notification.last_error = (
                "Worker stopped or failed to save the provider result. "
                "The SMS submission outcome is uncertain. "
                "Investigate before attempting another submission."
            )

            notification.save(
                update_fields=[
                    "status",
                    "locked_at",
                    "last_error",
                    "updated_at",
                ]
            )

            recovered += 1

            logger.warning(
                "Recovered stale SMS notification %s as unknown.",
                notification.pk,
            )

    return recovered


def claim_notification():
    """
    Atomically claim one eligible notification.
    """

    now = timezone.now()

    with transaction.atomic():
        notification = (
            Notification.objects
            .select_for_update(skip_locked=True)
            .filter(
                status=Notification.STATUS_PENDING,
                next_retry_at__lte=now,
            )
            .order_by("created_at")
            .first()
        )

        if notification is None:
            return None

        notification.status = Notification.STATUS_PROCESSING
        notification.locked_at = now
        notification.attempts += 1

        notification.save(
            update_fields=[
                "status",
                "locked_at",
                "attempts",
                "updated_at",
            ]
        )

        return notification


def update_notification(notification_id, result):
    """
    Save provider result and determine the next action.
    """

    now = timezone.now()

    with transaction.atomic():
        notification = (
            Notification.objects
            .select_for_update()
            .get(pk=notification_id)
        )

        # A recovered notification must never be overwritten.
        if notification.status != Notification.STATUS_PROCESSING:
            logger.warning(
                "Ignoring late SMS result for notification %s. "
                "Current status: %s",
                notification_id,
                notification.status,
            )
            return

        notification.provider_response = result.get("response")
        notification.last_error = result.get("error", "")
        notification.locked_at = None

        if result.get("success"):
            notification.status = Notification.STATUS_SENT
            notification.sent_at = now

        elif result.get("unknown"):
            notification.status = Notification.STATUS_UNKNOWN

        elif (
            result.get("retryable")
            and notification.attempts < MAX_ATTEMPTS
        ):
            delay_minutes = RETRY_DELAYS.get(
                notification.attempts,
                60,
            )

            notification.status = Notification.STATUS_PENDING
            notification.next_retry_at = (
                now + timedelta(minutes=delay_minutes)
            )

        else:
            notification.status = Notification.STATUS_FAILED

        notification.save(
            update_fields=[
                "status",
                "provider_response",
                "last_error",
                "locked_at",
                "sent_at",
                "next_retry_at",
                "updated_at",
            ]
        )


class Command(BaseCommand):
    help = "Process pending Exxabay SMS notifications."

    def add_arguments(self, parser):
        parser.add_argument(
            "--limit",
            type=int,
            default=50,
            help="Maximum notifications to process in one run.",
        )

        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview eligible notifications without sending SMS.",
        )

    def handle(self, *args, **options):
        limit = options["limit"]

        if limit < 1:
            self.stderr.write(
                self.style.ERROR(
                    "Limit must be greater than zero."
                )
            )
            return

        cutoff = timezone.now() - timedelta(
            minutes=STALE_PROCESSING_MINUTES
        )

        if options["dry_run"]:
            ready_count = Notification.objects.filter(
                status=Notification.STATUS_PENDING,
                next_retry_at__lte=timezone.now(),
            ).count()

            stale_count = (
                Notification.objects
                .filter(status=Notification.STATUS_PROCESSING)
                .filter(
                    Q(locked_at__lte=cutoff)
                    | Q(locked_at__isnull=True)
                )
                .count()
            )

            self.stdout.write(
                self.style.WARNING(
                    f"DRY RUN: {ready_count} notification(s) ready "
                    f"for processing. {stale_count} stale "
                    "processing notification(s) would be moved "
                    "to unknown. No SMS sent and no records changed."
                )
            )
            return

        # Recover abandoned processing records before claiming new work.
        recovered = recover_stale_notifications()

        if recovered:
            self.stdout.write(
                self.style.WARNING(
                    f"Recovered {recovered} stale notification(s) "
                    "as unknown. No automatic resend was attempted."
                )
            )

        processed = 0

        while processed < limit:
            notification = claim_notification()

            if notification is None:
                break

            self.stdout.write(
                f"Processing notification {notification.pk}"
            )

            try:
                result = send_sms(
                    phone_number=notification.phone_number,
                    message=notification.message,
                    reference=str(notification.pk),
                )

            except Exception:
                logger.exception(
                    "Unexpected SMS processing error for %s",
                    notification.pk,
                )

                result = {
                    "success": False,
                    "retryable": False,
                    "unknown": True,
                    "error": (
                        "Unexpected processing error; "
                        "outcome requires investigation."
                    ),
                }

            try:
                update_notification(notification.pk, result)

            except Exception:
                logger.exception(
                    "Could not save SMS result for %s",
                    notification.pk,
                )

                self.stderr.write(
                    self.style.ERROR(
                        f"Could not save result for {notification.pk}"
                    )
                )

            processed += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"Processing finished. Attempted: {processed}"
            )
        )
