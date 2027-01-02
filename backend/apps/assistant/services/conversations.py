"""Owner-scoped persistent state. Inference is always outside a transaction.

Conditional writes fence conversation versions on SQLite as well as row-locking
databases. Food confirmations deliberately require SQLite: its database write
lock also serializes existing manual Food writers, which have no shared row-lock
protocol. Do not lift that restriction without the Food owner's lock contract.
"""
import hashlib
import json
import logging
import time
import uuid
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import DEFAULT_DB_ALIAS, DatabaseError, connection, router, transaction
from django.db.models import F, Max
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from apps.core.owner_auth import is_owner
from apps.core.session_backend import SessionConflict, SessionUnavailable
from apps.food import models as food

from ..models import (
    Conversation, ConversationMessage, ConversationTurn, FoodProposal,
    ProposalEvent, ToolExecution,
)
from .agent import READ_TOOL_NAMES, run_assistant_turn
from .food_write_tools import (
    FoodPreviewConflict, validate_food_write_tool, execute_food_write_tool,
    require_reviewed_food_preview,
)
from .ollama import (
    OllamaConnectionError, OllamaTimeoutError, OllamaHTTPError, OllamaResponseError,
)

PROPOSAL_LIFETIME = timedelta(hours=24)
TURN_LIFETIME = timedelta(minutes=10)
logger = logging.getLogger(__name__)


class StateError(Exception):
    def __init__(self, code, status=409, *, terminal=False):
        self.code, self.status = code, status
        self.terminal = terminal
        super().__init__(code)


def _digest(value):
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, cls=DjangoJSONEncoder, separators=(",", ":"),
        allow_nan=False,
    ).encode()).hexdigest()


def _owner(request):
    # Re-read active identity, not just AuthenticationMiddleware's cached user.
    from django.contrib.auth import get_user_model
    current = get_user_model().objects.filter(pk=request.user.pk).first()
    if current is None or not is_owner(current):
        raise StateError("permission_denied", 403)
    return current


def _session(request):
    from ..views import _permissions, CONFIGURATION_KEY
    if not request.session.session_key:
        raise StateError("session_unavailable")
    fresh = type(request.session)(session_key=request.session.session_key)
    # Loading before guarded_save provides the signed CAS baseline.
    fresh.get(CONFIGURATION_KEY)
    from django.contrib.auth import HASH_SESSION_KEY, SESSION_KEY
    actor = _owner(request)
    if (fresh.session_key != request.session.session_key
            or fresh.get(SESSION_KEY) != str(actor.pk)
            or not constant_time_compare(fresh.get(HASH_SESSION_KEY, ""), actor.get_session_auth_hash())):
        raise SessionUnavailable
    original = request.session
    try:
        request.session = fresh
        if hasattr(request, "_request"):
            request._request.session = fresh
        permissions = _permissions(request)
    finally:
        request.session = original
    return fresh, permissions, fresh.get(CONFIGURATION_KEY)


def _guard_session(request, fresh):
    fresh.guarded_save()
    # Preserve the freshly committed revision for response middleware; never
    # let it replay the stale request snapshot after a persisted mutation.
    request.session = fresh
    fresh.modified = False
    fresh._skip_response_save = True


def _configuration(configuration):
    from ..views import _config_fingerprint
    return _config_fingerprint(configuration)


def _same_database(request):
    models = [Conversation, ConversationMessage, ConversationTurn, FoodProposal,
              ProposalEvent, ToolExecution, request.session.model]
    if any(router.db_for_write(m) != DEFAULT_DB_ALIAS for m in models):
        raise StateError("database_unavailable", 503)


def get_conversation(request, conversation_id):
    _owner(request)
    try:
        return Conversation.objects.get(pk=conversation_id, owner_id=request.user.pk)
    except Conversation.DoesNotExist:
        raise StateError("not_found", 404)


def _lock(request, conversation_id, version=None, *, touch=True):
    _same_database(request)
    qs = Conversation.objects.filter(pk=conversation_id, owner_id=request.user.pk)
    if version is not None:
        qs = qs.filter(version=version)
    # First statement is a write: do not upgrade a SQLite deferred read lock.
    update = {"updated_at": timezone.now()} if touch else {"version": F("version")}
    if not qs.update(**update):
        if not Conversation.objects.filter(pk=conversation_id, owner_id=request.user.pk).exists():
            raise StateError("not_found", 404)
        raise StateError("version_conflict")
    _owner(request)
    return qs.get()


