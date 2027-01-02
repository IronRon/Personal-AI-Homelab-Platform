"""One fixed, Windows-only shutdown action; not a general command interface.

An OS schedule and a database commit cannot be atomic. A committed reservation
therefore precedes invocation, and pending/unknown/failed rows NEVER relaunch.
A killed request may remain pending indefinitely; it requires operator review,
not deletion or an automatic retry. Accepted means scheduled, not completed.
This also applies when SQLite contention prevents the post-launch state write.
Recovery is owner inspection of the UUID status and the host's actual schedule,
not assuming a pending row means no shutdown was scheduled. Retain the row;
only a separate, deliberate confirmation with a new key is a new operation.
"""
import ctypes
import hashlib
import ntpath
import re
import subprocess
import sys

from django.db import DatabaseError, IntegrityError, transaction
from django.utils import timezone
from django.views.decorators.cache import never_cache
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.response import Response

from apps.core.models import SystemShutdownRequest

from .idempotency import KEY_PATTERN
from .permissions import IsOwner
from .session_views import bounded_body, parse_object

State = SystemShutdownRequest.State


class ShutdownSessionAuthentication(SessionAuthentication):
    def enforce_csrf(self, request):
        # DRF Request.POST parses JSON, including invalid/oversized bodies,
        # before the view's bounded reader. Django HttpRequest.POST does not
        # parse application/json. Keep the same Django CSRF/origin checks.
        super().enforce_csrf(request._request)


def _error(status, code, message):
    return Response({"error": {"code": code, "message": message, "fields": {}}}, status=status)


def _representation(record, *, state=None):
    state = state or record.state
    messages = {
        State.PENDING: "Outcome unresolved. This request will not launch again.",
        State.UNKNOWN: "Outcome unknown. This request will not launch again.",
        State.FAILED: "The shutdown request failed. This request will not launch again.",
        State.ACCEPTED: "The OS accepted a shutdown schedule; shutdown completion is not confirmed.",
    }
    return {"id": str(record.pk), "state": state, "message": messages[state]}


def _operation_response(record, *, state=None, unresolved=False):
    state = state or record.state
    response = Response(
        {"data": _representation(record, state=state)},
        status=503 if unresolved or state == State.FAILED else 202 if state == State.ACCEPTED else 409,
    )
    response["Location"] = f"/api/v1/system/shutdown/{record.pk}/"
    return response


def _windows_system_directory():
    # GetSystemDirectoryW is authoritative, unlike SystemRoot from an inherited
    # environment or PATH. kernel32 is a Windows KnownDLL, not a client path.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    get_directory = kernel.GetSystemDirectoryW
    get_directory.argtypes = (ctypes.c_wchar_p, ctypes.c_uint)
    get_directory.restype = ctypes.c_uint
    buffer = ctypes.create_unicode_buffer(32768)
    length = get_directory(buffer, len(buffer))
    if not 0 < length < len(buffer):
        raise ValueError("System directory unavailable")
    directory = buffer.value
    drive, tail = ntpath.splitdrive(directory)
    if not re.fullmatch(r"[A-Za-z]:", drive) or not tail.startswith("\\"):
        raise ValueError("System directory unavailable")
    return directory


def _run_shutdown():
    """Return only a safe state, never process output or exception details."""
    if sys.platform != "win32":
        return State.FAILED
    try:
        command = [
            ntpath.join(_windows_system_directory(), "shutdown.exe"),
            "/s", "/t", "60", "/c", "Homelab owner requested shutdown.",
        ]
    except Exception:
        # No launch was attempted.
        return State.FAILED
    try:
        result = subprocess.run(
            command, shell=False, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            check=False,
        )
        return State.ACCEPTED if result.returncode == 0 else State.FAILED
    except (FileNotFoundError, PermissionError):
        return State.FAILED
    except Exception:
        # Includes timeout and uncertain errors after possible process creation.
        # Killing shutdown.exe after timeout would not undo an accepted schedule.
        return State.UNKNOWN


