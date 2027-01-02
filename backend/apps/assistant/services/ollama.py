
import base64
import binascii
import ipaddress
import json
import math
import re
import socket
import time
from dataclasses import dataclass, field
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, urlopen

from django.conf import settings

from apps.core.diagnostics import log_event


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
MAX_HTTP_ERROR_BYTES = 4096
MAX_DISCOVERED_MODELS = 512
_LEGACY_THINK = object()
_MODEL_NAME = re.compile(r"(?!.*://)(?!.*//)[A-Za-z0-9][A-Za-z0-9._:/-]{0,254}\Z")

_METRIC_LIMITS = {
    "prompt_eval_count": 1_000_000_000,
    "eval_count": 1_000_000_000,
    "total_duration_ns": 86_400_000_000_000,
    "load_duration_ns": 86_400_000_000_000,
    "prompt_eval_duration_ns": 86_400_000_000_000,
    "eval_duration_ns": 86_400_000_000_000,
}


def _bounded_integer(fields, name, value, maximum, minimum=0):
    if type(value) is int and minimum <= value <= maximum:
        fields[name] = value


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate key.")
        result[key] = value
    return result


def _reject_json_constant(value):
    raise ValueError("Non-finite JSON constant.")


def _strict_json_loads(body):
    return json.loads(
        body.decode("utf-8"),
        object_pairs_hook=_unique_object,
        parse_constant=_reject_json_constant,
    )


