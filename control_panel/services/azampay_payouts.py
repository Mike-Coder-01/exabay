
import base64
import hashlib
import logging
import time
import uuid

from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit
import requests

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding

from django.conf import settings


logger = logging.getLogger(__name__)

def generate_attempt_reference() -> str:
    """
    Generate a unique reference for one AzamPay transfer attempt.

    The permanent SellerPayout.order_reference remains unchanged.
    """
    return f"AX{uuid.uuid4().hex[:16].upper()}"

# ============================================================
# AZAMPAY PRODUCTION ENDPOINTS
# ============================================================

BASE_URL = settings.AZAMPAY_DISBURSEMENT_BASE_URL.rstrip("/")

AUTH_URL = settings.AZAMPAY_DISBURSEMENT_AUTH_URL

BALANCE_CHECK_URL = (
    f"{BASE_URL}/api/v1/azampay/checkbalance/azampesa"
)

BANK_NAMES_URL = (
    f"{BASE_URL}/api/v1/azampay/BankNames"
)

NAME_LOOKUP_URL = (
    f"{BASE_URL}/api/v1/azampay/namelookup"
)

PAYOUT_CREATE_URL = (
    f"{BASE_URL}/api/v1/azampay/disburse"
)

PAYOUT_QUERY_URL = (
    f"{BASE_URL}/api/v1/azampay/transactionstatus"
)

AZAMPAY_PROVIDER_MAP = {
    "mpesa": "Vodacom",
    "tigo_pesa": "Yas",
    "airtel_money": "Airtel",
    "halopesa": "Halotel",
}


def get_azampay_provider(seller_settings):
    """
    Convert Exxabay mobile money provider values
    into AzamPay Disbursement identifiers.
    """

    if seller_settings is None:
        raise ValueError("Seller payout settings are missing.")

    provider = seller_settings.mobile_money_provider

    bank_name = AZAMPAY_PROVIDER_MAP.get(provider)

    if not bank_name:
        raise ValueError(
            f"Unsupported AzamPay payout provider: {provider}"
        )

    return bank_name

# ============================================================
# 1. GENERATE DISBURSEMENT TOKEN
# ============================================================

def generate_disbursement_token():
    """
    Generate an AzamPay production access token.

    AzamPay confirmed that Disbursement uses the
    same production credentials as Collections.
    """

    payload = {
        "appName": settings.AZAMPAY_DISBURSEMENT_APP_NAME,
        "clientId": settings.AZAMPAY_DISBURSEMENT_CLIENT_ID,
        "clientSecret": settings.AZAMPAY_DISBURSEMENT_CLIENT_SECRET,
    }

    try:
        response = requests.post(
            AUTH_URL,
            json=payload,
            timeout=(10, 30),
        )

        response.raise_for_status()

        data = response.json()

        token_data = data.get("data")

        if isinstance(token_data, dict):
            token = token_data.get("accessToken")
        else:
            token = None

        if not token:
            logger.error(
                "AzamPay Disbursement authentication "
                "succeeded but accessToken is missing."
            )
            return None

        logger.info(
            "AzamPay Disbursement token generated successfully."
        )

        return token

    except requests.RequestException:
        logger.exception(
            "AzamPay Disbursement authentication failed."
        )
        return None

    except (ValueError, AttributeError, TypeError):
        logger.exception(
            "Invalid AzamPay authentication response."
        )
        return None


# ============================================================
# 2. REQUEST HEADERS
# ============================================================

def _headers(token, *, accept="application/json"):
    """
    Build authenticated AzamPay API headers.
    """

    if not token:
        raise ValueError(
            "AzamPay access token is required."
        )

    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": accept,
    }


# ============================================================
# 3. SHARED HTTP REQUEST HELPER
# ============================================================

