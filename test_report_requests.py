import unittest
from unittest.mock import Mock, patch

import requests

from daily_report import ReportMisp


class ReportRequestTests(unittest.TestCase):
    def setUp(self):
        self.client = object.__new__(ReportMisp)
        self.client.url = "https://example.invalid"
        self.client.verify = True
        self.client.session = Mock()
        self.client.delay = 5
        self.client.retry_delay = 30
        self.client.attempts = 3

    def response(self, status, headers=None):
        response = Mock(status_code=status, headers=headers or {})
        response.json.return_value = {"response": []}
        return response

    @patch("daily_report.clock.sleep")
    def test_retry_after_and_progress(self, sleep):
        self.client.session.request.side_effect = [self.response(429, {"Retry-After": "90"}), self.response(200)]
        with self.assertLogs("daily_report", level="INFO") as logs:
            self.client.search({"page": 7})
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [5, 90, 5])
        self.assertIn("page=7", "\n".join(logs.output))
        self.assertIn("HTTP 200", "\n".join(logs.output))

    @patch("daily_report.clock.time", return_value=0)
    @patch("daily_report.clock.sleep")
    def test_retry_after_http_date(self, sleep, now):
        self.client.session.request.side_effect = [self.response(429, {"Retry-After": "Thu, 01 Jan 1970 00:02:00 GMT"}), self.response(200)]
        self.client.request_data("GET", "/logs/event_index/123")
        self.assertIn(120, [c.args[0] for c in sleep.call_args_list])

    @patch("daily_report.clock.sleep")
    def test_exhaustion_reports_endpoint(self, sleep):
        self.client.session.request.return_value = self.response(429)
        with self.assertRaisesRegex(RuntimeError, "eventid=123.*HTTP 429.*3 попыток"):
            self.client.search({"eventid": "123"})
        self.assertEqual(self.client.session.request.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [5, 30, 5, 60, 5])

    @patch("daily_report.clock.sleep")
    def test_forbidden_not_retried(self, sleep):
        self.client.session.request.return_value = self.response(403)
        with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
            self.client.request_data("GET", "/logs/event_index/123")
        self.assertEqual(self.client.session.request.call_count, 1)

    @patch("daily_report.clock.sleep")
    def test_missing_discussion_is_paced(self, sleep):
        self.client.session.request.return_value = self.response(404)
        self.assertEqual(self.client.discussion("123"), {})
        sleep.assert_called_once_with(5)

    @patch("daily_report.clock.sleep")
    def test_timeout_does_not_log_sensitive_exception(self, sleep):
        self.client.session.request.side_effect = requests.Timeout("secret")
        with self.assertRaisesRegex(RuntimeError, "Timeout") as caught:
            self.client.request_data("GET", "/logs/event_index/123")
        self.assertNotIn("secret", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
