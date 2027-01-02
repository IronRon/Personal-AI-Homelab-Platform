"""Opt-in replay for short, exclusively default-database JSON mutations.

Call ``idempotent_db_write(request, operation)`` from a DRF view, after any
resource-specific authorization and before parsing the request body. The
zero-argument operation must perform no external, filesystem, worker dispatch,
session mutation or non-default-database operations. Short default-database
creation of durable job rows is permitted, but not queue operations that dispatch
workers or perform other external work. On-commit callbacks are forbidden except
for exception-contained, robust=True, strictly non-authoritative diagnostics on
the default database; successful operation must not depend on these callbacks.
It must return a DRF Response
and must not catch errors after a partial mutation and return success.
The helper must own the outer database transaction; callers cannot wrap it in
another transaction or disable autocommit. Django TestCase wrappers are exempt
for tests only and do not demonstrate durable commits.
Only JSON requests and JSON responses are accepted. Only relative API Location
and ETag response headers are retained; cookies and other headers are not.
Response bodies are stored verbatim and can reproduce request data; callers
must exclude credentials and other sensitive request content. Records do not
expire: removing them can permit a delayed retry to repeat the operation.
"""
import hashlib
import logging
import re
import sqlite3
from urllib.parse import urlsplit

from django.core.exceptions import PermissionDenied, RequestDataTooBig
from django.db import DatabaseError, IntegrityError, transaction
from django.http import Http404, HttpResponse
from django.http.request import RawPostDataException
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import APIException
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from apps.core.models import APIIdempotencyRecord
from apps.core.owner_auth import access_error, is_owner


KEY_PATTERN = re.compile(r"[A-Za-z0-9._~-]{1,128}\Z")
MAX_BODY_BYTES = 1024 * 1024
SAFE_METHODS = frozenset(("POST", "PUT", "PATCH", "DELETE"))
logger = logging.getLogger(__name__)


def _error(status, code, message, *, retry=False):
    response = Response({"error": {"code": code, "message": message, "fields": {}}}, status=status)
    if retry:
        response["Retry-After"] = "1"
    return response


def _digest(parts):
    digest = hashlib.sha256()
    for part in parts:
        digest.update(len(part).to_bytes(8, "big"))
        digest.update(part)
    return digest.hexdigest()


def _sqlite_contention(exc):
    cause = exc.__cause__
    code = getattr(cause, "sqlite_errorcode", None)
    return isinstance(cause, sqlite3.Error) and isinstance(code, int) and (code & 255) in (
        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
    )


def _headers(response):
    result = {}
    location = response.get("Location")
    if location:
        parsed = urlsplit(location)
        if (len(location) > 2048 or parsed.scheme or parsed.netloc or parsed.query
                or not parsed.path.startswith("/api/v1/") or parsed.fragment):
            raise ValueError("Unsafe response location")
        result["Location"] = location
    etag = response.get("ETag")
    if etag:
        if len(etag) > 256 or not re.fullmatch(r'(?:W/)?"[\x21\x23-\x7e]*"', etag):
            raise ValueError("Unsafe response ETag")
        result["ETag"] = etag
    return result


def _replay(record):
    if record.status_code is None or record.response_body is None:
        return _error(503, "idempotency_unavailable", "The operation is temporarily unavailable.", retry=True)
    result = HttpResponse(record.response_body.encode("utf-8"), status=record.status_code,
                          content_type="application/json")
    for name, value in record.response_headers.items():
        if name in ("Location", "ETag"):
            result[name] = value
    return result


