
import requests

from django.conf import settings


NEXTSMS_URL = (
    "https://messaging-service.co.tz/api/sms/v2/text/single"
)


def send_sms(*, phone_number, message, reference):
    token = settings.NEXTSMS_API_TOKEN
    sender_id = settings.NEXTSMS_SENDER_ID

    if not token:
        return {
            "success": False,
            "retryable": False,
            "error": "NextSMS API token is not configured.",
        }

    if not sender_id:
        return {
            "success": False,
            "retryable": False,
            "error": "NextSMS Sender ID is not configured.",
        }

    payload = {
        "from": sender_id,
        "to": [str(phone_number)],
        "text": str(message),
        "reference": str(reference)[:50],
    }

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

    try:
        response = requests.post(
            NEXTSMS_URL,
            headers=headers,
            json=payload,
            timeout=(5, 20),
        )

        try:
            response_data = response.json()
        except ValueError:
            response_data = {}

        if not response.ok:
            return {
                "success": False,
                "retryable": response.status_code >= 500
                or response.status_code == 429,
                "error": f"NextSMS HTTP {response.status_code}",
                "response": response_data,
            }

        messages = response_data.get("messages", [])

        if not messages:
            return {
                "success": False,
                "retryable": False,
                "error": "NextSMS returned no message results.",
                "response": response_data,
            }

        result = messages[0]
        status = result.get("status", {})
        group_name = status.get("groupName", "").upper()

        if group_name == "PENDING":
            return {
                "success": True,
                "retryable": False,
                "provider_message_id": str(
                    result.get("messageId", "")
                ),
                "response": response_data,
            }

        return {
            "success": False,
            "retryable": False,
            "error": (
                status.get("description")
                or f"NextSMS status: {group_name or 'UNKNOWN'}"
            ),
            "response": response_data,
        }

    except requests.Timeout:
        return {
            "success": False,
            "retryable": False,
            "unknown": True,
            "error": "NextSMS request timed out; delivery status is unknown.",
        }

    except requests.RequestException as error:
        return {
            "success": False,
            "retryable": False,
            "unknown": True,
            "error": str(error),
        }
