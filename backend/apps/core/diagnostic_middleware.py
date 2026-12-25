"""Request correlation without collecting request-derived data.

Defer request.started until view resolution so successful Guided status GETs
emit no request events. Other requests keep their started/completed pair;
middleware short-circuits emit the pair at response time. Poll failures also
emit the pair and exceptions are recorded once. Identify polls only by the
resolved route and application callback, never URL strings or headers.

Streaming responses are observed at response creation, not iterator completion;
iterators are neither consumed nor wrapped. Sync/async context is restored even
when a handler escapes. No polling aggregation or retention is performed here.
"""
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
        except Exception as exception:
            self.process_exception(request, exception)
            raise
        finally:
            request_id_context.reset(token)

    async def __acall__(self, request):
        token = request_id_context.set(request_id_context.get())
        try:
            return await super().__acall__(request)
        except Exception as exception:
            self.process_exception(request, exception)
            raise
        finally:
            request_id_context.reset(token)

    def process_request(self, request):
        request._diagnostic_previous = request_id_context.get()
        request_id_context.set(str(uuid.uuid4()))
        request._diagnostic_started = time.monotonic()
        request._diagnostic_start_logged = False
        request._diagnostic_exception_logged = False

    @staticmethod
    def _is_status_poll(request):
        match = getattr(request, 'resolver_match', None)
        callback = getattr(match, 'func', None)
        return (
            request.method == 'GET'
            and getattr(match, 'url_name', None) == 'video_guided_run_status'
            and getattr(callback, '__module__', None) == 'apps.video_editor.views'
            and getattr(callback, '__name__', None) == 'guided_run_status'
        )

    @staticmethod
    def _log_started(request):
        if not getattr(request, '_diagnostic_start_logged', False):
            request._diagnostic_start_logged = True
            log_event('request.started', 'http')

    def process_view(self, request, view_func, view_args, view_kwargs):
        if not self._is_status_poll(request):
            self._log_started(request)

    def process_exception(self, request, exception):
        self._log_started(request)
        if not getattr(request, '_diagnostic_exception_logged', False):
            request._diagnostic_exception_logged = True
            log_event('request.exception', 'http', severity='ERROR', exception=exception)

    def process_response(self, request, response):
        try:
            started = getattr(request, '_diagnostic_started', None)
            if started is not None:
                if (self._is_status_poll(request)
                    and 200 <= response.status_code < 300
                    and not request._diagnostic_exception_logged
                    and not request._diagnostic_start_logged):
                    return response
                self._log_started(request)
                duration = min(int((time.monotonic() - started) * 1000), 86400000)
                severity = ('ERROR' if response.status_code >= 500 else
                            'WARNING' if response.status_code >= 400 else 'INFO')
                log_event('request.completed', 'http', severity=severity, fields={
                    'http_status': response.status_code, 'duration_ms': duration,
                })
        finally:
            if hasattr(request, '_diagnostic_previous'):
                request_id_context.set(request._diagnostic_previous)
        return response
