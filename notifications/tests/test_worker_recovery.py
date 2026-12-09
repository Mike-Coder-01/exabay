
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from notifications.models import Notification
from notifications.management.commands.process_notifications import (
    Command,
    update_notification,
)


class StaleNotificationRecoveryTests(TestCase):

    def setUp(self):
        self.notification = Notification.objects.create(
            event_type=Notification.EVENT_PAYMENT_SUCCESS,
            phone_number="255712345678",
            message="Test SMS notification",
            event_key="test:stale-recovery:payment",
            status=Notification.STATUS_PROCESSING,
            attempts=1,
            locked_at=timezone.now() - timedelta(minutes=10),
        )

    @patch(
        "notifications.management.commands.process_notifications.send_sms"
    )
    def test_stale_notification_is_recovered_without_resending(
        self,
        mock_send_sms,
    ):
        """
        A stale notification must become unknown.
        The worker must not resend it automatically.
        """

        command = Command(
            stdout=StringIO(),
            stderr=StringIO(),
        )

        command.handle(
            limit=10,
            dry_run=False,
        )

        self.notification.refresh_from_db()

        self.assertEqual(
            self.notification.status,
            Notification.STATUS_UNKNOWN,
        )

        self.assertIsNone(
            self.notification.locked_at,
        )

        self.assertEqual(
            self.notification.attempts,
            1,
        )

        mock_send_sms.assert_not_called()

    @patch(
        "notifications.management.commands.process_notifications.send_sms"
    )
    def test_late_success_result_does_not_overwrite_unknown(
        self,
        mock_send_sms,
    ):
        """
        A late provider success result must not overwrite
        the recovered unknown status.
        """

        command = Command(
            stdout=StringIO(),
            stderr=StringIO(),
        )

        command.handle(
            limit=10,
            dry_run=False,
        )

        self.notification.refresh_from_db()

        self.assertEqual(
            self.notification.status,
            Notification.STATUS_UNKNOWN,
        )

        update_notification(
            self.notification.pk,
            {
                "success": True,
                "response": {
                    "status": "PENDING",
                },
                "error": "",
            },
        )

        self.notification.refresh_from_db()

        self.assertEqual(
            self.notification.status,
            Notification.STATUS_UNKNOWN,
        )

        self.assertIsNone(
            self.notification.sent_at,
        )

        mock_send_sms.assert_not_called()

class NotificationResultHandlingTests(TestCase):

    def setUp(self):
        self.notification = Notification.objects.create(
            event_type=Notification.EVENT_PAYMENT_SUCCESS,
            phone_number="255712345678",
            message="Test SMS notification",
            event_key="test:result-handling:payment",
            status=Notification.STATUS_PROCESSING,
            attempts=1,
            locked_at=timezone.now(),
        )

    def test_first_retryable_failure_retries_after_one_minute(self):
        before = timezone.now()

        update_notification(
            self.notification.pk,
            {
                "success": False,
                "retryable": True,
                "unknown": False,
                "error": "Temporary provider error",
                "response": {"status": "ERROR"},
            },
        )

        self.notification.refresh_from_db()

        self.assertEqual(
            self.notification.status,
            Notification.STATUS_PENDING,
        )

        self.assertGreaterEqual(
            self.notification.next_retry_at,
            before + timedelta(minutes=1),
        )

        self.assertLessEqual(
            self.notification.next_retry_at,
            timezone.now() + timedelta(minutes=1),
        )

    def test_second_attempt_retries_after_five_minutes(self):
        self.notification.attempts = 2
        self.notification.save(update_fields=["attempts"])

        before = timezone.now()

        update_notification(
            self.notification.pk,
            {
                "success": False,
                "retryable": True,
                "unknown": False,
                "error": "Temporary provider error",
                "response": {"status": "ERROR"},
            },
        )

        self.notification.refresh_from_db()

        self.assertEqual(
            self.notification.status,
            Notification.STATUS_PENDING,
        )

        self.assertGreaterEqual(
            self.notification.next_retry_at,
            before + timedelta(minutes=5),
        )

        self.assertLessEqual(
            self.notification.next_retry_at,
            timezone.now() + timedelta(minutes=5),
        )

    def test_fifth_retryable_failure_becomes_failed(self):
        self.notification.attempts = 5
        self.notification.save(update_fields=["attempts"])

        update_notification(
            self.notification.pk,
            {
                "success": False,
                "retryable": True,
                "unknown": False,
                "error": "Provider failure",
                "response": {"status": "ERROR"},
            },
        )

        self.notification.refresh_from_db()

        self.assertEqual(
            self.notification.status,
            Notification.STATUS_FAILED,
        )

    def test_provider_success_marks_notification_sent(self):
        update_notification(
            self.notification.pk,
            {
                "success": True,
                "retryable": False,
                "unknown": False,
                "error": "",
                "response": {"status": "PENDING"},
            },
        )

        self.notification.refresh_from_db()

        self.assertEqual(
            self.notification.status,
            Notification.STATUS_SENT,
        )

        self.assertIsNotNone(
            self.notification.sent_at,
        )

        self.assertIsNone(
            self.notification.locked_at,
        )

    def test_ambiguous_provider_result_becomes_unknown(self):
        update_notification(
            self.notification.pk,
            {
                "success": False,
                "retryable": False,
                "unknown": True,
                "error": "Timeout; provider outcome uncertain",
                "response": None,
            },
        )

        self.notification.refresh_from_db()

        self.assertEqual(
            self.notification.status,
            Notification.STATUS_UNKNOWN,
        )

        self.assertIsNone(
            self.notification.locked_at,
        )