def _request(
    method,
    url,
    token,
    *,
    headers_override=None,
    **kwargs,
):
    """
    Make an authenticated AzamPay API request.

    Returns:
        requests.Response on an HTTP response.
        None on a network/request exception.

    Important:
        A timeout during a POST disbursement does
        not prove that the transfer failed.
        Never automatically retry such a transfer.
    """

    headers = _headers(token)

    if headers_override:
        headers.update(headers_override)

    try:
        response = requests.request(
            method,
            url,
            headers=headers,
            timeout=(10, 60),
            **kwargs,
        )

        logger.info(
            "AzamPay Disbursement API request: "
            "method=%s status=%s",
            method,
            response.status_code,
        )

        if response.status_code >= 400:
            logger.warning(
                "AzamPay HTTP error diagnostic: "
                "method=%s endpoint=%s status=%s "
                "content_type=%s body_length=%s",
                method,
                urlsplit(url).path,
                response.status_code,
                response.headers.get("Content-Type", "unknown"),
                len(response.content),
            )
        try:
            result = response.json()

            if isinstance(result, dict):
                safe_fields = {}

                for key in ("success", "errorCode", "code"):
                    value = result.get(key)
                    if isinstance(value, (bool, int, float)):
                        safe_fields[key] = value
                    elif isinstance(value, str) and len(value) <= 60:
                        if value.isalnum() or value.replace("_", "").isalnum():
                            safe_fields[key] = value

                safe_fields["has_pg_reference"] = bool(
                    result.get("pgReferenceId")
                )

                # Log only a safe error category, not raw gateway text.
                # Gateway messages may contain account numbers or other PII.
                for key in ("message", "error", "errors"):
                    value = result.get(key)

                    if value is None:
                        continue

                    if isinstance(value, str):
                        import re

                        cleaned = re.sub(
                            r"[^a-zA-Z ]",
                            " ",
                            value[:200],
                        )
                        words = cleaned.lower().split()

                        allowed = {
                            "checksum", "invalid", "amount",
                            "signature", "source", "destination",
                            "account", "balance", "insufficient",
                            "currency", "reference", "required",
                            "missing", "duplicate", "unauthorized",
                            "forbidden", "failed", "error",
                            "validation", "transfer", "operator",
                            "bank", "date", "epoch", "expired",
                        }

                        categories = sorted(set(words) & allowed)

                        safe_fields["error_categories"] = categories
                        safe_fields["error_message_present"] = True
                    else:
                        safe_fields["error_message_type"] = type(value).__name__

                logger.info(
                    "AzamPay response summary: %s",
                    safe_fields,
                )
            else:
                logger.warning(
                    "AzamPay returned unexpected JSON type: %s",
                    type(result).__name__,
                )

        except ValueError:
            logger.warning(
                "AzamPay returned non-JSON response: status=%s",
                response.status_code,
            )

        return response

    except requests.RequestException:
        logger.exception(
            "AzamPay Disbursement API request failed: "
            "method=%s",
            method,
        )
        return None


# ============================================================
# 4. CHECK DISBURSEMENT WALLET BALANCE
# ============================================================

def retrieve_account_balance(token):
    """
    Retrieve the AzamPay disbursement wallet balance.

    This is a read-only operation.

    Production endpoint confirmed by AzamPay:
    GET /api/v1/azampay/checkbalance/azampesa
    """

    return _request(
        "GET",
        BALANCE_CHECK_URL,
        token,
        headers_override={
            "Accept": "text/plain",
        },
    )


# ============================================================
# 5. RETRIEVE SUPPORTED BANK NAMES
# ============================================================

def retrieve_bank_names(token):
    """
    Retrieve supported bank/operator names.

    Production endpoint:
    GET /api/v1/azampay/BankNames

    The provider's example did not specify whether
    bearer authentication is required. This function
    sends it for consistency.
    """

    return _request(
        "GET",
        BANK_NAMES_URL,
        token,
    )


# ============================================================
# 6. GENERATE DISBURSEMENT CHECKSUM
# ============================================================