def idempotent_db_write(request, operation):
    def run(request):
        # Verify the same browser session and its CSRF token even if a future
        # caller configures a different DRF permission/authentication class.
        if not request.user.is_authenticated:
            return access_error(401)
        if not is_owner(request.user):
            return access_error(403)
        session_auth = SessionAuthentication().authenticate(request)
        if session_auth is None or session_auth[0].pk != request.user.pk:
            return access_error(401)
        if not request.path_info.startswith("/api/v1/"):
            return _error(400, "invalid_request", "The request was invalid.")
        if request.method not in SAFE_METHODS:
            return _error(405, "method_not_allowed", "This method is not allowed.")
        key = request.headers.get("Idempotency-Key", "")
        if not KEY_PATTERN.fullmatch(key):
            return _error(400, "invalid_idempotency_key", "A valid Idempotency-Key is required.")
        if request._request.content_type != "application/json":
            return _error(415, "unsupported_media_type", "The request content type is not supported.")
        try:
            body = request.body
        except RequestDataTooBig:
            return _error(413, "request_too_large", "The request is too large.")
        except RawPostDataException:
            logger.error("Idempotent database write failed unexpectedly.")
            return _error(500, "operation_failed", "The operation could not be completed.")
        if len(body) > MAX_BODY_BYTES:
            return _error(413, "request_too_large", "The request is too large.")
        fingerprint = _digest([
            request.method.encode("ascii"),
            request.path.encode("utf-8"),
            request.META.get("QUERY_STRING", "").encode("utf-8"),
            request.META.get("CONTENT_TYPE", "").encode("utf-8"),
            request.headers.get("If-Match", "").encode("utf-8"),
            request.headers.get("If-None-Match", "").encode("utf-8"),
            request.headers.get("If-Unmodified-Since", "").encode("utf-8"),
            body,
        ])
        key_digest = hashlib.sha256(key.encode("ascii")).hexdigest()

        try:
            connection = transaction.get_connection(using="default")
            if connection.in_atomic_block:
                # Django wraps TestCase tests in marked atomic blocks. Production
                # transaction nesting must never escape as a successful response.
                if any(not block._from_testcase for block in connection.atomic_blocks):
                    return _error(500, "transaction_not_durable", "The operation could not be completed.")
            elif not connection.get_autocommit():
                return _error(500, "transaction_not_durable", "The operation could not be completed.")
            with transaction.atomic(using="default", durable=True):
                try:
                    with transaction.atomic(using="default"):
                        record = APIIdempotencyRecord.objects.using("default").create(
                            owner_id=request.user.pk, key_digest=key_digest, fingerprint=fingerprint,
                        )
                except IntegrityError:
                    record = APIIdempotencyRecord.objects.using("default").filter(
                        owner_id=request.user.pk, key_digest=key_digest,
                    ).first()
                    if record is None:
                        raise
                    if record.fingerprint != fingerprint:
                        return _error(409, "idempotency_conflict", "This key was used for a different request.")
                    return _replay(record)

                response = operation()
                if not isinstance(response, Response):
                    raise TypeError("Idempotent views must return a DRF Response")
                if not 200 <= response.status_code < 300:
                    transaction.set_rollback(True, using="default")
                    return response
                encoded = JSONRenderer().render(response.data)
                if len(encoded) > MAX_BODY_BYTES:
                    raise ValueError("Idempotent response exceeds the limit")
                record.status_code = response.status_code
                record.response_body = encoded.decode("utf-8")
                record.response_headers = _headers(response)
                record.save(using="default", update_fields=("status_code", "response_body", "response_headers"))
                return _replay(record)
        except IntegrityError:
            logger.warning("Idempotent database write violated a database constraint.")
            return _error(409, "integrity_conflict", "The operation conflicts with existing data.")
        except DatabaseError as exc:
            if _sqlite_contention(exc):
                return _error(409, "idempotency_busy", "The operation is busy; retry the same request.", retry=True)
            logger.error("Idempotent database write failed unexpectedly.")
            return _error(503, "database_unavailable", "The operation is temporarily unavailable.", retry=True)
        except (APIException, Http404, PermissionDenied):
            raise
        except Exception:
            logger.error("Idempotent database write failed unexpectedly.")
            return _error(500, "operation_failed", "The operation could not be completed.")
    return run(request)