def _http_error_category(exc, model):
    """Classify only complete, unambiguous, known Ollama error envelopes."""
    try:
        body = exc.read(MAX_HTTP_ERROR_BYTES + 1)
        if not isinstance(body, bytes) or len(body) > MAX_HTTP_ERROR_BYTES:
            return "http"
        data = _strict_json_loads(body)
        if not isinstance(data, dict) or set(data) != {"error"}:
            return "http"
        message = data["error"]
        if not isinstance(message, str):
            return "http"
        if exc.code == 404 and message in {
            f"model '{model}' not found",
            f"model '{model}' not found, try pulling it first",
        }:
            return "model_missing"
        if exc.code == 400 and message in {
            "input length exceeds maximum context length",
            "the input length exceeds the context length",
        }:
            return "context_exhausted"
        if exc.code == 500 and message == "model requires more system memory than is available":
            return "resource_exhausted"
    except Exception:
        # Error bodies and their parsing exceptions are never reported.
        pass
    return "http"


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

    def chat_messages(
        self, messages, tools=None, response_format=None, *, think=_LEGACY_THINK,
        generation_options=None,
    ) -> OllamaChatResponse:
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
        if think is not _LEGACY_THINK:
            if think is None:
                del payload["think"]
            elif type(think) is bool or (
                isinstance(think, str) and think in ("low", "medium", "high")
            ):
                payload["think"] = think
            else:
                raise ValueError("Invalid thinking preference.")
        if generation_options is not None:
            if not isinstance(generation_options, dict) or set(generation_options) - {
                "temperature", "top_p", "num_predict", "num_ctx"
            }:
                raise ValueError("Invalid generation options.")
            for key, value in generation_options.items():
                if key in ("num_predict", "num_ctx"):
                    maximum = 8192 if key == "num_predict" else 1_048_576
                    valid = type(value) is int and 1 <= value <= maximum
                else:
                    maximum = 2 if key == "temperature" else 1
                    valid = (
                        type(value) in (float, int) and math.isfinite(value)
                        and 0 <= value <= maximum
                    )
                if not valid:
                    raise ValueError("Invalid generation options.")
                payload["options"][key] = value
        if tools:
            payload["tools"] = tools
        if response_format is not None:
            payload["format"] = response_format

        return self._operation("chat", "/api/chat", payload, self._parse_chat)

    @staticmethod
    def _parse_chat(data):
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
        return self._operation(
            "capabilities", "/api/show", {"model": self.model}, self._parse_capabilities,
        )

    def list_installed_models(self):
        """Bounded tags lookup. A tag is installed, not necessarily loaded."""
        data = self._request_json("/api/tags", None, {})
        models = data.get("models")
        if not isinstance(models, list) or len(models) > MAX_DISCOVERED_MODELS:
            raise OllamaResponseError("Ollama returned an invalid model list.")
        result = []
        for item in models:
            name = item.get("name") if isinstance(item, dict) else None
            if not isinstance(name, str) or not _MODEL_NAME.fullmatch(name) or name in result:
                raise OllamaResponseError("Ollama returned an invalid model list.")
            result.append(name)
        return result

    def list_running_models(self) -> list[str]:
        """Return running names only; unsupported/unavailable discovery raises."""
        data = self._request_json("/api/ps", None, {})
        if not isinstance(data, dict) or set(data) != {"models"}:
            raise OllamaResponseError("Ollama returned an invalid running model list.")
        models = data["models"]
        if not isinstance(models, list) or len(models) > MAX_DISCOVERED_MODELS:
            raise OllamaResponseError("Ollama returned an invalid running model list.")
        result = []
        seen = set()
        for item in models:
            name = item.get("name") if isinstance(item, dict) else None
            if (
                not isinstance(name, str)
                or not _MODEL_NAME.fullmatch(name)
                # Namespaced tags are valid; filesystem traversal/drive paths are not.
                or any(part in (".", "..") for part in name.split("/"))
                or re.match(r"[A-Za-z]:/", name)
                or name in seen
            ):
                raise OllamaResponseError("Ollama returned an invalid running model list.")
            seen.add(name)
            result.append(name)
        return result

    def get_thinking_choices(self):
        """Return supported explicit choices, conservatively interpreting /api/show."""
        data = self._request_json("/api/show", {"model": self.model}, {})
        thinking = data.get("thinking")
        if not isinstance(thinking, dict):
            return {}
        values = thinking.get("values")
        if not isinstance(values, list) or not values or len(values) > 16:
            return {}
        if any(type(value) is not bool and (
            not isinstance(value, str) or value not in ("low", "medium", "high")
        ) for value in values):
            return {}
        if len({(type(value), value) for value in values}) != len(values):
            return {}
        if "default" not in thinking:
            return {}
        default = thinking["default"]
        if not any(
            type(default) is type(value) and default == value for value in values
        ):
            return {}
        choices = {}
        if any(value is True for value in values):
            choices["on"] = True
        if any(value is False for value in values):
            choices["off"] = False
        # Ollama's named levels are preferences, not proof reasoning is off.
        if "low" in values and "high" in values:
            choices.setdefault("off", "low")
            choices.setdefault("on", "high")
        return choices

    @staticmethod
    def _parse_capabilities(data):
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

    def _operation(self, operation, path, payload, parse):
        # State belongs to this invocation, not the service: callers can reuse it.
        fields = {"operation": operation}
        if operation == "chat":
            _bounded_integer(fields, "context_size", payload["options"]["num_ctx"], 1_048_576)
        try:
            started = time.monotonic_ns()
        except Exception:
            started = None
        try:
            data = self._request_json(path, payload, fields)
            try:
                result = parse(data)
            except OllamaResponseError:
                fields["error_category"] = "invalid_response_envelope"
                raise
            # Generation metrics belong only to validated chat responses.
            if operation == "chat":
                try:
                    for name, maximum in _METRIC_LIMITS.items():
                        _bounded_integer(fields, name, data.get(name), maximum)
                except Exception:
                    pass
        except Exception:
            fields.setdefault("error_category", "unknown")
            fields["outcome"] = "timeout" if fields["error_category"] == "timeout" else "failure"
            self._emit_terminal("ollama.failed", fields, started, severity="ERROR")
            raise
        fields["outcome"] = "success"
        self._emit_terminal("ollama.completed", fields, started)
        return result

    @staticmethod
    def _emit_terminal(event_type, fields, started, severity="INFO"):
        try:
            if started is not None:
                try:
                    elapsed = (time.monotonic_ns() - started) // 1_000_000
                    _bounded_integer(fields, "duration_ms", elapsed, 86_400_000)
                except Exception:
                    pass
            log_event(event_type, "assistant", severity=severity, fields=fields)
        except Exception:
            # Diagnostics must not change provider results or errors.
            pass

    def _request_json(self, path, payload, fields):
        """Send bounded JSON using this service's transport policy."""
        try:
            request_body = None if payload is None else json.dumps(payload).encode("utf-8")
        except (TypeError, ValueError, UnicodeEncodeError):
            fields["error_category"] = "invalid_request"
            raise ValueError("Ollama request data must be valid JSON.") from None
        _bounded_integer(fields, "request_bytes", len(request_body or b""), 52_428_800)
        if request_body is not None and len(request_body) > MAX_CHAT_REQUEST_BYTES:
            fields["error_category"] = "request_too_large"
            raise ValueError("Ollama request exceeds the maximum payload size.")

        request = Request(
            url=f"{self.base_url}{path}",
            data=request_body,
            headers={"Content-Type": "application/json"},
            method="GET" if payload is None else "POST",
        )

        try:
            open_request = (
                build_opener(ProxyHandler({}), _NoRedirect()).open
                if self.local_only else urlopen
            )
            with open_request(request, timeout=self.timeout) as response:
                if payload is None and type(response.status) is int and not 200 <= response.status < 300:
                    raise OllamaHTTPError("Ollama returned an HTTP error.")
                response_body = response.read(MAX_PROVIDER_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            _bounded_integer(fields, "http_status", exc.code, 599, minimum=100)
            try:
                fields["error_category"] = _http_error_category(exc, self.model)
            except Exception:
                fields["error_category"] = "http"
            if "http_status" in fields:
                raise OllamaHTTPError(f"Ollama returned HTTP {exc.code}.") from None
            raise OllamaHTTPError("Ollama returned an HTTP error.") from None
        except (socket.timeout, TimeoutError):
            fields["error_category"] = "timeout"
            raise OllamaTimeoutError("Ollama took too long to respond.") from None
        except URLError as exc:
            if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                fields["error_category"] = "timeout"
                raise OllamaTimeoutError("Ollama took too long to respond.") from None
            fields["error_category"] = "connection"
            raise OllamaConnectionError(
                "Could not connect to Ollama. Check that Ollama is running."
            ) from None
        except OSError:
            fields["error_category"] = "connection"
            raise OllamaConnectionError(
                "Could not connect to Ollama. Check that Ollama is running."
            ) from None

        if not isinstance(response_body, (bytes, bytearray)):
            fields["error_category"] = "invalid_response_envelope"
            raise OllamaResponseError("Ollama returned an unexpected response body.")
        if len(response_body) > MAX_PROVIDER_RESPONSE_BYTES:
            fields["error_category"] = "response_too_large"
            raise OllamaResponseError("Ollama response exceeds the maximum size.")
        _bounded_integer(fields, "response_bytes", len(response_body), 52_428_800)
        try:
            data = _strict_json_loads(response_body)
        except (ValueError, AttributeError):
            fields["error_category"] = "invalid_provider_json"
            raise OllamaResponseError("Ollama returned invalid JSON.") from None
        if not isinstance(data, dict):
            fields["error_category"] = "invalid_response_envelope"
            raise OllamaResponseError("Ollama returned an unexpected response.")
        return data