def _append(conversation, role, content):
    seq = (conversation.messages.aggregate(n=Max("sequence"))["n"] or 0) + 1
    return ConversationMessage.objects.create(
        conversation=conversation, sequence=seq, role=role, content=content,
    )


def _event(proposal, kind, actor=None):
    ProposalEvent.objects.create(proposal=proposal, kind=kind, actor=actor)


def _expire(conversation):
    for proposal in conversation.proposals.filter(status="pending", expires_at__lte=timezone.now()):
        proposal.status, proposal.outcome = "expired", "expired"
        proposal.save(update_fields=["status", "outcome"])
        _event(proposal, "expired")


def create_conversation(request, title="Saved conversation"):
    _same_database(request)
    return Conversation.objects.create(owner=_owner(request), title=title)


def inspect_conversation(request, conversation_id):
    with transaction.atomic():
        conversation = _lock(request, conversation_id)
        _interrupt_expired(conversation)
        _expire(conversation)
        return conversation


def rename_conversation(request, conversation_id, version, title):
    """Rename only an idle, non-archived conversation under the state fence."""
    with transaction.atomic():
        conversation = _lock(request, conversation_id, version)
        if conversation.archived_at is not None:
            raise StateError("conversation_archived")
        _interrupt_expired(conversation)
        _expire(conversation)
        if conversation.proposals.filter(status="pending").exists():
            raise StateError("proposal_pending")
        if conversation.lease:
            raise StateError("turn_busy")
        fresh, _, _ = _session(request)
        _guard_session(request, fresh)
        conversation.title = title
        conversation.version += 1
        conversation.save(update_fields=["title", "version", "updated_at"])
        return conversation


def set_archived(request, conversation_id, version, archived):
    """Preserve history and fence lifecycle changes against turns and retries."""
    # Recovery must survive a subsequent stale-version or pending-state error.
    with transaction.atomic(durable=True):
        conversation = _lock(request, conversation_id, touch=False)
        _interrupt_expired(conversation)
        _expire(conversation)
    with transaction.atomic():
        conversation = _lock(request, conversation_id, touch=False)
        if (conversation.archived_at is not None) == archived:
            # A lost response may replay only the latest lifecycle transition,
            # not a transition hidden by intervening cycles or other mutations.
            if version == conversation.version or (
                version == conversation.version - 1
                and conversation.archive_state_version == conversation.version
            ):
                return conversation
            raise StateError("version_conflict")
        if version != conversation.version:
            raise StateError("version_conflict")
        if conversation.lease:
            raise StateError("turn_busy")
        if conversation.proposals.filter(status="pending").exists():
            raise StateError("proposal_pending")
        fresh, _, _ = _session(request)
        _guard_session(request, fresh)
        conversation.archived_at = timezone.now() if archived else None
        conversation.version += 1
        conversation.archive_state_version = conversation.version
        conversation.save(update_fields=[
            "archived_at", "archive_state_version", "version", "updated_at",
        ])
        return conversation


def inspect_turn(request, conversation_id, request_id):
    """Read persisted state by client request ID, recovering expired leases."""
    with transaction.atomic():
        conversation = _lock(request, conversation_id, touch=False)
        _interrupt_expired(conversation)
        turn = conversation.turns.filter(request_id=request_id).first()
        if turn is None:
            raise StateError("not_found", 404)
        return conversation, turn


def _domain_fingerprint(name, arguments):
    """Fingerprint persisted dependencies, not model-provided previews.

    All Food rows are included for destructive edits and reference/price
    selection safety. This conservative local-MVP fence may invalidate a
    proposal after an unrelated Food change; it never approves stale state.
    The digest alone is stored, not a second private Food archive.
    """
    state = {"name": name, "arguments": arguments}
    for model in (food.FoodItem, food.PriceObservation, food.Recipe,
                  food.RecipeIngredient, food.MealPrepBatch, food.BatchIngredient,
                  food.ConsumptionEntry, food.FoodPurchase):
        state[model._meta.label] = list(model.objects.order_by("pk").values())
    return _digest(state)


def _new_proposal(conversation, pending, configuration, actor=None):
    preview = validate_food_write_tool(pending["name"], pending["arguments"])
    proposal = FoodProposal.objects.create(
        conversation=conversation, version=conversation.version,
        name=pending["name"], arguments=pending["arguments"], preview=preview,
        domain_fingerprint=_domain_fingerprint(pending["name"], pending["arguments"]),
        configuration_fingerprint=_configuration(configuration),
        expires_at=timezone.now() + PROPOSAL_LIFETIME,
    )
    _event(proposal, "created", actor)
    return proposal


