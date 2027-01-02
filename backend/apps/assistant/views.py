import json
import hashlib
import logging
import time
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import DEFAULT_DB_ALIAS, DatabaseError, router, transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from apps.core.session_backend import SessionConflict, SessionUnavailable, _sqlite_busy
from apps.food.models import ConsumptionEntry, FoodItem, MealPrepBatch, Recipe, RecipeIngredient

from .services.agent import DEFAULT_PERMISSIONS, READ_TOOL_NAMES, run_assistant_turn
from .services.food_write_tools import (
    FOOD_WRITE_TOOL_NAMES, FoodPreviewConflict, execute_food_write_tool,
    require_reviewed_food_preview,
)
from .forms import AssistantProfileForm, MODEL_NAME
from .models import AssistantProfile
from .services.ollama import (
    OllamaConnectionError,
    OllamaHTTPError,
    OllamaResponseError,
    OllamaTimeoutError,
    OllamaService,
)

SESSION_MESSAGES_KEY = "assistant_chat_messages"
MAX_MESSAGE_LENGTH = 8000
MAX_HISTORY_MESSAGES = 40
SETTINGS_SESSION_KEY = "assistant_permissions"
PENDING_ACTION_SESSION_KEY = "assistant_pending_food_action"
ACTIVE_TURN_KEY = "assistant_active_turn"
CONFIGURATION_KEY = "assistant_configuration"
logger = logging.getLogger(__name__)


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate key.")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError("Non-finite number.")


