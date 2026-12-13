import importlib.util
from pathlib import Path
from unittest.mock import Mock, patch

import msal
from tests import unittest


class BrokerErrorTestCase(unittest.TestCase):
    def setUp(self):
        # Load an isolated adaptor with a mocked runtime; no native broker or UI.
        spec = importlib.util.spec_from_file_location(
            "msal._broker_error_test",
            Path(msal.__file__).with_name("broker.py"))
        self.broker = importlib.util.module_from_spec(spec)
        with patch.dict("sys.modules", {"pymsalruntime": Mock()}):
            spec.loader.exec_module(self.broker)
        self.error = Mock()
        self.error.get_status.return_value = "Status_TransientError"
        self.error.get_error_code.return_value = 2148008704
        self.error.get_tag.return_value = 123

    def test_missing_context_returns_native_broker_error(self):
        self.error.get_context.return_value = None
        self.assertEqual(self.broker._convert_error(self.error, "client_id"), {
            "error": "broker_error",
            "error_description":
                "None. Status: Status_TransientError, Error code: 2148008704, Tag: 123",
            "_broker_status": "Status_TransientError",
            "_broker_error_code": 2148008704,
            "_broker_tag": 123,
        })

    def test_non_redirect_context_is_preserved(self):
        for context in ("", "Native broker failure"):
            with self.subTest(context=context):
                self.error.get_context.return_value = context
                result = self.broker._convert_error(self.error, "client_id")
                self.assertEqual(result["error"], "broker_error")
                self.assertEqual(result["error_description"],
                    "{}. Status: Status_TransientError, Error code: 2148008704, Tag: 123".format(context))

    def test_redirect_uri_errors_still_raise(self):
        for code in ("AADSTS50011", "AADSTS7000218"):
            with self.subTest(code=code):
                self.error.get_context.return_value = "Native error: " + code
                with self.assertRaises(self.broker.RedirectUriError) as raised:
                    self.broker._convert_error(self.error, "client_id")
                self.assertIn(
                    "ms-appx-web://Microsoft.AAD.BrokerPlugin/client_id",
                    str(raised.exception))

    def test_convert_result_preserves_error_with_missing_context(self):
        self.error.get_context.return_value = None
        result = Mock()
        result.get_error.return_value = self.error
        result.get_telemetry_data.return_value = {"test": "value"}
        converted = self.broker._convert_result(result, "client_id")
        self.assertEqual(converted["error"], "broker_error")
        self.assertEqual(converted["_broker_status"], "Status_TransientError")
        self.assertEqual(converted["_broker_error_code"], 2148008704)
        self.assertEqual(converted["_broker_tag"], 123)
        self.assertEqual(converted["_msalruntime_telemetry"], {"test": "value"})
