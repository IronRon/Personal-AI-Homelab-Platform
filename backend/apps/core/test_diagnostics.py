import asyncio
import contextlib
import datetime as dt
import io
import json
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
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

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

    def test_partial_append_finishes_short_writes_and_repairs_failed_rollback(self):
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
        self.assertTrue(d.log_event('job.completed', 'worker', job_id=4))
        self.assertEqual([json.loads(line)['job_id'] for line in path.read_bytes().splitlines()],
                         [1, 2, 4])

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