def _json(request):
    if len(request.body) > 32768:
        return None
    try:
        value = json.loads(
            request.body.decode("utf-8"),
            parse_constant=_invalid_constant, object_pairs_hook=_unique_pairs,
        )
    except (ValueError, UnicodeDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _config_fingerprint(configuration, turn_thinking=None):
    config = configuration if configuration is not None else {
        "legacy_model": settings.OLLAMA_MODEL, "legacy_think": settings.OLLAMA_THINK,
        "legacy_num_ctx": settings.OLLAMA_NUM_CTX,
    }
    data = {"configuration": config, "turn_thinking": turn_thinking}
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _provider(model=None):
    return OllamaService(model=model, timeout=max(1, min(settings.OLLAMA_TIMEOUT_SECONDS, 10)))


def _legacy_model():
    model = settings.OLLAMA_MODEL
    return model if isinstance(model, str) and MODEL_NAME.fullmatch(model) else ""


def _profile_data(profile):
    return {
        "id": profile.pk, "name": profile.name, "description": profile.description,
        "prompt": profile.prompt, "preferred_model": profile.preferred_model,
        "temperature": profile.temperature, "top_p": profile.top_p,
        "num_predict": profile.num_predict, "default_thinking": profile.default_thinking,
    }


@never_cache
def models_api(request):
    if request.method != "GET":
        return JsonResponse({"error": "Method not allowed."}, status=405)
    try:
        models = _provider().list_installed_models()
    except OllamaConnectionError:
        return JsonResponse({
            "state": "unreachable", "models": [], "legacy_default": _legacy_model(),
            "loaded": "unknown", "error": "Model discovery could not reach the provider.",
        }, status=503)
    except OllamaTimeoutError:
        return JsonResponse({
            "state": "timeout", "models": [], "legacy_default": _legacy_model(),
            "loaded": "unknown", "error": "Model discovery timed out.",
        }, status=504)
    except (OllamaHTTPError, OllamaResponseError, ValueError):
        return JsonResponse({
            "state": "error", "models": [], "legacy_default": _legacy_model(),
            "loaded": "unknown", "error": "Model discovery returned an error.",
        }, status=502)
    return JsonResponse({
        "state": "installed" if models else "empty", "models": models,
        "legacy_default": _legacy_model(), "loaded": "unknown",
    })


@never_cache
def thinking_api(request):
    if request.method != "GET":
        return JsonResponse({"error": "Method not allowed."}, status=405)
    config = request.session.get(CONFIGURATION_KEY)
    model = request.GET.get("model", config["model"] if config else _legacy_model())
    if not MODEL_NAME.fullmatch(model):
        return JsonResponse({"error": "Invalid model name."}, status=400)
    try:
        choices = _provider(model).get_thinking_choices()
    except (OllamaConnectionError, OllamaTimeoutError, OllamaHTTPError, OllamaResponseError, ValueError):
        choices = {}
    return JsonResponse({"choices": list(choices), "model": model})


@never_cache
def profiles_api(request):
    if request.method == "GET":
        return JsonResponse({"profiles": [_profile_data(p) for p in AssistantProfile.objects.all()]})
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed."}, status=405)
    data = _json(request)
    if data is None or set(data) - {"action", "id", "profile"} or data.get("action") not in ("save", "delete"):
        return JsonResponse({"error": "Invalid profile request."}, status=400)
    profile_id = data.get("id")
    if profile_id is not None and (type(profile_id) is not int or profile_id < 1):
        return JsonResponse({"error": "Invalid profile ID."}, status=400)
    instance = None
    if profile_id is not None:
        instance = AssistantProfile.objects.filter(pk=profile_id).first()
        if instance is None:
            return JsonResponse({"error": "Profile no longer exists."}, status=404)
    if data["action"] == "delete":
        if "profile" in data:
            return JsonResponse({"error": "Invalid profile request."}, status=400)
        if instance is None:
            return JsonResponse({"error": "Choose a profile to delete."}, status=400)
        instance.delete()
        return JsonResponse({"ok": True})
    values = data.get("profile")
    if not isinstance(values, dict) or set(values) != set(AssistantProfileForm.Meta.fields):
        return JsonResponse({"error": "Invalid profile fields."}, status=400)
    form = AssistantProfileForm(values, instance=instance)
    if not form.is_valid():
        return JsonResponse({"errors": form.errors.get_json_data()}, status=400)
    preference = form.cleaned_data["default_thinking"]
    if preference != "default":
        try:
            choices = _provider(form.cleaned_data["preferred_model"]).get_thinking_choices()
        except (OllamaConnectionError, OllamaTimeoutError, OllamaHTTPError, OllamaResponseError, ValueError):
            choices = {}
        if preference not in choices:
            return JsonResponse({"error": "Thinking preference is unsupported or unknown for this model; choose provider default."}, status=400)
    return JsonResponse({"profile": _profile_data(form.save())})


@require_POST
def apply_configuration(request):
    data = _json(request)
    if data is None or set(data) - {"profile_id", "model", "confirm_history", "expected_preferred_model"}:
        return JsonResponse({"error": "Invalid configuration request."}, status=400)
    if "confirm_history" in data and type(data["confirm_history"]) is not bool:
        return JsonResponse({"error": "History confirmation must be true or false."}, status=400)
    if request.session.get(PENDING_ACTION_SESSION_KEY):
        return JsonResponse({"error": "Confirm or cancel the pending Food change first."}, status=409)
    if request.session.get(SESSION_MESSAGES_KEY) and data.get("confirm_history") is not True:
        return JsonResponse({"error": "Confirm that existing history will be replayed under the new configuration."}, status=409)
    profile_id = data.get("profile_id")
    if profile_id is not None and (type(profile_id) is not int or profile_id < 1):
        return JsonResponse({"error": "Invalid profile ID."}, status=400)
    profile = AssistantProfile.objects.filter(pk=profile_id).first() if profile_id else None
    if profile_id and not profile:
        return JsonResponse({"error": "Profile no longer exists."}, status=404)
    if "expected_preferred_model" in data and (
        not profile or "model" in data
        or not isinstance(data["expected_preferred_model"], str)
        or data["expected_preferred_model"] != profile.preferred_model
    ):
        return JsonResponse({"error": "The saved profile changed. Refresh profiles and try again."}, status=409)
    model = data["model"] if "model" in data else (profile.preferred_model if profile else _legacy_model())
    if not isinstance(model, str) or not MODEL_NAME.fullmatch(model):
        return JsonResponse({"error": "Invalid model name."}, status=400)
    try:
        models = _provider().list_installed_models()
    except (OllamaConnectionError, OllamaTimeoutError, OllamaHTTPError, OllamaResponseError, ValueError):
        if model != _legacy_model():
            return JsonResponse({"error": "Discovery is unavailable; only the configured legacy model can be tried."}, status=503)
    else:
        if model not in models:
            return JsonResponse({"error": "The selected model is not in the installed model list."}, status=400)
    config = profile.snapshot() if profile else {
        "profile_id": None, "profile_name": "Session model",
        "prompt": "", "temperature": None, "top_p": None,
        "num_predict": None, "num_ctx": settings.OLLAMA_NUM_CTX, "thinking": "default",
    }
    config["model"] = model
    if config["thinking"] in ("on", "off"):
        try:
            choices = _provider(model).get_thinking_choices()
        except (OllamaConnectionError, OllamaTimeoutError, OllamaHTTPError, OllamaResponseError, ValueError):
            choices = {}
        if config["thinking"] not in choices:
            return JsonResponse({"error": "The profile's thinking preference is unsupported or unknown for this model."}, status=400)
    if profile:
        latest = AssistantProfile.objects.filter(pk=profile.pk).first()
        if latest is None or latest.snapshot() != profile.snapshot():
            return JsonResponse({"error": "The saved profile changed. Refresh profiles and try again."}, status=409)
    request.session[CONFIGURATION_KEY] = config
    boundary = None
    if request.session.get(SESSION_MESSAGES_KEY):
        boundary = {
            "role": "boundary",
            "content": f"Configuration changed to {config['profile_name']} · {model}. Earlier history is replayed under this configuration.",
        }
        request.session[SESSION_MESSAGES_KEY] = (
            list(request.session[SESSION_MESSAGES_KEY]) + [boundary]
        )[-MAX_HISTORY_MESSAGES:]
    request.session.pop(ACTIVE_TURN_KEY, None)
    try:
        _save(request)
    except (SessionConflict, SessionUnavailable):
        return _conflict(request)
    return JsonResponse({"configuration": config, "boundary": boundary})


def _conflict(request, message="The conversation changed. Refresh and try again."):
    # Do not let response middleware save a failed request's stale snapshot.
    request.session.modified = False
    request.session._skip_response_save = True
    return JsonResponse({"error": message}, status=409)


def _database_failure(request, exc):
    if _sqlite_busy(exc):
        return _conflict(request)
    request.session.modified = False
    request.session._skip_response_save = True
    logger.warning("Assistant database operation failed.")
    return JsonResponse({"error": "Database unavailable."}, status=503)


def _save(request):
    request.session.guarded_save()


def _release_turn(request, token):
    """Release only this token from fresh session state, without replaying a turn."""
    key = request.session.session_key
    request.session.modified = False
    request.session._skip_response_save = True
    if not key:
        return False
    for _ in range(3):
        current = type(request.session)(session_key=key)
        active = current.get(ACTIVE_TURN_KEY)
        if not isinstance(active, dict) or active.get("id") != token:
            return True
        current.pop(ACTIVE_TURN_KEY, None)
        try:
            current.guarded_save()
            return True
        except SessionConflict:
            continue
        except SessionUnavailable:
            return False
    return False


def _turn_error(request, token, message, status):
    if not _release_turn(request, token):
        message += " The turn could not be released; refresh. A new conversation clears its history and pending proposal."
    return JsonResponse({"error": message}, status=status)


def _permissions(request):
    saved = request.session.get(SETTINGS_SESSION_KEY, {})
    permissions = {
        "read_enabled": bool(saved.get("read_enabled", DEFAULT_PERMISSIONS["read_enabled"])),
        "write_enabled": bool(saved.get("write_enabled", DEFAULT_PERMISSIONS["write_enabled"])),
        "read_tools": sorted(set(saved.get("read_tools", DEFAULT_PERMISSIONS["read_tools"])) & READ_TOOL_NAMES),
        "write_tools": sorted(set(saved.get("write_tools", DEFAULT_PERMISSIONS["write_tools"])) & FOOD_WRITE_TOOL_NAMES),
    }
    return permissions


@never_cache
def chat_page(request):
    """Render the chat interface and current session conversation."""
    pending = request.session.get(PENDING_ACTION_SESSION_KEY)
    if isinstance(pending, dict) and not pending.get("proposal_id"):
        pending = {**pending, "proposal_id": uuid.uuid4().hex}
        request.session[PENDING_ACTION_SESSION_KEY] = pending
        try:
            _save(request)
        except (SessionConflict, SessionUnavailable):
            return _conflict(request)
    return render(
        request,
        "assistant/chat.html",
        {
            "chat_messages": request.session.get(SESSION_MESSAGES_KEY, []),
            "ollama_model": _legacy_model() or "Invalid configured model",
            "assistant_permissions": _permissions(request),
            "read_tool_names": sorted(READ_TOOL_NAMES),
            "write_tool_names": sorted(FOOD_WRITE_TOOL_NAMES),
            "pending_action": pending,
            "configuration": request.session.get(CONFIGURATION_KEY),
        },
    )


@require_POST
def chat_api(request):
    """Send a message to Ollama and retain the conversation in the session."""
    payload = _json(request)
    if payload is None or set(payload) - {"message", "thinking"}:
        return JsonResponse({"error": "The request must be a valid JSON object."}, status=400)

    message = payload.get("message")
    if not isinstance(message, str) or not message.strip():
        return JsonResponse({"error": "Please enter a message."}, status=400)

    message = message.strip()
    if len(message) > MAX_MESSAGE_LENGTH:
        return JsonResponse(
            {"error": f"Messages must be {MAX_MESSAGE_LENGTH} characters or fewer."},
            status=400,
        )

    if request.session.get(PENDING_ACTION_SESSION_KEY):
        return JsonResponse({"error": "Please confirm or cancel the pending Food change before sending another message."}, status=409)

    active = request.session.get(ACTIVE_TURN_KEY)
    if isinstance(active, dict) and active.get("expires", 0) > time.time():
        return JsonResponse({"error": "A message is already being processed. Refresh and try again."}, status=409)

    stored_messages = request.session.get(SESSION_MESSAGES_KEY, [])
    history = [
        {"role": item["role"], "content": item["content"]}
        for item in stored_messages
        if item.get("role") in ("user", "assistant")
        and isinstance(item.get("content"), str)
    ][-MAX_HISTORY_MESSAGES:]

    permissions = _permissions(request)
    configuration = request.session.get(CONFIGURATION_KEY)
    if not configuration and not _legacy_model():
        return JsonResponse({"error": "The configured legacy model name is invalid."}, status=400)
    preference = payload.get("thinking", "profile")
    if preference not in ("profile", "default", "on", "off"):
        return JsonResponse({"error": "Invalid thinking preference."}, status=400)
    effective = configuration.get("thinking", "default") if configuration else "legacy"
    if preference != "profile":
        effective = preference
    think = None
    legacy_think = settings.OLLAMA_THINK if effective == "legacy" else None
    if effective in ("on", "off"):
        model = configuration["model"] if configuration else settings.OLLAMA_MODEL
        try:
            choices = _provider(model).get_thinking_choices()
        except (OllamaConnectionError, OllamaTimeoutError, OllamaHTTPError, OllamaResponseError, ValueError):
            choices = {}
        if effective not in choices:
            return JsonResponse({"error": "This thinking choice is unavailable or unknown for the model. Use provider default."}, status=400)
        think = choices[effective]
    turn_configuration = configuration
    if turn_configuration is None and effective != "legacy":
        turn_configuration = {
            "model": settings.OLLAMA_MODEL, "prompt": "", "temperature": None,
            "top_p": None, "num_predict": None, "num_ctx": settings.OLLAMA_NUM_CTX,
        }
    token = uuid.uuid4().hex
    request.session[ACTIVE_TURN_KEY] = {
        "id": token, "expires": time.time() + max(600, settings.OLLAMA_TIMEOUT_SECONDS + 60)
    }
    try:
        _save(request)
    except (SessionConflict, SessionUnavailable):
        return _conflict(request)

    try:
        if turn_configuration is None:
            result = run_assistant_turn(
                message, history=history, permissions=permissions, legacy_think=legacy_think,
            )
        else:
            result = run_assistant_turn(
                message, history=history, permissions=permissions,
                configuration=turn_configuration, think=think,
            )
    except OllamaConnectionError:
        return _turn_error(
            request, token, "Could not connect to Ollama. Make sure Ollama is running on this PC.", 503,
        )
    except OllamaTimeoutError:
        return _turn_error(
            request, token, "Ollama took too long to respond. Try again in a moment.", 504,
        )
    except (OllamaHTTPError, OllamaResponseError):
        return _turn_error(
            request, token, "Ollama returned an unexpected response. Check that the model is available.", 502,
        )
    except DatabaseError as exc:
        return _database_failure(request, exc)
    except ValueError as exc:
        return _turn_error(request, token, str(exc), 400)

    stored_messages = list(request.session.get(SESSION_MESSAGES_KEY, []))
    stored_messages.extend([
        {"role": "user", "content": message},
        {
            "role": "assistant",
            "content": result["content"],
            "thinking": result["thinking"],
            "tools_used": result["tools_used"],
            "requested_thinking": effective,
            "requested_thinking_value": legacy_think,
            "observed_thinking": bool(result["thinking"]),
        },
    ])
    request.session[SESSION_MESSAGES_KEY] = stored_messages[-MAX_HISTORY_MESSAGES:]
    if result.get("pending_action"):
        turn_thinking = {"requested": effective, "resolved": legacy_think if effective == "legacy" else think}
        result["pending_action"] = {
            **result["pending_action"], "proposal_id": uuid.uuid4().hex,
            "turn_thinking": turn_thinking,
            "configuration_fingerprint": _config_fingerprint(configuration, turn_thinking),
        }
        request.session[PENDING_ACTION_SESSION_KEY] = result["pending_action"]
    request.session.pop(ACTIVE_TURN_KEY, None)
    try:
        _save(request)
    except (SessionConflict, SessionUnavailable):
        if not _release_turn(request, token):
            return _conflict(request, "The conversation changed and the turn could not be released. Refresh; a new conversation clears its history and pending proposal.")
        return _conflict(request)

    return JsonResponse({
        "answer": result["content"],
        "thinking": result["thinking"],
        "tools_used": result["tools_used"],
        "pending_action": result.get("pending_action"),
        "model": configuration["model"] if configuration else settings.OLLAMA_MODEL,
        "requested_thinking": effective,
        "requested_thinking_value": legacy_think,
        "observed_thinking": bool(result["thinking"]),
    })


@require_POST
def new_conversation(request):
    """Clear the assistant conversation in the current browser session."""
    request.session.pop(SESSION_MESSAGES_KEY, None)
    request.session.pop(PENDING_ACTION_SESSION_KEY, None)
    request.session.pop(ACTIVE_TURN_KEY, None)
    warning = ""
    configuration = request.session.get(CONFIGURATION_KEY)
    if configuration and configuration.get("profile_id"):
        profile = AssistantProfile.objects.filter(pk=configuration["profile_id"]).first()
        if profile:
            refreshed = profile.snapshot()
            changed = [
                label for key, label in (
                    ("profile_name", "profile name"), ("model", "model"),
                    ("prompt", "custom prompt"), ("temperature", "temperature"),
                    ("top_p", "top-p"), ("num_predict", "output limit"),
                    ("num_ctx", "context size"), ("thinking", "thinking"),
                ) if configuration.get(key) != refreshed.get(key)
            ]
            request.session[CONFIGURATION_KEY] = refreshed
            if changed:
                warning = "New conversation refreshed the profile. Changed: " + ", ".join(changed) + "."
        else:
            request.session.pop(CONFIGURATION_KEY, None)
            warning = "The selected profile was deleted. Using the configured legacy default."
    try:
        _save(request)
    except (SessionConflict, SessionUnavailable):
        return _conflict(request)
    return JsonResponse({
        "ok": True, "warning": warning,
        "configuration": request.session.get(CONFIGURATION_KEY),
    })


@require_POST
def assistant_settings_api(request):
    """Read or update per-browser-session tool permissions."""
    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"error": "The request was not valid JSON."}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"error": "The request must be a JSON object."}, status=400)
    current = _permissions(request)
    for key in ("read_enabled", "write_enabled"):
        if key in payload:
            if not isinstance(payload[key], bool):
                return JsonResponse({"error": f"{key} must be true or false."}, status=400)
            current[key] = payload[key]
    for key, allowed in (("read_tools", READ_TOOL_NAMES), ("write_tools", FOOD_WRITE_TOOL_NAMES)):
        if key in payload:
            value = payload[key]
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                return JsonResponse({"error": f"{key} must be a list of function names."}, status=400)
            if not set(value) <= allowed:
                return JsonResponse({"error": f"{key} contains an unknown function."}, status=400)
            current[key] = sorted(set(value))
    if current != _permissions(request):
        request.session[SETTINGS_SESSION_KEY] = current
        request.session.pop(ACTIVE_TURN_KEY, None)
        try:
            _save(request)
        except (SessionConflict, SessionUnavailable):
            return _conflict(request)
    return JsonResponse({"settings": current})


