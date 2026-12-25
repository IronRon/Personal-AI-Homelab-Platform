"""Request correlation without collecting request-derived data."""
import time
import uuid

from django.utils.deprecation import MiddlewareMixin

from .diagnostics import log_event, request_id_context


class DiagnosticMiddleware(MiddlewareMixin):
    def __call__(self, request):
        if self.async_mode:
            return self.__acall__(request)
        token = request_id_context.set(request_id_context.get())
        try:
            return super().__call__(request)
        finally:
            request_id_context.reset(token)

    async def __acall__(self, request):
        token = request_id_context.set(request_id_context.get())
        try:
            return await super().__acall__(request)
        finally:
            request_id_context.reset(token)

    def process_request(self, request):
        request._diagnostic_previous = request_id_context.get()
        request_id_context.set(str(uuid.uuid4()))
        request._diagnostic_started = time.monotonic()
        log_event('request.started', 'http')

    def process_exception(self, request, exception):
        log_event('request.exception', 'http', severity='ERROR', exception=exception)

    def process_response(self, request, response):
        try:
            started = getattr(request, '_diagnostic_started', None)
            if started is not None:
                duration = min(int((time.monotonic() - started) * 1000), 86400000)
                log_event('request.completed', 'http', fields={
                    'http_status': response.status_code, 'duration_ms': duration,
                })
        finally:
            if hasattr(request, '_diagnostic_previous'):
                request_id_context.set(request._diagnostic_previous)
        return response