def generate_disbursement_checksum(
    source_account,
    destination_account,
    currency,
    amount,
    epoch_date,
    external_reference_id,
    public_key_pem,
):
    """
    Generate the checksum using the existing
    Exxabay implementation.

    Process:
        1. Concatenate transaction fields.
        2. Generate SHA-512 digest.
        3. Encrypt digest with RSA PKCS1v15.
        4. Encode encrypted bytes using Base64.

    IMPORTANT:
        This algorithm must match AzamPay's
        official Disbursement checksum specification
        before real transfers are enabled.
    """

    if not public_key_pem:
        raise ValueError(
            "AzamPay Disbursement public key is missing."
        )

    # Step 1: Concatenate transaction fields.
    input_string = (
        str(source_account)
        + str(destination_account)
        + str(currency)
        + str(amount)
        + str(epoch_date)
        + str(external_reference_id)
    )

    # Step 2: Generate SHA-512 digest.
    sha512_hash = hashlib.sha512(
        input_string.encode("utf-8")
    ).digest()

    # Step 3: Normalize the public key.
    if isinstance(public_key_pem, str):
        public_key_pem = (
            public_key_pem
            .strip()
            .replace("\\n", "\n")
            .encode("utf-8")
        )

    # Step 4: Load RSA public key.
    public_key = serialization.load_pem_public_key(
        public_key_pem
    )

    # Step 5: Encrypt SHA-512 digest.
    encrypted_data = public_key.encrypt(
        sha512_hash,
        padding.PKCS1v15(),
    )

    # Step 6: Encode encrypted data using Base64.
    return base64.b64encode(
        encrypted_data
    ).decode("utf-8")

# ============================================================
# 7. LOOK UP SELLER ACCOUNT NAME
# ============================================================

def lookup_seller_name(
    token,
    bank_name,
    account_number,
    checksum,
):
    """
    Look up the registered name of a seller account.

    The endpoint is retained from your existing
    integration; its production contract still
    needs confirmation from AzamPay.
    """

    payload = {
        "bankName": bank_name,
        "accountNumber": account_number,
        "checksum": checksum,
    }

    return _request(
        "POST",
        NAME_LOOKUP_URL,
        token,
        json=payload,
    )

def validate_name_lookup_response(
    response,
    expected_account_number,
    expected_bank_name,
    expected_account_name,
):
    """
    Validate the recipient details returned by AzamPay.

    Fail closed: an invalid, incomplete, or mismatched
    response must never authorize a transfer.
    """

    if response is None or response.status_code != 200:
        return False

    try:
        data = response.json()
    except (ValueError, TypeError):
        return False

    if not isinstance(data, dict):
        return False

    if data.get("status") is not True:
        return False

    if data.get("statusCode") != 200:
        return False

    returned_number = str(
        data.get("accountNumber") or ""
    ).strip()

    returned_provider = str(
        data.get("bankName") or ""
    ).strip()

    returned_name = str(
        data.get("name") or ""
    ).strip()

    if not all((
        returned_number,
        returned_provider,
        returned_name,
    )):
        return False

    def normalize_phone(value):
        value = "".join(c for c in str(value) if c.isdigit())

        if value.startswith("255") and len(value) == 12:
            return value[3:]

        if value.startswith("0") and len(value) == 10:
            return value[1:]

        return value

    if normalize_phone(returned_number) != normalize_phone(
        expected_account_number
    ):
        return False

    if returned_provider.casefold() != str(
        expected_bank_name
    ).strip().casefold():
        return False

    def normalize_name(value):
        return " ".join(str(value).casefold().split())

    if not normalize_name(expected_account_name):
        return False

    if normalize_name(returned_name) != normalize_name(
        expected_account_name
    ):
        return False

    return True



