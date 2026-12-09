
def payment_success_buyer(*, amount, product_name, seller_name):
    return (
        f"Exxabay: Your payment of TSh {amount} for "
        f"{product_name} was successful. "
        "Our team will contact you soon. Thank you for shopping with Exxabay."
    )

def payment_success_seller(*, buyer_name, product_name, amount):
    return (
        f"Exxabay: You have received a new paid order from "
        f"{buyer_name} for {product_name}, worth TSh {amount}. "
        "Log in to your seller dashboard and process the order."
    )

def order_shipped_buyer(*, product_name, seller_name):
    return (
        f"Exxabay: Your order for {product_name} from {seller_name} "
        "has been marked as shipped. Once received, inspect your order "
        "and confirm receipt or raise a dispute through your Exxabay account."
    )


def receipt_confirmed_seller(*, product_name):
    return (
        f"Exxabay: The buyer has confirmed receipt of {product_name}. "
        "Your order is now eligible for payout processing, subject to Exxabay checks."
    )


def dispute_opened_buyer(*, product_name):
    return (
        f"Exxabay: Your dispute for {product_name} has been submitted. "
        "Our team will review it and contact you."
    )


def dispute_opened_seller(*, product_name):
    return (
        f"Exxabay: A dispute has been raised for {product_name}. "
        "The related payout is paused pending review. Please check your seller dashboard."
    )