class InvalidConfirmation(Exception):
    pass


class KeyConflict(Exception):
    pass


class UnsupportedPlatform(Exception):
    pass


def _reserve(owner_id, key_digest, fingerprint, confirmed, supported):
    connection = transaction.get_connection("default")
    if connection.in_atomic_block or not connection.get_autocommit():
        raise DatabaseError("Reservation requires its own durable transaction")
    with transaction.atomic(using="default", durable=True):
        if confirmed and supported:
            try:
                with transaction.atomic(using="default"):
                    record = SystemShutdownRequest.objects.using("default").create(
                        owner_id=owner_id, key_digest=key_digest, fingerprint=fingerprint,
                    )
                return record, True
            except IntegrityError:
                # A DB unique constraint, not a process-local lock, arbitrates.
                record = SystemShutdownRequest.objects.using("default").get(
                    owner_id=owner_id, key_digest=key_digest,
                )
        else:
            record = SystemShutdownRequest.objects.using("default").filter(
                owner_id=owner_id, key_digest=key_digest,
            ).first()
            if record is None:
                if not confirmed:
                    raise InvalidConfirmation
                raise UnsupportedPlatform
        if record.fingerprint != fingerprint:
            raise KeyConflict
        return record, False


def _finish(record, state):
    changed = SystemShutdownRequest.objects.using("default").filter(
        pk=record.pk, state=State.PENDING,
    ).update(state=state, updated_at=timezone.now())
    if changed != 1:
        raise DatabaseError("Outcome not recorded")
    record.state = state


@never_cache
@api_view(["POST"])
@authentication_classes([ShutdownSessionAuthentication])
@permission_classes([IsOwner])
def shutdown(request):
    if request.META.get("QUERY_STRING"):
        return _error(400, "invalid_request", "Query parameters are not accepted.")
    key = request.headers.get("Idempotency-Key", "")
    if not KEY_PATTERN.fullmatch(key):
        return _error(400, "invalid_idempotency_key", "A valid Idempotency-Key is required.")
    body, failure = bounded_body(request._request)
    if failure is not None:
        return failure
    data = parse_object(body)
    confirmed = data == {"confirm": "SHUTDOWN"}
    key_digest = hashlib.sha256(key.encode("ascii")).hexdigest()
    fingerprint = hashlib.sha256(body).hexdigest()
    try:
        record, created = _reserve(
            request.user.pk, key_digest, fingerprint, confirmed, sys.platform == "win32",
        )
    except UnsupportedPlatform:
        return _error(503, "shutdown_unsupported", "Shutdown control is available only on Windows.")
    except InvalidConfirmation:
        return _error(400, "invalid_confirmation", 'Exactly {"confirm":"SHUTDOWN"} is required.')
    except KeyConflict:
        return _error(409, "idempotency_conflict", "This key was used for a different request.")
    except DatabaseError:
        return _error(503, "shutdown_unavailable", "The request could not be reserved; no launch was attempted.")
    if not created:
        return _operation_response(record)

    # This line is reachable ONLY after the reservation transaction commits.
    state = _run_shutdown()
    try:
        _finish(record, state)
    except DatabaseError:
        # Even success cannot be reported as accepted without a durable outcome.
        # The original reservation still prevents this key from launching again.
        return _operation_response(record, state=State.UNKNOWN, unresolved=True)
    return _operation_response(record)


@never_cache
@api_view(["GET"])
@authentication_classes([SessionAuthentication])
@permission_classes([IsOwner])
def shutdown_status(request, request_uuid):
    try:
        record = SystemShutdownRequest.objects.using("default").filter(
            pk=request_uuid, owner_id=request.user.pk,
        ).first()
    except DatabaseError:
        return _error(503, "shutdown_unavailable", "The request state is temporarily unavailable.")
    if record is None:
        return _error(404, "not_found", "The requested resource was not found.")
    return Response({"data": _representation(record)})
