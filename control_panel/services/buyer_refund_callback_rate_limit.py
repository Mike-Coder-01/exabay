import hashlib
import hmac

from django.conf import settings
from django.db.models import F
from django.utils import timezone

from control_panel.models import BuyerRefundCallbackRateLimit


CALLBACK_LIMIT = 10


def allow_buyer_refund_callback(request):
    """
    Allow at most 10 buyer-refund callback requests per IP
    during each fixed 60-second window.
    """

    remote_ip = request.META.get("REMOTE_ADDR", "")

    if not remote_ip:
        return False

    ip_hash = hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        remote_ip.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    now = timezone.now()
    window_start = now.replace(
        second=0,
        microsecond=0,
    )

    counter, created = (
        BuyerRefundCallbackRateLimit.objects.get_or_create(
            ip_hash=ip_hash,
            window_start=window_start,
            defaults={"request_count": 1},
        )
    )

    if created:
        return True

    updated = (
        BuyerRefundCallbackRateLimit.objects
        .filter(
            pk=counter.pk,
            request_count__lt=CALLBACK_LIMIT,
        )
        .update(request_count=F("request_count") + 1)
    )

    return updated == 1