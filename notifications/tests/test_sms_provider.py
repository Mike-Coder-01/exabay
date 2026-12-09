from unittest.mock import Mock, patch

import requests
from django.test import SimpleTestCase, override_settings

from notifications.providers.sms import send_sms, NEXTSMS_URL


@override_settings(
    NEXTSMS_API_TOKEN="test-token",
    NEXTSMS_SENDER_ID="EXXABAY",
)
class NextSMSProviderTests(SimpleTestCase):

    def test_pending_response_is_success(self):
        response = Mock()
        response.ok = True
        response.status_code = 200
        response.json.return_value = {
            "messages": [
                {
                    "messageId": "msg-123",
                    "status": {
                        "groupName": "PENDING",
                    },
                }
            ]
        }

        with patch(
            "notifications.providers.sms.requests.post",
            return_value=response,
        ) as mock_post:

            result = send_sms(
                phone_number="255712345678",
                message="Test SMS",
                reference="test-reference",
            )

        self.assertTrue(result["success"])
        self.assertEqual(
            result["provider_message_id"],
            "msg-123",
        )

        mock_post.assert_called_once()

        args, kwargs = mock_post.call_args

        self.assertEqual(args[0], NEXTSMS_URL)
        self.assertEqual(
            kwargs["headers"]["Authorization"],
            "Bearer test-token",
        )
        self.assertEqual(
            kwargs["json"]["to"],
            ["255712345678"],
        )
        self.assertEqual(
            kwargs["json"]["from"],
            "EXXABAY",
        )
        self.assertEqual(
            kwargs["timeout"],
            (5, 20),
        )

    def test_http_429_is_retryable(self):
        response = Mock()
        response.ok = False
        response.status_code = 429
        response.json.return_value = {
            "error": "Too many requests",
        }

        with patch(
            "notifications.providers.sms.requests.post",
            return_value=response,
        ):
            result = send_sms(
                phone_number="255712345678",
                message="Test SMS",
                reference="test-429",
            )

        self.assertFalse(result["success"])
        self.assertTrue(result["retryable"])
        self.assertEqual(
            result["error"],
            "NextSMS HTTP 429",
        )

    def test_http_500_is_retryable(self):
        response = Mock()
        response.ok = False
        response.status_code = 500
        response.json.return_value = {}

        with patch(
            "notifications.providers.sms.requests.post",
            return_value=response,
        ):
            result = send_sms(
                phone_number="255712345678",
                message="Test SMS",
                reference="test-500",
            )

        self.assertFalse(result["success"])
        self.assertTrue(result["retryable"])

    def test_http_400_is_not_retryable(self):
        response = Mock()
        response.ok = False
        response.status_code = 400
        response.json.return_value = {
            "error": "Invalid recipient",
        }

        with patch(
            "notifications.providers.sms.requests.post",
            return_value=response,
        ):
            result = send_sms(
                phone_number="255712345678",
                message="Test SMS",
                reference="test-400",
            )

        self.assertFalse(result["success"])
        self.assertFalse(result["retryable"])

    def test_timeout_returns_unknown(self):
        with patch(
            "notifications.providers.sms.requests.post",
            side_effect=requests.Timeout,
        ):
            result = send_sms(
                phone_number="255712345678",
                message="Test SMS",
                reference="test-timeout",
            )

        self.assertFalse(result["success"])
        self.assertTrue(result["unknown"])
        self.assertFalse(result["retryable"])

    def test_request_exception_returns_unknown(self):
        with patch(
            "notifications.providers.sms.requests.post",
            side_effect=requests.ConnectionError(
                "Connection interrupted"
            ),
        ):
            result = send_sms(
                phone_number="255712345678",
                message="Test SMS",
                reference="test-connection",
            )

        self.assertFalse(result["success"])
        self.assertTrue(result["unknown"])
        self.assertFalse(result["retryable"])

    def test_missing_message_results_is_not_retryable(self):
        response = Mock()
        response.ok = True
        response.status_code = 200
        response.json.return_value = {
            "messages": [],
        }

        with patch(
            "notifications.providers.sms.requests.post",
            return_value=response,
        ):
            result = send_sms(
                phone_number="255712345678",
                message="Test SMS",
                reference="test-empty",
            )

        self.assertFalse(result["success"])
        self.assertFalse(result["retryable"])
        self.assertIn(
            "no message results",
            result["error"],
        )

    def test_missing_api_token_does_not_make_request(self):
        with override_settings(NEXTSMS_API_TOKEN=""):

            with patch(
                "notifications.providers.sms.requests.post"
            ) as mock_post:

                result = send_sms(
                    phone_number="255712345678",
                    message="Test SMS",
                    reference="test-no-token",
                )

        self.assertFalse(result["success"])
        self.assertFalse(result["retryable"])
        mock_post.assert_not_called()

    def test_missing_sender_id_does_not_make_request(self):
        with override_settings(NEXTSMS_SENDER_ID=""):

            with patch(
                "notifications.providers.sms.requests.post"
            ) as mock_post:

                result = send_sms(
                    phone_number="255712345678",
                    message="Test SMS",
                    reference="test-no-sender",
                )

        self.assertFalse(result["success"])
        self.assertFalse(result["retryable"])
        mock_post.assert_not_called()