@require_POST
def confirm_food_action(request):
    """Execute the exact server-stored proposal after an explicit confirmation click."""
    try:
        payload = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _conflict(request)
    proposal_id = payload.get("proposal_id") if isinstance(payload, dict) else None
    pending = request.session.get(PENDING_ACTION_SESSION_KEY)
    if not isinstance(pending, dict) or not proposal_id or proposal_id != pending.get("proposal_id"):
        return _conflict(request)
    configuration = request.session.get(CONFIGURATION_KEY)
    fingerprint = pending.get("configuration_fingerprint")
    if (fingerprint and fingerprint != _config_fingerprint(configuration, pending.get("turn_thinking"))) or (
        not fingerprint and configuration is not None
    ):
        return JsonResponse({"error": "The proposal belongs to another configuration. Cancel it and try again."}, status=409)
    permissions = _permissions(request)
    name = pending.get("name")
    if not permissions["write_enabled"] or name not in permissions["write_tools"]:
        return JsonResponse({"error": "Food write access or this function is no longer enabled. The proposed change was not made."}, status=403)
    models = (request.session.model, FoodItem, Recipe, RecipeIngredient, MealPrepBatch, ConsumptionEntry)
    if any(router.db_for_write(model) != DEFAULT_DB_ALIAS for model in models):
        return JsonResponse({"error": "The session and Food data must use the same database."}, status=503)
    try:
        with transaction.atomic(using=DEFAULT_DB_ALIAS):
            request.session.pop(PENDING_ACTION_SESSION_KEY, None)
            _save(request)
            require_reviewed_food_preview(name, pending.get("arguments", {}), pending.get("preview"))
            result = execute_food_write_tool(name, pending.get("arguments", {}))
            messages = list(request.session.get(SESSION_MESSAGES_KEY, []))
            messages.append({"role": "assistant", "content": f"Confirmed and completed: {result.get('name') or result.get('food') or result.get('created')} (ID {result.get('id')}).", "thinking": "", "tools_used": [name]})
            request.session[SESSION_MESSAGES_KEY] = messages[-MAX_HISTORY_MESSAGES:]
            _save(request)
    except FoodPreviewConflict as exc:
        request.session.modified = False
        request.session._skip_response_save = True
        return JsonResponse({"error": str(exc), "pending_action": pending}, status=409)
    except (ValueError, TypeError, ValidationError) as exc:
        request.session.modified = False
        request.session._skip_response_save = True
        return JsonResponse({"error": str(exc), "pending_action": pending}, status=400)
    except (SessionConflict, SessionUnavailable):
        return _conflict(request)
    except DatabaseError as exc:
        return _database_failure(request, exc)
    return JsonResponse({"ok": True, "result": result, "message": messages[-1]})


@require_POST
def cancel_food_action(request):
    try:
        payload = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _conflict(request)
    pending = request.session.get(PENDING_ACTION_SESSION_KEY)
    if not isinstance(payload, dict) or not isinstance(pending, dict) or not payload.get("proposal_id") or payload["proposal_id"] != pending.get("proposal_id"):
        return _conflict(request)
    request.session.pop(PENDING_ACTION_SESSION_KEY, None)
    try:
        _save(request)
    except (SessionConflict, SessionUnavailable):
        return _conflict(request)
    return JsonResponse({"ok": True})
