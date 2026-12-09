
from django.db import IntegrityError, transaction

from notifications.models import Notification
from notifications import templates


def create_sms_notification(
    *,
    event_type,
    event_key,
    phone_number,
    message,
    recipient=None,
):
    phone_number = str(phone_number).strip()
    message = str(message).strip()

    if not phone_number:
        raise ValueError("Recipient phone number is required.")

    if not message:
        raise ValueError("SMS message cannot be empty.")

    if event_type not in dict(Notification.EVENT_CHOICES):
        raise ValueError("Invalid notification event type.")

    if not event_key:
        raise ValueError("Notification event key is required.")

    try:
        with transaction.atomic():
            notification, created = Notification.objects.get_or_create(
                event_key=event_key,
                defaults={
                    "event_type": event_type,
                    "recipient": recipient,
                    "phone_number": phone_number,
                    "message": message,
                },
            )

        return notification, created

    except IntegrityError:
        notification = Notification.objects.get(event_key=event_key)
        return notification, False


def queue_payment_success(*, payment, order):
    """
    Queue one SMS for the buyer and one SMS per seller
    represented in the paid order.
    """
    from collections import defaultdict

    with transaction.atomic():
        items = list(
            order.items.select_related(
                "product__seller__user"
            ).all()
        )

        if not items:
            return []

        # Summarise products for the buyer.
        product_names = list(dict.fromkeys(
            item.product.name for item in items
        ))

        if len(product_names) <= 3:
            product_summary = ", ".join(product_names)
        else:
            product_summary = (
                ", ".join(product_names[:3])
                + f" and {len(product_names) - 3} more"
            )

        buyer_notification = create_sms_notification(
            event_type=Notification.EVENT_PAYMENT_SUCCESS,
            event_key=f"payment:{payment.pk}:buyer",
            recipient=order.user,
            phone_number=order.user.phone_number,
            message=templates.payment_success_buyer(
                amount=order.total_amount,
                product_name=product_summary,
                seller_name="the sellers",
            ),
        )

        # Group items by seller.
        seller_items = defaultdict(list)

        for item in items:
            seller_profile = item.product.seller
            seller_items[seller_profile.pk].append(item)

        notifications = [buyer_notification]

        for seller_id, seller_order_items in seller_items.items():
            seller = seller_order_items[0].product.seller
            seller_user = seller.user

            seller_products = list(dict.fromkeys(
                item.product.name for item in seller_order_items
            ))

            if len(seller_products) <= 3:
                seller_summary = ", ".join(seller_products)
            else:
                seller_summary = (
                    ", ".join(seller_products[:3])
                    + f" and {len(seller_products) - 3} more"
                )

            seller_amount = sum(
                (
                    item.seller_subtotal
                    if item.seller_subtotal is not None
                    else item.subtotal
                )
                for item in seller_order_items
            )

            seller_name = seller.business_name or seller_user.username

            notification = create_sms_notification(
                event_type=Notification.EVENT_PAYMENT_SUCCESS,
                event_key=f"payment:{payment.pk}:seller:{seller_id}",
                recipient=seller_user,
                phone_number=seller_user.phone_number,
                message=templates.payment_success_seller(
                    buyer_name=order.user.username,
                    product_name=seller_summary,
                    amount=seller_amount,
                ),
            )

            notifications.append(notification)

    return notifications


def queue_order_shipped(
    *,
    fulfillment_id,
    buyer,
    buyer_phone,
    product_name,
    seller_name,
):
    return create_sms_notification(
        event_type=Notification.EVENT_ORDER_SHIPPED,
        event_key=f"fulfillment:{fulfillment_id}:shipped:buyer",
        recipient=buyer,
        phone_number=buyer_phone,
        message=templates.order_shipped_buyer(
            product_name=product_name,
            seller_name=seller_name,
        ),
    )


def queue_receipt_confirmed(
    *,
    fulfillment_id,
    seller,
    seller_phone,
    product_name,
):
    return create_sms_notification(
        event_type=Notification.EVENT_RECEIPT_CONFIRMED,
        event_key=f"fulfillment:{fulfillment_id}:receipt:seller",
        recipient=seller,
        phone_number=seller_phone,
        message=templates.receipt_confirmed_seller(
            product_name=product_name,
        ),
    )


def queue_dispute_opened(
    *,
    dispute_id,
    buyer,
    buyer_phone,
    seller,
    seller_phone,
    product_name,
):
    with transaction.atomic():
        buyer_notification = create_sms_notification(
            event_type=Notification.EVENT_DISPUTE_OPENED,
            event_key=f"dispute:{dispute_id}:buyer",
            recipient=buyer,
            phone_number=buyer_phone,
            message=templates.dispute_opened_buyer(
                product_name=product_name,
            ),
        )

        seller_notification = create_sms_notification(
            event_type=Notification.EVENT_DISPUTE_OPENED,
            event_key=f"dispute:{dispute_id}:seller",
            recipient=seller,
            phone_number=seller_phone,
            message=templates.dispute_opened_seller(
                product_name=product_name,
            ),
        )

    return buyer_notification, seller_notification
