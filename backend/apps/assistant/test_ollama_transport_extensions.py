import base64
import json
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from apps.assistant.services.ollama import (
    MAX_CHAT_REQUEST_BYTES,
    MAX_IMAGE_BYTES,
    MAX_IMAGES_PER_MESSAGE,
    MAX_IMAGES_PER_REQUEST,
    MAX_PROVIDER_RESPONSE_BYTES,
    OllamaHTTPError,
    OllamaResponseError,
    OllamaService,
)


@override_settings(
    OLLAMA_BASE_URL="http://localhost:11434",
    OLLAMA_MODEL="qwen3.5:4b",
    OLLAMA_TIMEOUT_SECONDS=120,
    OLLAMA_THINK=True,
)
class OllamaTransportExtensionTests(SimpleTestCase):
    def setUp(self):
        self.service = OllamaService()

    @staticmethod
    def response(body):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = (
            body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        )
        return response

    @patch("apps.assistant.services.ollama.urlopen")
    def test_model_capabilities_are_reported_for_the_configured_model(self, mock_urlopen):
        mock_urlopen.return_value = self.response({
            "capabilities": ["completion", "vision", "future-capability"],
        })

        result = self.service.get_model_capabilities()

        self.assertEqual(result, frozenset({"completion", "vision"}))
        request = mock_urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "http://localhost:11434/api/show")
        self.assertEqual(json.loads(request.data), {"model": "qwen3.5:4b"})

    @patch("apps.assistant.services.ollama.urlopen")
    def test_absent_or_unrecognized_capabilities_are_not_inferred(self, mock_urlopen):
        mock_urlopen.return_value = self.response({"modelfile": "model data"})
        self.assertIsNone(self.service.get_model_capabilities())

        mock_urlopen.return_value = self.response({"capabilities": ["future-capability"]})
        self.assertIsNone(self.service.get_model_capabilities())

        mock_urlopen.return_value = self.response({"capabilities": []})
        self.assertEqual(self.service.get_model_capabilities(), frozenset())

    @patch("apps.assistant.services.ollama.urlopen")
    def test_malformed_capabilities_raise_response_error(self, mock_urlopen):
        for value in ("vision", {"vision": True}, ["vision", 1]):
            with self.subTest(value=value):
                mock_urlopen.return_value = self.response({"capabilities": value})
                with self.assertRaises(OllamaResponseError):
                    self.service.get_model_capabilities()

    @patch("apps.assistant.services.ollama.urlopen")
    def test_capability_http_errors_use_transport_error_types(self, mock_urlopen):
        from urllib.error import HTTPError

        mock_urlopen.side_effect = HTTPError(
            url="http://localhost:11434/api/show",
            code=404,
            msg="Not Found",
            hdrs=None,
            fp=None,
        )
        with self.assertRaises(OllamaHTTPError):
            self.service.get_model_capabilities()

    @patch("apps.assistant.services.ollama.urlopen")
    def test_user_message_sends_base64_images_without_path_access(self, mock_urlopen):
        mock_urlopen.return_value = self.response({"message": {"content": "Seen."}})
        encoded_image = base64.b64encode(b"\x89PNG\r\n\x1a\nsynthetic image").decode("ascii")

        result = self.service.chat_messages([{
            "role": "user",
            "content": "Describe this frame.",
            "images": [encoded_image],
        }])

        self.assertEqual(result.content, "Seen.")
        payload = json.loads(mock_urlopen.call_args.args[0].data)
        self.assertEqual(payload["messages"][0]["images"], [encoded_image])

    @patch("apps.assistant.services.ollama.urlopen")
    def test_image_shape_base64_and_size_are_validated_before_transport(self, mock_urlopen):
        invalid_messages = [
            {"role": "user", "content": "x", "images": "not-a-list"},
            {"role": "user", "content": "x", "images": ["not base64!"]},
            {"role": "user", "content": "x", "images": ["/tmp/frame.jpg"]},
            {"role": "assistant", "content": "x", "images": [base64.b64encode(b"x").decode()]},
            {
                "role": "user",
                "content": "x",
                "images": [base64.b64encode(b"x" * (MAX_IMAGE_BYTES + 1)).decode("ascii")],
            },
            {
                "role": "user",
                "content": "x",
                "images": [
                    base64.b64encode(b"x").decode("ascii")
                    for _ in range(MAX_IMAGES_PER_MESSAGE + 1)
                ],
            },
        ]
        for message in invalid_messages:
            with self.subTest(message=message), self.assertRaises(ValueError):
                self.service.chat_messages([message])
        mock_urlopen.assert_not_called()

    @patch("apps.assistant.services.ollama.urlopen")
    @patch("apps.assistant.services.ollama.MAX_TOTAL_IMAGE_BYTES", 3)
    def test_total_decoded_image_bytes_are_bounded(self, mock_urlopen):
        image = base64.b64encode(b"xx").decode("ascii")
        with self.assertRaises(ValueError):
            self.service.chat_messages([{
                "role": "user",
                "content": "x",
                "images": [image, image],
            }])
        mock_urlopen.assert_not_called()

    @patch("apps.assistant.services.ollama.urlopen")
    def test_total_image_count_is_bounded_across_messages(self, mock_urlopen):
        image = base64.b64encode(b"x").decode("ascii")
        messages = [
            {"role": "user", "content": "x", "images": [image] * MAX_IMAGES_PER_MESSAGE}
            for _ in range((MAX_IMAGES_PER_REQUEST // MAX_IMAGES_PER_MESSAGE) + 1)
        ]
        with self.assertRaises(ValueError):
            self.service.chat_messages(messages)
        mock_urlopen.assert_not_called()

    @patch("apps.assistant.services.ollama.urlopen")
    def test_oversized_chat_payload_is_rejected_before_transport(self, mock_urlopen):
        with self.assertRaises(ValueError):
            self.service.chat_messages([{
                "role": "user",
                "content": "x" * (MAX_CHAT_REQUEST_BYTES + 1),
            }])
        mock_urlopen.assert_not_called()

    @patch("apps.assistant.services.ollama.urlopen")
    def test_oversized_provider_response_is_rejected(self, mock_urlopen):
        mock_urlopen.return_value = self.response(b"x" * (MAX_PROVIDER_RESPONSE_BYTES + 1))
        with self.assertRaises(OllamaResponseError):
            self.service.chat("hello")
        self.assertEqual(
            mock_urlopen.return_value.__enter__.return_value.read.call_args.args[0],
            MAX_PROVIDER_RESPONSE_BYTES + 1,
        )

    @patch("apps.assistant.services.ollama.urlopen")
    @patch("apps.assistant.services.ollama.build_opener")
    def test_local_capability_request_bypasses_proxies_and_redirects(
        self, mock_build_opener, mock_urlopen,
    ):
        mock_build_opener.return_value.open.return_value = self.response({
            "capabilities": ["vision"],
        })
        service = OllamaService(local_only=True)

        self.assertEqual(service.get_model_capabilities(), frozenset({"vision"}))
        handlers = mock_build_opener.call_args.args
        self.assertEqual(handlers[0].proxies, {})
        self.assertIsNone(
            handlers[1].redirect_request(None, None, 302, "", {}, "http://example.com")
        )
        request = mock_build_opener.return_value.open.call_args.args[0]
        self.assertEqual(request.full_url, "http://localhost:11434/api/show")
        mock_urlopen.assert_not_called()
