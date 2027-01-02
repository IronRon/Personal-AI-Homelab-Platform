"""Sanitize versioned API errors, including errors raised before view dispatch."""
import json
import logging
import sys

from django.core import signals
from django.core.exceptions import BadRequest, PermissionDenied, SuspiciousOperation
from django.http import Http404, JsonResponse

from apps.core.owner_auth import private_response

from .exceptions import DATABASE_BUSY_MESSAGE, ERRORS, database_error_details

logger = logging.getLogger(__name__)

SAFE_500_CODES = {
    'operation_failed': 'The operation could not be completed.',
    'transaction_not_durable': 'The operation could not be completed.',
}


def is_api(request):
    return request.path_info.startswith('/api/v1/')


class APIErrorLogFilter(logging.Filter):
    def filter(self, record):
        request = getattr(record, 'request', None)
        security = record.name == 'django.security' or record.name.startswith('django.security.')
        status = getattr(record, 'status_code', None)
        request_error = record.name == 'django.request' and (
            (isinstance(status, int) and status >= 500) or record.exc_info
        )
        if request is not None and is_api(request) and (security or request_error):
            record.msg = 'API security request rejected.' if security else 'Unexpected API error.'
            record.args = ()
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
            record.request = None
        return True


def error_response(status, code=None):
    if status == 500 and code in SAFE_500_CODES:
        message = SAFE_500_CODES[code]
    elif status == 409 and code == 'database_busy':
        message = DATABASE_BUSY_MESSAGE
    else:
        code, message = ERRORS[status]
    response = private_response(JsonResponse(
        {'error': {'code': code, 'message': message, 'fields': {}}}, status=status,
    ))
    if status == 503 or code == 'database_busy':
        response['Retry-After'] = '1'
    return response


def safe_500_code(response):
    if response.streaming or response.get('Content-Type', '').split(';', 1)[0].strip().lower() != 'application/json':
        return None
    content = response.content
    if len(content) > 4096:
        return None
    try:
        payload = json.loads(content)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get('error'), dict):
        return None
    code = payload['error'].get('code')
    return code if isinstance(code, str) and code in SAFE_500_CODES else None


def record_api_exception(sender, request, **kwargs):
    if request is not None and is_api(request):
        details = database_error_details(sys.exc_info()[1])
        if details:
            request._api_database_error_details = details


def transfer_closers(original, replacement):
    replacement._resource_closers.extend(original._resource_closers)
    original._resource_closers.clear()
    return replacement


def install_log_filters():
    log_filter = APIErrorLogFilter()
    request_logger = logging.getLogger('django.request')
    if not any(isinstance(item, APIErrorLogFilter) for item in request_logger.filters):
        request_logger.addFilter(log_filter)

    classes = [SuspiciousOperation]
    for cls in classes:
        classes.extend(cls.__subclasses__())
    names = {f'django.security.{cls.__name__}' for cls in classes}
    names.update(name for name in logging.root.manager.loggerDict if name.startswith('django.security.'))
    loggers = [logging.getLogger(name) for name in names]
    for security_logger in loggers:
        if not any(isinstance(item, APIErrorLogFilter) for item in security_logger.filters):
            security_logger.addFilter(log_filter)
    # Handler filters cover future security logger names propagating to the
    # configured Django/root handlers, without changing non-API records.
    for parent in (logging.getLogger('django'), logging.getLogger('django.security'), logging.root, *loggers):
        for handler in parent.handlers:
            if not any(isinstance(item, APIErrorLogFilter) for item in handler.filters):
                handler.addFilter(log_filter)


class APIErrorMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        # Django converts middleware exceptions before outer middleware can
        # inspect the response, and logs their traceback at conversion time.
        install_log_filters()
        signals.got_request_exception.connect(
            record_api_exception, dispatch_uid='core.api.record_database_exception', weak=False,
        )

    def __call__(self, request):
        response = self.get_response(request)
        if not is_api(request):
            return response
        status = response.status_code
        if status == 500:
            logger.error('Unexpected API error.')
            details = getattr(request, '_api_database_error_details', None)
            failure_status, failure_code = details or (500, safe_500_code(response))
            response = transfer_closers(response, error_response(failure_status, failure_code))
            response._has_been_logged = True
        elif status in (400, 403, 404, 405) and not response.get('Content-Type', '').startswith('application/json'):
            original = response
            response = transfer_closers(original, error_response(status))
            for header in ('Allow', 'Retry-After', 'WWW-Authenticate', 'Cache-Control'):
                if header in original:
                    response[header] = original[header]
        return response

    def process_exception(self, request, exception):
        if not is_api(request):
            return None
        if isinstance(exception, Http404):
            return error_response(404)
        if isinstance(exception, PermissionDenied):
            return error_response(403)
        if isinstance(exception, (BadRequest, SuspiciousOperation)):
            return error_response(400)
        logger.error('Unexpected API error.')
        details = database_error_details(exception)
        return error_response(*details) if details else error_response(500)