def adopt_session(request):
    """Explicitly move this session's legacy snapshot once, atomically.

    Never scan other sessions. Keep legacy chat usable until the owner chooses
    adoption; after adoption, later legacy messages are not implicitly copied.
    """
    from ..views import (
        SESSION_MESSAGES_KEY, PENDING_ACTION_SESSION_KEY, ACTIVE_TURN_KEY,
        _config_fingerprint,
    )
    _same_database(request)
    if not request.session.session_key:
        raise StateError("session_unavailable")
    key = salted_hmac("assistant-adoption", request.session.session_key).hexdigest()
    with transaction.atomic():
        # First obtain SQLite's write lock even if no adoption exists yet.
        Conversation.objects.filter(owner_id=request.user.pk).update(updated_at=timezone.now())
        actor = _owner(request)
        existing = Conversation.objects.filter(owner=actor, adoption_key=key).first()
        if existing:
            return existing
        fresh, permissions, configuration = _session(request)
        active = fresh.get(ACTIVE_TURN_KEY)
        if isinstance(active, dict) and active.get("expires", 0) > time.time():
            raise StateError("turn_busy")
        conversation = Conversation.objects.create(owner=actor, adoption_key=key)
        for item in fresh.get(SESSION_MESSAGES_KEY, []):
            if (isinstance(item, dict) and item.get("role") in ("user", "assistant", "boundary")
                    and isinstance(item.get("content"), str)):
                _append(conversation, item["role"], item["content"])
        pending = fresh.get(PENDING_ACTION_SESSION_KEY)
        if pending:
            fingerprint = pending.get("configuration_fingerprint")
            if ((fingerprint and fingerprint != _config_fingerprint(configuration, pending.get("turn_thinking")))
                    or (not fingerprint and configuration is not None)):
                raise StateError("configuration_conflict")
            try:
                proposal = _new_proposal(conversation, pending, configuration, actor)
                # Adoption moves the reviewed snapshot; it is not approval to
                # silently replace missing content from an old proposal.
                proposal.preview = pending.get("preview") or {}
                proposal.save(update_fields=["preview"])
            except (ValueError, TypeError, KeyError, ValidationError):
                raise StateError("invalid_legacy_proposal", 400)
        fresh.pop(SESSION_MESSAGES_KEY, None)
        fresh.pop(PENDING_ACTION_SESSION_KEY, None)
        fresh.pop(ACTIVE_TURN_KEY, None)
        _guard_session(request, fresh)
        return conversation


def _interrupt_expired(conversation):
    if conversation.lease and conversation.lease_expires_at <= timezone.now():
        ConversationTurn.objects.filter(pk=conversation.lease, status="running").update(
            status="interrupted", outcome="lease_expired", finished_at=timezone.now(),
        )
        ToolExecution.objects.filter(turn_id=conversation.lease, status="started").update(
            status="interrupted", outcome="unknown",
        )
        conversation.lease = conversation.lease_expires_at = None
        conversation.save(update_fields=["lease", "lease_expires_at", "updated_at"])


class _TurnAudit:
    def __init__(self, request, conversation_id, token):
        self.request, self.conversation_id, self.token = request, conversation_id, token

    def _fence(self):
        if not Conversation.objects.filter(
            pk=self.conversation_id, owner_id=self.request.user.pk, lease=self.token,
            lease_expires_at__gt=timezone.now(),
            turns__id=self.token, turns__status="running",
        ).update(updated_at=timezone.now()):
            raise StateError("turn_interrupted")

    def start(self, name):
        with transaction.atomic(durable=True):
            self._fence()
            return ToolExecution.objects.create(
                conversation_id=self.conversation_id, turn_id=self.token,
                name=name, status="started", outcome="unknown",
            ).pk

    def finish(self, attempt, status):
        with transaction.atomic(durable=True):
            self._fence()
            if not ToolExecution.objects.filter(
                pk=attempt, turn_id=self.token, status="started",
            ).update(status=status, outcome=""):
                raise StateError("turn_interrupted")


