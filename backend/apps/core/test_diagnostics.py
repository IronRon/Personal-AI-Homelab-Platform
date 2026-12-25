import asyncio
import contextlib
import datetime as dt
import io
import json
import logging
import multiprocessing
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
import uuid
from unittest import mock

from asgiref.sync import async_to_sync
from django.conf import settings
from django.http import HttpResponse, StreamingHttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import resolve

from . import diagnostics as d
from .diagnostic_middleware import DiagnosticMiddleware


def _process_writer(directory, start, count, queue):
    # Spawned processes must not read the developer's dotenv file.
    import dotenv
    dotenv.load_dotenv = lambda *args, **kwargs: False
    settings.DIAGNOSTICS_DIR = directory
    settings.DIAGNOSTICS_MAX_BYTES = 4096
    settings.DIAGNOSTICS_BACKUP_COUNT = 20
    settings.DIAGNOSTICS_LOCK_WAIT_MS = 2000
    start.wait(15)
    failures = 0
    for index in range(count):
        if not d.log_event('job.completed', 'worker', job_id=os.getpid(),
                           fields={'attempt': index}):
            failures += 1
    queue.put((os.getpid(), failures))


def _hold_lock(directory, ready, release):
    with d._Locked(Path(directory), 2000, True):
        ready.set()
        release.wait(10)


