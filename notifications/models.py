
import uuid

from django.db import models
from django.utils import timezone


class Notification(models.Model):

    EVENT_PAYMENT_SUCCESS = "payment_success"
    EVENT_ORDER_SHIPPED = "order_shipped"
    EVENT_RECEIPT_CONFIRMED = "receipt_confirmed"
    EVENT_DISPUTE_OPENED = "dispute_opened"
    EVENT_DISPUTE_RESOLVED = "dispute_resolved"

    EVENT_CHOICES = [
        (EVENT_PAYMENT_SUCCESS, "Payment Successful"),
        (EVENT_ORDER_SHIPPED, "Order Shipped"),
        (EVENT_RECEIPT_CONFIRMED, "Receipt Confirmed"),
        (EVENT_DISPUTE_OPENED, "Dispute Opened"),
        (EVENT_DISPUTE_RESOLVED, "Dispute Resolved"),
    ]

    CHANNEL_SMS = "sms"

    CHANNEL_CHOICES = [
        (CHANNEL_SMS, "SMS"),
    ]

    STATUS_PENDING = "pending"
    STATUS_PROCESSING = "processing"
    STATUS_SENT = "sent"
    STATUS_FAILED = "failed"
    STATUS_UNKNOWN = "unknown"

    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_PROCESSING, "Processing"),
        (STATUS_SENT, "Sent"),
        (STATUS_FAILED, "Failed"),
        (STATUS_UNKNOWN, "Unknown"),
    ]

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
    )

    event_type = models.CharField(
        max_length=50,
        choices=EVENT_CHOICES,
    )

    channel = models.CharField(
        max_length=20,
        choices=CHANNEL_CHOICES,
        default=CHANNEL_SMS,
    )

    recipient = models.ForeignKey(
        "users.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="notifications",
    )

    phone_number = models.CharField(max_length=20)

    message = models.TextField()

    event_key = models.CharField(
        max_length=150,
        unique=True,
    )

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
        db_index=True,
    )

    attempts = models.PositiveIntegerField(default=0)

    provider_response = models.JSONField(
        null=True,
        blank=True,
    )

    last_error = models.TextField(blank=True)

    next_retry_at = models.DateTimeField(
        default=timezone.now,
        db_index=True,
    )

    locked_at = models.DateTimeField(
        null=True,
        blank=True,
    )

    sent_at = models.DateTimeField(
        null=True,
        blank=True,
    )

    created_at = models.DateTimeField(auto_now_add=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [
            models.Index(
                fields=["status", "next_retry_at"],
                name="notif_pending_retry_idx",
            ),
        ]

    def __str__(self):
        return f"{self.event_type} - {self.phone_number} - {self.status}"
