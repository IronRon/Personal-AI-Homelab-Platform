import io
import json
import socket
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

from django.test import SimpleTestCase, override_settings

from .services.ollama import (
    MAX_DISCOVERED_MODELS,
    MAX_PROVIDER_RESPONSE_BYTES,
    OllamaConnectionError,
    OllamaHTTPError,
    OllamaResponseError,
    OllamaService,
    OllamaTimeoutError,
)


@override_settings(
    OLLAMA_BASE_URL="http://localhost:11434",
    OLLAMA_MODEL="synthetic:latest",
    OLLAMA_TIMEOUT_SECONDS=3,
)
class RunningModelTests(SimpleTestCase):
    def setUp(self):
        self.service = OllamaService()
        opener = patch("apps.assistant.services.ollama.urlopen")
        self.open = opener.start()
        self.addCleanup(opener.stop)

    def reply(self, body):
        response = MagicMock()
        response.__enter__.return_value.status = 200
        response.__enter__.return_value.read.return_value = (
            body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        )
        self.open.return_value = response
        return response.__enter__.return_value

    def test_running_names_only_and_bounded_get(self):
        response = self.reply({"models": [
            {
                "name": "alpha:latest",
                "model": "alpha:latest",
                "digest": "synthetic-private-digest",
                "size": 123456,
                "details": {"path": "/synthetic/private/model"},
                "expires_at": "2027-01-01T00:00:00Z",
            },
            {"name": "library/beta:1"},
        ]})
        self.assertEqual(
            self.service.list_running_models(), ["alpha:latest", "library/beta:1"],
        )
        request = self.open.call_args.args[0]
        self.assertEqual(request.full_url, "http://localhost:11434/api/ps")
        self.assertEqual(request.method, "GET")
        self.assertIsNone(request.data)
        self.assertEqual(self.open.call_args.kwargs, {"timeout": 3})
        response.read.assert_called_once_with(MAX_PROVIDER_RESPONSE_BYTES + 1)

    def test_empty_running_list_is_supported(self):
        self.reply({"models": []})
        self.assertEqual(self.service.list_running_models(), [])

    def test_strict_envelope_and_model_shapes(self):
        for body in (
            [], None, {}, {"error": "synthetic-private-error"},
            {"models": [], "error": "unsupported"},
            {"models": [], "extra": True},
            {"models": None}, {"models": {}}, {"models": "alpha"},
            {"models": [None]}, {"models": ["alpha"]},
            {"models": [{}]}, {"models": [{"model": "alpha"}]},
            {"models": [{"name": None}]}, {"models": [{"name": 1}]},
        ):
            with self.subTest(body=body):
                self.reply(body)
                with self.assertRaises(OllamaResponseError):
                    self.service.list_running_models()

    def test_maximum_count_is_accepted(self):
        names = [f"synthetic-{index}:latest" for index in range(MAX_DISCOVERED_MODELS)]
        self.reply({"models": [{"name": name} for name in names]})
        self.assertEqual(self.service.list_running_models(), names)

    def test_oversized_list_is_rejected(self):
        self.reply({"models": [
            {"name": f"synthetic-{index}"}
            for index in range(MAX_DISCOVERED_MODELS + 1)
        ]})
        with self.assertRaises(OllamaResponseError):
            self.service.list_running_models()

    def test_duplicate_names_are_rejected(self):
        self.reply({"models": [{"name": "alpha:1"}, {"name": "alpha:1"}]})
        with self.assertRaises(OllamaResponseError):
            self.service.list_running_models()

    def test_invalid_and_path_like_names_are_not_exposed(self):
        for name in (
            "", "../alpha", "/tmp/alpha", "./alpha", "library/../alpha",
            "library/./alpha", "C:/private/alpha", "C:\\private\\alpha",
            "https://private.example/alpha", "alpha//beta", "alpha\n",
            "alpha model", "a" * 256,
        ):
            with self.subTest(name=name):
                self.reply({"models": [{"name": name}]})
                with self.assertRaises(OllamaResponseError) as raised:
                    self.service.list_running_models()
                self.assertEqual(str(raised.exception), "Ollama returned an invalid running model list.")

    def test_invalid_json_is_rejected(self):
        for body in (
            b"not-json", b"\xff", b'{"models": [], "models": []}',
            b'{"models": [], "extra": NaN}',
        ):
            with self.subTest(body=body):
                self.reply(body)
                with self.assertRaises(OllamaResponseError):
                    self.service.list_running_models()

    def test_response_byte_limit_is_enforced(self):
        self.reply(b"x" * (MAX_PROVIDER_RESPONSE_BYTES + 1))
        with self.assertRaises(OllamaResponseError):
            self.service.list_running_models()

    def test_timeout_categories_are_preserved(self):
        for error in (socket.timeout(), TimeoutError(), URLError(socket.timeout())):
            with self.subTest(error=type(error).__name__):
                self.open.side_effect = error
                with self.assertRaises(OllamaTimeoutError):
                    self.service.list_running_models()

    def test_connection_categories_are_preserved(self):
        for error in (URLError("synthetic-private-host"), OSError("synthetic-private-path")):
            with self.subTest(error=type(error).__name__):
                self.open.side_effect = error
                with self.assertRaises(OllamaConnectionError) as raised:
                    self.service.list_running_models()
                self.assertNotIn("synthetic-private", str(raised.exception))

    def test_unsupported_and_other_http_errors_are_not_empty_lists(self):
        for status in (404, 405, 500, 503):
            with self.subTest(status=status):
                self.open.side_effect = HTTPError(
                    "http://localhost:11434/api/ps", status, "synthetic-private-error",
                    None, io.BytesIO(b'{"error":"synthetic-private-provider-details"}'),
                )
                with self.assertRaises(OllamaHTTPError) as raised:
                    self.service.list_running_models()
                self.assertEqual(str(raised.exception), f"Ollama returned HTTP {status}.")

    def test_non_success_response_status_is_not_empty(self):
        response = self.reply({"models": []})
        response.status = 404
        with self.assertRaises(OllamaHTTPError):
            self.service.list_running_models()

    def test_local_only_policy_uses_existing_no_proxy_opener(self):
        service = OllamaService(local_only=True)
        response = self.reply({"models": [{"name": "alpha"}]})
        with patch("apps.assistant.services.ollama.build_opener") as build:
            build.return_value.open.return_value.__enter__.return_value = response
            self.assertEqual(service.list_running_models(), ["alpha"])
            request = build.return_value.open.call_args.args[0]
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.full_url, "http://localhost:11434/api/ps")
            self.assertEqual(build.return_value.open.call_args.kwargs, {"timeout": 3})
            self.assertEqual(build.call_args.args[0].proxies, {})
        self.open.assert_not_called()

    def test_synthetic_transport_errors_are_not_swallowed(self):
        for error in (
            OllamaHTTPError("unsupported"), OllamaTimeoutError("timeout"),
            OllamaConnectionError("unavailable"), OllamaResponseError("invalid"),
        ):
            with self.subTest(error=type(error).__name__):
                with patch.object(self.service, "_request_json", side_effect=error) as request:
                    with self.assertRaises(type(error)) as raised:
                        self.service.list_running_models()
                    self.assertIs(raised.exception, error)
                    request.assert_called_once_with("/api/ps", None, {})
