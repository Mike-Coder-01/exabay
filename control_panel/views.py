from decimal import Decimal
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import user_passes_test
from django.contrib.admin.views.decorators import staff_member_required
from django.core.mail import send_mail
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, DecimalField, ExpressionWrapper, F, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_POST
from orders.models import Order, OrderItem
from users.models import SellerProfile, User
from .forms import (
    ContactUserForm,
    SellerRejectionForm,
    FulfillmentDisputeDecisionForm,
    BuyerRefundForm,
)
from orders.models import BuyerRefund, BuyerRefundRecoveryAudit, generate_buyer_refund_reference
from .models import (
    AdminNotification,
    SellerPayout,
    SellerPayoutReservation,
    SellerVerificationReview,
)
from django.db import transaction, IntegrityError
from .payout_services import (
    create_mobile_money_payout,
    extract_payout_fee,
    extract_total_deducted,
    generate_payout_reference,
    generate_token,
    query_payout_status,
    retrieve_account_balance,
)
from control_panel.services.payout_reconciliation import (
    reconcile_seller_payout,
)
from control_panel.services.azampay_payout_callbacks import (
    verify_disbursement_callback,
)
from control_panel.services.azampay_buyer_refund_callbacks import (
    verify_buyer_refund_callback,
)
from control_panel.services.buyer_refund_callback_rate_limit import (
    allow_buyer_refund_callback,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.contrib import messages
from django.views.decorators.http import require_http_methods

from control_panel.forms import SellerPayoutResolutionRequestForm
from control_panel.models import (
    SellerPayout,
    SellerPayoutInvestigation,
    SellerPayoutResolution,
)
from control_panel.services.payout_resolution_requests import (
    request_payout_resolution,
)
from main.utils import send_custom_email
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.http import require_POST
from orders.models import SellerFulfillment
from orders.models import FulfillmentDispute
from notifications.models import Notification
from notifications.services import create_sms_notification
from django.db.models import Q
from django.utils import timezone
from decimal import Decimal
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from django.shortcuts import get_object_or_404, render, redirect
from django.views.decorators.http import require_http_methods
from control_panel.services.payout_validation import validate_payout_items
from control_panel.forms import SellerPayoutInvestigationForm
from control_panel.models import SellerPayout
import logging
from control_panel.models import SellerPayoutAttempt
from control_panel.services.payout_initiation import (
    mark_payout_submitting,
    record_payout_submission_result,
    record_name_lookup_failure,
)
from control_panel.services.azampay_payouts import (
    get_azampay_provider,
    lookup_seller_name,
    validate_name_lookup_response,
)

logger = logging.getLogger(__name__)



ORDER_STATUS_FILTERS = [
    ("all", "All orders"),
    ("pending", "Pending"),
    ("paid", "Paid"),
    ("processing", "Processing"),
    ("completed", "Completed"),
    ("cancelled", "Cancelled"),
]

ORDER_STATUS_ACTIONS = [
    ("paid", "Paid"),
    ("processing", "Processing"),
    ("completed", "Completed"),
    ("cancelled", "Cancelled"),
    ("refunded", "refunded"),
]

PAYOUT_ELIGIBLE_ORDER_STATUSES = ["completed"]
EXABAY_COMMISSION_RATE = Decimal("10.00")
PAYOUT_BLOCKING_STATUSES = [
    SellerPayout.STATUS_AUTHORIZED,
    SellerPayout.STATUS_PENDING,
    SellerPayout.STATUS_PROCESSING,
    SellerPayout.STATUS_SUCCESS,
    SellerPayout.STATUS_REFUNDED,
]

superuser_required = user_passes_test(lambda user: user.is_authenticated and user.is_superuser)


def notify_user(admin_user, recipient, notification_type, subject, message, seller=None, order=None):
    notification = AdminNotification.objects.create(
        sender=admin_user,
        recipient=recipient,
        notification_type=notification_type,
        subject=subject,
        message=message,
        related_seller=seller,
        related_order=order,
    )

    if recipient.email:
        try:
            send_custom_email(
                user_email=recipient.email,   
                username=recipient.username,
                subject=subject,
                body=message,                 
            )
        except Exception:
            pass                              

    return notification


def normalize_tz_phone(phone_number):
    if not phone_number:
        return ""

    digits = "".join(char for char in str(phone_number) if char.isdigit())

    if digits.startswith("255") and len(digits) == 12:
        return digits
    if digits.startswith("0") and len(digits) == 10:
        return f"255{digits[1:]}"
    if len(digits) == 9:
        return f"255{digits}"

    return digits


def get_seller_settings(seller):
    try:
        return seller.settings
    except Exception:
        return None


def get_seller_payout_phone(seller):
    seller_settings = get_seller_settings(seller)
    payout_phone = getattr(seller_settings, "payout_phone_number", "") if seller_settings else ""
    return normalize_tz_phone(payout_phone or seller.user.phone_number)


def get_seller_payout_account_name(seller):
    seller_settings = get_seller_settings(seller)
    account_name = getattr(seller_settings, "payout_account_name", "") if seller_settings else ""
    return account_name or seller.business_name or seller.user.get_full_name() or seller.user.username


from .models import SellerPayout, SellerPayoutReservation
def seller_payable_items(seller):
    now = timezone.now()

    # --------------------------------------------------
    # STEP 1: Calculate seller and buyer totals
    # --------------------------------------------------

    # Amount owed to the seller.
    seller_line_total = ExpressionWrapper(
        F("quantity") * F("seller_price"),
        output_field=DecimalField(
            max_digits=14,
            decimal_places=2,
        ),
    )

    # Amount paid by the buyer.
    buyer_line_total = ExpressionWrapper(
        F("quantity") * F("price"),
        output_field=DecimalField(
            max_digits=14,
            decimal_places=2,
        ),
    )

    # --------------------------------------------------
    # STEP 2: Determine payout eligibility
    # --------------------------------------------------

    # The seller must have shipped the products.
    shipped = Q(
        fulfillment__shipped_at__isnull=False
    )

    # Administrator explicitly approved release.
    admin_released = Q(
        fulfillment__dispute_status="release"
    )

    # No dispute has been raised.
    no_dispute = Q(
        fulfillment__dispute_status="none"
    )

    # Buyer confirmed receiving the products.
    buyer_confirmed = Q(
        fulfillment__buyer_confirmed_at__isnull=False
    )

    # The 60-hour waiting period has expired.
    timer_expired = (
        Q(fulfillment__release_at__isnull=False)
        &
        Q(fulfillment__release_at__lte=now)
    )

    # Eligible when:
    # - Products have been shipped, AND
    # - Admin released the payout, OR
    # - No dispute exists and buyer confirmed,
    #   OR the 60-hour deadline expired.
    eligible_fulfillment = (
        shipped
        &
        (
            admin_released
            |
            (
                no_dispute
                &
                (
                    buyer_confirmed
                    |
                    timer_expired
                )
            )
        )
    )

    # --------------------------------------------------
    # STEP 3: Select eligible order items
    # --------------------------------------------------

    queryset = (
        OrderItem.objects
        .filter(
            product__seller=seller,
            order__payment__status="paid",
            seller_price__isnull=False,
            fulfillment__seller=seller,
        )
        .filter(
            eligible_fulfillment
        )
        # Exclude items linked to an active payout.
        .exclude(
            seller_payouts__status__in=PAYOUT_BLOCKING_STATUSES
        )
        # Exclude items already reserved in the database.
        .filter(
            payout_reservation__isnull=True
        )
        .select_related(
            "order",
            "order__payment",
            "product",
            "product__seller",
            "fulfillment",
        )
        .annotate(
            seller_line_total=seller_line_total,
            buyer_line_total=buyer_line_total,
        )
        .distinct()
    )

    return queryset

def seller_payable_summary(seller):
    items = seller_payable_items(seller)

    items = items.annotate(
        seller_line_total=ExpressionWrapper(
            F("seller_price") * F("quantity"),
            output_field=DecimalField(
                max_digits=14,
                decimal_places=2,
            ),
        ),
        buyer_line_total=ExpressionWrapper(
            F("price") * F("quantity"),
            output_field=DecimalField(
                max_digits=14,
                decimal_places=2,
            ),
        ),
    )

    summary = items.aggregate(
        seller_amount=Sum("seller_line_total"),
        gross_amount=Sum("buyer_line_total"),
        order_count=Count("order", distinct=True),
        item_count=Count("id"),
        unit_count=Sum("quantity"),
    )

    seller_amount = summary["seller_amount"] or Decimal("0.00")
    gross_amount = summary["gross_amount"] or Decimal("0.00")

    summary["gross_amount"] = gross_amount

    # Exxabay earns the difference between customer
    # price and seller's original price.
    summary["commission_amount"] = gross_amount - seller_amount

    # The seller receives the full original seller price.
    summary["amount"] = seller_amount

    summary["commission_rate"] = EXABAY_COMMISSION_RATE

    summary["order_count"] = summary["order_count"] or 0
    summary["item_count"] = summary["item_count"] or 0
    summary["unit_count"] = summary["unit_count"] or 0

    return summary



def map_clickpesa_payout_status(status):
    normalized = (status or "").lower()
    if normalized == "success":
        return SellerPayout.STATUS_SUCCESS
    if normalized == "authorized":
        return SellerPayout.STATUS_AUTHORIZED
    if normalized == "processing":
        return SellerPayout.STATUS_PROCESSING
    if normalized == "pending":
        return SellerPayout.STATUS_PENDING
    if normalized == "failed":
        return SellerPayout.STATUS_FAILED
    if normalized == "reversed":
        return SellerPayout.STATUS_REVERSED
    if normalized == "refunded":
        return SellerPayout.STATUS_REFUNDED
    return SellerPayout.STATUS_PROCESSING


def parse_response_json(response):
    try:
        return response.json()
    except Exception:
        return {"raw": response.text}


@staff_member_required
def admin_dashboard(request):
    panel = request.GET.get("panel", "all")
    status = request.GET.get("status", "all")
    seller_status = request.GET.get("seller_status", "pending")
    seller_page_number = request.GET.get("seller_page", 1)
    order_page_number = request.GET.get("order_page", 1)
    date_from = request.GET.get("date_from", "")
    date_to = request.GET.get("date_to", "")
    order_q = request.GET.get("order_q", "").strip()
    parsed_date_from = parse_date(date_from) if date_from else None
    parsed_date_to = parse_date(date_to) if date_to else None

    if panel not in {"all", "sellers", "orders"}:
        panel = "all"

    sellers = SellerProfile.objects.select_related("user", "verification_review").order_by("-created_at")
    if seller_status == "verified":
        sellers = sellers.filter(is_verified=True)
    elif seller_status == "rejected":
        sellers = sellers.filter(verification_review__status=SellerVerificationReview.STATUS_REJECTED)
    elif seller_status == "pending":
        sellers = sellers.filter(is_verified=False).exclude(
            verification_review__status=SellerVerificationReview.STATUS_REJECTED
        )

    if parsed_date_from:
        sellers = sellers.filter(created_at__date__gte=parsed_date_from)
    if parsed_date_to:
        sellers = sellers.filter(created_at__date__lte=parsed_date_to)

    seller_paginator = Paginator(sellers, 10)
    sellers = seller_paginator.get_page(seller_page_number)

    orders = (
        Order.objects
        .select_related("user")
        .prefetch_related(
            "items__product",
            "items__product__seller",
            "items__product__seller__user",
            "items__product__images",
        )
        .order_by("-id")
    )
    if status != "all":
        orders = orders.filter(status=status)

    if order_q:
        if order_q.isdigit():
            orders = orders.filter(id=int(order_q))
        else:
            orders = orders.none()

    order_date_field = "created_at"
    if parsed_date_from:
        orders = orders.filter(**{f"{order_date_field}__date__gte": parsed_date_from})
    if parsed_date_to:
        orders = orders.filter(**{f"{order_date_field}__date__lte": parsed_date_to})

    order_paginator = Paginator(orders, 10)
    orders = order_paginator.get_page(order_page_number)

    line_total = ExpressionWrapper(
        F("quantity") * F("price"),
        output_field=DecimalField(max_digits=12, decimal_places=2),
    )

    pending_seller_filter = Q(is_verified=False) & (
        Q(verification_review__isnull=True) |
        ~Q(verification_review__status=SellerVerificationReview.STATUS_REJECTED)
    )

    seller_summary = SellerProfile.objects.aggregate(
        total_sellers=Count("id"),
        verified_sellers=Count("id", filter=Q(is_verified=True)),
        rejected_sellers=Count(
            "id",
            filter=Q(verification_review__status=SellerVerificationReview.STATUS_REJECTED),
        ),
        pending_sellers=Count("id", filter=pending_seller_filter),
    )

    order_summary = Order.objects.aggregate(
        total_orders=Count("id"),
        pending_orders=Count("id", filter=Q(status="pending")),
        paid_orders=Count("id", filter=Q(status="paid")),
        processing_orders=Count("id", filter=Q(status="processing")),
        completed_orders=Count("id", filter=Q(status="completed")),
        total_revenue=Sum("total_amount"),
    )

    sold_summary = OrderItem.objects.aggregate(
        units_sold=Sum("quantity"),
        marketplace_line_total=Sum(line_total),
    )

    order_summary["total_revenue"] = order_summary["total_revenue"] or Decimal("0.00")
    sold_summary["marketplace_line_total"] = sold_summary["marketplace_line_total"] or Decimal("0.00")
    sold_summary["units_sold"] = sold_summary["units_sold"] or 0

    recent_notifications = AdminNotification.objects.select_related(
        "recipient",
        "sender",
        "related_seller",
        "related_order",
    )[:8]

    return render(request, "control_panel/admin_dashboard.html", {
        "sellers": sellers,
        "orders": orders,
        "panel": panel,
        "seller_status": seller_status,
        "seller_summary": seller_summary,
        "status": status,
        "date_from": date_from,
        "date_to": date_to,
        "order_q": order_q,
        "order_status_filters": ORDER_STATUS_FILTERS,
        "order_status_actions": ORDER_STATUS_ACTIONS,
        "order_summary": order_summary,
        "sold_summary": sold_summary,
        "recent_notifications": recent_notifications,
    })



@superuser_required
def seller_payouts(request):
    preview_id = request.GET.get("preview")
    seller_page_number = request.GET.get("seller_page", 1)
    payout_page_number = request.GET.get("payout_page", 1)
    gateway_balance = None

    # Read the AzamPay disbursement wallet balance.
    # This GET request does not initiate a payout.
    balance_token = generate_disbursement_token()

    if balance_token:
        balance_response = retrieve_azampay_account_balance(balance_token)

        if balance_response is not None and balance_response.status_code == 200:
            try:
                balance_payload = balance_response.json()

                if (
                    isinstance(balance_payload, dict)
                    and balance_payload.get("success") is True
                ):
                    raw_balance = balance_payload.get("data")
                    balance_amount = Decimal(str(raw_balance).strip())

                    if balance_amount.is_finite():
                        gateway_balance = {
                            "balance": balance_amount,
                        }

            except (ValueError, TypeError, InvalidOperation):
                gateway_balance = None

    sellers_qs = (
        SellerProfile.objects
        .filter(is_verified=True)
        .select_related("user")
        .order_by("business_name", "user__username")
    )

    seller_rows = []
    total_payable = Decimal("0.00")

    for seller in sellers_qs:
        summary = seller_payable_summary(seller)
        total_payable += summary["amount"]
        phone_number = get_seller_payout_phone(seller)

        seller_rows.append({
            "seller": seller,
            "settings": get_seller_settings(seller),
            "phone_number": phone_number,
            "account_name": get_seller_payout_account_name(seller),
            "summary": summary,
            "can_preview": bool(
                phone_number and summary["amount"] > 0
            ),
        })

    seller_paginator = Paginator(seller_rows, 10)
    seller_rows = seller_paginator.get_page(seller_page_number)

    payouts_qs = (
        SellerPayout.objects
        .select_related("seller", "seller__user", "created_by")
        .prefetch_related("order_items")
    )

    payout_paginator = Paginator(payouts_qs, 10)
    payouts = payout_paginator.get_page(payout_page_number)

    preview_payout = None

    if preview_id:
        preview_payout = get_object_or_404(
            SellerPayout.objects.select_related(
                "seller",
                "seller__user",
            ),
            pk=preview_id,
            status=SellerPayout.STATUS_PREVIEWED,
        )

    # NEW: Pending manual payout resolution requests
    pending_resolutions = (
        SellerPayoutResolution.objects
        .filter(
            status=SellerPayoutResolution.STATUS_PENDING
        )
        .select_related(
            "payout",
            "payout__seller",
            "requested_by",
            "investigation",
        )
        .order_by("-created_at")
    )

    payout_summary = SellerPayout.objects.aggregate(
        success_amount=Sum(
            "amount",
            filter=Q(status=SellerPayout.STATUS_SUCCESS),
        ),
        processing_amount=Sum(
            "amount",
            filter=Q(status__in=[
                SellerPayout.STATUS_AUTHORIZED,
                SellerPayout.STATUS_PENDING,
                SellerPayout.STATUS_PROCESSING,
            ]),
        ),
        failed_amount=Sum(
            "amount",
            filter=Q(status__in=[
                SellerPayout.STATUS_FAILED,
                SellerPayout.STATUS_REVERSED,
                SellerPayout.STATUS_REFUNDED,
            ]),
        ),
        total_payouts=Count("id"),
        successful_payouts=Count(
            "id",
            filter=Q(status=SellerPayout.STATUS_SUCCESS),
        ),
    )

    payout_summary["success_amount"] = (
        payout_summary["success_amount"] or Decimal("0.00")
    )
    payout_summary["processing_amount"] = (
        payout_summary["processing_amount"] or Decimal("0.00")
    )
    payout_summary["failed_amount"] = (
        payout_summary["failed_amount"] or Decimal("0.00")
    )
    payout_summary["total_payouts"] = (
        payout_summary["total_payouts"] or 0
    )
    payout_summary["successful_payouts"] = (
        payout_summary["successful_payouts"] or 0
    )

    open_disputes = FulfillmentDispute.objects.filter(
        fulfillment__dispute_status="open"
    ).select_related(
        "fulfillment",
        "fulfillment__order",
        "fulfillment__order__user",
        "fulfillment__seller",
        "fulfillment__seller__user",
    ).order_by("-created_at")

    return render(
        request,
        "control_panel/seller_payouts.html",
        {
            "seller_rows": seller_rows,
            "payouts": payouts,
            "preview_payout": preview_payout,
            "gateway_balance": gateway_balance,
            "total_payable": total_payable,
            "payout_summary": payout_summary,
            "eligible_statuses": ", ".join(
                PAYOUT_ELIGIBLE_ORDER_STATUSES
            ),

            # NEW: Available to seller_payouts.html
            "pending_resolutions": pending_resolutions,
            "open_disputes": open_disputes,
        },
    )



@superuser_required
@require_http_methods(["GET"])
def buyer_refunds_dashboard(request):
    status_filter = request.GET.get("status", "all")

    valid_statuses = {
        value for value, label in BuyerRefund.STATUS_CHOICES
    }

    refunds_qs = (
        BuyerRefund.objects
        .select_related(
            "dispute",
            "dispute__fulfillment",
            "dispute__fulfillment__order",
            "dispute__fulfillment__order__user",
            "recovery_audit",
        )
        .order_by("-created_at")
    )

    if status_filter in valid_statuses:
        refunds_qs = refunds_qs.filter(status=status_filter)
    else:
        status_filter = "all"

    refund_counts = {
        value: BuyerRefund.objects.filter(status=value).count()
        for value, label in BuyerRefund.STATUS_CHOICES
    }
    refund_counts["all"] = BuyerRefund.objects.count()

    status_options = [
        {
            "value": value,
            "label": label,
            "count": refund_counts[value],
        }
        for value, label in BuyerRefund.STATUS_CHOICES
    ]

    paginator = Paginator(refunds_qs, 20)
    refunds = paginator.get_page(request.GET.get("page", 1))

    return render(
        request,
        "control_panel/buyer_refunds_dashboard.html",
        {
            "refunds": refunds,
            "status_filter": status_filter,
            "refund_counts": refund_counts,
            "status_options": status_options,
        },
    )


def _normalize_dispute_phone(raw):
    digits = "".join(
        character for character in str(raw or "")
        if character.isdigit()
    )

    if len(digits) == 10 and digits.startswith("0"):
        return "255" + digits[1:]

    if len(digits) == 12 and digits.startswith("255"):
        return digits

    return None


def _queue_dispute_resolution_sms(fulfillment_id, outcome):
    try:
        fulfillment = SellerFulfillment.objects.select_related(
            "order",
            "order__user",
            "seller",
            "seller__user",
        ).get(pk=fulfillment_id)

        buyer = fulfillment.order.user
        seller_user = fulfillment.seller.user

        if outcome == FulfillmentDispute.RESOLUTION_RELEASE:
            buyer_message = (
                f"Exxabay: Malalamiko yako kuhusu oda "
                f"#{fulfillment.order_id} yamepitiwa na kutatuliwa. "
                "Uamuzi ni kuruhusu malipo ya muuzaji kuendelea "
                "katika mchakato wa malipo wa Exxabay."
            )
            seller_message = (
                f"Exxabay: Malalamiko kuhusu oda "
                f"#{fulfillment.order_id} yametatuliwa. "
                "Uamuzi ni kuruhusu malipo yako kuendelea "
                "katika mchakato wa malipo wa Exxabay."
            )
        else:
            buyer_message = (
                f"Exxabay: Ombi lako la kurejeshewa fedha kwa oda "
                f"#{fulfillment.order_id} limeidhinishwa. "
                "Uamuzi huu si uthibitisho kwamba fedha tayari "
                "zimerudishwa. Tutakujulisha hatua inayofuata."
            )
            seller_message = (
                f"Exxabay: Malalamiko kuhusu oda "
                f"#{fulfillment.order_id} yameamuliwa kwa "
                "kuidhinisha refund kwa mnunuzi. Malipo yako "
                "yataendelea kuzuiwa wakati hatua za refund "
                "zinashughulikiwa."
            )

        recipients = [
            (
                buyer,
                "buyer",
                buyer_message,
            ),
            (
                seller_user,
                "seller",
                seller_message,
            ),
        ]

        for recipient, role, message in recipients:
            phone = _normalize_dispute_phone(
                recipient.phone_number
            )

            if not phone:
                logger.warning(
                    "[SMS] Missing phone for dispute resolution. "
                    "Fulfillment=%s Recipient=%s",
                    fulfillment_id,
                    role,
                )
                continue

            create_sms_notification(
                event_type=Notification.EVENT_DISPUTE_RESOLVED,
                event_key=(
                    f"fulfillment:{fulfillment_id}:"
                    f"dispute_resolved:{outcome}:{role}"
                ),
                recipient=recipient,
                phone_number=phone,
                message=message,
            )

    except Exception:
        logger.exception(
            "[SMS] Could not queue dispute resolution notifications. "
            "Fulfillment=%s",
            fulfillment_id,
        )


@superuser_required
@require_http_methods(["GET", "POST"])
def review_fulfillment_dispute(request, dispute_id):

    dispute = get_object_or_404(
        FulfillmentDispute.objects.select_related(
            "fulfillment",
            "fulfillment__order",
            "fulfillment__order__user",
            "fulfillment__seller",
            "fulfillment__seller__user",
            "resolved_by",
        ),
        pk=dispute_id,
    )

    if request.method == "GET":
        form = FulfillmentDisputeDecisionForm()

        return render(
            request,
            "control_panel/fulfillment_dispute_review.html",
            {
                "dispute": dispute,
                "form": form,
            },
        )

    form = FulfillmentDisputeDecisionForm(request.POST)

    if not form.is_valid():
        return render(
            request,
            "control_panel/fulfillment_dispute_review.html",
            {
                "dispute": dispute,
                "form": form,
            },
        )

    decision = form.cleaned_data["decision"]
    notes = form.cleaned_data["resolution_notes"].strip()

    try:
        with transaction.atomic():

            # Lock seller first, matching the existing
            # fulfillment and payout locking convention.
            fulfillment_info = SellerFulfillment.objects.only(
                "id",
                "seller_id",
            ).get(pk=dispute.fulfillment_id)

            SellerProfile.objects.select_for_update().get(
                pk=fulfillment_info.seller_id
            )

            # Lock the fulfillment next.
            fulfillment = get_object_or_404(
                SellerFulfillment.objects
                .select_for_update()
                .select_related(
                    "order",
                    "order__user",
                    "seller",
                    "seller__user",
                ),
                pk=dispute.fulfillment_id,
            )

            # Finally lock the dispute.
            locked_dispute = get_object_or_404(
                FulfillmentDispute.objects.select_for_update(),
                pk=dispute_id,
                fulfillment=fulfillment,
            )

            if (
                fulfillment.dispute_status != "open"
                or locked_dispute.resolved_at is not None
                or locked_dispute.resolution_outcome
            ):
                messages.error(
                    request,
                    "This dispute has already been resolved "
                    "or is no longer open.",
                )
                return redirect("control_panel:seller_payouts")

            # Never bypass an existing payout reservation.
            reservation_exists = (
                SellerPayoutReservation.objects.filter(
                    order_item__fulfillment=fulfillment,
                ).exists()
            )

            if reservation_exists:
                messages.error(
                    request,
                    "A payout reservation exists for this delivery. "
                    "Investigate it before resolving the dispute.",
                )
                return redirect("control_panel:seller_payouts")

            # Also block decisions if a payout is already in
            # an active, successful, or refunded state.
            active_payout_exists = SellerPayout.objects.filter(
                order_items__fulfillment=fulfillment,
                status__in=PAYOUT_BLOCKING_STATUSES,
            ).exists()

            if active_payout_exists:
                messages.error(
                    request,
                    "A payout is already active or processed "
                    "for this delivery. Investigate it first.",
                )
                return redirect("control_panel:seller_payouts")

            locked_dispute.resolution_outcome = decision
            locked_dispute.resolution_notes = notes
            locked_dispute.resolved_by = request.user
            locked_dispute.resolved_at = timezone.now()

            locked_dispute.save(
                update_fields=[
                    "resolution_outcome",
                    "resolution_notes",
                    "resolved_by",
                    "resolved_at",
                    "updated_at",
                ]
            )

            if decision == FulfillmentDispute.RESOLUTION_RELEASE:
                fulfillment.dispute_status = "release"
            else:
                fulfillment.dispute_status = "refund"

            fulfillment.save(
                update_fields=[
                    "dispute_status",
                    "updated_at",
                ]
            )

            # Queue notifications only after the decision commits.
            transaction.on_commit(
                lambda fid=fulfillment.pk, outcome=decision:
                    _queue_dispute_resolution_sms(fid, outcome)
            )

    except SellerProfile.DoesNotExist:
        messages.error(
            request,
            "The seller profile could not be found. "
            "No decision was recorded.",
        )
        return redirect("control_panel:seller_payouts")

    messages.success(
        request,
        "Dispute decision recorded successfully.",
    )

    if decision == FulfillmentDispute.RESOLUTION_REFUND:
        return redirect(
            "control_panel:create_buyer_refund",
            dispute_id=dispute.pk,
        )

    return redirect("control_panel:seller_payouts")



@superuser_required
@require_POST
def recover_buyer_refund_view(request, refund_id):
    refund = get_object_or_404(BuyerRefund, pk=refund_id)

    rejection_message = (
        "The field ExternalReferenceId must be a string "
        "with a maximum length of 30."
    )

    try:
        with transaction.atomic():
            locked = (
                BuyerRefund.objects
                .select_for_update()
                .get(pk=refund_id)
            )

            payload = locked.gateway_response
            if not isinstance(payload, dict):
                payload = {}

            valid_rejection = (
                locked.status == "unknown"
                and not locked.provider_reference_id
                and payload.get("statusCode") == 400
                and payload.get("success") is False
                and payload.get("message") == rejection_message
                and payload.get("pgReferenceId") in (None, "")
                and not BuyerRefundRecoveryAudit.objects.filter(
                    refund_id=locked.pk
                ).exists()
            )

            if not valid_rejection:
                messages.error(
                    request,
                    "This refund does not meet the strict recovery "
                    "conditions. No changes were made.",
                )
                return redirect(
                    "control_panel:create_buyer_refund",
                    dispute_id=locked.dispute_id,
                )

            BuyerRefundRecoveryAudit.objects.create(
                refund=locked,
                previous_external_reference=(
                    locked.external_reference_id
                ),
                original_gateway_response=payload.copy(),
                recovered_by=request.user,
            )

            locked.external_reference_id = (
                generate_buyer_refund_reference()
            )
            locked.status = "failed"
            locked.provider_status = "failed"
            locked.save(update_fields=[
                "external_reference_id",
                "status",
                "provider_status",
                "updated_at",
            ])

    except Exception:
        logger.exception(
            "Buyer refund recovery failed for refund %s",
            refund_id,
        )
        messages.error(
            request,
            "Recovery could not be completed. No transfer was initiated.",
        )
        return redirect(
            "control_panel:create_buyer_refund",
            dispute_id=refund.dispute_id,
        )

    messages.success(
        request,
        "The verified rejection was recorded. A fresh reference "
        "was generated. No money was sent. Review the refund before "
        "submitting it.",
    )
    return redirect(
        "control_panel:create_buyer_refund",
        dispute_id=refund.dispute_id,
    )


@superuser_required
@require_POST
def process_buyer_refund_view(request, refund_id):
    refund = get_object_or_404(
        BuyerRefund.objects.select_related("dispute"),
        pk=refund_id,
    )

    recovered_refund = (
        refund.status == "failed"
        and BuyerRefundRecoveryAudit.objects.filter(
            refund_id=refund.pk,
            consumed_at__isnull=True,
        ).exists()
    )

    if refund.status != "approved" and not recovered_refund:
        messages.warning(
            request,
            "This refund is not eligible for submission. "
            "No new transfer was initiated.",
        )
        return redirect(
            "control_panel:create_buyer_refund",
            dispute_id=refund.dispute_id,
        )

    from control_panel.services.buyer_refunds import process_buyer_refund

    accepted = process_buyer_refund(refund.pk, request.user)
    refund.refresh_from_db()

    if accepted and refund.status == "processing":
        messages.success(
            request,
            "Refund submitted to AzamPay successfully. "
            "Awaiting provider confirmation.",
        )
    elif refund.status == "approved":
        messages.error(
            request,
            "Refund was not submitted. It remains approved. "
            "Check the error before trying again.",
        )
    elif refund.status in ("submitting", "unknown"):
        messages.warning(
            request,
            "The transfer outcome is uncertain. Do not retry. "
            "Reconcile the refund with AzamPay first.",
        )
    else:
        messages.warning(
            request,
            f"Refund status: {refund.get_status_display()}.",
        )

    return redirect(
        "control_panel:create_buyer_refund",
        dispute_id=refund.dispute_id,
    )


@superuser_required
@require_http_methods(["GET", "POST"])
def create_buyer_refund(request, dispute_id):
    dispute = get_object_or_404(
        FulfillmentDispute.objects.select_related("fulfillment"),
        pk=dispute_id,
    )

    def render_refund_page(form=None, refund=None, eligible_amount=None):
        return render(
            request,
            "control_panel/buyer_refund_form.html",
            {
                "dispute": dispute,
                "form": form,
                "refund": refund,
                "eligible_amount": eligible_amount,
            },
        )

    # Read-only initial check.
    if (
        dispute.resolution_outcome != FulfillmentDispute.RESOLUTION_REFUND
        or dispute.resolved_at is None
        or dispute.fulfillment.dispute_status != "refund"
    ):
        messages.error(
            request,
            "A buyer refund can only be created after a refund decision.",
        )
        return redirect(
            "control_panel:review_fulfillment_dispute",
            dispute_id=dispute_id,
        )

    existing_refund = BuyerRefund.objects.filter(
        dispute=dispute
    ).first()

    if existing_refund:
        eligible_amount = sum(
            (item.subtotal for item in dispute.fulfillment.items.all()),
            Decimal("0.00"),
        )
        return render_refund_page(
            refund=existing_refund,
            eligible_amount=eligible_amount,
        )

    if request.method == "GET":
        eligible_amount = sum(
            (item.subtotal for item in dispute.fulfillment.items.all()),
            Decimal("0.00"),
        )
        return render_refund_page(
            form=BuyerRefundForm(),
            eligible_amount=eligible_amount,
        )

    form = BuyerRefundForm(request.POST)

    if not form.is_valid():
        eligible_amount = sum(
            (item.subtotal for item in dispute.fulfillment.items.all()),
            Decimal("0.00"),
        )
        return render_refund_page(
            form=form,
            eligible_amount=eligible_amount,
        )

    try:
        from control_panel.services.buyer_refunds import calculate_buyer_refund

        amount, fee, net = calculate_buyer_refund(
            form.cleaned_data["approved_amount"]
        )

        with transaction.atomic():
            # Lock seller first.
            fulfillment_info = SellerFulfillment.objects.only(
                "id",
                "seller_id",
            ).get(pk=dispute.fulfillment_id)

            SellerProfile.objects.select_for_update().get(
                pk=fulfillment_info.seller_id
            )

            # Lock fulfillment next.
            fulfillment = (
                SellerFulfillment.objects
                .select_for_update()
                .get(pk=dispute.fulfillment_id)
            )

            # Lock dispute last.
            locked_dispute = (
                FulfillmentDispute.objects
                .select_for_update()
                .get(
                    pk=dispute_id,
                    fulfillment=fulfillment,
                )
            )

            if (
                locked_dispute.resolution_outcome
                != FulfillmentDispute.RESOLUTION_REFUND
                or locked_dispute.resolved_at is None
                or fulfillment.dispute_status != "refund"
            ):
                raise ValueError(
                    "The dispute is no longer eligible for a refund."
                )

            if BuyerRefund.objects.filter(
                dispute=locked_dispute
            ).exists():
                raise ValueError(
                    "A refund record already exists for this dispute."
                )

            # Calculate the limit while the fulfillment is locked.
            eligible_amount = sum(
                (item.subtotal for item in fulfillment.items.all()),
                Decimal("0.00"),
            )

            if amount > eligible_amount:
                raise ValueError(
                    "The refund cannot exceed the eligible item subtotal."
                )

            BuyerRefund.objects.create(
                dispute=locked_dispute,
                phone_number=form.cleaned_data["phone_number"],
                network=form.cleaned_data["network"],
                approved_amount=amount,
                fee_amount=fee,
                net_amount=net,
            )

    except SellerProfile.DoesNotExist:
        messages.error(
            request,
            "The seller profile could not be found. No refund record was created.",
        )
        return redirect(
            "control_panel:review_fulfillment_dispute",
            dispute_id=dispute_id,
        )

    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect(
            "control_panel:create_buyer_refund",
            dispute_id=dispute_id,
        )

    messages.success(
        request,
        "Buyer refund record created. No money has been transferred.",
    )
    return redirect(
        "control_panel:create_buyer_refund",
        dispute_id=dispute_id,
    )

# This view:
# - Requires the seller to be logged in.
# - Accepts only POST requests.
# - Ensures the fulfillment belongs to that seller.
# - Prevents duplicate shipping actions through mark_shipped().
# - Checks that payment has been confirmed.
# - Starts the 60-hour countdown for that fulfillment only.
@login_required
@require_POST
def mark_order_shipped(request, fulfillment_id):

    with transaction.atomic():

        fulfillment = get_object_or_404(
            SellerFulfillment.objects
            .select_for_update()
            .select_related("seller", "order"),
            pk=fulfillment_id,
            seller__user=request.user,
        )

        try:
            fulfillment.mark_shipped()

        except ValidationError as error:
            messages.error(
                request,
                "; ".join(error.messages),
            )
            return redirect("control_panel:dashboard")

    messages.success(
        request,
        "Order marked as shipped. "
        "The 60-hour countdown has started.",
    )

    return redirect("control_panel:dashboard")



@superuser_required
@require_POST
def preview_seller_payout(request, seller_id):

    seller = get_object_or_404(
        SellerProfile.objects.select_related("user"),
        pk=seller_id,
        is_verified=True,
    )

    phone_number = get_seller_payout_phone(seller)
    account_name = get_seller_payout_account_name(seller)

    if not phone_number:
        messages.error(
            request,
            "Seller has no payout phone number."
        )
        return redirect("control_panel:seller_payouts")

    # --------------------------------------------------
    # STEP 1: Get currently eligible items
    # --------------------------------------------------

    items = list(
        seller_payable_items(seller)
        .select_related("fulfillment", "order")
        .order_by("pk")
    )

    if not items:
        messages.error(
            request,
            "This seller has no eligible unpaid order items."
        )
        return redirect("control_panel:seller_payouts")

    # Calculate amounts from the SAME item snapshot.
    amount = sum(
        (
            item.seller_price * item.quantity
            for item in items
        ),
        Decimal("0.00"),
    )

    gross_amount = sum(
        (
            item.price * item.quantity
            for item in items
        ),
        Decimal("0.00"),
    )

    commission_amount = gross_amount - amount

    if amount <= 0:
        messages.error(
            request,
            "The seller payout amount must be greater than zero."
        )
        return redirect("control_panel:seller_payouts")

    # --------------------------------------------------
    # STEP 2: Prepare local AzamPay payout preview
    # --------------------------------------------------

    seller_settings = get_seller_settings(seller)

    try:
        bank_name = get_azampay_provider(seller_settings)
    except ValueError:
        logger.warning(
            "Payout preview blocked: missing or unsupported "
            "AzamPay provider for seller=%s",
            seller.pk,
        )
        messages.error(
            request,
            "Seller has no supported AzamPay payout provider. "
            "Please update the seller's payout settings."
        )
        return redirect("control_panel:seller_payouts")

    if not account_name or not account_name.strip():
        messages.error(
            request,
            "Seller payout account name is missing."
        )
        return redirect("control_panel:seller_payouts")

    # Generate the payout reference locally.
    # No gateway request or money transfer occurs here.
    order_reference = generate_payout_reference()

    preview_payload = {
        "provider": "AzamPay",
        "bankName": bank_name,
        "previewOnly": True,
        "gatewayFeeConfirmed": False,
    }
    # STEP 3: Revalidate and save the preview
    # --------------------------------------------------

    with transaction.atomic():

        # Lock seller row to serialize preview creation
        # for this seller, provided all preview paths
        # use this same lock.
        SellerProfile.objects.select_for_update().get(
            pk=seller.pk
        )

        # Lock the relevant fulfillments.
        fulfillment_ids = sorted({
            item.fulfillment_id
            for item in items
            if item.fulfillment_id is not None
        })

        list(
            SellerFulfillment.objects
            .select_for_update()
            .filter(pk__in=fulfillment_ids)
            .order_by("pk")
        )

        # Fetch currently eligible items again.
        current_items = list(
            seller_payable_items(seller)
            .filter(pk__in=[item.pk for item in items])
            .order_by("pk")
        )

        original_ids = {item.pk for item in items}
        current_ids = {item.pk for item in current_items}

        if original_ids != current_ids:
            messages.error(
                request,
                "Payout eligibility changed during preview. "
                "Please generate a new preview."
            )
            return redirect("control_panel:seller_payouts")

        # Recheck amount in case an item changed.
        current_amount = sum(
            (
                item.seller_price * item.quantity
                for item in current_items
            ),
            Decimal("0.00"),
        )

        current_gross_amount = sum(
            (
                item.price * item.quantity
                for item in current_items
            ),
            Decimal("0.00"),
        )

        if (
            current_amount != amount
            or current_gross_amount != gross_amount
        ):
            messages.error(
                request,
                "Payout amounts changed during preview. "
                "Please generate a new preview."
            )
            return redirect("control_panel:seller_payouts")

        payout = SellerPayout.objects.create(
            seller=seller,
            created_by=request.user,
            gross_amount=gross_amount,
            commission_rate=Decimal("10.00"),
            commission_amount=commission_amount,
            amount=amount,
            currency="TZS",
            phone_number=phone_number,
            account_name=account_name,
            order_reference=order_reference,
            status=SellerPayout.STATUS_PREVIEWED,
            channel_provider=bank_name,
            clickpesa_fee=Decimal("0.00"),
            clickpesa_total_deducted=Decimal("0.00"),
            preview_response=preview_payload,
        )

        payout.order_items.set(current_items)

    messages.success(
        request,
        "Payout preview is ready. Review it before sending funds."
    )

    return redirect(
        f"{reverse('control_panel:seller_payouts')}"
        f"?preview={payout.id}"
    )






import json
import logging
from decimal import Decimal, InvalidOperation

from django.db import DatabaseError, IntegrityError, transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from control_panel.models import SellerPayout
from control_panel.services.azampay_payouts import (
    generate_disbursement_token,
    query_payout_status,
    retrieve_account_balance as retrieve_azampay_account_balance,
)

logger = logging.getLogger(__name__)

MAX_CALLBACK_BYTES = 16_384

ACTIVE_STATUSES = (
    SellerPayout.STATUS_PENDING,
    SellerPayout.STATUS_PROCESSING,
)

TERMINAL_STATUSES = (
    SellerPayout.STATUS_SUCCESS,
    SellerPayout.STATUS_FAILED,
    SellerPayout.STATUS_REVERSED,
    SellerPayout.STATUS_REFUNDED,
)


def normalize_provider(value):
    """
    Normalize provider names for comparison.
    Example: Azampesa and azampesa.
    """
    if not isinstance(value, str):
        return ""

    return value.strip().casefold()


def parse_positive_amount(value):
    """
    Parse an amount safely without using float.
    """
    if isinstance(value, bool) or value is None:
        raise ValueError("Invalid amount")

    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("Invalid amount")

    if not amount.is_finite() or amount <= 0:
        raise ValueError("Invalid amount")

    return amount


@csrf_exempt
@require_POST
def azampay_disbursement_callback(request):
    """
    Receive an AzamPay callback and delegate all transaction
    verification and payout updates to the callback service.
    """

    if len(request.body) > MAX_CALLBACK_BYTES:
        return JsonResponse(
            {"error": "Payload too large"},
            status=413,
        )

    try:
        payload = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse(
            {"error": "Invalid JSON payload"},
            status=400,
        )

    if not isinstance(payload, dict):
        return JsonResponse(
            {"error": "Expected a JSON object"},
            status=400,
        )

    reference = payload.get("initiatorReferenceId")
    pg_reference = payload.get("pgReferenceId")
    operator = payload.get("operator")

    if not all(
        isinstance(value, str) and value.strip()
        for value in (reference, pg_reference, operator)
    ):
        return JsonResponse(
            {"error": "Missing transaction identifiers"},
            status=400,
        )

    payload["initiatorReferenceId"] = reference.strip()
    payload["pgReferenceId"] = pg_reference.strip()
    payload["operator"] = operator.strip()

    if "amount" in payload:
        try:
            parse_positive_amount(payload["amount"])
        except (ValueError, InvalidOperation, TypeError):
            return JsonResponse(
                {"error": "Invalid callback amount"},
                status=400,
            )

    logger.info(
        "AzamPay disbursement callback received: "
        "attempt_reference=%s pg_reference=%s",
        payload["initiatorReferenceId"],
        payload["pgReferenceId"],
    )

    try:
        result = verify_disbursement_callback(payload)

    except ValueError as exc:
        logger.warning(
            "AzamPay callback verification rejected: "
            "attempt_reference=%s error=%s",
            payload["initiatorReferenceId"],
            exc,
        )
        return JsonResponse(
            {"error": "Transaction verification mismatch"},
            status=400,
        )

    except Exception:
        logger.exception(
            "AzamPay callback processing unavailable: "
            "attempt_reference=%s",
            payload["initiatorReferenceId"],
        )
        return JsonResponse(
            {"error": "Verification temporarily unavailable"},
            status=503,
        )

    if result == "ignored":
        return JsonResponse(
            {"message": "Callback ignored"},
            status=200,
        )

    return JsonResponse(
        {
            "message": "Callback processed",
            "status": result,
        },
        status=200,
    )


@csrf_exempt
@require_POST
def azampay_buyer_refund_callback(request):
    """
    Receive and independently verify AzamPay buyer-refund callbacks.
    """

    if not allow_buyer_refund_callback(request):
        return JsonResponse(
            {"error": "Too many callback requests"},
            status=429,
        )

    if len(request.body) > MAX_CALLBACK_BYTES:
        return JsonResponse(
            {"error": "Payload too large"},
            status=413,
        )

    try:
        payload = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse(
            {"error": "Invalid JSON payload"},
            status=400,
        )

    if not isinstance(payload, dict):
        return JsonResponse(
            {"error": "Expected a JSON object"},
            status=400,
        )

    reference = payload.get("initiatorReferenceId")
    pg_reference = payload.get("pgReferenceId")
    operator = payload.get("operator")

    if not all(
        isinstance(value, str) and value.strip()
        for value in (reference, pg_reference, operator)
    ):
        return JsonResponse(
            {"error": "Missing transaction identifiers"},
            status=400,
        )

    payload["initiatorReferenceId"] = reference.strip()
    payload["pgReferenceId"] = pg_reference.strip()
    payload["operator"] = operator.strip()

    if "amount" in payload:
        try:
            parse_positive_amount(payload["amount"])
        except (ValueError, InvalidOperation, TypeError):
            return JsonResponse(
                {"error": "Invalid callback amount"},
                status=400,
            )

    logger.info(
        "AzamPay buyer-refund callback received: "
        "reference=%s pg_reference=%s",
        payload["initiatorReferenceId"],
        payload["pgReferenceId"],
    )

    try:
        result = verify_buyer_refund_callback(payload)

    except ValueError as exc:
        logger.warning(
            "Buyer-refund callback verification rejected: "
            "reference=%s error=%s",
            payload["initiatorReferenceId"],
            exc,
        )
        return JsonResponse(
            {"error": "Transaction verification mismatch"},
            status=400,
        )

    except Exception:
        logger.exception(
            "Buyer-refund callback processing unavailable: "
            "reference=%s",
            payload["initiatorReferenceId"],
        )
        return JsonResponse(
            {"error": "Verification temporarily unavailable"},
            status=503,
        )

    return JsonResponse(
        {
            "message": "Buyer refund callback processed",
            "status": result,
        },
        status=200,
    )


import logging
import time

from django.conf import settings
from django.contrib import messages
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.views.decorators.http import require_POST

from control_panel.services.azampay_payouts import (
    generate_disbursement_token,
    generate_disbursement_checksum,
    create_mobile_money_payout,
    generate_attempt_reference,
)

logger = logging.getLogger(__name__)



@superuser_required
@require_POST
def confirm_seller_payout(request, payout_id):
    redirect_name = "control_panel:seller_payouts"

    # STEP 1: Lock, validate, reserve and create attempt.
    try:
        with transaction.atomic():
            payout_info = get_object_or_404(
                SellerPayout.objects.only("id", "seller_id"),
                pk=payout_id,
                status=SellerPayout.STATUS_PREVIEWED,
            )

            # Maintain seller -> payout -> fulfillment lock order.
            SellerProfile.objects.select_for_update().get(
                pk=payout_info.seller_id
            )

            payout = get_object_or_404(
                SellerPayout.objects
                .select_for_update()
                .select_related("seller", "seller__user"),
                pk=payout_id,
                status=SellerPayout.STATUS_PREVIEWED,
            )

            fulfillment_ids = sorted(set(
                payout.order_items
                .exclude(fulfillment_id__isnull=True)
                .values_list("fulfillment_id", flat=True)
            ))

            list(
                SellerFulfillment.objects
                .select_for_update()
                .filter(pk__in=fulfillment_ids)
                .order_by("pk")
            )

            items = list(
                payout.order_items
                .select_related("fulfillment", "product")
                .order_by("pk")
            )

            if not items:
                messages.error(
                    request,
                    "This payout contains no order items.",
                )
                return redirect(redirect_name)

            item_ids = [item.pk for item in items]

            blocking_exists = (
                OrderItem.objects
                .filter(
                    pk__in=item_ids,
                    seller_payouts__status__in=PAYOUT_BLOCKING_STATUSES,
                )
                .exclude(seller_payouts=payout)
                .exists()
            )

            if blocking_exists:
                messages.error(
                    request,
                    "One or more items belong to another active payout.",
                )
                return redirect(redirect_name)

            reserved_exists = (
                SellerPayoutReservation.objects
                .filter(order_item_id__in=item_ids)
                .exists()
            )

            if reserved_exists:
                messages.error(
                    request,
                    "One or more items are already reserved.",
                )
                return redirect(redirect_name)

            error = validate_payout_items(payout)

            if error:
                messages.error(request, error)
                return redirect(redirect_name)

            if not all([
                payout.account_name.strip(),
                payout.phone_number.strip(),
                payout.channel_provider.strip(),
            ]):
                messages.error(
                    request,
                    "Payout requires a verified destination "
                    "name, phone number and provider.",
                )
                return redirect(redirect_name)

            if payout.currency != "TZS" or payout.amount <= 0:
                messages.error(
                    request,
                    "Invalid payout amount or currency.",
                )
                return redirect(redirect_name)

            # Reserve all items before any external request.
            SellerPayoutReservation.objects.bulk_create([
                SellerPayoutReservation(
                    payout=payout,
                    order_item=item,
                )
                for item in items
            ])

            payout.status = SellerPayout.STATUS_PENDING
            payout.failure_reason = ""
            payout.save(
                update_fields=[
                    "status",
                    "failure_reason",
                    "updated_at",
                ]
            )

            # Persist the unique attempt in this same transaction.
            attempt = SellerPayoutAttempt.objects.create(
                payout=payout,
                external_reference_id=generate_attempt_reference(),
                status=SellerPayoutAttempt.STATUS_CLAIMED,
            )

            # Snapshot the validated payout details.
            amount = payout.amount
            reference = payout.order_reference
            attempt_reference = attempt.external_reference_id
            phone = payout.phone_number
            destination_name = payout.account_name
            bank_name = payout.channel_provider
            seller_user = payout.seller.user

    except IntegrityError:
        logger.warning(
            "Duplicate payout reservation prevented: %s",
            payout_id,
        )
        messages.error(
            request,
            "Payout reservation conflict. No transfer was sent.",
        )
        return redirect(redirect_name)

    # STEP 2: Authenticate with AzamPay.
    try:
        token = generate_disbursement_token()
    except Exception:
        logger.exception(
            "AzamPay authentication error: payout=%s",
            payout_id,
        )
        token = None

    if not token:
        SellerPayout.objects.filter(
            pk=payout_id,
            status=SellerPayout.STATUS_PENDING,
        ).update(
            failure_reason=(
                "AzamPay authentication failed. "
                "Payout remains reserved for review."
            )
        )

        messages.error(
            request,
            "AzamPay authentication failed. "
            "Payout remains reserved.",
        )
        return redirect(redirect_name)

    # STEP 3: Generate the disbursement checksum.
    try:
        source = settings.AZAMPAY_DISBURSEMENT_SOURCE
        epoch_date = int(time.time())

        checksum = generate_disbursement_checksum(
            source_account=source["accountNumber"],
            destination_account=phone,
            currency="TZS",
            amount=str(amount),
            epoch_date=epoch_date,
            external_reference_id=attempt_reference,
            public_key_pem=settings.AZAMPAY_DISBURSEMENT_PUBLIC_KEY,
        )

    except Exception:
        logger.exception(
            "AzamPay checksum generation failed: payout=%s",
            payout_id,
        )

        SellerPayout.objects.filter(
            pk=payout_id,
            status=SellerPayout.STATUS_PENDING,
        ).update(
            failure_reason="Checksum generation failed."
        )

        messages.error(
            request,
            "Could not prepare AzamPay payout. "
            "Reservation remains active.",
        )
        return redirect(redirect_name)

    
    # STEP 3A: Verify recipient with AzamPay NameLookup.
    # Never send money to an unverified destination.
    try:
        lookup_response = lookup_seller_name(
            token=token,
            bank_name=bank_name,
            account_number=phone,
            checksum=checksum,
        )

        recipient_verified = validate_name_lookup_response(
            response=lookup_response,
            expected_account_number=phone,
            expected_bank_name=bank_name,
            expected_account_name=destination_name,
        )

    except Exception:
        record_name_lookup_failure(
        attempt.pk,
        "recipient_lookup_unavailable",
        )

        logger.exception(
            "Manual payout NameLookup unavailable: payout=%s",
            payout_id,
        )
    
        messages.error(
            request,
            "Recipient verification is unavailable. "
            "No transfer was sent. "
            "Payout requires manual review.",
        )
        return redirect(redirect_name)

    if not recipient_verified:
        record_name_lookup_failure(
        attempt.pk,
        "recipient_verification_failed",
        )
        
        logger.warning(
            "Manual payout recipient verification failed: "
            "payout=%s",
            payout_id,
        )

        messages.error(
            request,
            "Recipient details could not be verified. "
            "No transfer was sent. "
            "Payout requires manual review.",
        )
        return redirect(redirect_name)

    # STEP 4: Revalidate and mark this attempt SUBMITTING.
    # Do not call AzamPay unless this succeeds.
    verified_details = {
        "phone_number": phone,
        "channel_provider": bank_name,
        "account_name": destination_name,
        "amount": amount,
        "currency": "TZS",
        "order_reference": reference,
        "external_reference_id": attempt_reference,
    }

    if not mark_payout_submitting(
        attempt.pk,
        verified_details=verified_details,
    ):
    
        logger.warning(
            "Manual payout submission blocked: payout=%s",
            payout_id,
        )

        messages.error(
            request,
            "Payout submission was blocked. "
            "Please review eligibility and attempt status.",
        )
        return redirect(redirect_name)

    # STEP 5: Submit exactly one request to AzamPay.
    # A timeout is not proof that no transfer occurred.
    response = None

    try:
        response = create_mobile_money_payout(
            token=token,
            amount=amount,
            order_reference=attempt_reference,
            phone_number=phone,
            source=source,
            destination_name=destination_name,
            bank_name=bank_name,
            transfer_type="MobileMoney",
            checksum=checksum,
            date_in_epoch=epoch_date,
        )

    except Exception:
        logger.exception(
            "AzamPay disbursement request error: payout=%s",
            payout_id,
        )

    # STEP 6: Persist the outcome without sending another request.
    try:
        recorded = record_payout_submission_result(
            attempt.pk,
            response=response,
        )
    except Exception:
        logger.exception(
            "Could not record payout submission result: payout=%s",
            payout_id,
        )
        messages.error(
            request,
            "Payout requires manual reconciliation. "
            "Do not retry the transfer.",
        )
        return redirect(redirect_name)

    if not recorded:
        logger.error(
            "Payout submission result was not recorded: payout=%s",
            payout_id,
        )
        messages.error(
            request,
            "Payout requires manual reconciliation. "
            "Do not retry the transfer.",
        )
        return redirect(redirect_name)

    attempt.refresh_from_db()
    payout.refresh_from_db()

    if attempt.status != SellerPayoutAttempt.STATUS_ACCEPTED:
        messages.warning(
            request,
            "AzamPay acceptance was not confirmed. "
            "Manual reconciliation is required. "
            "Do not retry this payout.",
        )
        return redirect(redirect_name)

    # ACCEPTED means the gateway accepted the request.
    # Only a verified callback/status query confirms settlement.
    logger.info(
        "AzamPay accepted payout %s with reference %s",
        payout_id,
        payout.pg_reference_id,
    )

    # STEP 7: Notify the seller.
    try:
        notify_user(
            request.user,
            seller_user,
            AdminNotification.TYPE_SELLER_MESSAGE,
            "Seller payout initiated",
            (
                f"Your Exxabay payout of Tsh {amount} "
                f"has been submitted for processing. "
                f"Reference: {reference}."
            ),
            seller=payout.seller,
        )
    except Exception:
        logger.exception(
            "Seller payout notification failed: %s",
            payout_id,
        )

    messages.success(
        request,
        "Payout submitted to AzamPay. "
        "Awaiting verified transaction outcome.",
    )

    return redirect(redirect_name)


@superuser_required
@require_POST
def refresh_seller_payout_status(request, payout_id):
    payout = get_object_or_404(
        SellerPayout.objects.select_related("seller", "seller__user"),
        pk=payout_id,
    )

    token = generate_token()
    if not token:
        messages.error(request, "Could not authenticate with ClickPesa.")
        return redirect("control_panel:seller_payouts")

    response = query_payout_status(token, payout.order_reference)
    if response is None:
        messages.error(request, "Could not reach ClickPesa payout status endpoint.")
        return redirect("control_panel:seller_payouts")

    payload = parse_response_json(response)
    if response.status_code != 200:
        messages.error(request, payload.get("message", "Could not refresh payout status.") if isinstance(payload, dict) else "Could not refresh payout status.")
        return redirect("control_panel:seller_payouts")

    record = payload[0] if isinstance(payload, list) and payload else payload
    clickpesa_status = record.get("status", "") if isinstance(record, dict) else ""
    payout.status = map_clickpesa_payout_status(clickpesa_status)
    payout.channel_provider = record.get("channelProvider", payout.channel_provider) if isinstance(record, dict) else payout.channel_provider
    payout.clickpesa_fee = extract_payout_fee(record) if isinstance(record, dict) else payout.clickpesa_fee
    payout.clickpesa_total_deducted = extract_total_deducted(record) if isinstance(record, dict) else payout.clickpesa_total_deducted
    payout.gateway_response = record

    if payout.status == SellerPayout.STATUS_SUCCESS and not payout.completed_at:
        payout.completed_at = timezone.now()

    payout.save(update_fields=[
        "status",
        "channel_provider",
        "clickpesa_fee",
        "clickpesa_total_deducted",
        "gateway_response",
        "completed_at",
        "updated_at",
    ])

    messages.success(request, f"Payout status refreshed: {payout.get_status_display()}.")
    return redirect("control_panel:seller_payouts")


@staff_member_required
@require_POST
def verify_seller(request, seller_id):
    seller = get_object_or_404(SellerProfile.objects.select_related("user"), pk=seller_id)

    if seller.is_verified:
        messages.info(request, f"{seller} is already verified.")
        return redirect("control_panel:dashboard")

    review, _ = SellerVerificationReview.objects.get_or_create(seller=seller)
    reason = request.POST.get(
        "reason",
        "Your seller profile has already been verified by Exabay. You can now sell with verified trust status.",
    )
    review.mark_verified(request.user, reason)

    notify_user(
        request.user,
        seller.user,
        AdminNotification.TYPE_SELLER_VERIFIED,
        "Your Exabay seller profile is verified",
        reason,
        seller=seller,
    )

    messages.success(request, f"{seller} has been verified.")
    return redirect("control_panel:dashboard")


@staff_member_required
@require_POST
def unverify_seller(request, seller_id):
    seller = get_object_or_404(SellerProfile.objects.select_related("user"), pk=seller_id)
    reason = request.POST.get(
        "reason",
        "Your Exabay seller verification has been removed. Please review your business profile and documents.",
    )
    review, _ = SellerVerificationReview.objects.get_or_create(seller=seller)
    review.mark_unverified(request.user, reason)

    notify_user(
        request.user,
        seller.user,
        AdminNotification.TYPE_SELLER_UNVERIFIED,
        "Your Exabay seller verification was removed",
        reason,
        seller=seller,
    )

    messages.success(request, f"{seller} has been unverified.")
    return redirect("control_panel:dashboard")


@staff_member_required
@require_POST
def reject_seller(request, seller_id):
    seller = get_object_or_404(SellerProfile.objects.select_related("user"), pk=seller_id)
    form = SellerRejectionForm(request.POST)

    if not form.is_valid():
        messages.error(request, "Please provide a clear rejection reason.")
        return redirect("control_panel:dashboard")

    reason = form.cleaned_data["reason"]
    review, _ = SellerVerificationReview.objects.get_or_create(seller=seller)
    review.mark_rejected(request.user, reason)

    notify_user(
        request.user,
        seller.user,
        AdminNotification.TYPE_SELLER_REJECTED,
        "Your Exabay seller verification needs attention",
        reason,
        seller=seller,
    )

    messages.success(request, f"{seller} has been rejected with feedback.")
    return redirect("control_panel:dashboard")


@staff_member_required
@require_POST
def update_order_status(request, order_id):
    order = get_object_or_404(Order.objects.select_related("user"), pk=order_id)
    status = request.POST.get("status")

    if status not in dict(ORDER_STATUS_ACTIONS):
        messages.error(request, "Invalid order status.")
        return redirect("control_panel:dashboard")

    order.status = status
    order.save(update_fields=["status"])

    notify_user(
        request.user,
        order.user,
        AdminNotification.TYPE_ORDER_FOLLOW_UP,
        f"Order #{order.id} status updated",
        f"Your Exabay order #{order.id} is now {status}.",
        order=order,
    )

    messages.success(request, f"Order #{order.id} marked as {status}.")
    return redirect("control_panel:dashboard")


@staff_member_required
@require_POST
def contact_user(request, user_id):
    recipient = get_object_or_404(User, pk=user_id)
    form = ContactUserForm(request.POST)

    if not form.is_valid():
        messages.error(request, "Please enter a subject and message.")
        return redirect("control_panel:dashboard")

    notification_type = request.POST.get("notification_type") or AdminNotification.TYPE_ORDER_FOLLOW_UP
    order_id = request.POST.get("order_id")
    seller_id = request.POST.get("seller_id")
    order = Order.objects.filter(pk=order_id).first() if order_id else None
    seller = SellerProfile.objects.filter(pk=seller_id).first() if seller_id else None

    notify_user(
        request.user,
        recipient,
        notification_type,
        form.cleaned_data["subject"],
        form.cleaned_data["message"],
        seller=seller,
        order=order,
    )

    messages.success(request, f"Message sent to {recipient.get_full_name() or recipient.username}.")
    return redirect("control_panel:dashboard")


@superuser_required
@require_POST
def reconcile_payout_view(request, payout_id):
    result = reconcile_seller_payout(payout_id)

    if result["success"]:
        messages.success(
            request,
            f"Payout reconciliation completed: "
            f"{result['status']}."
        )
    else:
        messages.warning(
            request,
            result["message"]
        )

    return redirect("control_panel:seller_payouts")



@superuser_required
@require_http_methods(["GET", "POST"])
def investigate_seller_payout(request, payout_id):

    payout = get_object_or_404(
        SellerPayout.objects.select_related(
            "seller",
            "seller__user",
        ),
        pk=payout_id,
    )

    if request.method == "POST":
        form = SellerPayoutInvestigationForm(
            request.POST
        )

        if form.is_valid():
            investigation = form.save(commit=False)

            investigation.payout = payout
            investigation.investigated_by = request.user
            investigation.save()

            messages.success(
                request,
                "Payout investigation recorded successfully."
            )

            return redirect(
                "control_panel:seller_payouts"
            )

    else:
        form = SellerPayoutInvestigationForm()

    investigations = payout.investigations.select_related(
        "investigated_by"
    ).all()

    return render(
        request,
        "control_panel/investigate_seller_payout.html",
        {
            "payout": payout,
            "form": form,
            "investigations": investigations,
        },
    )


@superuser_required
@require_http_methods(["GET", "POST"])
def request_seller_payout_resolution(request, payout_id):

    payout = get_object_or_404(
        SellerPayout,
        pk=payout_id,
    )

    investigations = (
        SellerPayoutInvestigation.objects
        .filter(
            payout=payout,
            outcome__in=[
                SellerPayoutInvestigation.OUTCOME_CONFIRMED_PAID,
                SellerPayoutInvestigation.OUTCOME_CONFIRMED_FAILED,
            ],
        )
        .order_by("-created_at")
    )

    pending_resolution = SellerPayoutResolution.objects.filter(
        payout=payout,
        status=SellerPayoutResolution.STATUS_PENDING,
    ).first()

    if request.method == "POST":

        form = SellerPayoutResolutionRequestForm(request.POST)

        if form.is_valid():

            investigation_id = form.cleaned_data["investigation_id"]

            result = request_payout_resolution(
                payout_id=payout.pk,
                investigation_id=investigation_id,
                requested_by=request.user,
                proposed_outcome=form.cleaned_data["proposed_outcome"],
                provider_reference=form.cleaned_data["provider_reference"],
                evidence=form.cleaned_data["evidence"],
            )

            if result["success"]:
                messages.success(
                    request,
                    "Manual payout resolution request submitted."
                )

                return redirect(
                    "control_panel:seller_payouts"
                )

            messages.error(
                request,
                result["message"],
            )

    else:
        form = SellerPayoutResolutionRequestForm()

    return render(
        request,
        "control_panel/request_payout_resolution.html",
        {
            "payout": payout,
            "investigations": investigations,
            "pending_resolution": pending_resolution,
            "form": form,
        },
    )

from django.shortcuts import get_object_or_404, redirect, render
from django.contrib import messages
from django.views.decorators.http import require_http_methods

from control_panel.forms import SellerPayoutResolutionDecisionForm
from control_panel.models import SellerPayoutResolution
from control_panel.services.payout_resolution_approval import (
    decide_payout_resolution,
)



@superuser_required
@require_http_methods(["GET", "POST"])
def review_payout_resolution(request, resolution_id):
    """
    Review, approve, or reject a manual payout resolution.

    Approval does not:
    - Initiate an AzamPay transfer
    - Change the payout status
    - Remove payout reservations

    Approved resolutions can subsequently be finalized
    through the separate manual finalization workflow.
    """

    resolution = get_object_or_404(
        SellerPayoutResolution.objects.select_related(
            "payout",
            "payout__seller",
            "investigation",
            "requested_by",
            "approved_by",
            "finalization",
            "finalization__finalized_by",
        ),
        pk=resolution_id,
    )

    can_decide = (
        resolution.status == SellerPayoutResolution.STATUS_PENDING
        and resolution.requested_by_id != request.user.pk
        and resolution.payout.status in {
            SellerPayout.STATUS_PENDING,
            SellerPayout.STATUS_PROCESSING,
        }
    )

    if request.method == "POST":

        form = SellerPayoutResolutionDecisionForm(
            request.POST
        )

        if not can_decide:
            form.add_error(
                None,
                "You are not allowed to decide this resolution.",
            )

        elif form.is_valid():

            result = decide_payout_resolution(
                resolution_id=resolution.pk,
                decided_by=request.user,
                decision=form.cleaned_data["decision"],
                approval_notes=form.cleaned_data["approval_notes"],
            )

            if result["success"]:
                messages.success(
                    request,
                    result["message"],
                )

                if (
                    form.cleaned_data["decision"] == "approve"
                    and resolution.outcome == "confirmed_failed"
                ):
                    return redirect(
                        "control_panel:finalize_payout_resolution",
                        resolution_id=resolution.pk,
                    )

                return redirect(
                    "control_panel:seller_payouts"
                )

            form.add_error(
                None,
                result["message"],
            )

    else:
        form = SellerPayoutResolutionDecisionForm()

    return render(
        request,
        "control_panel/review_payout_resolution.html",
        {
            "resolution": resolution,
            "form": form,
            "can_decide": can_decide,
        },
    )


from django.shortcuts import get_object_or_404, redirect, render
from django.contrib import messages
from django.views.decorators.http import require_http_methods

from control_panel.forms import SellerPayoutFinalizationForm
from control_panel.models import SellerPayoutResolution
from control_panel.services.payout_finalization import (
    finalize_manual_payout,
)


@superuser_required
@require_http_methods(["GET", "POST"])
def finalize_payout_resolution_view(request, resolution_id):
    resolution = get_object_or_404(
        SellerPayoutResolution.objects.select_related(
            "payout",
            "payout__seller",
            "requested_by",
            "approved_by",
        ),
        pk=resolution_id,
    )

    if request.method == "POST":
        form = SellerPayoutFinalizationForm(request.POST)

        if form.is_valid():
            result = finalize_manual_payout(
                resolution_id=resolution.pk,
                finalized_by=request.user,
                **form.cleaned_data,
            )

            if result["success"]:
                messages.success(request, result["message"])
                return redirect("control_panel:seller_payouts")

            form.add_error(None, result["message"])

    else:
        form = SellerPayoutFinalizationForm(
            initial={
                "provider_reference": resolution.provider_reference,
            }
        )

    return render(
        request,
        "control_panel/finalize_payout_resolution.html",
        {
            "resolution": resolution,
            "form": form,
        },
    )


# --------------------------------------------------
# SELLER PAYOUT RESEND WORKFLOW
# --------------------------------------------------

from control_panel.forms import (
    SellerPayoutResendRequestForm,
    SellerPayoutResendDecisionForm,
)
from control_panel.services.payout_resend_requests import (
    request_payout_resend,
)
from control_panel.services.payout_resend_approval import (
    decide_payout_resend,
)
from control_panel.services.payout_resend_execution import (
    execute_approved_payout_resend,
)


@superuser_required
@require_POST
def request_seller_payout_resend(request, payout_id):
    form = SellerPayoutResendRequestForm(request.POST)

    if not form.is_valid():
        messages.error(
            request,
            "Please provide a valid reason for the resend request.",
        )
        return redirect("control_panel:seller_payouts")

    result = request_payout_resend(
        payout_id=payout_id,
        requested_by=request.user,
        reason=form.cleaned_data["reason"],
    )

    if result["success"]:
        messages.success(request, result["message"])
    else:
        messages.error(request, result["message"])

    return redirect("control_panel:seller_payouts")


@superuser_required
@require_POST
def decide_seller_payout_resend(request, attempt_id):
    form = SellerPayoutResendDecisionForm(request.POST)

    if not form.is_valid():
        messages.error(
            request,
            "Please provide a valid resend decision and notes.",
        )
        return redirect("control_panel:seller_payouts")

    result = decide_payout_resend(
        attempt_id=attempt_id,
        decided_by=request.user,
        decision=form.cleaned_data["decision"],
        approval_notes=form.cleaned_data["approval_notes"],
    )

    if result["success"]:
        messages.success(request, result["message"])
    else:
        messages.error(request, result["message"])

    return redirect("control_panel:seller_payouts")


@superuser_required
@require_POST
def execute_seller_payout_resend(request, attempt_id):
    result = execute_approved_payout_resend(
        attempt_id=attempt_id,
        executed_by=request.user,
    )

    if result["success"]:
        messages.warning(request, result["message"])
    else:
        messages.error(request, result["message"])

    return redirect("control_panel:seller_payouts")