def _release(request, conversation_id, token, outcome):
    from ..views import ACTIVE_TURN_KEY
    # Release only our token. A replacement lease must never be touched.
    with transaction.atomic():
        released = Conversation.objects.filter(
            pk=conversation_id, owner_id=request.user.pk, lease=token,
        ).update(lease=None, lease_expires_at=None)
        if released:
            ConversationTurn.objects.filter(pk=token, status="running").update(
                status="interrupted" if outcome == "turn_interrupted" else "failed",
                outcome=outcome, finished_at=timezone.now(),
            )
            ToolExecution.objects.filter(turn_id=token, status="started").update(
                status="interrupted", outcome="unknown",
            )
    # Failure accounting must survive an expired/conflicting originating session.
    # Session cleanup is separate and can remove only our own active token.
    with transaction.atomic():
        fresh, _, _ = _session(request)
        active = fresh.get(ACTIVE_TURN_KEY)
        if isinstance(active, dict) and active.get("id") == str(token):
            fresh.pop(ACTIVE_TURN_KEY, None)
            _guard_session(request, fresh)


def _failure_is_terminal(conversation_id, token, outcome):
    # Releasing a stale worker can be a no-op; the error alone is not proof.
    return ConversationTurn.objects.filter(
        pk=token, conversation_id=conversation_id, status="failed", outcome=outcome,
    ).exists()


def _validate_result(result, permissions):
    from .food_write_tools import FOOD_WRITE_TOOL_NAMES
    if (not isinstance(result, dict) or not isinstance(result.get("content"), str)
            or not result["content"].strip() or len(result["content"]) > 100000
            or not isinstance(result.get("tools_used"), list)):
        raise ValueError("Malformed turn.")
    pending = result.get("pending_action")
    allowed = set(permissions["read_tools"]) if permissions["read_enabled"] else set()
    if pending:
        if (not isinstance(pending, dict) or pending.get("name") not in FOOD_WRITE_TOOL_NAMES
                or not permissions["write_enabled"]
                or pending["name"] not in permissions["write_tools"]
                or not isinstance(pending.get("arguments"), dict)):
            raise ValueError("Malformed proposal.")
        validate_food_write_tool(pending["name"], pending["arguments"])
        allowed.add(pending["name"])
    if any(not isinstance(name, str) or name not in allowed for name in result["tools_used"]):
        raise ValueError("Malformed tools.")


