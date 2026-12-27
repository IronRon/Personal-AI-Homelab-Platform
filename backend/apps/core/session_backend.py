"""Database sessions with guarded Assistant updates and compatible response saves."""

import copy
import logging
import re
import sqlite3
import time
import uuid

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.sessions.backends.base import CreateError
from django.contrib.sessions.backends.db import SessionStore as DatabaseSessionStore
from django.contrib.sessions.middleware import SessionMiddleware as DjangoSessionMiddleware
from django.db import IntegrityError, OperationalError, router, transaction
from django.http import JsonResponse
from django.utils import timezone
from django.utils.cache import patch_cache_control, patch_vary_headers


REVISION_KEY = "_homelab_session_revision"
NOTICE_COOKIE = "homelab_session_notice"
NOTICE_TEXT = (
    "Some session changes were not saved. Other changes may have completed; "
    "check the result before trying again."
)
NOTICE_HTML = (
    '<div role="alert" class="warning" style="margin:1rem">'
    + NOTICE_TEXT + "</div>"
)
logger = logging.getLogger(__name__)
PROTECTED_KEYS = frozenset({
    REVISION_KEY,
    "assistant_chat_messages",
    "assistant_permissions",
    "assistant_pending_food_action",
    "assistant_active_turn",
    "assistant_configuration",
})


class SessionConflict(Exception):
    """A guarded update was based on an out-of-date session."""


class SessionUnavailable(Exception):
    """The loaded session expired or was removed."""

    def __init__(self, reason="expired-or-rotated"):
        self.reason = reason
        super().__init__(reason)


