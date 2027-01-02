import logging

from django.db import DatabaseError, IntegrityError
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import exception_handler, set_rollback

from apps.core.session_backend import SessionConflict, SessionUnavailable, _sqlite_busy

logger = logging.getLogger(__name__)

ERRORS = {
    400: ('invalid_request', 'The request was invalid.'),
    401: ('not_authenticated', 'Authentication is required.'),
    403: ('permission_denied', 'Permission denied.'),
    404: ('not_found', 'The requested resource was not found.'),
    405: ('method_not_allowed', 'This method is not allowed.'),
    406: ('not_acceptable', 'The requested response format is not supported.'),
    409: ('state_conflict', 'The operation conflicts with existing data.'),
    415: ('unsupported_media_type', 'The request content type is not supported.'),
    429: ('throttled', 'Too many requests.'),
    500: ('internal_error', 'The request could not be completed.'),
    503: ('database_unavailable', 'The operation is temporarily unavailable.'),
}


def database_error_details(exc):
    if not isinstance(exc, DatabaseError):
        return None
    if isinstance(exc, IntegrityError):
        return 409, 'state_conflict'
    if _sqlite_busy(exc):
        return 409, 'database_busy'
    return 503, 'database_unavailable'


DATABASE_BUSY_MESSAGE = 'The database is busy; retry the request.'


def skip_session_save(request):
    for source in (request, getattr(request, '_request', None)):
        session = getattr(source, 'session', None)
        if session is not None:
            session.modified = False
            session._skip_response_save = True


def api_exception_handler(exc, context):
    response = exception_handler(exc, context)
    if response is None:
        request = context.get('request')
        if request is not None and request.path_info.startswith('/api/v1/'):
            if isinstance(exc, (SessionConflict, SessionUnavailable)):
                set_rollback()
                skip_session_save(request)
                if isinstance(exc, SessionConflict):
                    code, message, status = 'state_conflict', 'State conflict.', 409
                else:
                    code, message, status = 'session_unavailable', 'Session unavailable.', 401
                result = Response({'error': {'code': code, 'message': message, 'fields': {}}}, status=status)
                if status == 401:
                    result['WWW-Authenticate'] = 'Session'
                return result
            logger.error('Unexpected API error.')
            set_rollback()
            if isinstance(exc, DatabaseError):
                skip_session_save(request)
            details = database_error_details(exc)
            status, code = details or (500, 'internal_error')
            message = DATABASE_BUSY_MESSAGE if code == 'database_busy' else ERRORS[status][1]
            result = Response({'error': {'code': code, 'message': message, 'fields': {}}}, status=status)
            if status == 503 or code == 'database_busy':
                result['Retry-After'] = '1'
            return result
        return None

    code, message = ERRORS.get(
        response.status_code, ('request_failed', 'The request could not be completed.'),
    )
    fields = {}
    if isinstance(exc, ValidationError):
        code = 'validation_error'
        fields = response.data if isinstance(response.data, dict) else {'non_field_errors': response.data}
    response.data = {'error': {'code': code, 'message': message, 'fields': fields}}
    return response