def validate_payout_account_lookup(
    response,
    expected_account_number,
    expected_bank_name,
):
    """
    Validate AzamPay NameLookup during seller account setup.

    Return verified account details or None.
    """

    if response is None or response.status_code != 200:
        return None

    try:
        data = response.json()
    except (ValueError, TypeError):
        return None

    if not isinstance(data, dict):
        return None

    if data.get("status") is not True:
        return None

    if data.get("statusCode") != 200:
        return None

    account_number = str(
        data.get("accountNumber") or ""
    ).strip()

    bank_name = str(
        data.get("bankName") or ""
    ).strip()

    account_name = str(
        data.get("name") or ""
    ).strip()

    if not all((account_number, bank_name, account_name)):
        return None

    def normalize_phone(value):
        digits = "".join(
            char for char in str(value) if char.isdigit()
        )

        if digits.startswith("255") and len(digits) == 12:
            return digits[3:]

        if digits.startswith("0") and len(digits) == 10:
            return digits[1:]

        return digits

    if normalize_phone(account_number) != normalize_phone(
        expected_account_number
    ):
        return None

    if bank_name.casefold() != str(
        expected_bank_name
    ).strip().casefold():
        return None

    return {
        "account_number": account_number,
        "bank_name": bank_name,
        "account_name": account_name,
        "first_name": str(data.get("fname") or "").strip(),
        "last_name": str(data.get("lname") or "").strip(),
    }


def verify_seller_payout_account(provider, phone_number):
    """
    Verify a seller's mobile-money account through AzamPay.

    TZS 200 is used only to construct the checksum.
    No money transfer is initiated.
    """

    import time
    import uuid

    bank_name = AZAMPAY_PROVIDER_MAP.get(provider)

    if not bank_name:
        raise ValueError("Unsupported mobile money provider.")

    phone_number = str(phone_number).strip()

    if not phone_number:
        raise ValueError("Payout phone number is required.")

    token = generate_disbursement_token()

    if not token:
        raise ValueError("Unable to authenticate with AzamPay.")

    source = settings.AZAMPAY_DISBURSEMENT_SOURCE

    reference_id = (
        f"EXX-VERIFY-{uuid.uuid4().hex[:16].upper()}"
    )

    epoch_date = int(time.time())

    checksum = generate_disbursement_checksum(
        source_account=source["accountNumber"],
        destination_account=phone_number,
        currency="TZS",
        amount="200",
        epoch_date=epoch_date,
        external_reference_id=reference_id,
        public_key_pem=settings.AZAMPAY_DISBURSEMENT_PUBLIC_KEY,
    )

    response = lookup_seller_name(
        token=token,
        bank_name=bank_name,
        account_number=phone_number,
        checksum=checksum,
    )

    result = validate_payout_account_lookup(
        response=response,
        expected_account_number=phone_number,
        expected_bank_name=bank_name,
    )

    if result is None:
        raise ValueError(
            "AzamPay could not verify this mobile money account."
        )

    return result

# ============================================================
# 8. VALIDATE TRANSFER AMOUNT
# ============================================================

def _validate_transfer_amount(amount):
    """
    Validate a positive TZS transfer amount.

    Returns Decimal without converting to float.
    """

    try:
        value = Decimal(str(amount))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(
            "Invalid disbursement amount."
        )

    if not value.is_finite() or value <= 0:
        raise ValueError(
            "Disbursement amount must be positive."
        )

    if value != value.to_integral_value():
        raise ValueError(
            "TZS disbursement amount must be a whole number."
        )

    return value


# ============================================================
# 9. CREATE MOBILE MONEY PAYOUT
# ============================================================