def _sqlite_busy(error):
    cause = error.__cause__
    code = getattr(cause, "sqlite_errorcode", None)
    return code is not None and (code & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


class SessionStore(DatabaseSessionStore):
    """Use the stored signed payload as the compare-and-swap baseline."""

    def __init__(self, session_key=None):
        super().__init__(session_key)
        self._baseline_raw = None
        self._baseline_data = {}

    def load(self):
        row = self._get_session_from_db()
        self._baseline_raw = row.session_data if row else None
        data = self.decode(row.session_data) if row else {}
        self._baseline_data = copy.deepcopy(data)
        return data

    async def aload(self):
        return await sync_to_async(self.load, thread_sensitive=True)()

    def clear(self):
        self._get_session()
        super().clear()

    def _record(self, data, raw):
        self._session_cache = data
        self._baseline_data = copy.deepcopy(data)
        self._baseline_raw = raw

    def _write(self, data, expected, using):
        data = copy.deepcopy(data)
        data[REVISION_KEY] = uuid.uuid4().hex
        raw = self.encode(data)
        previous = self._session_cache
        self._session_cache = data
        try:
            expiry = self.get_expiry_date()
        finally:
            self._session_cache = previous
        count = self.model.objects.using(using).filter(
            session_key=self.session_key, session_data=expected,
            expire_date__gt=timezone.now(),
        ).update(session_data=raw, expire_date=expiry)
        if count:
            self._record(data, raw)
        return bool(count)

    def guarded_save(self):
        """Persist current state exactly once, or raise without replaying it."""
        data = self._get_session()
        if self.session_key is None:
            self.create()
            return
        if self._baseline_raw is None:
            raise SessionUnavailable
        using = router.db_for_write(self.model)
        try:
            if not self._write(data, self._baseline_raw, using):
                raise SessionConflict
        except OperationalError as exc:
            if _sqlite_busy(exc):
                raise SessionConflict from exc
            raise
        self.modified = True

    def save(self, must_create=False):
        if self.session_key is None:
            return self.create()
        data = self._get_session(no_load=must_create)
        using = router.db_for_write(self.model)
        if must_create:
            data = copy.deepcopy(data)
            data[REVISION_KEY] = uuid.uuid4().hex
            raw = self.encode(data)
            try:
                with transaction.atomic(using=using):
                    self.model.objects.using(using).create(
                        session_key=self.session_key, session_data=raw,
                        expire_date=self.get_expiry_date(),
                    )
            except IntegrityError as exc:
                raise CreateError from exc
            self._record(data, raw)
            return

        if self._baseline_raw is None:
            raise SessionUnavailable
        if any(data.get(k) != self._baseline_data.get(k) or
               (k in data) != (k in self._baseline_data) for k in PROTECTED_KEYS):
            try:
                if not self._write(data, self._baseline_raw, using):
                    raise SessionConflict
            except OperationalError as exc:
                if _sqlite_busy(exc):
                    raise SessionConflict from exc
                raise
            return

        # Reapply only this request's non-Assistant changes, not its stale
        # snapshot. This retains the normal last-writer behavior for those keys.
        sentinel = object()
        changes = {
            k: copy.deepcopy(data[k]) if k in data else sentinel
            for k in data.keys() | self._baseline_data.keys()
            if k not in PROTECTED_KEYS and (
                data.get(k, sentinel) != self._baseline_data.get(k, sentinel)
            )
        }
        for attempt in range(10):
            try:
                row = self.model.objects.using(using).filter(
                    session_key=self.session_key, expire_date__gt=timezone.now()
                ).first()
                if row is None:
                    raise SessionUnavailable
                latest = self.decode(row.session_data)
                for key, value in changes.items():
                    if value is sentinel:
                        latest.pop(key, None)
                    else:
                        latest[key] = value
                if self._write(latest, row.session_data, using):
                    return
            except OperationalError as exc:
                if not _sqlite_busy(exc):
                    raise
            time.sleep(0.01 * (attempt + 1))
        raise SessionUnavailable("concurrent-update")

    async def asave(self, must_create=False):
        return await sync_to_async(self.save, thread_sensitive=True)(must_create)

    def cycle_key(self):
        self._get_session()
        old_key = self.session_key
        using = router.db_for_write(self.model)
        with transaction.atomic(using=using):
            if old_key is not None:
                # The conditional write obtains the database write lock before
                # moving the snapshot, including on SQLite.
                self.guarded_save()
            self.create()
            if old_key:
                self.model.objects.using(using).filter(session_key=old_key).delete()
        self.modified = True

    async def acycle_key(self):
        return await sync_to_async(self.cycle_key, thread_sensitive=True)()


class SessionMiddleware(DjangoSessionMiddleware):
    """Do not replace a rotated cookie after an unrelated committed action."""

    def _notify(self, request, response, discarded=None):
        pending = request.COOKIES.get(NOTICE_COOKIE) == "1"
        if not discarded and not pending:
            return response
        if discarded:
            logger.warning("A session update was discarded.")
            response["X-Session-Update-Discarded"] = discarded
        else:
            response["X-Session-Update-Discarded"] = "previous-update"
        response["X-Session-Update-Warning"] = NOTICE_TEXT
        patch_vary_headers(response, ("Cookie",))
        patch_cache_control(response, private=True, no_store=True)

        content_type = response.get("Content-Type", "").split(";", 1)[0].lower()
        is_page = (
            content_type == "text/html" and not response.streaming
            and not response.get("Content-Encoding")
            and not 300 <= response.status_code < 400
            and response.status_code not in (204, 205)
        )
        if is_page:
            try:
                content = response.content.decode(response.charset)
            except (UnicodeError, LookupError):
                is_page = False
        if is_page:
            body = re.search(r"<body\b[^>]*>", content, re.IGNORECASE)
            offset = body.end() if body else 0
            response.content = (content[:offset] + NOTICE_HTML + content[offset:]).encode(response.charset)
            if "Content-Length" in response:
                response["Content-Length"] = str(len(response.content))
            if pending:
                response.delete_cookie(
                    NOTICE_COOKIE, path="/", samesite=settings.SESSION_COOKIE_SAMESITE
                )
        elif discarded:
            # A separate, non-sensitive marker survives redirects without ever
            # reissuing the expired/rotated authentication session cookie.
            response.set_cookie(
                NOTICE_COOKIE, "1", max_age=300, path="/",
                secure=settings.SESSION_COOKIE_SECURE or None, httponly=True,
                samesite=settings.SESSION_COOKIE_SAMESITE,
            )
        return response

    def process_response(self, request, response):
        if getattr(getattr(request, "session", None), "_skip_response_save", False):
            patch_vary_headers(response, ("Cookie",))
            return self._notify(request, response)
        try:
            response = super().process_response(request, response)
        except SessionUnavailable as exc:
            return self._notify(request, response, discarded=exc.reason)
        except SessionConflict:
            conflict = JsonResponse(
                {"error": "The session changed. Refresh and try again."}, status=409
            )
            patch_vary_headers(conflict, ("Cookie",))
            return self._notify(request, conflict)
        return self._notify(request, response)

    def process_exception(self, request, exception):
        if isinstance(exception, (SessionConflict, SessionUnavailable)):
            request.session._skip_response_save = True
            response = JsonResponse(
                {"error": "The session changed. Refresh and try again."}, status=409
            )
            patch_vary_headers(response, ("Cookie",))
            return response