class DiagnosticTests(SimpleTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name) / 'diagnostics'
        self.override = override_settings(
            DIAGNOSTICS_DIR=self.directory, DIAGNOSTICS_MAX_BYTES=4096,
            DIAGNOSTICS_BACKUP_COUNT=5, DIAGNOSTICS_LOCK_WAIT_MS=250,
        )
        self.override.enable()
        self.addCleanup(self.override.disable)
        d.request_id_context.set(None)
        d._warning_time = 0
        d._terminal_warning_time = None

    def test_lazy_and_persistent_structured_output(self):
        self.assertEqual(d.read_events()['events'], [])
        self.assertFalse(self.directory.exists())
        self.directory.mkdir()
        self.assertFalse(d.read_events()['unavailable'])
        self.assertFalse((self.directory / '.events.lock').exists())
        self.assertTrue(d.log_event('job.started', 'worker', project_id=7,
                                    fields={'status': 'running', 'attempt': 2}))
        row = d.read_events()['events'][0]
        self.assertEqual(row['project_id'], 7)
        self.assertEqual(row['fields'], {'status': 'running', 'attempt': 2})
        self.assertEqual(dt.datetime.fromisoformat(row['timestamp']).utcoffset(),
                         dt.timedelta(0))
        self.assertEqual(json.loads((self.directory / d._NAME).read_text()), row)
        if os.name != 'nt':
            self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)
            self.assertEqual((self.directory / d._NAME).stat().st_mode & 0o777, 0o600)
            self.assertEqual((self.directory / '.events.lock').stat().st_mode & 0o777, 0o600)

    def test_bootstrap_read_rechecks_active_rotation_under_writer_lock(self):
        self.directory.mkdir()
        ready, release = threading.Event(), threading.Event()
        stage = self.directory / '.rotation-active'
        errors = []

        def writer():
            try:
                with d._Locked(self.directory, 2000, True):
                    (self.directory / d._NAME).touch()
                    stage.mkdir()
                    ready.set()
                    if not release.wait(5):
                        raise AssertionError('reader did not release writer')
                    stage.rmdir()
            except Exception as exc:
                errors.append(exc)
                ready.set()

        worker = threading.Thread(target=writer)
        check = d._check_staging
        scans = []

        def interleaved(directory):
            scans.append(d._thread_lock.locked())
            if len(scans) == 1:
                worker.start()
                self.assertTrue(ready.wait(5))
                self.assertFalse(errors)
                try:
                    return check(directory)
                finally:
                    release.set()
            return check(directory)

        try:
            with mock.patch.object(d, '_check_staging', side_effect=interleaved), \
                 contextlib.redirect_stderr(io.StringIO()) as stderr:
                result = d.read_events()
            self.assertEqual(result, {'events': [], 'next_offset': None,
                                      'truncated': False, 'unavailable': False})
            self.assertEqual(stderr.getvalue(), '')
            self.assertEqual(scans, [False, True])
        finally:
            release.set()
            if worker.ident is not None:
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertFalse(errors)

    def test_bootstrap_clean_scan_rechecks_new_writer(self):
        self.directory.mkdir()
        check = d._check_staging
        scans = 0
        row = d._event('job.started', 'worker', {'job_id': 9}, 'INFO', None, None)

        def interleaved(directory):
            nonlocal scans
            scans += 1
            check(directory)
            if scans == 1:
                with d._Locked(directory, 2000, True):
                    (directory / d._NAME).write_text(json.dumps(row) + '\n')

        with mock.patch.object(d, '_check_staging', side_effect=interleaved):
            result = d.read_events()
        self.assertEqual([event['job_id'] for event in result['events']], [9])
        self.assertFalse(result['unavailable'])
        self.assertEqual(scans, 2)

    def test_rejects_bad_names_and_ids_and_omits_unknown_fields(self):
        self.assertFalse(d.log_event('secret', 'worker'))
        self.assertFalse(d.log_event('job.started', 'token'))
        self.assertFalse(d.log_event('job.started', 'worker', job_id='secret-token'))
        self.assertFalse(d.log_event('job.started', 'worker', request_id='header-token'))
        self.assertTrue(d.log_event('job.started', 'worker', fields={
            'prompt': 'token123', 'status': 'token123', 'phase': '/secret/file',
            'attempt': True, 'revision': 3, 'argv': 'token123'}))
        raw = (self.directory / d._NAME).read_text()
        self.assertNotIn('token123', raw)
        self.assertEqual(d.read_events()['events'][0]['fields'], {'revision': 3})

    def test_transition_vocabulary_round_trips_and_remains_closed(self):
        types = (
            'job.queued', 'job.claimed', 'job.cancellation_requested', 'job.cancelled',
            'run.queued', 'run.cancelled', 'run.retry_requested', 'run.recovery_started',
            'run.recovery_completed', 'run.recovery_blocked', 'run.decision_required',
            'phase.queued', 'phase.cancelled', 'phase.retry_requested',
            'process.started', 'process.completed', 'process.failed',
            'process.cancelled', 'process.timed_out', 'worker.claim_rejected',
        )
        outcomes = ('timeout', 'interrupted', 'recovered')
        for index, event_type in enumerate(types):
            fields = {'status': 'awaiting_decision', 'outcome': outcomes[index % 3]}
            with self.subTest(event_type=event_type):
                self.assertTrue(d.log_event(event_type, 'video_editor', fields=fields))
                rows = d.read_events(event_type=event_type)['events']
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]['fields'], fields)
        self.assertFalse(d.log_event('process.secret_token', 'video_editor'))
        self.assertTrue(d.log_event('process.failed', 'video_editor', fields={
            'status': 'awaiting_decision_secret', 'outcome': 'timeout_secret',
            'message': 'secret_token',
        }))
        self.assertNotIn('fields', d.read_events(event_type='process.failed')['events'][0])
        with self.assertRaises(ValueError):
            d.read_events(event_type='process.secret_token')

    def test_ollama_contract_round_trips_closed_categories_and_severity(self):
        for category in d._CATEGORIES['error_category']:
            with self.subTest(category=category):
                self.assertTrue(d.log_event('ollama.failed', 'assistant', fields={
                    'operation': 'chat', 'error_category': category,
                    'outcome': 'failure',
                }))
                row = d.read_events(event_type='ollama.failed')['events'][0]
                self.assertEqual(row['severity'], 'ERROR')
                self.assertEqual(row['fields']['error_category'], category)
        for severity in ('WARNING', 'ERROR'):
            self.assertTrue(d.log_event('ollama.failed', 'video_editor', severity=severity))
            self.assertEqual(d.read_events(event_type='ollama.failed')['events'][0]
                             ['severity'], severity)
        self.assertTrue(d.log_event('ollama.completed', 'assistant', fields={
            'operation': 'capabilities', 'outcome': 'success',
        }))
        self.assertEqual(len(d.read_events(event_type='ollama.completed')['events']), 1)
        self.assertFalse(d.log_event('ollama.started', 'assistant'))
        self.assertFalse(d.log_event('ollama.failed', 'assistant', severity='secret'))

    def test_ollama_integer_metadata_exact_types_and_bounds(self):
        names = (
            'request_bytes', 'response_bytes', 'context_size', 'http_status',
            'duration_ms', 'prompt_eval_count', 'eval_count', 'total_duration_ns',
            'load_duration_ns', 'prompt_eval_duration_ns', 'eval_duration_ns',
        )
        for name in names:
            low, high = d._NUMBERS[name]
            for value in (low, high, low - 1, high + 1, True, False, '1',
                          1.0, None, [], {'secret': 'body'}):
                with self.subTest(name=name, value=value):
                    row = d._event('ollama.completed', 'assistant', {}, 'INFO',
                                   {name: value}, None)
                    expected = {name: value} if type(value) is int and low <= value <= high else {}
                    self.assertEqual(row.get('fields', {}), expected)
        fields = {name: d._NUMBERS[name][1] for name in names}
        self.assertTrue(d.log_event('ollama.completed', 'assistant', fields=fields))
        self.assertEqual(d.read_events()['events'][0]['fields'], fields)

    def test_ollama_untrusted_metadata_excluded_without_token_inference(self):
        fields = {key: 'private-secret' for key in (
            'model', 'model_name', 'text', 'message', 'url', 'headers',
            'source_path', 'prompt', 'transcript', 'body', 'stderr',
            'worker_token', 'credentials', 'argv', 'command_args',
        )}
        fields.update(operation='chat/private-secret', error_category='private-secret',
                      outcome='private-secret', request_bytes=100, response_bytes=200,
                      prompt_eval_count={'count': 10}, eval_count='10')
        self.assertTrue(d.log_event('ollama.completed', 'assistant', fields=fields))
        self.assertEqual(d.read_events()['events'][0]['fields'],
                         {'request_bytes': 100, 'response_bytes': 200})
        self.assertNotIn('private-secret', (self.directory / d._NAME).read_text())
        self.assertTrue(d.log_event('ollama.failed', 'assistant', fields={
            'operation': 'chat', 'error_category': 'unknown', 'outcome': 'unknown',
            'message': 'connection timeout model missing',
        }))
        self.assertEqual(d.read_events()['events'][0]['fields'], {
            'operation': 'chat', 'error_category': 'unknown', 'outcome': 'unknown',
        })

    def test_ollama_malformed_input_and_storage_failure_are_fail_open(self):
        class MaliciousFields(dict):
            def items(self):
                raise RuntimeError('private-secret')

        for fields in ([], 'private-secret', MaliciousFields()):
            self.assertFalse(d.log_event('ollama.failed', 'assistant', fields=fields))
        self.assertFalse(self.directory.exists())
        with mock.patch.object(d, '_append', side_effect=OSError('private-secret')) as append, \
             contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertFalse(d.log_event('ollama.failed', 'assistant'))
        self.assertEqual(append.call_count, 1)  # No retry/duplicate terminal emission.
        self.assertEqual(stderr.getvalue(), d._WARNING)

    def test_old_records_unchanged_and_new_stored_metadata_revalidated(self):
        # This literal represents the pre-extension stored schema, including
        # historical failure severity; do not rewrite historical records.
        old = {
            'timestamp': '2026-12-01T00:00:00+00:00',
            'event_type': 'job.failed', 'component': 'worker', 'severity': 'INFO',
            'job_id': 7, 'fields': {'attempt': 1, 'outcome': 'unknown'},
            'exception': {'class': 'RuntimeError', 'frames': []},
        }
        self.assertTrue(d._valid_stored(old))
        self.assertTrue(d.log_event('ollama.completed', 'assistant',
                                    fields={'operation': 'chat', 'eval_count': 1}))
        path = self.directory / d._NAME
        new = json.loads(path.read_text())
        bad_rows = []
        for fields in ({'model': 'private-secret'}, {'eval_count': True},
                       {'request_bytes': 52428801}, {'operation': 'private-secret'},
                       {'error_category': 'private-secret'}):
            bad_rows.append(dict(new, fields=fields))
        bad_rows.append(dict(new, event_type='ollama.failed', severity='INFO'))
        path.write_text('\n'.join(json.dumps(row) for row in [old, new, *bad_rows]) + '\n')
        self.assertEqual(d.read_events()['events'], [new, old])

    def test_correlation_nested_reset_and_explicit_precedence(self):
        request_id = str(uuid.uuid4())
        token = d.request_id_context.set(request_id)
        self.addCleanup(d.request_id_context.reset, token)
        with d.diagnostic_correlation(project_id=1, run_id=2, job_id=3):
            with d.diagnostic_correlation(phase_id=4, job_id=5):
                self.assertTrue(d.log_event('ollama.completed', 'video_editor',
                                            job_id=6, fields={'operation': 'chat'}))
            self.assertTrue(d.log_event('job.completed', 'worker'))
        self.assertTrue(d.log_event('worker.completed', 'worker'))
        outside, outer, inner = d.read_events()['events']
        self.assertEqual({key: inner[key] for key in d._ID_KEYS}, {
            'request_id': request_id, 'project_id': 1, 'run_id': 2,
            'phase_id': 4, 'job_id': 6,
        })
        self.assertEqual(outer['job_id'], 3)
        self.assertNotIn('phase_id', outer)
        self.assertNotIn('project_id', outside)
        self.assertEqual(outside['request_id'], request_id)
        explicit_request_id = str(uuid.uuid4())
        with d.diagnostic_correlation(job_id=7):
            d.log_event('job.completed', 'worker', request_id=explicit_request_id)
        self.assertEqual(d.read_events()['events'][0]['request_id'], explicit_request_id)
        self.assertEqual(d.request_id_context.get(), request_id)

    def test_correlation_resets_on_exception(self):
        with d.diagnostic_correlation(job_id=1):
            with self.assertRaises(RuntimeError):
                with d.diagnostic_correlation(job_id=2):
                    raise RuntimeError('private-secret')
            d.log_event('job.completed', 'worker')
        d.log_event('worker.completed', 'worker')
        rows = d.read_events()['events']
        self.assertNotIn('job_id', rows[0])
        self.assertEqual(rows[1]['job_id'], 1)

    def test_correlation_invalid_ids_fail_open_and_mask_outer_scope(self):
        invalid = (True, 0, -1, 9223372036854775808, 'private-secret', [],
                   {'worker_token': 'private-secret'})
        for value in invalid:
            with self.subTest(value=value), d.diagnostic_correlation(job_id=1):
                with d.diagnostic_correlation(job_id=value, project_id=2):
                    self.assertTrue(d.log_event('ollama.failed', 'video_editor'))
                    row = d.read_events()['events'][0]
                    self.assertNotIn('job_id', row)
                    self.assertEqual(row['project_id'], 2)
                    # Explicit invalid IDs still reject the event, not fall back.
                    self.assertFalse(d.log_event('job.failed', 'worker', job_id=value))
        identifier = uuid.uuid4()
        with d.diagnostic_correlation(run_id=identifier, job_id=str(identifier)):
            d.log_event('job.completed', 'worker')
        self.assertEqual(d.read_events()['events'][0]['run_id'], str(identifier))
        self.assertIsNone(d._correlation_context.get())

    def test_correlation_cross_thread_isolation(self):
        barrier = threading.Barrier(3)
        observed = []
        errors = []

        def worker(job_id):
            try:
                self.assertIsNone(d._correlation_context.get())
                with d.diagnostic_correlation(job_id=job_id):
                    barrier.wait(5)
                    self.assertTrue(d.log_event('job.completed', 'worker'))
                    observed.append(d._correlation_context.get()['job_id'])
                self.assertIsNone(d._correlation_context.get())
            except Exception as exception:
                errors.append(exception)

        with d.diagnostic_correlation(job_id=99):
            threads = [threading.Thread(target=worker, args=(job_id,)) for job_id in (1, 2)]
            for thread in threads:
                thread.start()
            barrier.wait(5)
            for thread in threads:
                thread.join(5)
                self.assertFalse(thread.is_alive())
            self.assertEqual(d._correlation_context.get()['job_id'], 99)
        self.assertFalse(errors)
        self.assertEqual(sorted(observed), [1, 2])
        self.assertEqual(sorted(row['job_id'] for row in d.read_events()['events']), [1, 2])

    def test_correlation_async_isolation_inheritance_and_cancellation_reset(self):
        async def worker(job_id):
            self.assertEqual(d._correlation_context.get()['project_id'], 10)
            with d.diagnostic_correlation(job_id=job_id):
                await asyncio.sleep(0)
                with self.assertRaises(asyncio.CancelledError):
                    with d.diagnostic_correlation(phase_id=20):
                        raise asyncio.CancelledError()
                self.assertNotIn('phase_id', d._correlation_context.get())
                d.log_event('ollama.completed', 'video_editor')
            self.assertNotIn('job_id', d._correlation_context.get())

        async def run():
            with d.diagnostic_correlation(project_id=10):
                await asyncio.gather(worker(1), worker(2))
                self.assertEqual(d._correlation_context.get(), {'project_id': 10})
            self.assertIsNone(d._correlation_context.get())

        async_to_sync(run)()
        self.assertEqual(sorted(row['job_id'] for row in d.read_events()['events']), [1, 2])
        self.assertTrue(all(row['project_id'] == 10 for row in d.read_events()['events']))
        self.assertIsNone(d._correlation_context.get())

    def test_terminal_renders_only_safe_lifecycle_content(self):
        stream = io.StringIO()
        with d.diagnostic_terminal(stream), d.diagnostic_correlation(
            project_id=1, run_id=2, phase_id=3, job_id=4,
        ):
            self.assertTrue(d.log_event('ollama.failed', 'video_editor', fields={
                'phase': 'draft', 'status': 'failed', 'outcome': 'unknown',
                'duration_ms': 12, 'error_category': 'unknown',
                'operation': 'chat', 'request_bytes': 100, 'eval_count': 50,
                'model': 'private-secret', 'prompt': 'private-secret',
                'stderr': 'private-secret', 'worker_token': 'private-secret',
            }, exception=RuntimeError('private-secret /private/path')))
        self.assertEqual(stream.getvalue(),
                         'ollama.failed project_id=1 run_id=2 phase_id=3 job_id=4 '
                         'phase=draft status=failed outcome=unknown duration_ms=12 '
                         'error_category=unknown\n')
        self.assertEqual(len(d.read_events()['events']), 1)

    def test_terminal_filters_requests_process_chatter_and_unrelated_loggers(self):
        stream = io.StringIO()
        with d.diagnostic_terminal(stream):
            for event_type in ('request.started', 'request.completed', 'process.started',
                               'process.completed', 'job.queued', 'phase.queued',
                               'worker.claim_rejected'):
                self.assertTrue(d.log_event(event_type, 'worker'))
            self.assertFalse(d.log_event('worker.heartbeat', 'worker'))
            self.assertFalse(d.log_event('worker.idle', 'worker'))
            logger = logging.getLogger('unrelated-terminal-test')
            with mock.patch.object(logger, 'handlers', [logging.NullHandler()]), \
                 mock.patch.object(logger, 'propagate', False):
                logger.error('private-secret')
            for event_type in sorted(d.TERMINAL_EVENT_TYPES):
                self.assertTrue(d.log_event(event_type, 'worker'))
        self.assertEqual(stream.getvalue().splitlines(), sorted(d.TERMINAL_EVENT_TYPES))

    def test_terminal_writer_failure_still_visible_without_duplicate_writes(self):
        stream = io.StringIO()
        with d.diagnostic_terminal(stream), \
             mock.patch.object(d, '_append', side_effect=OSError('private-secret')) as append, \
             contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertFalse(d.log_event('job.failed', 'worker', job_id=1))
        self.assertEqual(stream.getvalue(), 'job.failed job_id=1\n')
        self.assertEqual(append.call_count, 1)
        self.assertEqual(stderr.getvalue(), d._WARNING)
        with d.diagnostic_terminal(stream), mock.patch.object(d, '_append', wraps=d._append) as append:
            self.assertTrue(d.log_event('job.completed', 'worker', job_id=1))
        self.assertEqual(append.call_count, 1)
        self.assertEqual(len(d.read_events()['events']), 1)
        self.assertEqual(len(stream.getvalue().splitlines()), 2)

    def test_terminal_nested_installation_and_exception_detach(self):
        stream = io.StringIO()
        original_handlers = list(d._logger.handlers)
        with d.diagnostic_terminal(stream):
            with self.assertRaises(RuntimeError):
                with d.diagnostic_terminal(stream):
                    d.log_event('job.started', 'worker')
                    raise RuntimeError('private-secret')
            d.log_event('job.completed', 'worker')
        d.log_event('worker.completed', 'worker')
        self.assertEqual(stream.getvalue().splitlines(), ['job.started', 'job.completed'])
        self.assertEqual(d._logger.handlers, original_handlers)
        self.assertEqual(len(d.read_events()['events']), 3)

    def test_terminal_revalidates_dtos_and_never_renders_exception_frames(self):
        stream = io.StringIO()
        handler = d._TerminalHandler(stream)
        handler.thread.start()
        self.addCleanup(handler.stop)
        event = d._event('job.failed', 'worker', {'job_id': 1}, 'ERROR', None, None)
        for bad in (dict(event, job_id='private-secret'),
                    dict(event, fields={'prompt': 'private-secret'}),
                    dict(event, fields={'duration_ms': True}),
                    dict(event, exception={'class': 'private-secret', 'frames': []})):
            record = logging.LogRecord(d._logger.name, logging.ERROR, 'private-secret',
                                       1, 'private-secret', (), None)
            record.event = bad
            handler.emit(record)
        self.assertEqual(stream.getvalue(), '')
        event['exception'] = {'class': 'RuntimeError', 'frames': [{
            'file': 'apps/core/views.py', 'line': 2, 'function': 'home',
        }]}
        record.event = event
        handler.emit(record)
        record.name = 'unrelated'
        handler.emit(record)
        handler.stop()
        self.assertEqual(stream.getvalue(), 'job.failed job_id=1\n')
        self.assertFalse(self.directory.exists())

    def test_terminal_uses_plain_json_not_subclass_formatting(self):
        class MaliciousString(str):
            def __str__(self):
                return 'private-secret'

            def __format__(self, spec):
                return 'private-secret'

        class MaliciousInteger(int):
            def __str__(self):
                return 'private-secret'

            def __format__(self, spec):
                return 'private-secret'

        stream = io.StringIO()
        with d.diagnostic_terminal(stream):
            self.assertTrue(d.log_event(MaliciousString('job.failed'), 'worker',
                                        job_id=MaliciousInteger(1), fields={
                'status': MaliciousString('failed'),
                'error_category': MaliciousString('unknown'),
            }))
        self.assertEqual(stream.getvalue(), 'job.failed job_id=1 status=failed '
                         'error_category=unknown\n')
        self.assertEqual(len(d.read_events()['events']), 1)

    def test_terminal_io_failure_and_reentry_are_fail_open_nonrecursive(self):
        writes = []

        class FailingStream:
            def write(self, text):
                writes.append(text)
                d.log_event('worker.completed', 'worker')
                raise OSError('private-secret')

        original_handlers = list(d._logger.handlers)
        with contextlib.redirect_stderr(io.StringIO()) as stderr, \
             d.diagnostic_terminal(FailingStream()):
            self.assertTrue(d.log_event('job.completed', 'worker'))
            self.assertTrue(d.log_event('job.completed', 'worker'))
        if d._terminal_warning_thread is not None:
            d._terminal_warning_thread.join(0.5)
        self.assertEqual(writes, ['job.completed\n', 'job.completed\n'])
        self.assertEqual(stderr.getvalue(), d._TERMINAL_WARNING)
        self.assertEqual(d._logger.handlers, original_handlers)
        self.assertFalse(getattr(d._terminal_local, 'active', False))
        self.assertEqual(len(d.read_events()['events']), 4)

    def test_terminal_blocked_stream_does_not_stall_event_or_detach(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        errors = []
        handlers = []
        original_handlers = list(d._logger.handlers)

        class BlockedStream:
            def write(self, text):
                entered.set()
                release.wait()  # Never completes until test cleanup, no stream timeout.

        def work():
            try:
                with d.diagnostic_terminal(BlockedStream()):
                    handlers.extend(item for item in d._logger.handlers
                                    if isinstance(item, d._TerminalHandler))
                    self.assertTrue(d.log_event('job.completed', 'worker', job_id=1))
                    self.assertTrue(entered.wait(1))
            except Exception as exception:
                errors.append(exception)
            finally:
                finished.set()

        worker = threading.Thread(target=work, daemon=True)
        with mock.patch.object(d, '_append', wraps=d._append) as append:
            worker.start()
            try:
                self.assertTrue(finished.wait(1), 'blocked terminal stalled work/detach')
                self.assertFalse(errors)
                self.assertEqual(append.call_count, 1)
                self.assertEqual(len(d.read_events()['events']), 1)
                self.assertEqual(d._logger.handlers, original_handlers)
                self.assertEqual(len(handlers), 1)
                self.assertTrue(handlers[0].thread.daemon)
                self.assertTrue(handlers[0].thread.is_alive())
            finally:
                release.set()
                worker.join(1)
                for handler in handlers:
                    handler.thread.join(1)
        self.assertFalse(worker.is_alive())
        self.assertTrue(all(not handler.thread.is_alive() for handler in handlers))

    def test_terminal_queue_full_drops_only_output_and_warns_once(self):
        entered, release = threading.Event(), threading.Event()
        lines = []
        warning_written = threading.Event()
        warnings = []

        class BlockedStream:
            def write(self, text):
                lines.append(text)
                entered.set()
                release.wait()

        class WarningStream:
            def write(self, text):
                warnings.append(text)
                warning_written.set()

        handler = None
        with mock.patch.object(d, '_TERMINAL_QUEUE_SIZE', 1), \
             contextlib.redirect_stderr(WarningStream()), \
             mock.patch.object(d, '_append', wraps=d._append) as append:
            try:
                with d.diagnostic_terminal(BlockedStream()):
                    handler = next(item for item in d._logger.handlers
                                   if isinstance(item, d._TerminalHandler))
                    self.assertTrue(d.log_event('job.started', 'worker', job_id=1))
                    self.assertTrue(entered.wait(1))
                    self.assertTrue(d.log_event('job.cancellation_requested', 'worker', job_id=1))
                    self.assertEqual(handler.pending.qsize(), 1)
                    self.assertEqual(handler.pending.queue[0],
                                     'job.cancellation_requested job_id=1\n')
                    for _ in range(3):
                        self.assertTrue(d.log_event('job.completed', 'worker', job_id=1))
                    self.assertTrue(warning_written.wait(1))
                    self.assertEqual(warnings, [d._TERMINAL_WARNING])
                    self.assertEqual(handler.pending.qsize(), 1)
                self.assertEqual(append.call_count, 5)
                self.assertEqual(len(d.read_events()['events']), 5)
                self.assertEqual(lines, ['job.started job_id=1\n'])
            finally:
                release.set()
                if handler is not None:
                    handler.thread.join(1)
        self.assertEqual(lines, ['job.started job_id=1\n',
                                 'job.cancellation_requested job_id=1\n'])
        self.assertFalse(handler.thread.is_alive())

    def test_terminal_blocked_warning_stream_never_blocks_caller_or_spawns_more(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()

        class BlockedWarning:
            def write(self, text):
                self.assert_constant(text)
                entered.set()
                release.wait()

            def assert_constant(self, text):
                if text != d._TERMINAL_WARNING:
                    raise AssertionError('unsafe warning')

        def work():
            d._terminal_warn()
            if entered.wait(1):
                for _ in range(10):
                    d._terminal_warn()
                finished.set()

        worker = threading.Thread(target=work, daemon=True)
        with contextlib.redirect_stderr(BlockedWarning()):
            worker.start()
            try:
                self.assertTrue(finished.wait(1))
                warning_thread = d._terminal_warning_thread
                self.assertTrue(warning_thread.daemon)
                self.assertTrue(warning_thread.is_alive())
                self.assertEqual(sum(thread.name == 'diagnostic-terminal-warning'
                                     for thread in threading.enumerate()), 1)
            finally:
                release.set()
                worker.join(1)
                if d._terminal_warning_thread is not None:
                    d._terminal_warning_thread.join(1)
        self.assertFalse(worker.is_alive())

    def test_terminal_nested_detach_keeps_one_daemon_until_outer_exit(self):
        stream = io.StringIO()
        with d.diagnostic_terminal(stream):
            handler = next(item for item in d._logger.handlers
                           if isinstance(item, d._TerminalHandler))
            with d.diagnostic_terminal(stream):
                self.assertEqual(handler.users, 2)
                self.assertTrue(d.log_event('run.retry_requested', 'worker'))
            self.assertEqual(handler.users, 1)
            self.assertFalse(handler.stopped.is_set())
            self.assertTrue(d.log_event('phase.retry_requested', 'worker'))
        self.assertTrue(handler.stopped.is_set())
        self.assertFalse(handler.thread.is_alive())
        self.assertTrue(handler.thread.daemon)
        self.assertEqual(stream.getvalue().splitlines(),
                         ['run.retry_requested', 'phase.retry_requested'])
        self.assertEqual(len(d.read_events()['events']), 2)

    def test_terminal_shutdown_join_has_fixed_timeout_outside_install_lock(self):
        context = d.diagnostic_terminal(io.StringIO())
        context.__enter__()
        handler = next(item for item in d._logger.handlers
                       if isinstance(item, d._TerminalHandler))
        join = handler.thread.join
        observations = []

        def bounded_join(*, timeout):
            observations.append((timeout, d._terminal_install_lock.locked()))
            join(timeout=timeout)

        with mock.patch.object(handler.thread, 'join', side_effect=bounded_join):
            context.__exit__(None, None, None)
        self.assertEqual(observations, [(0.05, False)])
        self.assertFalse(handler.thread.is_alive())
        self.assertTrue(all(thread.daemon for thread in threading.enumerate()
                            if thread.name.startswith('diagnostic-terminal-')))

    def test_terminal_concurrent_installations_share_handler_and_detach(self):
        stream = io.StringIO()
        barrier = threading.Barrier(2)
        handlers = []
        errors = []

        def work(job_id):
            try:
                with d.diagnostic_terminal(stream):
                    handlers.append(next(item for item in d._logger.handlers
                                         if isinstance(item, d._TerminalHandler)))
                    barrier.wait(1)
                    self.assertTrue(d.log_event('job.completed', 'worker', job_id=job_id))
                    barrier.wait(1)
            except Exception as exception:
                errors.append(exception)

        threads = [threading.Thread(target=work, args=(job_id,), daemon=True)
                   for job_id in (1, 2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(2)
            self.assertFalse(thread.is_alive())
        self.assertFalse(errors)
        self.assertEqual(len(handlers), 2)
        self.assertIs(handlers[0], handlers[1])
        self.assertNotIn(handlers[0], d._logger.handlers)
        self.assertFalse(handlers[0].thread.is_alive())
        self.assertEqual(sorted(stream.getvalue().splitlines()),
                         ['job.completed job_id=1', 'job.completed job_id=2'])
        self.assertEqual(len(d.read_events()['events']), 2)

    def test_terminal_drainer_limit_fails_open_without_unbounded_threads(self):
        entered, release = threading.Event(), threading.Event()
        handler = None
        warnings = []

        class BlockedStream:
            def write(self, text):
                entered.set()
                release.wait()

        try:
            with mock.patch.object(d, '_TERMINAL_MAX_DRAINERS', 1), \
                 mock.patch.object(d, '_terminal_warn', side_effect=lambda: warnings.append(True)):
                with d.diagnostic_terminal(BlockedStream()):
                    handler = next(item for item in d._logger.handlers
                                   if isinstance(item, d._TerminalHandler))
                    self.assertTrue(d.log_event('job.started', 'worker'))
                    self.assertTrue(entered.wait(1))
                with d.diagnostic_terminal(io.StringIO()):
                    self.assertFalse(any(isinstance(item, d._TerminalHandler)
                                         for item in d._logger.handlers))
                    self.assertTrue(d.log_event('job.completed', 'worker'))
                self.assertEqual(warnings, [True])
                self.assertEqual(len(d.read_events()['events']), 2)
        finally:
            release.set()
            if handler is not None:
                handler.thread.join(1)
        self.assertFalse(handler.thread.is_alive())

    def test_frame_cleanup_failure_is_a_closed_filterable_event(self):
        self.assertTrue(d.log_event('frames.cleanup_failed', 'video_editor', job_id=7,
                                    fields={'outcome': 'failure', 'message': 'secret'}))
        events = d.read_events(event_type='frames.cleanup_failed')['events']
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['job_id'], 7)
        self.assertEqual(events[0]['fields'], {'outcome': 'failure'})
        self.assertFalse(d.log_event('frames.secret', 'video_editor'))
        self.assertNotIn('secret', (self.directory / d._NAME).read_text())

    def test_video_exception_frames_remain_narrow_and_sanitized(self):
        examples = (
            ('render.py', 'render_job'),
            ('run_render.py', 'render_video_run'),
            ('frames.py', 'extract_frames_job'),
            ('audio_analysis.py', 'analyze_audio_job'),
            ('transcription.py', 'transcribe_job'),
            ('drafting.py', 'draft_job'),
            ('process_runner.py', 'run_process'),
            ('jobs.py', 'recover_interrupted_runs'),
            ('automated_run.py', 'resolve_run_decision'),
        )
        for filename, function in examples:
            with self.subTest(filename=filename):
                source = f"def {function}():\n    raise ValueError('secret-token')\n"
                path = d._BACKEND / 'apps/video_editor/services' / filename
                namespace = {}
                exec(compile(source, str(path), 'exec'), namespace)
                try:
                    namespace[function]()
                except ValueError as exc:
                    self.assertTrue(d.log_event('process.failed', 'video_editor',
                                                exception=exc))
                frame = d.read_events(event_type='process.failed')['events'][0]['exception']
                self.assertEqual(frame, {'class': 'ValueError', 'frames': [{
                    'file': f'apps/video_editor/services/{filename}',
                    'line': 2, 'function': function,
                }]})
        for path, function in (
            (d._BACKEND / 'apps/video_editor/services/render.py', 'secret_function'),
            (d._BACKEND / 'apps/video_editor/services/private.py', 'render_job'),
        ):
            source = f"def {function}():\n    raise ValueError('secret-token')\n"
            namespace = {}
            exec(compile(source, str(path), 'exec'), namespace)
            try:
                namespace[function]()
            except ValueError as exc:
                self.assertTrue(d.log_event('process.failed', 'video_editor', exception=exc))
            self.assertEqual(d.read_events(event_type='process.failed')['events'][0]
                             ['exception']['frames'], [])
        for path in self.directory.glob('events.jsonl*'):
            self.assertNotIn('secret-token', path.read_text())

    def test_exception_message_and_untrusted_frames_never_stored(self):
        source = "def home():\n    raise ValueError('secret-token /private/file')\n"
        namespace = {}
        exec(compile(source, str(d._BACKEND / 'apps/core/views.py'), 'exec'), namespace)
        try:
            namespace['home']()
        except ValueError as exc:
            self.assertTrue(d.log_event('job.failed', 'worker', exception=exc))
        raw = (self.directory / d._NAME).read_text()
        self.assertNotIn('secret-token', raw)
        self.assertNotIn('/private/file', raw)
        exception = d.read_events()['events'][0]['exception']
        self.assertEqual(exception['class'], 'ValueError')
        self.assertEqual(exception['frames'], [
            {'file': 'apps/core/views.py', 'line': 2, 'function': 'home'}])

    def test_custom_exception_class_and_unapproved_function_are_redacted(self):
        secret_exception = type('SecretToken', (Exception,), {})
        try:
            raise secret_exception('secret')
        except Exception as exc:
            self.assertTrue(d.log_event('job.failed', 'worker', exception=exc))
        self.assertEqual(d.read_events()['events'][0]['exception'],
                         {'class': 'Exception', 'frames': []})

    def test_rotation_retention_and_newest_order(self):
        for i in range(160):
            self.assertTrue(d.log_event('job.completed', 'worker', fields={'attempt': i}))
        paths = list(self.directory.glob('events.jsonl*'))
        self.assertLessEqual(len(paths), 6)
        self.assertGreater(len(paths), 1)
        self.assertTrue(all(path.stat().st_size <= 4096 for path in paths))
        events = d.read_events(limit=200)['events']
        attempts = [event['fields']['attempt'] for event in events]
        self.assertEqual(attempts[0], 159)
        self.assertEqual(attempts, list(range(159, 159 - len(attempts), -1)))

    def test_partial_append_rolls_back_and_next_event_remains_valid(self):
        self.assertTrue(d.log_event('job.started', 'worker', job_id=1))
        path = self.directory / d._NAME
        before = path.read_bytes()
        write = os.write
        calls = 0

        def partial_then_fail(fd, data):
            nonlocal calls
            calls += 1
            if calls == 1:
                return write(fd, data[:12])
            raise OSError('secret')

        with mock.patch.object(d.os, 'write', side_effect=partial_then_fail), \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(d.log_event('job.failed', 'worker', job_id=2))
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(d.log_event('job.completed', 'worker', job_id=3))
        self.assertEqual([json.loads(line)['job_id'] for line in path.read_bytes().splitlines()],
                         [1, 3])

    def test_partial_append_finishes_short_writes_and_preserves_failed_rollback(self):
        self.assertTrue(d.log_event('job.started', 'worker', job_id=1))
        path = self.directory / d._NAME
        write = os.write
        with mock.patch.object(d.os, 'write', side_effect=lambda fd, data: write(fd, data[:5])):
            self.assertTrue(d.log_event('job.completed', 'worker', job_id=2))
        before = path.read_bytes()
        calls = 0

        def partial_then_fail(fd, data):
            nonlocal calls
            calls += 1
            if calls == 1:
                return write(fd, data[:12])
            raise OSError('secret')

        with mock.patch.object(d.os, 'write', side_effect=partial_then_fail), \
             mock.patch.object(d.os, 'ftruncate', side_effect=OSError('secret')), \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(d.log_event('job.failed', 'worker', job_id=3))
        self.assertGreater(path.stat().st_size, len(before))
        damaged = path.read_bytes()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(d.log_event('job.completed', 'worker', job_id=4))
        self.assertEqual(path.read_bytes(), damaged)
        self.assertEqual([json.loads(line)['job_id'] for line in before.splitlines()], [1, 2])

    def _rotation_fixture(self, directory, backups):
        with override_settings(DIAGNOSTICS_DIR=directory, DIAGNOSTICS_BACKUP_COUNT=backups):
            self.assertTrue(d.log_event('job.started', 'worker'))
        path = directory / d._NAME
        row = path.read_bytes()
        path.write_bytes(row * (4096 // len(row)))
        for index in range(1, backups + 1):
            (directory / f'{d._NAME}.{index}').write_bytes(row)
        return {p.name: p.read_bytes() for p in directory.glob('events.jsonl*')}

    def test_rotation_stages_before_any_history_loss_on_write_failure(self):
        for backups in (0, 2):
            with self.subTest(backups=backups):
                directory = Path(self.tmp.name) / f'write-{backups}'
                before = self._rotation_fixture(directory, backups)
                write = os.write
                calls = 0

                def partial_then_fail(fd, data):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        return write(fd, data[:10])
                    raise OSError('secret')

                with override_settings(DIAGNOSTICS_DIR=directory, DIAGNOSTICS_BACKUP_COUNT=backups):
                    with mock.patch.object(d.os, 'write', side_effect=partial_then_fail), \
                         contextlib.redirect_stderr(io.StringIO()):
                        self.assertFalse(d.log_event(
                            'job.failed', 'worker', request_id=str(uuid.uuid4()), job_id=1))
                    self.assertEqual(
                        {p.name: p.read_bytes() for p in directory.glob('events.jsonl*')}, before)
                    self.assertFalse(list(directory.glob('.rotation-*')))
                    self.assertTrue(d.log_event(
                        'job.completed', 'worker', request_id=str(uuid.uuid4()), job_id=2))

    def test_rotation_rename_failure_restores_all_retained_files(self):
        # Three old files, two backup publications, then new-file publication.
        for failure_at in range(1, 7):
            with self.subTest(failure_at=failure_at):
                directory = Path(self.tmp.name) / f'rename-{failure_at}'
                before = self._rotation_fixture(directory, 2)
                replace = os.replace
                calls = 0

                def fail_once(source, target):
                    nonlocal calls
                    calls += 1
                    if calls == failure_at:
                        raise OSError('secret')
                    return replace(source, target)

                with override_settings(DIAGNOSTICS_DIR=directory, DIAGNOSTICS_BACKUP_COUNT=2):
                    with mock.patch.object(d.os, 'replace', side_effect=fail_once), \
                         contextlib.redirect_stderr(io.StringIO()):
                        self.assertFalse(d.log_event(
                            'job.failed', 'worker', request_id=str(uuid.uuid4()), job_id=1))
                    self.assertEqual(
                        {p.name: p.read_bytes() for p in directory.glob('events.jsonl*')}, before)
                    self.assertFalse(list(directory.glob('.rotation-*')))
                    self.assertTrue(d.log_event(
                        'job.completed', 'worker', request_id=str(uuid.uuid4()), job_id=2))

    def test_rotation_repeated_rename_fault_preserves_staged_history(self):
        directory = Path(self.tmp.name) / 'rollback-failure'
        before = self._rotation_fixture(directory, 2)
        replace = os.replace
        calls = 0

        def fail_rollback(source, target):
            nonlocal calls
            calls += 1
            if calls in (5, 6):
                raise OSError('secret')
            return replace(source, target)

        with override_settings(DIAGNOSTICS_DIR=directory, DIAGNOSTICS_BACKUP_COUNT=2), \
             mock.patch.object(d.os, 'replace', side_effect=fail_rollback), \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(d.log_event(
                'job.failed', 'worker', request_id=str(uuid.uuid4()), job_id=1))
        stages = list(directory.glob('.rotation-*'))
        self.assertEqual(len(stages), 1)
        # Every pre-existing payload survives in a live or retained staging file.
        contents = [p.read_bytes() for p in directory.glob('events.jsonl*')]
        contents.extend(p.read_bytes() for p in stages[0].glob('old*'))
        self.assertEqual(sorted(contents), sorted(before.values()))
        snapshot = {p.relative_to(directory): p.read_bytes()
                    for p in directory.rglob('*') if p.is_file()}
        names = {p.relative_to(directory) for p in directory.rglob('*')}
        d._warning_time = 0
        stderr = io.StringIO()
        with override_settings(DIAGNOSTICS_DIR=directory, DIAGNOSTICS_BACKUP_COUNT=2), \
             mock.patch.object(d.tempfile, 'mkdtemp', side_effect=AssertionError('new stage')), \
             contextlib.redirect_stderr(stderr):
            for _ in range(3):
                result = d.read_events()
                self.assertEqual(result, {'events': [], 'next_offset': None,
                                          'truncated': False, 'unavailable': True})
                self.assertFalse(d.log_event('job.started', 'worker'))
        self.assertEqual(stderr.getvalue(), d._WARNING)
        self.assertEqual({p.relative_to(directory): p.read_bytes()
                          for p in directory.rglob('*') if p.is_file()}, snapshot)
        self.assertEqual({p.relative_to(directory) for p in directory.rglob('*')}, names)
        self.assertEqual(len(list(directory.glob('.rotation-*'))), 1)

    def test_staging_entry_types_fail_closed_without_following_or_deleting(self):
        for kind in ('directory', 'file', 'hardlink', 'symlink', 'dangling'):
            with self.subTest(kind=kind):
                directory = Path(self.tmp.name) / f'stage-{kind}'
                directory.mkdir()
                target = Path(self.tmp.name) / f'stage-target-{kind}'
                target.write_bytes(b'unchanged')
                stage = directory / '.ROTATION-untrusted'
                try:
                    if kind == 'directory':
                        stage.mkdir()
                    elif kind == 'file':
                        stage.write_bytes(b'unrelated')
                    elif kind == 'hardlink':
                        os.link(target, stage)
                    elif kind == 'symlink':
                        stage.symlink_to(target)
                    else:
                        stage.symlink_to(directory / 'missing')
                except OSError:
                    continue  # Some platforms prohibit hardlinks/symlinks.
                with override_settings(DIAGNOSTICS_DIR=directory), \
                     contextlib.redirect_stderr(io.StringIO()):
                    # No lock or active log exists: the reader must still refuse it.
                    self.assertTrue(d.read_events()['unavailable'])
                    self.assertFalse((directory / '.events.lock').exists())
                    self.assertFalse(d.log_event('job.started', 'worker'))
                    self.assertTrue(d.read_events()['unavailable'])
                self.assertTrue(os.path.lexists(stage))
                self.assertEqual(target.read_bytes(), b'unchanged')
                self.assertFalse((directory / d._NAME).exists())
                if kind == 'file':
                    self.assertEqual(stage.read_bytes(), b'unrelated')

    def test_staging_check_fails_closed_at_scan_limit(self):
        class FakeEntry:
            name = 'unrelated'

        class FakeScan:
            def __enter__(self):
                return iter([FakeEntry()] * (d._SCAN_ENTRIES + 1))

            def __exit__(self, *args):
                pass

        self.directory.mkdir()
        with mock.patch.object(d.os, 'scandir', return_value=FakeScan()), \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(d.read_events()['unavailable'])
            self.assertFalse(d.log_event('job.started', 'worker'))
        self.assertFalse((self.directory / d._NAME).exists())

    def test_locked_staging_guard_resumes_after_manual_archive(self):
        self.assertTrue(d.log_event('job.started', 'worker', job_id=1))
        stage = self.directory / '.rotation-manual'
        stage.mkdir()
        check = d._check_staging
        observations = []

        def guarded(directory):
            observations.append(d._thread_lock.locked())
            return check(directory)

        with mock.patch.object(d, '_check_staging', side_effect=guarded), \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(d.read_events()['unavailable'])
            self.assertFalse(d.log_event('job.completed', 'worker', job_id=2))
        self.assertEqual(observations, [True, True])
        # An operator has verified this synthetic empty artifact and archived it.
        stage.rename(Path(self.tmp.name) / 'archived')
        self.assertEqual([row['job_id'] for row in d.read_events()['events']], [1])
        self.assertTrue(d.log_event('job.completed', 'worker', job_id=2))

    def test_independent_processes_rotate_without_losing_retained_tail(self):
        context = multiprocessing.get_context('spawn')
        start, queue = context.Event(), context.Queue()
        workers = [context.Process(target=_process_writer,
                                   args=(str(self.directory), start, 80, queue))
                   for _ in range(3)]
        for worker in workers:
            worker.start()
        start.set()
        results = [queue.get(timeout=30) for _ in workers]
        for worker in workers:
            worker.join(30)
            self.assertEqual(worker.exitcode, 0)
        self.assertTrue(all(failures == 0 for _, failures in results))
        rows = []
        for path in self.directory.glob('events.jsonl*'):
            self.assertLessEqual(path.stat().st_size, 4096)
            rows.extend(json.loads(line) for line in path.read_text().splitlines())
        self.assertEqual(len(rows), 240)
        self.assertTrue(all(d._valid_stored(row) for row in rows))
        for pid, _ in results:
            attempts = sorted(row['fields']['attempt'] for row in rows if row['job_id'] == pid)
            self.assertEqual(attempts, list(range(80)))

    def test_filters_pagination_and_date_range(self):
        for index in range(6):
            d.log_event('job.completed', 'worker', project_id=1 + index % 2,
                        fields={'attempt': index})
        page = d.read_events(limit=2, project_id=1)
        self.assertEqual([x['fields']['attempt'] for x in page['events']], [4, 2])
        self.assertEqual(page['next_offset'], 2)
        page = d.read_events(limit=2, project_id=1, offset=2)
        self.assertEqual([x['fields']['attempt'] for x in page['events']], [0])
        self.assertIsNone(page['next_offset'])
        self.assertEqual(d.read_events(since=dt.datetime.now(dt.timezone.utc))['events'], [])
        self.assertEqual(d.read_events(event_type='job.failed')['events'], [])
        for kwargs in ({'limit': 201}, {'offset': 1001}, {'component': 'secret'},
                       {'event_type': []},
                       {'since': dt.datetime.now()}, {'job_id': 'secret'},
                       {'since': dt.datetime.max.replace(tzinfo=dt.timezone.utc),
                        'until': dt.datetime.min.replace(tzinfo=dt.timezone.utc)}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                d.read_events(**kwargs)

    def test_malformed_and_oversized_lines_are_skipped_and_scan_bounded(self):
        d.log_event('job.started', 'worker')
        path = self.directory / d._NAME
        valid = path.read_bytes()
        path.write_bytes(valid + b'{bad\n' + b'x' * 5000 + b'\n'
                         + b'{"event_type":"secret"}\n')
        self.assertEqual(len(d.read_events()['events']), 1)
        path.write_bytes(valid * 2100)
        result = d.read_events(limit=200)
        self.assertTrue(result['truncated'])
        self.assertEqual(len(result['events']), 200)
        path.write_bytes(b'x' * (d._READ_BYTES + 100) + b'\n' + valid)
        result = d.read_events()
        self.assertTrue(result['truncated'])
        self.assertEqual(len(result['events']), 1)

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'named pipes unavailable')
    def test_reader_refuses_named_pipe_without_blocking(self):
        d.log_event('job.started', 'worker')
        path = self.directory / d._NAME
        path.unlink()
        os.mkfifo(path)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(d.read_events()['unavailable'])

    def test_reader_refuses_injected_schema(self):
        d.log_event('job.started', 'worker')
        path = self.directory / d._NAME
        row = json.loads(path.read_text())
        row['fields'] = {'prompt': 'secret'}
        path.write_text(json.dumps(row) + '\n')
        self.assertEqual(d.read_events()['events'], [])

    def test_request_correlation_ignores_headers_and_resets_context(self):
        request = RequestFactory().get('/secret-url?token=secret', HTTP_X_REQUEST_ID='header-token')
        middleware = DiagnosticMiddleware(lambda request: HttpResponse('ok'))
        response = middleware(request)
        self.assertEqual(response.status_code, 200)
        events = d.read_events()['events']
        self.assertEqual([e['event_type'] for e in events],
                         ['request.completed', 'request.started'])
        self.assertEqual(events[0]['request_id'], events[1]['request_id'])
        uuid.UUID(events[0]['request_id'])
        self.assertIsNone(d.request_id_context.get())
        data = (self.directory / d._NAME).read_text()
        self.assertNotIn('secret', data)
        self.assertNotIn('header-token', data)

    def _poll_request(self):
        request = RequestFactory().get(
            f'/video/{uuid.uuid4()}/guided/{uuid.uuid4()}/status/?token=private-secret',
            HTTP_X_REQUEST_ID='private-secret',
        )
        request.resolver_match = resolve(request.path_info)
        return request

    def test_successful_guided_polls_emit_no_request_events(self):
        ids = []

        def handler(request):
            middleware.process_view(request, request.resolver_match.func, (), {})
            ids.append(d.request_id_context.get())
            return HttpResponse()

        middleware = DiagnosticMiddleware(handler)
        for _ in range(3):
            self.assertEqual(middleware(self._poll_request()).status_code, 200)
            self.assertIsNone(d.request_id_context.get())
        self.assertEqual(len(set(ids)), 3)
        for request_id in ids:
            uuid.UUID(request_id)
        self.assertEqual(d.read_events()['events'], [])
        self.assertFalse(self.directory.exists())

    def test_failing_guided_polls_logged_and_correlated(self):
        for status, severity in ((302, 'INFO'), (400, 'WARNING'),
                                 (404, 'WARNING'), (500, 'ERROR')):
            with self.subTest(status=status):
                request = self._poll_request()
                middleware = DiagnosticMiddleware(lambda request: HttpResponse(status=status))
                middleware(request)
                rows = d.read_events(limit=2)['events']
                self.assertEqual([row['event_type'] for row in rows],
                                 ['request.completed', 'request.started'])
                self.assertEqual(rows[0]['severity'], severity)
                self.assertEqual(rows[0]['fields']['http_status'], status)
                self.assertEqual(rows[0]['request_id'], rows[1]['request_id'])
                self.assertIsNone(d.request_id_context.get())
        self.assertNotIn('private-secret', (self.directory / d._NAME).read_text())

    def test_poll_exception_even_when_handled_as_success_logged_once(self):
        request = self._poll_request()

        def handler(request):
            exception = RuntimeError('private-secret')
            middleware.process_exception(request, exception)
            middleware.process_exception(request, exception)
            return HttpResponse()

        middleware = DiagnosticMiddleware(handler)
        middleware(request)
        rows = d.read_events()['events']
        self.assertEqual([row['event_type'] for row in rows],
                         ['request.completed', 'request.exception', 'request.started'])
        self.assertEqual(rows[1]['severity'], 'ERROR')
        self.assertEqual(len({row['request_id'] for row in rows}), 1)
        self.assertIsNone(d.request_id_context.get())

    def test_escaping_poll_exception_logged_and_context_restored(self):
        def handler(request):
            raise RuntimeError('private-secret')

        with self.assertRaises(RuntimeError):
            DiagnosticMiddleware(handler)(self._poll_request())
        rows = d.read_events()['events']
        self.assertEqual([row['event_type'] for row in rows],
                         ['request.exception', 'request.started'])
        self.assertIsNone(d.request_id_context.get())

    def test_poll_identity_not_url_or_route_name_alone(self):
        for change in ('unresolved', 'callback', 'name', 'method'):
            request = self._poll_request()
            if change == 'unresolved':
                request.resolver_match = None
            elif change == 'callback':
                request.resolver_match.func = lambda request: HttpResponse()
            elif change == 'name':
                request.resolver_match.url_name = 'video_guided_run'
            else:
                request.method = 'POST'
            before = len(d.read_events()['events'])
            DiagnosticMiddleware(lambda request: HttpResponse())(request)
            self.assertEqual(len(d.read_events()['events']), before + 2)

    def test_normal_request_started_before_view_and_not_duplicated(self):
        request = RequestFactory().get('/')
        request.resolver_match = resolve('/')

        def handler(request):
            middleware.process_view(request, request.resolver_match.func, (), {})
            self.assertEqual([row['event_type'] for row in d.read_events()['events']],
                             ['request.started'])
            return HttpResponse()

        middleware = DiagnosticMiddleware(handler)
        middleware(request)
        self.assertEqual(len(d.read_events()['events']), 2)

    def test_async_poll_and_streaming_response_do_not_leak_context(self):
        prior = str(uuid.uuid4())
        consumed = []

        def content():
            consumed.append(d.request_id_context.get())
            yield b'ok'

        async def handler(request):
            self.assertNotEqual(d.request_id_context.get(), prior)
            return StreamingHttpResponse(content())

        async def run():
            token = d.request_id_context.set(prior)
            try:
                responses = await asyncio.gather(*(
                    DiagnosticMiddleware(handler)(self._poll_request()) for _ in range(3)
                ))
                self.assertEqual(d.request_id_context.get(), prior)
                self.assertFalse(consumed)
                for response in responses:
                    response.close()
            finally:
                d.request_id_context.reset(token)

        async_to_sync(run)()
        self.assertEqual(d.read_events()['events'], [])
        self.assertIsNone(d.request_id_context.get())

    def test_poll_failure_response_survives_unwritable_diagnostics(self):
        with mock.patch.object(d, '_append', side_effect=OSError('private-secret')) as append, \
             contextlib.redirect_stderr(io.StringIO()) as stderr:
            response = DiagnosticMiddleware(lambda request: HttpResponse(status=503))(
                self._poll_request())
        self.assertEqual(response.status_code, 503)
        self.assertEqual(append.call_count, 2)
        self.assertEqual(stderr.getvalue(), d._WARNING)
        self.assertIsNone(d.request_id_context.get())

    def test_async_request_context_is_restored(self):
        prior = str(uuid.uuid4())
        request = RequestFactory().get('/')

        async def handler(request):
            self.assertNotEqual(d.request_id_context.get(), prior)
            d.log_event('job.started', 'worker')
            return HttpResponse()

        async def run():
            token = d.request_id_context.set(prior)
            try:
                await DiagnosticMiddleware(handler)(request)
                self.assertEqual(d.request_id_context.get(), prior)
            finally:
                d.request_id_context.reset(token)

        async_to_sync(run)()
        events = d.read_events()['events']
        self.assertEqual(len(events), 3)
        self.assertEqual(len({event['request_id'] for event in events}), 1)

    def test_request_context_restored_when_sync_handler_escapes(self):
        prior = str(uuid.uuid4())
        token = d.request_id_context.set(prior)
        try:
            def handler(request):
                self.assertNotEqual(d.request_id_context.get(), prior)
                raise RuntimeError('secret')

            with self.assertRaises(RuntimeError):
                DiagnosticMiddleware(handler)(RequestFactory().get('/'))
            self.assertEqual(d.request_id_context.get(), prior)
        finally:
            d.request_id_context.reset(token)

    def test_async_cancellation_and_concurrent_context_isolation(self):
        async def handler(request):
            before = d.request_id_context.get()
            await asyncio.sleep(0)
            self.assertEqual(d.request_id_context.get(), before)
            if request.cancel:
                raise asyncio.CancelledError()
            return HttpResponse(before)

        async def one(cancel):
            prior = str(uuid.uuid4())
            token = d.request_id_context.set(prior)
            request = RequestFactory().get('/')
            request.cancel = cancel
            try:
                if cancel:
                    with self.assertRaises(asyncio.CancelledError):
                        await DiagnosticMiddleware(handler)(request)
                    result = None
                else:
                    result = (await DiagnosticMiddleware(handler)(request)).content.decode()
                    self.assertNotEqual(result, prior)
                self.assertEqual(d.request_id_context.get(), prior)
                return result
            finally:
                d.request_id_context.reset(token)

        async def run():
            return await asyncio.gather(one(True), one(False), one(False))

        results = async_to_sync(run)()
        self.assertNotEqual(results[1], results[2])

    def test_exception_middleware_and_explicit_correlation(self):
        request = RequestFactory().get('/')
        middleware = DiagnosticMiddleware(lambda request: HttpResponse())
        middleware.process_request(request)
        current = d.request_id_context.get()
        d.log_event('job.started', 'worker', run_id=3)
        middleware.process_exception(request, RuntimeError('secret'))
        middleware.process_response(request, HttpResponse(status=500))
        events = d.read_events()['events']
        self.assertEqual({e['request_id'] for e in events}, {current})
        self.assertEqual(events[1]['exception']['class'], 'RuntimeError')
        self.assertNotIn('secret', (self.directory / d._NAME).read_text())

    def test_failure_is_open_and_warning_is_constant_rate_limited(self):
        stderr = io.StringIO()
        with mock.patch.object(d, '_append', side_effect=PermissionError('secret path')), \
             contextlib.redirect_stderr(stderr):
            self.assertFalse(d.log_event('job.started', 'worker'))
            self.assertFalse(d.log_event('job.started', 'worker'))
        self.assertEqual(stderr.getvalue(), d._WARNING)

    def test_warning_stderr_reentry_is_nonrecursive_and_outside_lock(self):
        class GuardLock:
            held = False

            def __enter__(self):
                if self.held:
                    raise AssertionError('recursive warning lock')
                self.held = True

            def __exit__(self, *args):
                self.held = False

        guard = GuardLock()
        writes = []

        class ReenteringStderr:
            def write(self, text):
                self.assert_not_held()
                writes.append(text)
                d._warning_time = 0  # Exercise the thread guard even if the rate limit is reset.
                self.assert_false(d.log_event('job.failed', 'worker'))

            def assert_not_held(self):
                if guard.held:
                    raise AssertionError('stderr written while holding warning lock')

            def assert_false(self, value):
                if value:
                    raise AssertionError('nested emission unexpectedly succeeded')

        with mock.patch.object(d, '_warning_lock', guard), \
             mock.patch.object(d, '_append', side_effect=OSError('secret')), \
             contextlib.redirect_stderr(ReenteringStderr()):
            self.assertFalse(d.log_event('job.failed', 'worker'))
        self.assertEqual(writes, [d._WARNING])
        self.assertFalse(guard.held)

    def test_request_succeeds_when_diagnostics_are_unwritable(self):
        request = RequestFactory().get('/')
        middleware = DiagnosticMiddleware(lambda request: HttpResponse('ok'))
        with mock.patch.object(d, '_append', side_effect=PermissionError('secret path')) as write, \
             contextlib.redirect_stderr(io.StringIO()) as stderr:
            response = middleware(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(write.call_count, 2)
        self.assertEqual(stderr.getvalue(), d._WARNING)
        self.assertIsNone(d.request_id_context.get())

    def test_failed_lock_write_and_bad_settings_fail_open(self):
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            with mock.patch.object(d._Locked, '__enter__', side_effect=TimeoutError('secret')):
                self.assertFalse(d.log_event('job.started', 'worker'))
            with mock.patch.object(d.os, 'write', side_effect=OSError('secret')):
                self.assertFalse(d.log_event('job.started', 'worker'))
            with override_settings(DIAGNOSTICS_MAX_BYTES='secret'):
                self.assertFalse(d.log_event('job.started', 'worker'))
                self.assertTrue(d.read_events()['unavailable'])
        self.assertEqual(stderr.getvalue(), d._WARNING)

    def test_actual_process_lock_timeout_is_bounded_and_fail_open(self):
        context = multiprocessing.get_context('spawn')
        ready, release = context.Event(), context.Event()
        worker = context.Process(target=_hold_lock, args=(str(self.directory), ready, release))
        worker.start()
        try:
            self.assertTrue(ready.wait(10))
            with override_settings(DIAGNOSTICS_LOCK_WAIT_MS=30), \
                 contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertFalse(d.log_event('job.started', 'worker'))
                self.assertEqual(stderr.getvalue(), d._WARNING)
            self.assertFalse((self.directory / d._NAME).exists())
        finally:
            release.set()
            worker.join(10)
        self.assertEqual(worker.exitcode, 0)

    def test_thread_and_process_share_one_lock_wait_budget(self):
        context = multiprocessing.get_context('spawn')
        ready, release = context.Event(), context.Event()
        worker = context.Process(target=_hold_lock, args=(str(self.directory), ready, release))
        worker.start()
        timer = None
        try:
            self.assertTrue(ready.wait(10))
            d._thread_lock.acquire()
            timer = threading.Timer(0.25, d._thread_lock.release)
            timer.start()
            with override_settings(DIAGNOSTICS_LOCK_WAIT_MS=400), \
                 contextlib.redirect_stderr(io.StringIO()):
                start = time.monotonic()
                self.assertFalse(d.log_event('job.started', 'worker'))
                elapsed = time.monotonic() - start
            self.assertGreaterEqual(elapsed, 0.35)
            self.assertLess(elapsed, 0.58)
        finally:
            if timer:
                timer.join()
            release.set()
            worker.join(10)
        self.assertEqual(worker.exitcode, 0)

    @unittest.skipIf(os.name == 'nt', 'POSIX flock fault injection')
    def test_expired_budget_does_not_attempt_os_lock(self):
        import fcntl
        with mock.patch.object(d.time, 'monotonic', side_effect=[0.0, 0.0, 0.101]), \
             mock.patch.object(fcntl, 'flock') as flock:
            with self.assertRaises(TimeoutError):
                d._Locked(self.directory, 100, True).__enter__()
        flock.assert_not_called()
        self.assertTrue(d._thread_lock.acquire(blocking=False))
        d._thread_lock.release()
        with override_settings(DIAGNOSTICS_LOCK_WAIT_MS=0):
            self.assertTrue(d.log_event('job.started', 'worker'))

    def test_lock_close_fault_releases_thread_lock_on_exit(self):
        real_close = os.close
        self.directory.mkdir()
        locked = d._Locked(self.directory, 100, True)
        locked.__enter__()
        lock_fd = locked.fd

        def fail_after_close(fd):
            real_close(fd)
            if fd == lock_fd:
                raise OSError('secret')

        with mock.patch.object(d.os, 'close', side_effect=fail_after_close):
            with self.assertRaises(OSError):
                locked.__exit__(None, None, None)
        self.assertTrue(d._thread_lock.acquire(blocking=False))
        d._thread_lock.release()
        self.assertTrue(d.log_event('job.started', 'worker'))

    @unittest.skipIf(os.name == 'nt', 'POSIX flock fault injection')
    def test_os_unlock_failure_still_closes_and_releases_thread_lock(self):
        import fcntl
        locked = d._Locked(self.directory, 100, True)
        locked.__enter__()
        with mock.patch.object(fcntl, 'flock', side_effect=OSError('secret')):
            with self.assertRaises(OSError):
                locked.__exit__(None, None, None)
        self.assertTrue(d._thread_lock.acquire(blocking=False))
        d._thread_lock.release()
        self.assertTrue(d.log_event('job.started', 'worker'))

    @unittest.skipIf(os.name == 'nt', 'POSIX flock fault injection')
    def test_lock_close_fault_releases_thread_lock_on_enter_failure(self):
        import fcntl
        real_close = os.close

        def fail_after_close(fd):
            real_close(fd)
            raise OSError('secret')

        with mock.patch.object(fcntl, 'flock', side_effect=OSError('secret')), \
             mock.patch.object(d.os, 'close', side_effect=fail_after_close):
            with self.assertRaises(OSError):
                d._Locked(self.directory, 0, True).__enter__()
        self.assertTrue(d._thread_lock.acquire(blocking=False))
        d._thread_lock.release()
        self.assertTrue(d.log_event('job.started', 'worker'))

    def test_repository_path_and_symlink_to_repository_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with override_settings(DIAGNOSTICS_DIR=d._REPO / 'logs'):
                self.assertFalse(d.log_event('job.started', 'worker'))
            link = Path(self.tmp.name) / 'repo-link'
            try:
                link.symlink_to(d._REPO, target_is_directory=True)
            except OSError:
                self.skipTest('symlinks unavailable')
            with override_settings(DIAGNOSTICS_DIR=link / 'logs'):
                self.assertFalse(d.log_event('job.started', 'worker'))
                self.assertTrue(d.read_events()['unavailable'])

    def test_symlink_log_file_is_not_followed(self):
        self.directory.mkdir()
        outside = Path(self.tmp.name) / 'target'
        outside.write_text('unchanged')
        try:
            (self.directory / d._NAME).symlink_to(outside)
        except OSError:
            self.skipTest('symlinks unavailable')
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(d.log_event('job.started', 'worker'))
        self.assertEqual(outside.read_text(), 'unchanged')

    def test_hardlinked_log_and_lock_are_not_modified(self):
        for name in (d._NAME, '.events.lock'):
            with self.subTest(name=name):
                directory = Path(self.tmp.name) / f'hardlink-{name}'
                directory.mkdir()
                target = Path(self.tmp.name) / f'target-{name}'
                target.write_text('unchanged')
                if os.name != 'nt':
                    target.chmod(0o644)
                try:
                    os.link(target, directory / name)
                except OSError:
                    self.skipTest('hardlinks unavailable')
                mode = target.stat().st_mode
                with override_settings(DIAGNOSTICS_DIR=directory), \
                     contextlib.redirect_stderr(io.StringIO()):
                    self.assertFalse(d.log_event('job.started', 'worker'))
                self.assertEqual(target.read_text(), 'unchanged')
                self.assertEqual(target.stat().st_mode, mode)

    def test_unrelated_loggers_are_not_forwarded(self):
        import logging
        with contextlib.redirect_stderr(io.StringIO()):
            logging.getLogger('unrelated').warning('secret')
        self.assertFalse(self.directory.exists())