def send(request, conversation_id, version, request_id, message):
    from ..views import ACTIVE_TURN_KEY, _legacy_model
    token = uuid.uuid4()
    request_fingerprint = _digest({"message": message, "version": version})
    # Recovery commits independently of the retry's subsequent conflict response.
    with transaction.atomic(durable=True):
        conversation = _lock(request, conversation_id)
        _interrupt_expired(conversation)
    with transaction.atomic():
        conversation = _lock(request, conversation_id)
        previous = conversation.turns.filter(request_id=request_id).first()
        if previous:
            if previous.request_fingerprint != request_fingerprint:
                raise StateError("request_conflict")
            if previous.status == "succeeded":
                return conversation, previous
            raise StateError("request_" + previous.status)
        if conversation.version != version:
            raise StateError("version_conflict")
        if conversation.archived_at is not None:
            raise StateError("conversation_archived", terminal=True)
        _expire(conversation)
        if conversation.proposals.filter(status="pending").exists():
            raise StateError("proposal_pending")
        if conversation.lease and conversation.lease_expires_at > timezone.now():
            raise StateError("turn_busy")
        fresh, permissions, configuration = _session(request)
        active = fresh.get(ACTIVE_TURN_KEY)
        if isinstance(active, dict) and active.get("expires", 0) > time.time():
            raise StateError("turn_busy")
        if not configuration and not _legacy_model():
            raise StateError("invalid_model", 400)
        turn = ConversationTurn.objects.create(
            id=token, conversation=conversation, request_id=request_id, version=version,
            request_fingerprint=request_fingerprint,
        )
        conversation.lease = token
        conversation.lease_expires_at = timezone.now() + TURN_LIFETIME
        conversation.save(update_fields=["lease", "lease_expires_at"])
        fresh[ACTIVE_TURN_KEY] = {
            "id": str(token), "expires": conversation.lease_expires_at.timestamp(),
        }
        _guard_session(request, fresh)
        # Full history persists; only allowed conversational roles enter context.
        history = list(conversation.messages.filter(role__in=["user", "assistant"])
                       .order_by("-sequence").values("role", "content")[:40])[::-1]
    try:
        # Respect the session profile thinking preference. Capability discovery
        # is needed only for explicit On/Off, never for CRUD/history.
        think = None
        effective = configuration.get("thinking", "default") if configuration else "legacy"
        if effective in ("on", "off"):
            from .ollama import OllamaService
            choices = OllamaService(model=configuration["model"]).get_thinking_choices()
            if effective not in choices:
                raise ValueError("Unsupported thinking preference.")
            think = choices[effective]
        result = run_assistant_turn(
            message, history=history, permissions=permissions,
            configuration=configuration, think=think,
            legacy_think=settings.OLLAMA_THINK if configuration is None else None,
            audit=_TurnAudit(request, conversation_id, token),
        )
        _validate_result(result, permissions)
    except DatabaseError:
        logger.warning("Assistant turn database operation failed.")
        raise
    except StateError:
        try:
            _release(request, conversation_id, token, "turn_interrupted")
        except (SessionConflict, SessionUnavailable):
            pass
        raise
    except (OllamaConnectionError, OllamaTimeoutError, OllamaHTTPError, OllamaResponseError,
            ValueError, TypeError, ValidationError):
        try:
            _release(request, conversation_id, token, "provider_failed")
        except (SessionConflict, SessionUnavailable):
            pass
        raise StateError("provider_failed", 502, terminal=_failure_is_terminal(
            conversation_id, token, "provider_failed",
        ))
    except Exception:
        logger.warning("Assistant turn failed unexpectedly.")
        try:
            _release(request, conversation_id, token, "turn_failed")
        except (SessionConflict, SessionUnavailable):
            pass
        raise StateError("turn_failed", 502, terminal=_failure_is_terminal(
            conversation_id, token, "turn_failed",
        ))
    try:
        with transaction.atomic():
            conversation = _lock(request, conversation_id, version)
            if conversation.lease != token or conversation.lease_expires_at <= timezone.now():
                raise StateError("turn_interrupted")
            fresh, current_permissions, current_configuration = _session(request)
            active = fresh.get(ACTIVE_TURN_KEY)
            if (not isinstance(active, dict) or active.get("id") != str(token)
                    or current_permissions != permissions
                    or _configuration(current_configuration) != _configuration(configuration)):
                raise StateError("turn_interrupted")
            fresh.pop(ACTIVE_TURN_KEY, None)
            _guard_session(request, fresh)
            _append(conversation, "user", message)
            reply = _append(conversation, "assistant", result["content"])
            conversation.version += 1
            conversation.lease = conversation.lease_expires_at = None
            conversation.save(update_fields=["version", "lease", "lease_expires_at", "updated_at"])
            if result.get("pending_action"):
                proposal = _new_proposal(conversation, result["pending_action"], configuration)
                if not ToolExecution.objects.filter(
                    pk=result.get("proposal_audit_id"), turn_id=token,
                    name=proposal.name, status="started",
                ).update(proposal=proposal, status="proposed", outcome=""):
                    raise StateError("turn_interrupted")
            turn.reply, turn.status, turn.finished_at = reply, "succeeded", timezone.now()
            turn.save(update_fields=["reply", "status", "finished_at"])
            return conversation, turn
    except DatabaseError:
        logger.warning("Assistant turn commit failed.")
        raise
    except (StateError, SessionConflict, SessionUnavailable, ValueError, TypeError, ValidationError):
        try:
            _release(request, conversation_id, token, "turn_interrupted")
        except (SessionConflict, SessionUnavailable):
            pass
        raise StateError("turn_interrupted")


def interrupt(request, conversation_id, version):
    """Fence a stopped/reset turn without deleting any saved history."""
    with transaction.atomic():
        conversation = _lock(request, conversation_id, version)
        if conversation.archived_at is not None:
            raise StateError("conversation_archived")
        from ..views import ACTIVE_TURN_KEY
        fresh, _, _ = _session(request)
        active = fresh.get(ACTIVE_TURN_KEY)
        if isinstance(active, dict) and active.get("id") == str(conversation.lease):
            fresh.pop(ACTIVE_TURN_KEY, None)
        _guard_session(request, fresh)
        if conversation.lease:
            ConversationTurn.objects.filter(pk=conversation.lease, status="running").update(
                status="interrupted", outcome="owner_interrupted", finished_at=timezone.now(),
            )
            ToolExecution.objects.filter(turn_id=conversation.lease, status="started").update(
                status="interrupted", outcome="unknown",
            )
        conversation.lease = conversation.lease_expires_at = None
        conversation.version += 1
        conversation.save(update_fields=["lease", "lease_expires_at", "version"])
        return conversation


