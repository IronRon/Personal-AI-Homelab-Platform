
import base64
import binascii
import ipaddress
import json
import socket
from dataclasses import dataclass, field
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, urlopen

from django.conf import settings


RECOGNIZED_OLLAMA_CAPABILITIES = frozenset({
    "completion",
    "embedding",
    "tools",
    "vision",
})
MAX_IMAGES_PER_MESSAGE = 8
MAX_IMAGES_PER_REQUEST = 16
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_IMAGE_BYTES = 16 * 1024 * 1024
MAX_CHAT_REQUEST_BYTES = 24 * 1024 * 1024
MAX_PROVIDER_RESPONSE_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class OllamaChatResponse:
    """Final response and optional reasoning returned by Ollama."""

    content: str
    thinking: str = ""
    tool_calls: list = field(default_factory=list)


class OllamaError(Exception):
    """Base exception for Ollama integration errors."""


class OllamaConnectionError(OllamaError):
    """Raised when Django cannot connect to Ollama."""


class OllamaTimeoutError(OllamaError):
    """Raised when Ollama takes too long to respond."""


class OllamaHTTPError(OllamaError):
    """Raised when Ollama returns an HTTP error."""


class OllamaResponseError(OllamaError):
    """Raised when Ollama returns an invalid response."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class OllamaService:
    """Handles communication between Django and local Ollama."""

    def __init__(self, base_url=None, model=None, timeout=None, local_only=False):
        self.base_url = (
            base_url or settings.OLLAMA_BASE_URL
        ).rstrip("/")

        self.model = model or settings.OLLAMA_MODEL

        self.timeout = (
            timeout
            if timeout is not None
            else settings.OLLAMA_TIMEOUT_SECONDS
        )
        self.local_only = local_only
        if local_only:
            parts = urlsplit(self.base_url)
            host = parts.hostname
            try:
                loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
                port = parts.port
            except ValueError:
                loopback = False
                port = None
            if (
                parts.scheme != "http" or not loopback or parts.username or parts.password
                or parts.path not in ("", "/") or parts.query or parts.fragment
                or (port is not None and port < 1)
            ):
                raise ValueError("Video drafting requires a loopback-only Ollama HTTP URL.")

    def chat(self, message: str, history=None, tools=None) -> OllamaChatResponse:
        """Send a user message with optional history and Ollama tool definitions."""
        if not isinstance(message, str) or not message.strip():
            raise ValueError("Message cannot be empty.")

        conversation = []
        if history is not None:
            if not isinstance(history, list):
                raise ValueError("Conversation history must be a list.")
            for item in history:
                if not isinstance(item, dict):
                    raise ValueError("Conversation history contains an invalid item.")
                role = item.get("role")
                content = item.get("content", "")
                if role not in ("user", "assistant", "tool") or not isinstance(content, str):
                    raise ValueError("Conversation history contains an invalid message.")
                message_item = {"role": role, "content": content}
                if role == "assistant" and isinstance(item.get("tool_calls"), list):
                    message_item["tool_calls"] = item["tool_calls"]
                conversation.append(message_item)

        conversation.append({"role": "user", "content": message.strip()})
        return self.chat_messages(conversation, tools=tools)

    def chat_messages(self, messages, tools=None, response_format=None) -> OllamaChatResponse:
        """Send a complete Ollama conversation, optionally enabling function tools."""
        if not isinstance(messages, list) or not messages:
            raise ValueError("At least one conversation message is required.")
        validated_messages = []
        total_image_bytes = 0
        total_images = 0
        for item in messages:
            if not isinstance(item, dict) or item.get("role") not in ("system", "user", "assistant", "tool"):
                raise ValueError("Conversation contains an invalid message.")
            if not isinstance(item.get("content", ""), str):
                raise ValueError("Conversation message content must be text.")
            message = dict(item)
            if "images" in item:
                if item["role"] != "user":
                    raise ValueError("Images are only supported on user messages.")
                images = item["images"]
                if not isinstance(images, list) or not images:
                    raise ValueError("Images must be a non-empty list of base64 strings.")
                if len(images) > MAX_IMAGES_PER_MESSAGE:
                    raise ValueError(
                        f"A message may contain at most {MAX_IMAGES_PER_MESSAGE} images."
                    )
                total_images += len(images)
                if total_images > MAX_IMAGES_PER_REQUEST:
                    raise ValueError(
                        f"A request may contain at most {MAX_IMAGES_PER_REQUEST} images."
                    )
                validated_images = []
                for image in images:
                    if not isinstance(image, str) or not image:
                        raise ValueError("Each image must be non-empty base64 text.")
                    if len(image) > ((MAX_IMAGE_BYTES + 2) // 3) * 4:
                        raise ValueError("An image exceeds the maximum decoded size.")
                    try:
                        image_bytes = base64.b64decode(image, validate=True)
                    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
                        raise ValueError("Each image must contain valid base64 data.") from exc
                    if (
                        not image_bytes
                        or base64.b64encode(image_bytes).decode("ascii") != image
                    ):
                        raise ValueError("Each image must contain canonical base64 data.")
                    if len(image_bytes) > MAX_IMAGE_BYTES:
                        raise ValueError("An image exceeds the maximum decoded size.")
                    total_image_bytes += len(image_bytes)
                    if total_image_bytes > MAX_TOTAL_IMAGE_BYTES:
                        raise ValueError("Images exceed the maximum total decoded size.")
                    validated_images.append(image)
                message["images"] = validated_images
            validated_messages.append(message)

        payload = {
            "model": self.model,
            "messages": validated_messages,
            "stream": False,
            "think": settings.OLLAMA_THINK,
            "options": {
                "num_ctx": settings.OLLAMA_NUM_CTX,
            },
        }
        if tools:
            payload["tools"] = tools
        if response_format is not None:
            payload["format"] = response_format

        data = self._request_json("/api/chat", payload)
        assistant_message = data.get("message")
        if not isinstance(assistant_message, dict):
            raise OllamaResponseError("Ollama response is missing its message.")

        content = assistant_message.get("content", "")
        if not isinstance(content, str):
            raise OllamaResponseError("Ollama returned invalid assistant content.")
        tool_calls = assistant_message.get("tool_calls", [])
        if not isinstance(tool_calls, list):
            raise OllamaResponseError("Ollama returned invalid tool calls.")
        if not content.strip() and not tool_calls:
            raise OllamaResponseError("Ollama returned an empty assistant response.")

        thinking = assistant_message.get("thinking", "")
        if not isinstance(thinking, str):
            thinking = ""
        return OllamaChatResponse(
            content=content.strip(),
            thinking=thinking.strip(),
            tool_calls=tool_calls,
        )

    def get_model_capabilities(self) -> frozenset[str] | None:
        """Return recognized capabilities reported for this model, or None if unknown."""
        data = self._request_json("/api/show", {"model": self.model})
        if "capabilities" not in data:
            return None
        capabilities = data["capabilities"]
        if not isinstance(capabilities, list) or any(
            not isinstance(item, str) for item in capabilities
        ):
            raise OllamaResponseError("Ollama returned malformed model capabilities.")
        recognized = frozenset(capabilities) & RECOGNIZED_OLLAMA_CAPABILITIES
        if capabilities and not recognized:
            return None
        return recognized

    def _request_json(self, path, payload):
        """POST bounded JSON to Ollama using this service's transport policy."""
        try:
            request_body = json.dumps(payload).encode("utf-8")
        except (TypeError, ValueError, UnicodeEncodeError) as exc:
            raise ValueError("Ollama request data must be valid JSON.") from exc
        if len(request_body) > MAX_CHAT_REQUEST_BYTES:
            raise ValueError("Ollama request exceeds the maximum payload size.")

        request = Request(
            url=f"{self.base_url}{path}",
            data=request_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        try:
            open_request = (
                build_opener(ProxyHandler({}), _NoRedirect()).open
                if self.local_only else urlopen
            )
            with open_request(request, timeout=self.timeout) as response:
                response_body = response.read(MAX_PROVIDER_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            raise OllamaHTTPError(f"Ollama returned HTTP {exc.code}.") from exc
        except (socket.timeout, TimeoutError) as exc:
            raise OllamaTimeoutError("Ollama took too long to respond.") from exc
        except URLError as exc:
            if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                raise OllamaTimeoutError("Ollama took too long to respond.") from exc
            raise OllamaConnectionError(
                "Could not connect to Ollama. Check that Ollama is running."
            ) from exc
        except OSError as exc:
            raise OllamaConnectionError(
                "Could not connect to Ollama. Check that Ollama is running."
            ) from exc

        if not isinstance(response_body, (bytes, bytearray)):
            raise OllamaResponseError("Ollama returned an unexpected response body.")
        if len(response_body) > MAX_PROVIDER_RESPONSE_BYTES:
            raise OllamaResponseError("Ollama response exceeds the maximum size.")
        try:
            data = json.loads(response_body.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, AttributeError) as exc:
            raise OllamaResponseError("Ollama returned invalid JSON.") from exc
        if not isinstance(data, dict):
            raise OllamaResponseError("Ollama returned an unexpected response.")
        return data