def create_mobile_money_payout(
    token,
    amount,
    order_reference,
    phone_number,
    *,
    source,
    destination_name,
    bank_name,
    transfer_type,
    checksum,
    date_in_epoch,
):
    """
    Submit a seller payout to AzamPay.

    WARNING:
        This function can transfer real money
        when called with production credentials.

    It does not automatically retry failed or
    timed-out requests.

    Caller must handle:
        - Payout eligibility
        - Duplicate prevention
        - Reservation locking
        - Unknown outcomes
        - Provider reconciliation
    """

    validated_amount = _validate_transfer_amount(
        amount
    )

    if not order_reference:
        raise ValueError(
            "Payout order reference is required."
        )

    if not phone_number:
        raise ValueError(
            "Seller phone number is required."
        )

    if not checksum:
        raise ValueError(
            "AzamPay payout checksum is required."
        )

    if not isinstance(source, dict):
        raise ValueError(
            "Source account must be a dictionary."
        )

    destination = {
        "countryCode": "TZ",
        "fullName": destination_name,
        "bankName": bank_name,
        "accountNumber": phone_number,
        "currency": "TZS",
    }

    payload = {
        "source": source,
        "destination": destination,
        "transferDetails": {
            "type": transfer_type,
            "amount": int(validated_amount),
            "dateInEpoch": date_in_epoch,
        },
        "externalReferenceId": order_reference,
        "checksum": checksum,
        "remarks": "Exxabay seller payout",
    }

    logger.info(
        "Submitting AzamPay seller payout: "
        "reference=%s amount=%s",
        order_reference,
        validated_amount,
    )

    return _request(
        "POST",
        PAYOUT_CREATE_URL,
        token,
        json=payload,
    )


# ============================================================
# 10. QUERY PAYOUT TRANSACTION STATUS
# ============================================================

def query_payout_status(
    token,
    pg_reference_id,
    bank_name,
):
    """
    Query AzamPay for a payout's current status.

    Production endpoint confirmed by AzamPay:
    GET /api/v1/azampay/transactionstatus

    Query parameters:
        pgReferenceId
        bankName

    This function never initiates a transfer.
    """

    if not pg_reference_id:
        raise ValueError(
            "pgReferenceId is required."
        )

    if not bank_name:
        raise ValueError(
            "bankName is required."
        )

    return _request(
        "GET",
        PAYOUT_QUERY_URL,
        token,
        params={
            "pgReferenceId": pg_reference_id,
            "bankName": bank_name,
        },
    )


# ============================================================
# 11. EXTRACT PAYOUT FEE
# ============================================================

def extract_payout_fee(payload):
    """
    AzamPay's supplied Disbursement response
    documentation does not confirm a fee field.

    Do not invent a fee value.
    """

    return Decimal("0.00")


# ============================================================
# 12. EXTRACT TOTAL DEDUCTED
# ============================================================

def extract_total_deducted(payload):
    """
    Actual wallet deduction cannot be established
    from the transfer amount alone.

    The zero here is a compatibility placeholder,
    not a confirmed actual deduction.
    """

    return Decimal("0.00")


# ============================================================
# 13. CONTROLLED TEST PAYOUT
# ============================================================

def test_azampay_disbursement(
    token,
    *,
    source_account,
    source_name,
    destination_account,
    destination_name,
    amount,
    bank_name="Azampesa",
    confirm_live_transfer=False,
):
    """
    Explicitly controlled live transfer helper.

    This function sends real money when enabled.

    Requires:
        confirm_live_transfer=True

    Do not use arbitrary hardcoded test accounts
    in the production environment.
    """

    if confirm_live_transfer is not True:
        raise ValueError(
            "Live transfer not confirmed. "
            "Set confirm_live_transfer=True explicitly."
        )

    validated_amount = _validate_transfer_amount(
        amount
    )

    epoch_date = int(time.time())

    external_reference_id = (
        f"EXX-{uuid.uuid4().hex[:16].upper()}"
    )

    checksum = generate_disbursement_checksum(
        source_account=source_account,
        destination_account=destination_account,
        currency="TZS",
        amount=str(int(validated_amount)),
        epoch_date=epoch_date,
        external_reference_id=external_reference_id,
        public_key_pem=(
            settings.AZAMPAY_DISBURSEMENT_PUBLIC_KEY
        ),
    )

    source = {
        "countryCode": "TZ",
        "fullName": source_name,
        "bankName": "Azampesa",
        "accountNumber": source_account,
        "currency": "TZS",
    }

    return create_mobile_money_payout(
        token=token,
        amount=validated_amount,
        order_reference=external_reference_id,
        phone_number=destination_account,
        source=source,
        destination_name=destination_name,
        bank_name=bank_name,
        transfer_type="MobileMoney",
        checksum=checksum,
        date_in_epoch=epoch_date,
    )
