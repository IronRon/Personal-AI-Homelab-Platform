import contextlib
import io
import json
import socket
import traceback
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

from django.test import SimpleTestCase, override_settings

from apps.core.diagnostics import log_event as core_log_event
from apps.assistant.services.ollama import (
    MAX_HTTP_ERROR_BYTES,
    MAX_PROVIDER_RESPONSE_BYTES,
    OllamaConnectionError,
    OllamaHTTPError,
    OllamaResponseError,
    OllamaService,
    OllamaTimeoutError,
    _strict_json_loads,
)


@override_settings(
    OLLAMA_BASE_URL="http://localhost:11434",
    OLLAMA_MODEL="secret-model",
    OLLAMA_TIMEOUT_SECONDS=5,
    OLLAMA_NUM_CTX=8192,
    OLLAMA_THINK=True,
)
class OllamaDiagnosticsTests(SimpleTestCase):
    def setUp(self):
        self.service = OllamaService()
        self.log = self.enterContext(patch("apps.assistant.services.ollama.log_event"))
        self.open = self.enterContext(patch("apps.assistant.services.ollama.urlopen"))

    def response(self, body):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        response = MagicMock()
        response.__enter__.return_value.read.return_value = body
        self.open.return_value = response
        return body

    def terminal(self, event_type, operation, category=None):
        self.log.assert_called_once()
        args, kwargs = self.log.call_args
        self.assertEqual(args, (event_type, "assistant"))
        fields = kwargs["fields"]
        self.assertEqual(fields["operation"], operation)
        self.assertEqual(fields["outcome"], "success" if category is None else (
            "timeout" if category == "timeout" else "failure"
        ))
        self.assertEqual(fields.get("error_category"), category)
        self.assertEqual(kwargs["severity"], "INFO" if category is None else "ERROR")
        self.assertNotIn("exception", kwargs)
        return fields

    def test_success_metrics_and_measured_bytes(self):
        body = self.response({
            "message": {"content": "secret-output"},
            "prompt_eval_count": 123,
            "eval_count": 7,
            "total_duration_ns": 200,
            "load_duration_ns": 3,
            "prompt_eval_duration_ns": 4,
            "eval_duration_ns": 5,
        })
        self.assertEqual(self.service.chat("secret-prompt").content, "secret-output")
        fields = self.terminal("ollama.completed", "chat")
        self.assertEqual(fields["request_bytes"], len(self.open.call_args.args[0].data))
        self.assertEqual(fields["response_bytes"], len(body))
        self.assertEqual(fields["context_size"], 8192)
        self.assertEqual(fields["prompt_eval_count"], 123)
        self.assertEqual(fields["eval_count"], 7)
        self.assertEqual(fields["total_duration_ns"], 200)
        self.assertEqual(fields["load_duration_ns"], 3)
        self.assertEqual(fields["prompt_eval_duration_ns"], 4)
        self.assertEqual(fields["eval_duration_ns"], 5)
        self.assertNotIn("secret", repr(self.log.call_args))
        with patch("apps.core.diagnostics._logger.handle") as handle:
            core_log_event("ollama.completed", "assistant", fields=fields)
        event = handle.call_args.args[0].event
        self.assertEqual(event["fields"], fields)

    def test_metrics_require_exact_in_range_integers(self):
        self.response({
            "message": {"content": "ok"},
            "prompt_eval_count": True, "eval_count": -1,
            "total_duration_ns": 86_400_000_000_001, "load_duration_ns": "42",
            "prompt_eval_duration_ns": 1.0, "eval_duration_ns": None,
        })
        self.service.chat("hello")
        fields = self.terminal("ollama.completed", "chat")
        for key in ("prompt_eval_count", "eval_count", "total_duration_ns",
                    "load_duration_ns", "prompt_eval_duration_ns", "eval_duration_ns"):
            self.assertNotIn(key, fields)

    def test_metric_boundaries_are_accepted(self):
        self.response({
            "message": {"content": "ok"},
            "eval_count": 1_000_000_000,
            "total_duration_ns": 86_400_000_000_000,
            "load_duration_ns": 0,
        })
        self.service.chat("hello")
        fields = self.terminal("ollama.completed", "chat")
        self.assertEqual(fields["eval_count"], 1_000_000_000)
        self.assertEqual(fields["total_duration_ns"], 86_400_000_000_000)
        self.assertEqual(fields["load_duration_ns"], 0)

    def test_capabilities_no_inferred_context_or_metrics(self):
        self.response({"capabilities": ["vision"]})
        self.assertEqual(self.service.get_model_capabilities(), frozenset({"vision"}))
        fields = self.terminal("ollama.completed", "capabilities")
        self.assertNotIn("context_size", fields)
        self.assertNotIn("prompt_eval_count", fields)

    def test_capabilities_ignore_generation_metrics_even_when_valid(self):
        body = self.response({
            "capabilities": ["completion", "vision"],
            "prompt_eval_count": 123,
            "eval_count": 7,
            "total_duration_ns": 200,
            "load_duration_ns": 3,
            "prompt_eval_duration_ns": 4,
            "eval_duration_ns": 5,
        })
        self.assertEqual(
            self.service.get_model_capabilities(), frozenset({"completion", "vision"}),
        )
        fields = self.terminal("ollama.completed", "capabilities")
        for key in ("prompt_eval_count", "eval_count", "total_duration_ns",
                    "load_duration_ns", "prompt_eval_duration_ns", "eval_duration_ns"):
            self.assertNotIn(key, fields)
        self.assertEqual(fields["request_bytes"], len(self.open.call_args.args[0].data))
        self.assertEqual(fields["response_bytes"], len(body))
        self.assertIn("duration_ms", fields)

    def test_unvalidated_envelopes_never_emit_metrics(self):
        for operation, body in (
            ("chat", {"message": {"content": ""}, "eval_count": 12}),
            ("capabilities", {"capabilities": [1], "eval_count": 12}),
            ("chat", ["not", "an", "object"]),
        ):
            with self.subTest(operation=operation, body=body):
                self.log.reset_mock()
                self.response(body)
                with self.assertRaises(OllamaResponseError):
                    if operation == "chat":
                        self.service.chat("hello")
                    else:
                        self.service.get_model_capabilities()
                fields = self.terminal("ollama.failed", operation, "invalid_response_envelope")
                self.assertNotIn("eval_count", fields)

    def test_connection_and_timeout_are_sanitized(self):
        for failure, expected, category in (
            (URLError("secret-url"), OllamaConnectionError, "connection"),
            (OSError("secret-os"), OllamaConnectionError, "connection"),
            (socket.timeout("secret-timeout"), OllamaTimeoutError, "timeout"),
            (URLError(socket.timeout("secret-timeout")), OllamaTimeoutError, "timeout"),
        ):
            with self.subTest(category=category):
                self.log.reset_mock()
                self.open.side_effect = failure
                stderr = io.StringIO()
                prompt = "secret-prompt"
                with contextlib.redirect_stderr(stderr):
                    try:
                        self.service.chat(prompt)
                    except expected:
                        traceback.print_exc()
                    else:
                        self.fail("Expected transport error")
                self.terminal("ollama.failed", "chat", category)
                self.assertNotIn("secret", stderr.getvalue())
                self.assertNotIn("secret", repr(self.log.call_args))

    def test_http_patterns_and_untrusted_bodies(self):
        cases = (
            (404, b'{"error":"model \'secret-model\' not found"}', "model_missing"),
            (404, b'{"error":"model \'secret-model\' not found, try pulling it first"}', "model_missing"),
            (404, b'{"error":"model \'other\' not found, try pulling it first"}', "http"),
            (404, b'{"error":"model \'secret-model\' not found, try pulling it first secret-token"}', "http"),
            (500, b'{"error":"model \'secret-model\' not found, try pulling it first"}', "http"),
            (400, b'{"error":"input length exceeds maximum context length"}', "context_exhausted"),
            (400, b'{"error":"the input length exceeds the context length"}', "context_exhausted"),
            (500, b'{"error":"model requires more system memory than is available"}', "resource_exhausted"),
            (400, b'{"error":"secret arbitrary bad request"}', "http"),
            (500, b'{"error":"secret out of memory stderr"}', "http"),
            (404, b'{"error":"model \'other\' not found"}', "http"),
            (500, b'{"error":"model requires more system memory than is available","other":"secret"}', "http"),
            (400, b'{"error":"input length exceeds maximum context length","error":"secret"}', "http"),
            (404, b'{"error":"model \'secret-model\' not found, try pulling it first","extra":NaN}', "http"),
            (404, b'{"error":"model \'secret-model\' not found, try pulling it first","error":"secret"}', "http"),
            (400, b'{"error":', "http"),
            (400, b"\xff", "http"),
            (400, b'{"error":42}', "http"),
            (400, b"x" * (MAX_HTTP_ERROR_BYTES + 1), "http"),
            (500, b'{"error":"input length exceeds maximum context length"}', "http"),
        )
        for status, body, category in cases:
            with self.subTest(status=status, category=category, body=body[:40]):
                self.log.reset_mock()
                stream = MagicMock(wraps=io.BytesIO(body))
                self.open.side_effect = HTTPError(
                    "http://secret-url", status, "secret-http-message", {}, stream,
                )
                stderr = io.StringIO()
                prompt = "secret-prompt"
                with contextlib.redirect_stderr(stderr):
                    try:
                        self.service.chat(prompt)
                    except OllamaHTTPError:
                        traceback.print_exc()
                    else:
                        self.fail("Expected HTTP error")
                fields = self.terminal("ollama.failed", "chat", category)
                self.assertEqual(fields["http_status"], status)
                stream.read.assert_called_once_with(MAX_HTTP_ERROR_BYTES + 1)
                self.assertNotIn("secret", stderr.getvalue())
                self.assertNotIn("secret", repr(self.log.call_args))

    def test_oversized_http_error_discards_after_bounded_read(self):
        prefix = b'{"error":"model \'secret-model\' not found, try pulling it first'
        body = prefix + b"x" * MAX_HTTP_ERROR_BYTES + b'secret-token"}'
        raw = io.BytesIO(body)
        stream = MagicMock(wraps=raw)
        self.open.side_effect = HTTPError("http://x", 404, "secret-message", {}, stream)
        with self.assertRaises(OllamaHTTPError) as caught:
            self.service.get_model_capabilities()
        fields = self.terminal("ollama.failed", "capabilities", "http")
        self.assertEqual(str(caught.exception), "Ollama returned HTTP 404.")
        self.assertEqual(fields["http_status"], 404)
        self.assertEqual(raw.tell(), MAX_HTTP_ERROR_BYTES + 1)
        self.assertLess(raw.tell(), len(body))
        stream.read.assert_called_once_with(MAX_HTTP_ERROR_BYTES + 1)
        self.assertNotIn("secret", repr(self.log.call_args))

    def test_strict_decoder_rejects_nonfinite_constants_and_duplicate_keys(self):
        invalid = (
            b'{"error":NaN}', b'{"error":Infinity}', b'{"error":-Infinity}',
            b'{"error":{"nested":[NaN]}}',
            b'{"error":"secret","error":"other"}',
            b'{"error":{"nested":{"secret":1,"secret":2}}}',
        )
        for body in invalid:
            with self.subTest(body=body), self.assertRaises(ValueError):
                _strict_json_loads(body)
        self.assertEqual(_strict_json_loads(b'{"error":"NaN and Infinity"}'),
                         {"error": "NaN and Infinity"})

    def test_strict_provider_json_failures_are_safe_for_both_operations(self):
        bodies = (
            b'{"message":{"content":"ok"},"extra":NaN,"secret":"token"}',
            b'{"message":{"content":"ok"},"extra":Infinity,"secret":"token"}',
            b'{"message":{"content":"ok"},"extra":-Infinity,"secret":"token"}',
            b'{"message":{"content":"ok","content":"secret"},"capabilities":["vision"]}',
            b'{"message":{"content":"ok"},"capabilities":["vision"],"capabilities":["secret"]}',
            b'{"message":{"content":"ok"},"capabilities":["vision"],"extra":[{"nested":NaN}]}',
            b'{"message":{"content":"ok"},"capabilities":["vision"],"extra":{"x":1,"x":"secret"}}',
        )
        for operation in ("chat", "capabilities"):
            for body in bodies:
                with self.subTest(operation=operation, body=body):
                    self.log.reset_mock()
                    self.response(body)
                    stderr = io.StringIO()
                    with contextlib.redirect_stderr(stderr):
                        try:
                            if operation == "chat":
                                self.service.chat("hello")
                            else:
                                self.service.get_model_capabilities()
                        except OllamaResponseError as exc:
                            self.assertEqual(str(exc), "Ollama returned invalid JSON.")
                            traceback.print_exc()
                        else:
                            self.fail("Expected invalid JSON error")
                    fields = self.terminal("ollama.failed", operation, "invalid_provider_json")
                    self.assertEqual(fields["response_bytes"], len(body))
                    self.assertNotIn("eval_count", fields)
                    self.assertNotIn("secret", stderr.getvalue())
                    self.assertNotIn("secret", repr(self.log.call_args))
                    self.open.return_value.__enter__.return_value.read.assert_called_once_with(
                        MAX_PROVIDER_RESPONSE_BYTES + 1,
                    )

    def test_strict_json_accepts_constant_names_inside_model_text(self):
        self.response(b'{"message":{"content":"NaN Infinity -Infinity"}}')
        self.assertEqual(self.service.chat("hello").content, "NaN Infinity -Infinity")
        self.terminal("ollama.completed", "chat")

    def test_invalid_json_and_size_failures(self):
        for body, category in (
            (b'{"secret":', "invalid_provider_json"),
            (b"\xff", "invalid_provider_json"),
            (b"x" * (MAX_PROVIDER_RESPONSE_BYTES + 1), "response_too_large"),
        ):
            with self.subTest(category=category):
                self.log.reset_mock()
                self.response(body)
                with self.assertRaises(OllamaResponseError):
                    self.service.chat("hello")
                fields = self.terminal("ollama.failed", "chat", category)
                self.assertNotIn("eval_count", fields)
                if category == "response_too_large":
                    self.assertNotIn("response_bytes", fields)

    @patch("apps.assistant.services.ollama.MAX_CHAT_REQUEST_BYTES", 10)
    def test_request_too_large_is_recorded_without_transport(self):
        with self.assertRaises(ValueError):
            self.service.chat("hello")
        fields = self.terminal("ollama.failed", "chat", "request_too_large")
        self.assertGreater(fields["request_bytes"], 10)
        self.open.assert_not_called()

    def test_invalid_serialization_and_unknown_error(self):
        with self.assertRaises(ValueError):
            self.service.chat_messages([{"role": "user", "content": "hello"}], tools=[object()])
        self.terminal("ollama.failed", "chat", "invalid_request")
        self.log.reset_mock()
        self.open.side_effect = RuntimeError("secret-internal")
        with self.assertRaises(RuntimeError):
            self.service.chat("hello")
        self.terminal("ollama.failed", "chat", "unknown")
        self.assertNotIn("secret", repr(self.log.call_args))

    def test_logging_failure_does_not_change_success_or_failure(self):
        self.log.side_effect = RuntimeError("secret-diagnostic")
        self.response({"message": {"content": "ok"}})
        self.assertEqual(self.service.chat("hello").content, "ok")
        self.log.assert_called_once()
        self.log.reset_mock()
        self.open.side_effect = URLError("secret")
        with self.assertRaises(OllamaConnectionError):
            self.service.chat("hello")
        self.log.assert_called_once()

    def test_bad_error_classifier_cannot_change_http_failure(self):
        self.open.side_effect = HTTPError("http://x", 400, "secret", {}, io.BytesIO(b""))
        with patch("apps.assistant.services.ollama._http_error_category", side_effect=RuntimeError):
            with self.assertRaises(OllamaHTTPError):
                self.service.chat("hello")
        self.terminal("ollama.failed", "chat", "http")

    def test_error_body_read_failure_still_produces_safe_http_error(self):
        stream = MagicMock()
        stream.read.side_effect = OSError("secret-read-failure")
        self.open.side_effect = HTTPError("http://x", 500, "secret", {}, stream)
        with self.assertRaises(OllamaHTTPError):
            self.service.chat("hello")
        self.terminal("ollama.failed", "chat", "http")

    def test_input_rejection_does_not_count_as_provider_operation(self):
        with self.assertRaises(ValueError):
            self.service.chat_messages([{"role": "bad", "content": "hello"}])
        self.open.assert_not_called()
        self.log.assert_not_called()

    @override_settings(OLLAMA_NUM_CTX=12345)
    def test_num_ctx_per_chat_and_local_only(self):
        with patch("apps.assistant.services.ollama.build_opener") as opener:
            response = MagicMock()
            response.__enter__.return_value.read.return_value = b'{"message":{"content":"ok"}}'
            opener.return_value.open.return_value = response
            service = OllamaService(local_only=True)
            service.chat("hello")
            fields = self.terminal("ollama.completed", "chat")
            self.assertEqual(fields["context_size"], 12345)
            self.assertEqual(json.loads(opener.return_value.open.call_args.args[0].data)["options"]["num_ctx"], 12345)
            handlers = opener.call_args.args
            self.assertEqual(handlers[0].proxies, {})
            self.assertIsNone(handlers[1].redirect_request(None, None, 302, "", {}, "http://elsewhere"))
            self.open.assert_not_called()

    @override_settings(OLLAMA_NUM_CTX=True)
    def test_invalid_context_metadata_is_omitted_without_changing_request(self):
        self.response({"message": {"content": "ok"}})
        self.service.chat("hello")
        fields = self.terminal("ollama.completed", "chat")
        self.assertNotIn("context_size", fields)
        self.assertIs(json.loads(self.open.call_args.args[0].data)["options"]["num_ctx"], True)