def decide(request, proposal_id, conversation_id, version, approve):
    """Lock -> owner/session/version/expiry/state -> approval -> Food -> terminal.

    The inner savepoint rolls back Food changes on validation failure. Approval
    and a truthful failed terminal outcome are then committed in the outer
    transaction. A lost response can only replay the saved terminal result.
    """
    with transaction.atomic():
        conversation = _lock(request, conversation_id)
        try:
            proposal = conversation.proposals.get(pk=proposal_id)
        except FoodProposal.DoesNotExist:
            raise StateError("not_found", 404)
        _expire(conversation)
        proposal.refresh_from_db()
        # Terminal duplicate approval is read-only and never calls a Food tool.
        if proposal.status != "pending":
            return conversation, proposal
        if version != conversation.version or (approve and proposal.version != version):
            raise StateError("version_conflict")
        fresh, permissions, configuration = _session(request)
        _guard_session(request, fresh)
        actor = _owner(request)
        if not approve:
            proposal.status, proposal.outcome = "rejected", "owner_rejected"
            _event(proposal, "rejected", actor)
        else:
            if not permissions["write_enabled"] or proposal.name not in permissions["write_tools"]:
                raise StateError("write_disabled", 403)
            if proposal.configuration_fingerprint != _configuration(configuration):
                raise StateError("configuration_conflict")
            if (connection.vendor != "sqlite" or any(router.db_for_write(m) != DEFAULT_DB_ALIAS for m in (
                    food.FoodItem, food.PriceObservation, food.Recipe, food.RecipeIngredient,
                    food.MealPrepBatch, food.BatchIngredient, food.ConsumptionEntry, food.FoodPurchase))):
                raise StateError("food_atomicity_unavailable", 503)
            try:
                require_reviewed_food_preview(proposal.name, proposal.arguments, proposal.preview)
            except FoodPreviewConflict:
                raise StateError("reviewed_preview_conflict_cancel_and_regenerate")
            except (ValueError, TypeError, ValidationError, food.FoodItem.DoesNotExist,
                    food.Recipe.DoesNotExist, food.MealPrepBatch.DoesNotExist):
                # Keep existing terminal domain-validation failure accounting.
                pass
            _event(proposal, "approved", actor)
            try:
                with transaction.atomic():
                    if proposal.domain_fingerprint != _domain_fingerprint(proposal.name, proposal.arguments):
                        raise ValueError("Stale Food state.")
                    validate_food_write_tool(proposal.name, proposal.arguments)
                    result = execute_food_write_tool(proposal.name, proposal.arguments)
                    # Only known safe result fields survive into persistence/API.
                    proposal.result = {k: v for k, v in result.items() if k in (
                        "created", "updated", "deleted", "id", "name", "food",
                        "quantity", "unit", "ingredient_count", "yield_quantity", "yield_unit",
                    )}
                    proposal.status, proposal.outcome = "executed", "succeeded"
            except (ValueError, TypeError, ValidationError, food.FoodItem.DoesNotExist,
                    food.Recipe.DoesNotExist, food.MealPrepBatch.DoesNotExist):
                proposal.result = {}
                proposal.status, proposal.outcome = "failed", "food_state_changed"
            except DatabaseError:
                logger.warning("Assistant Food confirmation database operation failed.")
                raise
            except Exception:
                logger.warning("Assistant Food confirmation failed unexpectedly.")
                proposal.result = {}
                proposal.status, proposal.outcome = "failed", "execution_failed"
            _event(proposal, "succeeded" if proposal.status == "executed" else "failed", actor)
            ToolExecution.objects.create(
                conversation=conversation, proposal=proposal, name=proposal.name,
                status="succeeded" if proposal.status == "executed" else "failed",
                outcome=proposal.outcome,
            )
        proposal.save(update_fields=["status", "outcome", "result"])
        conversation.version += 1
        conversation.save(update_fields=["version", "updated_at"])
        _append(conversation, "assistant", {
            "executed": "Confirmed Food change completed.",
            "failed": "Food change failed; nothing was applied. Prepare a new proposal.",
            "rejected": "Food proposal rejected; nothing was applied.",
        }[proposal.status])
        return conversation, proposal
