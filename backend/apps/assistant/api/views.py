import logging
import uuid
from functools import wraps

from django.db import DatabaseError
from django.db.models import Q
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.response import Response

from apps.core.api.permissions import IsOwner
from apps.core.session_backend import SessionConflict, SessionUnavailable, _sqlite_busy

from ..models import AssistantProfile, Conversation
from ..services import conversations as state
from ..services.agent import READ_TOOL_NAMES
from ..services.food_write_tools import FOOD_WRITE_TOOL_NAMES
from ..views import _json, _permissions

logger = logging.getLogger(__name__)


def endpoint(methods):
    def decorate(fn):
        @wraps(fn)
        def guarded(request, *args, **kwargs):
            try:
                return fn(request, *args, **kwargs)
            except state.StateError as exc:
                response = error(exc.code, exc.status)
                if exc.terminal:
                    response.data["error"]["terminal"] = True
                return response
        dispatch = never_cache(api_view(methods)(
            authentication_classes([SessionAuthentication])(
                permission_classes([IsOwner])(guarded)
            )
        ))

        @wraps(dispatch)
        def catch_state_errors(request, *args, **kwargs):
            try:
                return dispatch(request, *args, **kwargs)
            except (SessionConflict, SessionUnavailable, DatabaseError) as exc:
                if hasattr(request, "session"):
                    request.session.modified = False
                    request.session._skip_response_save = True
                if isinstance(exc, SessionConflict) or (
                    isinstance(exc, DatabaseError) and _sqlite_busy(exc)
                ):
                    code, status = "state_conflict", 409
                elif isinstance(exc, SessionUnavailable):
                    code, status = "session_unavailable", 401
                else:
                    logger.warning("Assistant API database operation failed.")
                    code, status = "database_unavailable", 503
                return JsonResponse({"error": {
                    "code": code, "message": code.replace("_", " ").capitalize() + ".", "fields": {},
                }}, status=status)
        return catch_state_errors
    return decorate


def error(code, status):
    return Response({"error": {"code": code, "message": code.replace("_", " ").capitalize() + ".", "fields": {}}}, status=status)


def payload(request, keys, required=()):
    # Reuse strict duplicate-key/non-finite/size validation, not DRF's
    # permissive JSON parsing. Never accept model-supplied approval/arguments.
    data = _json(request)
    if data is None or set(data) - set(keys) or not set(required) <= set(data):
        raise state.StateError("invalid_request", 400)
    return data


def version(data):
    value = data.get("version")
    if type(value) is not int or value < 0:
        raise state.StateError("invalid_version", 400)
    return value


def opaque(data, key):
    try:
        if not isinstance(data.get(key), str):
            raise ValueError
        return uuid.UUID(data[key])
    except ValueError:
        raise state.StateError("invalid_id", 400)


def summary(conversation):
    return {"id": str(conversation.id), "title": conversation.title,
            "version": conversation.version, "created_at": conversation.created_at,
            "updated_at": conversation.updated_at,
            "archived_at": conversation.archived_at,
            "turn_state": "running" if conversation.lease and conversation.lease_expires_at > timezone.now() else "idle"}


def proposal_data(proposal):
    return {
        "id": str(proposal.id), "conversation_id": str(proposal.conversation_id),
        "version": proposal.version, "name": proposal.name, "preview": proposal.preview,
        "status": proposal.status, "outcome": proposal.outcome, "result": proposal.result,
        "created_at": proposal.created_at, "expires_at": proposal.expires_at,
        "events": list(proposal.events.values("kind", "created_at")),
    }


def detail(conversation):
    return {**summary(conversation),
            "proposals": [proposal_data(p) for p in conversation.proposals.all()]}


@endpoint(["GET", "POST"])
def conversations(request):
    if request.method == "GET":
        state._owner(request)
        # Bounded cursor pagination with deterministic UUID tie-breakers.
        qs = Conversation.objects.filter(owner=request.user)
        archived = request.GET.get("archived", "false")
        if archived not in ("true", "false") or len(request.GET.getlist("archived")) > 1:
            return error("invalid_archived", 400)
        cursor = request.GET.get("before")
        if cursor:
            try:
                previous = qs.get(pk=uuid.UUID(cursor))
            except (ValueError, Conversation.DoesNotExist):
                return error("invalid_cursor", 400)
            qs = qs.filter(Q(created_at__lt=previous.created_at) |
                           Q(created_at=previous.created_at, id__gt=previous.id))
        qs = qs.filter(archived_at__isnull=archived == "false")
        rows = list(qs[:51])
        return Response({"data": [summary(c) for c in rows[:50]],
                         "next": str(rows[49].pk) if len(rows) > 50 else None})
    data = payload(request, ["title"])
    title = data.get("title", "Saved conversation")
    if not isinstance(title, str) or not title.strip() or len(title) > 100:
        return error("invalid_title", 400)
    return Response({"data": summary(state.create_conversation(request, title.strip()))}, status=201)


