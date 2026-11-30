import logging
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from control_panel.services.azampay_payouts import _request


class AzamPayRequestLoggingTests(SimpleTestCase):

    @patch("control_panel.services.azampay_payouts.requests.request")
    def test_http_500_response_is_returned(self, mock_request):
        response = Mock()
        response.status_code = 500
        response.headers = {"Content-Type": "application/json"}
        response.content = b'{"error":"Internal server error"}'
        response.json.return_value = {
            "error": "Internal server error"
        }

        mock_request.return_value = response

        with self.assertLogs(
            "control_panel.services.azampay_payouts",
            level="INFO",
        ) as captured:

            result = _request(
                "POST",
                "https://example.com/namelookup",
                "test-token",
                json={"accountNumber": "REDACTED"},
            )

        self.assertEqual(result.status_code, 500)

        self.assertTrue(
            any(
                "AzamPay HTTP error diagnostic" in message
                and "status=500" in message
                and "body_length=" in message
                for message in captured.output
            )
        )

        self.assertFalse(
            any("REDACTED" in message or "test-token" in message
                for message in captured.output)
        )

    @patch("control_panel.services.azampay_payouts.requests.request")
    def test_network_exception_returns_none(self, mock_request):
        import requests

        mock_request.side_effect = requests.ConnectionError(
            "Connection failed"
        )

        with self.assertLogs(
            "control_panel.services.azampay_payouts",
            level="ERROR",
        ):

            result = _request(
                "POST",
                "https://example.com/namelookup",
                "test-token",
                json={"accountNumber": "REDACTED"},
            )

        self.assertIsNone(result)
