import logging
import time
import threading
from contextlib import contextmanager

from django.core.management.base import BaseCommand

from apps.core.diagnostic_retention import (
    diagnostic_retention_interval, request_diagnostic_maintenance,
)
from apps.core.diagnostics import _terminal_warn, diagnostic_terminal
from apps.video_editor.services.jobs import diagnostic_event, recover_interrupted_runs, run_next_job


def _report_maintenance_error():
    # Called only by a daemon thread, never on a job's execution thread.
    try:
        logging.getLogger(__name__).warning('Video diagnostic maintenance scheduling failed.')
    except Exception:
        pass


def _report_maintenance_start_error():
    # A slow or broken logging sink must not block worker polling.
    try:
        threading.Thread(target=_report_maintenance_error,
                         name='video-maintenance-warning', daemon=True).start()
    except Exception:
        # Core's rate-limited warning is also nonblocking and best effort.
        try:
            _terminal_warn()
        except Exception:
            pass


@contextmanager
def _safe_terminal(stream):
    scope = None
    try:
        scope = diagnostic_terminal(stream)
        scope.__enter__()
    except Exception:
        scope = None
    try:
        yield
    finally:
        if scope is not None:
            try:
                scope.__exit__(None, None, None)
            except Exception:
                pass


def _maintenance_timer(stopped):
    """Request bounded Core maintenance off the job thread, never wait for it."""
    try:
        interval = diagnostic_retention_interval()
        if interval is None:
            # Core distinguishes disabled from invalid configuration and emits
            # its own bounded warning for invalid settings.
            if not stopped.is_set():
                request_diagnostic_maintenance()
            return
        due = time.monotonic() + interval
        while not stopped.is_set():
            if stopped.wait(max(0, due - time.monotonic())):
                return
            if stopped.is_set():
                return
            try:
                request_diagnostic_maintenance()
            except Exception:
                # The Core API normally handles and reports its own failures.
                # An unexpected error must not terminate worker execution.
                _report_maintenance_error()
            due = time.monotonic() + interval
    except Exception:
        # Diagnostics are optional even if the scheduler itself fails.
        _report_maintenance_error()


class Command(BaseCommand):
    help = 'Run the local Video Editor background worker.'

    def add_arguments(self, parser):
        parser.add_argument('--poll-interval', type=float, default=2.0)
        parser.add_argument('--once', action='store_true', help='Process at most one queued job and exit.')

    def handle(self, *args, **options):
        interval = max(0.25, options['poll_interval'])
        with _safe_terminal(self.stdout):
            diagnostic_event('worker.started')
            stopped = threading.Event()
            timer = None
            try:
                # A one-shot process cannot safely promise enough lifetime for
                # background retention to finish; it never schedules a tick.
                if not options['once']:
                    try:
                        timer = threading.Thread(target=_maintenance_timer, args=(stopped,),
                                                 name='video-diagnostic-maintenance', daemon=True)
                        timer.start()
                    except Exception:
                        timer = None
                        _report_maintenance_start_error()
                while True:
                    recover_interrupted_runs()
                    processed = run_next_job()
                    if options['once']:
                        break
                    if not processed:
                        time.sleep(interval)
            except KeyboardInterrupt:
                diagnostic_event('worker.completed', fields={'outcome': 'cancelled'})
            except Exception as exc:
                diagnostic_event('worker.failed', exception=exc, severity='ERROR')
                raise
            else:
                diagnostic_event('worker.completed')
            finally:
                stopped.set()
                if timer is not None:
                    try:
                        timer.join(timeout=0.1)
                    except Exception:
                        pass
