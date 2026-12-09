BUYER_DASHBOARD_URL = "https://www.exxabay.co.tz/users/dashboard/"


def payment_success_buyer(*, amount, product_name, seller_name):
    return (
        f"Exxabay: Malipo yako ya TSh {amount} kwa "
        f"{product_name} yamefanikiwa. Tutakujulisha bidhaa "
        "zitakaposafirishwa. Asante kwa kununua Exxabay."
    )


def payment_success_seller(*, buyer_name, product_name, amount):
    return (
        f"Exxabay: Umepokea oda mpya iliyolipiwa kutoka kwa "
        f"{buyer_name} ya bidhaa {product_name}, yenye thamani ya "
        f"TSh {amount}. Ingia kwenye dashibodi yako ya muuzaji "
        "kuandaa oda."
    )


def order_shipped_buyer(*, product_name, seller_name):
    return (
        f"Exxabay: Oda yako ya {product_name} kutoka kwa "
        f"{seller_name} imesafirishwa. Ukiipokea, kagua bidhaa "
        "kisha thibitisha kupokea au wasilisha malalamiko kupitia "
        f"akaunti yako: {BUYER_DASHBOARD_URL} "
        "Fanya hivyo ndani ya saa 60 tangu oda isafirishwe."
    )


def receipt_confirmed_seller(*, product_name):
    return (
        f"Exxabay: Mnunuzi amethibitisha kupokea {product_name}. "
        "Oda hii sasa inastahili kuingizwa kwenye mchakato wa malipo, "
        "baada ya ukaguzi wa Exxabay."
    )


def dispute_opened_buyer(*, product_name):
    return (
        f"Exxabay: Malalamiko yako kuhusu {product_name} "
        "yamepokelewa. Timu yetu itayapitia na kuwasiliana nawe."
    )


def dispute_opened_seller(*, product_name):
    return (
        f"Exxabay: Mnunuzi amewasilisha malalamiko kuhusu "
        f"{product_name}. Malipo ya oda hii yamesitishwa wakati "
        "wa uchunguzi. Tafadhali angalia dashibodi yako ya muuzaji."
    )
