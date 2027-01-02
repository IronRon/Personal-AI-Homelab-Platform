"""JSON owner sessions, committed before a successful response is issued."""
import json
import logging
import time

from django.conf import settings
from django.contrib import auth
from django.contrib.sessions.backends.base import CreateError
from django.db import DatabaseError, router, transaction
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.utils.http import http_date
from django.views.decorators.csrf import csrf_exempt, csrf_protect

from apps.core.owner_auth import is_owner, private_response
from apps.core.session_backend import SessionConflict, SessionUnavailable, _sqlite_busy

logger = logging.getLogger(__name__)
MAX_BODY_BYTES = 8192


class SessionAllocationUnavailable(Exception):
    pass


def error(status, code, message, *, retry=False):
    response = private_response(JsonResponse(
        {'error': {'code': code, 'message': message, 'fields': {}}}, status=status,
    ))
    if status == 401:
        response['WWW-Authenticate'] = 'Session'
    if retry:
        response['Retry-After'] = '1'
    return response


def method_error(allowed):
    response = error(405, 'method_not_allowed', 'This method is not allowed.')
    response['Allow'] = allowed
    return response


def unavailable():
    return error(503, 'session_unavailable', 'The session is temporarily unavailable.', retry=True)


def skip_session(request):
    request.session.modified = False
    request.session._skip_response_save = True


def session_failure(request, exc, *, login=False):
    skip_session(request)
    if login and isinstance(exc, SessionUnavailable):
        return error(409, 'session_stale', 'The session expired; clear the session cookie before signing in.')
    if isinstance(exc, (SessionConflict, SessionUnavailable)) or (
        isinstance(exc, DatabaseError) and _sqlite_busy(exc)
    ):
        return error(409, 'session_conflict', 'The session changed; retry the request.', retry=True)
    logger.warning('Owner session operation failed.')
    return unavailable()


def write_cookie(response, session):
    if session.get_expire_at_browser_close():
        max_age = expires = None
    else:
        max_age = session.get_expiry_age()
        expires = http_date(time.time() + max_age)
    response.set_cookie(
        settings.SESSION_COOKIE_NAME, session.session_key, max_age=max_age,
        expires=expires, domain=settings.SESSION_COOKIE_DOMAIN,
        path=settings.SESSION_COOKIE_PATH, secure=settings.SESSION_COOKIE_SECURE or None,
        httponly=settings.SESSION_COOKIE_HTTPONLY or None, samesite=settings.SESSION_COOKIE_SAMESITE,
    )


def ready_connection(request):
    alias = router.db_for_write(request.session.model)
    connection = transaction.get_connection(using=alias)
    if alias != 'default' or connection.in_atomic_block or not connection.get_autocommit():
        return None
    return alias


def guard_existing_session(session):
    original_key = session.session_key
    session.get('_auth_user_id')
    if original_key and session.session_key != original_key:
        raise SessionUnavailable()
    if original_key:
        session.guarded_save()


def bound_session_creation(session):
    # The database backend retries CreateError indefinitely; bound allocation
    # within this request while retaining its normal create/save semantics.
    def create():
        for _ in range(3):
            session._session_key = session._get_new_session_key()
            try:
                session.save(must_create=True)
            except CreateError:
                continue
            session.modified = True
            return
        raise SessionAllocationUnavailable
    session.create = create


def bounded_body(request):
    if request.content_type != 'application/json':
        return None, error(415, 'unsupported_media_type', 'The request content type is not supported.')
    length = request.META.get('CONTENT_LENGTH', '')
    if length:
        try:
            length = int(length)
        except ValueError:
            return None, error(400, 'invalid_request', 'The request was invalid.')
        if length < 0:
            return None, error(400, 'invalid_request', 'The request was invalid.')
        if length > MAX_BODY_BYTES:
            return None, error(413, 'request_too_large', 'The request is too large.')
    body = request.read(MAX_BODY_BYTES + 1)
    if len(body) > MAX_BODY_BYTES:
        return None, error(413, 'request_too_large', 'The request is too large.')
    return body, None


def parse_object(body):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError
            result[key] = value
        return result

    def invalid_constant(value):
        raise ValueError

    try:
        data = json.loads(body, object_pairs_hook=pairs, parse_constant=invalid_constant)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def credentials(body):
    data = parse_object(body)
    if (
        data is None or set(data) != {'username', 'password'}
        or not isinstance(data['username'], str) or not 1 <= len(data['username']) <= 150
        or not isinstance(data['password'], str) or not 1 <= len(data['password']) <= 4096
    ):
        return None
    return data


@csrf_exempt
def csrf(request):
    if request.method != 'GET':
        return method_error('GET')
    # This endpoint commits no session; fail closed if CSRF is session-backed.
    if settings.CSRF_USE_SESSIONS:
        return unavailable()
    return private_response(JsonResponse({'data': {'csrf_token': get_token(request)}}))


@csrf_exempt
def login(request):
    if request.method != 'POST':
        return method_error('POST')
    if settings.CSRF_USE_SESSIONS:
        return unavailable()
    body, failure = bounded_body(request)
    return failure if failure is not None else protected_login(request, body)


@csrf_protect
def protected_login(request, body):
    data = credentials(body)
    if data is None:
        return error(400, 'invalid_request', 'The request was invalid.')
    try:
        user = auth.authenticate(request, username=data['username'], password=data['password'])
        if user is None or not is_owner(user):
            return error(401, 'invalid_credentials', 'Invalid credentials.')
        alias = ready_connection(request)
        if alias is None:
            skip_session(request)
            return unavailable()
        csrf_state = {
            key: (key in request.META, request.META.get(key))
            for key in ('CSRF_COOKIE', 'CSRF_COOKIE_NEEDS_UPDATE')
        }
        try:
            with transaction.atomic(using=alias, durable=True):
                guard_existing_session(request.session)
                previous_key = request.session.session_key
                bound_session_creation(request.session)
                auth.login(request, user)
                if request.session.session_key == previous_key:
                    request.session.cycle_key()
                request.session.guarded_save()
                response = private_response(JsonResponse({'data': {'authenticated': True}}))
                write_cookie(response, request.session)
        except Exception:
            for key, (present, value) in csrf_state.items():
                if present:
                    request.META[key] = value
                else:
                    request.META.pop(key, None)
            raise
        skip_session(request)
        return response
    except (SessionConflict, SessionUnavailable, SessionAllocationUnavailable, DatabaseError) as exc:
        return session_failure(request, exc, login=True)
    except Exception:
        skip_session(request)
        raise


@csrf_exempt
def logout(request):
    if request.method != 'POST':
        return method_error('POST')
    body, failure = bounded_body(request)
    return failure if failure is not None else protected_logout(request, body)


@csrf_protect
def protected_logout(request, body):
    if parse_object(body) != {}:
        return error(400, 'invalid_request', 'The request was invalid.')
    try:
        alias = ready_connection(request)
        if alias is None:
            skip_session(request)
            return unavailable()
        with transaction.atomic(using=alias, durable=True):
            guard_existing_session(request.session)
            auth.logout(request)
            response = private_response(JsonResponse({'data': {'authenticated': False}}))
            response.delete_cookie(
                settings.SESSION_COOKIE_NAME, path=settings.SESSION_COOKIE_PATH,
                domain=settings.SESSION_COOKIE_DOMAIN, samesite=settings.SESSION_COOKIE_SAMESITE,
            )
        skip_session(request)
        return response
    except (SessionConflict, SessionUnavailable, DatabaseError) as exc:
        return session_failure(request, exc)
    except Exception:
        skip_session(request)
        raise