@endpoint(["POST"])
def adopt(request):
    payload(request, ["confirm"], ["confirm"])
    if _json(request).get("confirm") is not True:
        return error("explicit_confirmation_required", 400)
    return Response({"data": detail(state.adopt_session(request))})


@endpoint(["GET", "PATCH"])
def retrieve(request, conversation_id):
    if request.method == "GET":
        return Response({"data": detail(state.inspect_conversation(request, conversation_id))})
    data = payload(request, ["title", "version"], ["title", "version"])
    title = data["title"]
    if not isinstance(title, str) or not title.strip() or len(title) > 100:
        return error("invalid_title", 400)
    conversation = state.rename_conversation(request, conversation_id, version(data), title.strip())
    return Response({"data": summary(conversation)})


@endpoint(["GET"])
def history(request, conversation_id):
    conversation = state.get_conversation(request, conversation_id)
    after = request.GET.get("after", "0")
    if not after.isascii() or not after.isdigit() or len(after) > 10:
        return error("invalid_cursor", 400)
    rows = list(conversation.messages.filter(sequence__gt=int(after))
                .values("id", "sequence", "role", "content", "created_at")[:201])
    return Response({"data": rows[:200], "version": conversation.version,
                     "next": rows[199]["sequence"] if len(rows) > 200 else None})


@endpoint(["POST"])
def send(request, conversation_id):
    data = payload(request, ["message", "version", "request_id"], ["message", "version", "request_id"])
    message = data["message"]
    if not isinstance(message, str) or not message.strip() or len(message) > 8000:
        return error("invalid_message", 400)
    conversation, turn = state.send(
        request, conversation_id, version(data), opaque(data, "request_id"), message.strip(),
    )
    return Response({"data": {**detail(conversation), "turn_id": str(turn.id),
                              "answer": turn.reply.content}})


@endpoint(["GET"])
def turn_status(request, conversation_id, request_id):
    conversation, turn = state.inspect_turn(request, conversation_id, request_id)
    # The turn ID doubles as a lease token; never expose it through polling.
    status = turn.status if turn.status in ("running", "succeeded", "failed", "interrupted") else "unknown"
    data = {
        "status": status,
        "created_at": turn.created_at, "finished_at": turn.finished_at,
        "version": conversation.version,
    }
    # Persisted outcomes are unconstrained strings: expose only known safe values
    # for their matching terminal status, never arbitrary stored/provider text.
    safe_outcomes = {
        "failed": ("provider_failed", "turn_failed"),
        "interrupted": ("turn_interrupted", "lease_expired", "owner_interrupted"),
    }
    if turn.outcome in safe_outcomes.get(status, ()):
        data["failure_code"] = turn.outcome
    return Response({"data": data})


@endpoint(["POST"])
def archive(request, conversation_id):
    data = payload(request, ["version"], ["version"])
    return Response({"data": summary(state.set_archived(
        request, conversation_id, version(data), True,
    ))})


@endpoint(["POST"])
def unarchive(request, conversation_id):
    data = payload(request, ["version"], ["version"])
    return Response({"data": summary(state.set_archived(
        request, conversation_id, version(data), False,
    ))})


@endpoint(["POST"])
def interrupt(request, conversation_id):
    data = payload(request, ["version"], ["version"])
    return Response({"data": summary(state.interrupt(request, conversation_id, version(data)))})


@endpoint(["GET"])
def inspect_proposal(request, proposal_id):
    state._owner(request)
    from ..models import FoodProposal
    proposal = FoodProposal.objects.filter(pk=proposal_id, conversation__owner=request.user).first()
    if proposal is None:
        return error("not_found", 404)
    state.inspect_conversation(request, proposal.conversation_id)
    proposal.refresh_from_db()
    return Response({"data": proposal_data(proposal)})


def decision(request, proposal_id, approve):
    data = payload(request, ["conversation_id", "version", "confirm"] if approve else ["conversation_id", "version"],
                   ["conversation_id", "version", "confirm"] if approve else ["conversation_id", "version"])
    if approve and data["confirm"] is not True:
        return error("explicit_confirmation_required", 400)
    conversation, proposal = state.decide(
        request, proposal_id, opaque(data, "conversation_id"), version(data), approve,
    )
    status = 200 if proposal.status == ("executed" if approve else "rejected") else (
        410 if proposal.status == "expired" else 409)
    return Response({"data": proposal_data(proposal), "version": conversation.version}, status=status)


@endpoint(["POST"])
def confirm(request, proposal_id):
    return decision(request, proposal_id, True)


@endpoint(["POST"])
def reject(request, proposal_id):
    return decision(request, proposal_id, False)


@endpoint(["GET"])
def profiles(request):
    return Response({"data": list(AssistantProfile.objects.values(
        "id", "name", "description", "preferred_model", "default_thinking",
    ))})


@endpoint(["GET"])
def tools(request):
    return Response({"data": {"read": sorted(READ_TOOL_NAMES), "write": sorted(FOOD_WRITE_TOOL_NAMES),
                              "permissions": _permissions(request)}})
