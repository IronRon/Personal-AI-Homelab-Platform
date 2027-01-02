"""Synthetic lifecycle diagnostics; no provider, footage or persistent database."""
import json
import io
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.db import transaction
from django.core.management import call_command
from django.test import SimpleTestCase, TransactionTestCase, override_settings

from apps.core import diagnostics
from .models import VideoJob, VideoProject, VideoRun, VideoRunPhase
from .services import automated_run as auto, jobs, process_runner
from .services.frames import _remove_old_frames


class LifecycleDiagnosticTests(TransactionTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='video-diagnostics-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        (self.root / 'inbox').mkdir()
        (self.root / 'inbox' / 'ambiguous.mp4').write_bytes(b'synthetic recording')
        settings = override_settings(
            VIDEO_EDITOR_STORAGE_ROOT=self.root, VIDEO_EDITOR_INBOX=self.root / 'inbox',
            DIAGNOSTICS_DIR=self.root / 'diagnostics', OLLAMA_MODEL='fake',
        )
        settings.enable()
        self.addCleanup(settings.disable)
        self.project = VideoProject.objects.create(name='Synthetic')
        self.events = []
        mocked = patch.object(jobs, 'log_event', side_effect=self.record)
        mocked.start()
        self.addCleanup(mocked.stop)
        heartbeat = patch.object(jobs, '_heartbeating', return_value=nullcontext())
        heartbeat.start()
        self.addCleanup(heartbeat.stop)

    def record(self, event_type, component, **kwargs):
        self.events.append((event_type, kwargs))
        return True

    def create(self):
        return auto.create_automated_run(
            self.project.pk, ['ambiguous.mp4'], idempotency_key='secret-key',
            create_authorized=True,
        )

    def names(self):
        return [event for event, _ in self.events]

    def test_queue_decision_correlation_and_rollback(self):
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                run = VideoRun.objects.create(project=self.project, idempotency_key='rollback',
                                              auto_authorized=True)
                phase = VideoRunPhase.objects.create(run=run, name='import', position=0)
                auto._queue(run, phase)
                raise RuntimeError('rollback')
        self.assertEqual(self.events, [])
        run = self.create()
        job = VideoJob.objects.get(phase__run=run)
        self.assertEqual(self.names().count('phase.queued'), 1)
        queued = next(data for event, data in self.events if event == 'job.queued')
        self.assertEqual((queued['project_id'], queued['run_id'], queued['phase_id'], queued['job_id']),
                         (self.project.pk, run.pk, job.phase_id, job.pk))
        self.assertTrue(jobs.run_next_job())
        self.assertIn('job.claimed', self.names())
        self.assertIn('phase.started', self.names())
        self.assertIn('run.decision_required', self.names())
        self.assertIn('job.completed', self.names())
        self.assertNotIn('secret-key', repr(self.events))

    def test_cancel_is_once_and_heartbeats_do_not_log(self):
        run = self.create()
        job = VideoJob.objects.get(phase__run=run)
        self.events.clear()
        self.assertEqual(jobs.request_job_cancellation(self.project.pk, job.pk), VideoJob.CANCELLED)
        self.assertEqual(jobs.request_job_cancellation(self.project.pk, job.pk), VideoJob.CANCELLED)
        self.assertEqual(self.names().count('job.cancellation_requested'), 1)
        self.assertEqual(self.names().count('job.cancelled'), 1)
        self.assertIn('run.cancelled', self.names())
        self.events.clear()
        jobs.heartbeat_job(job.pk, 'not-a-token')
        self.assertEqual(self.events, [])

    def test_running_cancellation_acknowledgement_and_claim_rejection(self):
        run = self.create()
        job = VideoJob.objects.get(phase__run=run)
        with jobs.job_execution_guard(self.project.pk, job.pk):
            self.assertFalse(jobs.run_next_job())
        self.assertIn('worker.claim_rejected', self.names())
        self.events.clear()

        def cancel_and_ack(job_id):
            self.assertEqual(jobs.request_job_cancellation(self.project.pk, job_id), VideoJob.RUNNING)
            raise jobs.JobCancellationAcknowledged()

        with patch.object(auto, 'automated_run_job', side_effect=cancel_and_ack):
            self.assertTrue(jobs.run_next_job())
        self.assertEqual(self.names().count('job.cancellation_requested'), 1)
        self.assertEqual(self.names().count('job.cancelled'), 1)

    def test_successful_phase_completion_and_stale_transition(self):
        run = VideoRun.objects.create(project=self.project, idempotency_key='phase')
        phase = VideoRunPhase.objects.create(run=run, name='analysis', position=0)
        self.assertTrue(jobs.transition_phase(self.project.pk, phase.pk, 0, VideoRunPhase.RUNNING))
        self.assertFalse(jobs.transition_phase(self.project.pk, phase.pk, 0, VideoRunPhase.RUNNING))
        self.assertTrue(jobs.complete_phase(self.project.pk, phase.pk, 1, {}, lambda _: True))
        self.assertEqual(self.names().count('phase.started'), 1)
        self.assertEqual(self.names().count('phase.completed'), 1)
        self.assertTrue(all(data['run_id'] == run.pk for _, data in self.events))

    def test_recovery_observation_lock_retry_and_blocked_validation(self):
        run = self.create()
        with patch.object(auto, 'automated_run_job', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                jobs.run_next_job()
        job = VideoJob.objects.get(phase__run=run)
        self.events.clear()
        with jobs.job_execution_guard(self.project.pk, job.pk):
            self.assertFalse(auto.recover_interrupted_job(self.project.pk, job.pk))
        self.assertEqual(self.names(), ['run.recovery_started', 'run.recovery_blocked'])
        self.assertEqual(self.events[0][1]['fields']['status'], 'pending')
        self.events.clear()
        self.assertTrue(auto.recover_interrupted_job(self.project.pk, job.pk))
        self.assertIn('run.recovery_completed', self.names())
        self.assertIn('started', [(item.get('fields') or {}).get('status') for _, item in self.events])
        run.refresh_from_db()
        self.assertTrue(auto.retry_automated_run(self.project.pk, run.pk, run.revision))
        self.assertIn('phase.retry_requested', self.names())
        self.assertIn('run.retry_requested', self.names())

    def test_recovery_invalid_checkpoint_is_blocked(self):
        run = self.create()
        with patch.object(auto, 'automated_run_job', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                jobs.run_next_job()
        job = VideoJob.objects.get(phase__run=run)
        VideoJob.objects.filter(pk=job.pk).update(phase=run.phases.get(name='analysis'))
        self.events.clear()
        with patch.object(auto, '_validate_inputs', side_effect=ValueError('secret')), \
             patch.object(auto, '_validate_inputs_metadata', side_effect=ValueError('secret')):
            self.assertTrue(auto.recover_interrupted_job(self.project.pk, job.pk))
        self.assertIn('run.recovery_blocked', self.names())
        self.assertNotIn('run.recovery_completed', self.names())

    def test_failure_retains_safe_ui_and_exception_is_captured(self):
        run = self.create()
        with patch.object(auto, 'suggest_filename_role', side_effect=RuntimeError('secret transcript /private/path')):
            self.assertTrue(jobs.run_next_job())
        job = VideoJob.objects.get(phase__run=run)
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.FAILED)
        self.assertNotIn('secret transcript', job.error_message)
        failure = next(data for event, data in self.events if event == 'job.failed')
        self.assertIsInstance(failure['exception'], RuntimeError)
        self.assertEqual(failure['run_id'], run.pk)
        self.assertEqual(failure['phase_id'], job.phase_id)

    def test_logging_failure_does_not_change_workflow(self):
        with patch.object(jobs, 'log_event', side_effect=RuntimeError('logger broken')):
            run = self.create()
            self.assertTrue(jobs.run_next_job())
        run.refresh_from_db()
        self.assertEqual(run.status, VideoRun.AWAITING_DECISION)

    def test_cleanup_warning_is_preserved_without_path_logging(self):
        job = VideoJob.objects.create(project=self.project, job_type=VideoJob.EXTRACT_FRAMES)
        old = self.root / '1'
        old.mkdir()

        def finish_with_cleanup(job_id):
            VideoJob.objects.filter(pk=job_id).update(status=VideoJob.COMPLETED)
            _remove_old_frames(self.root, {1}, job_id, self.project.pk)

        with patch('apps.video_editor.services.frames.shutil.rmtree',
                   side_effect=OSError('secret /private/path')), \
             patch.object(jobs, 'extract_frames_job', side_effect=finish_with_cleanup):
            self.assertTrue(jobs.run_next_job())
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.COMPLETED)
        self.assertEqual(job.message, 'Frames extracted, but old frame files could not be removed; check server logs.')
        self.assertEqual(self.names().count('job.completed'), 1)
        self.assertEqual(self.names().count('frames.cleanup_failed'), 1)
        failure = next(data for event, data in self.events if event == 'frames.cleanup_failed')
        self.assertEqual(failure['fields'], {'outcome': 'failure'})
        self.assertIsInstance(failure['exception'], OSError)

    def test_cleanup_failure_event_passes_central_sanitizer(self):
        job = VideoJob.objects.create(project=self.project, job_type=VideoJob.EXTRACT_FRAMES)
        old = self.root / '1'
        old.mkdir()
        with patch.object(jobs, 'log_event', diagnostics.log_event), \
             patch('apps.video_editor.services.frames.shutil.rmtree',
                   side_effect=OSError('SECRET /private/path')):
            _remove_old_frames(self.root, {1}, job.pk, self.project.pk)
        text = (self.root / 'diagnostics' / 'events.jsonl').read_text()
        event = json.loads(text)
        self.assertEqual(event['event_type'], 'frames.cleanup_failed')
        self.assertEqual(event['fields']['outcome'], 'failure')
        self.assertNotIn('SECRET', text)
        self.assertNotIn('/private/path', text)

    def test_central_sanitizer_removes_exception_message_and_paths(self):
        # Foundation's additional vocabulary is not necessarily integrated yet.
        with patch.object(jobs, 'log_event', diagnostics.log_event), \
             patch.object(diagnostics, 'EVENT_TYPES', diagnostics.EVENT_TYPES | {'job.failed'}):
            try:
                raise RuntimeError('SECRET /private/path transcript prompt')
            except RuntimeError as exc:
                jobs.diagnostic_event('job.failed', project_id=self.project.pk, exception=exc)
        text = (self.root / 'diagnostics' / 'events.jsonl').read_text()
        event = json.loads(text)
        self.assertEqual(event['exception']['class'], 'RuntimeError')
        for secret in ('SECRET', '/private/path', 'transcript', 'prompt'):
            self.assertNotIn(secret, text)

    def test_worker_console_pickup_failure_and_no_idle_spam(self):
        run = self.create()
        output = io.StringIO()
        with patch.object(jobs, 'log_event', diagnostics.log_event), \
             patch.object(auto, 'suggest_filename_role', side_effect=RuntimeError('SECRET /private/path')):
            call_command('run_video_worker', once=True, stdout=output)
        text = output.getvalue()
        for event in ('worker.started', 'job.claimed', 'job.started', 'job.failed', 'worker.completed'):
            self.assertEqual(text.count(event), 1)
        self.assertIn(f'run_id={run.pk}', text)
        self.assertNotIn('SECRET', text)
        self.assertNotIn('/private/path', text)
        output = io.StringIO()
        with patch.object(jobs, 'log_event', diagnostics.log_event):
            call_command('run_video_worker', once=True, stdout=output)
        self.assertEqual([line.split()[0] for line in output.getvalue().splitlines()],
                         ['worker.started', 'worker.completed'])

    def test_terminal_failure_and_worker_failure_are_safe(self):
        class BadStream(io.StringIO):
            def write(self, text):
                raise OSError('secret')
        run = self.create()
        with patch.object(jobs, 'log_event', diagnostics.log_event):
            call_command('run_video_worker', once=True, stdout=BadStream())
        run.refresh_from_db()
        self.assertEqual(run.status, VideoRun.AWAITING_DECISION)
        output = io.StringIO()
        with patch.object(jobs, 'log_event', diagnostics.log_event), \
             patch('apps.video_editor.management.commands.run_video_worker.recover_interrupted_runs',
                   side_effect=RuntimeError('secret')):
            with self.assertRaises(RuntimeError):
                call_command('run_video_worker', once=True, stdout=output)
        self.assertIn('worker.failed', output.getvalue())
        self.assertNotIn('secret', output.getvalue())

    def test_provider_correlation_resets_on_exception_and_thread(self):
        import threading
        run = self.create()
        job = VideoJob.objects.get(phase__run=run)
        def execute(job_id):
            diagnostics.log_event('ollama.completed', 'assistant', fields={'operation': 'chat'})
            thread = threading.Thread(target=lambda: diagnostics.log_event(
                'ollama.completed', 'assistant', fields={'operation': 'chat'}))
            thread.start()
            thread.join()
            raise RuntimeError('private')
        with patch.object(jobs, 'log_event', diagnostics.log_event), \
             patch.object(auto, 'automated_run_job', side_effect=execute):
            self.assertTrue(jobs.run_next_job())
            diagnostics.log_event('ollama.completed', 'assistant', fields={'operation': 'chat'})
        events = [json.loads(line) for line in (self.root / 'diagnostics' / 'events.jsonl').read_text().splitlines()]
        calls = [e for e in events if e['event_type'] == 'ollama.completed']
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0]['job_id'], job.pk)
        self.assertEqual(calls[0]['run_id'], str(run.pk))
        self.assertEqual(calls[0]['phase_id'], job.phase_id)
        self.assertNotIn('job_id', calls[1])
        self.assertNotIn('job_id', calls[2])

    def test_worker_console_cancellation_recovery_and_interrupt(self):
        run = self.create()
        job = VideoJob.objects.get(phase__run=run)
        output = io.StringIO()
        def recover():
            jobs.diagnostic_event('run.recovery_started', project_id=self.project.pk, run_id=run.pk)
            jobs.diagnostic_event('run.recovery_blocked', project_id=self.project.pk, run_id=run.pk)
        def cancel():
            jobs.request_job_cancellation(self.project.pk, job.pk)
            raise KeyboardInterrupt()
        with patch.object(jobs, 'log_event', diagnostics.log_event), \
             patch('apps.video_editor.management.commands.run_video_worker.recover_interrupted_runs', side_effect=recover), \
             patch('apps.video_editor.management.commands.run_video_worker.run_next_job', side_effect=cancel):
            call_command('run_video_worker', stdout=output)
        text = output.getvalue()
        for event in ('run.recovery_started', 'run.recovery_blocked', 'job.cancelled', 'worker.completed'):
            self.assertEqual(text.count(event), 1)
        self.assertIn('outcome=cancelled', text)

    def test_standalone_job_masks_outer_run_and_restores_scope(self):
        job = VideoJob.objects.create(project=self.project, job_type=VideoJob.TRANSCRIBE)
        def execute(job_id):
            diagnostics.log_event('ollama.completed', 'assistant', fields={'operation': 'chat'})
            VideoJob.objects.filter(pk=job_id).update(status=VideoJob.COMPLETED)
        with patch.object(jobs, 'log_event', diagnostics.log_event), \
             patch.object(jobs, 'transcribe_job', side_effect=execute), \
             diagnostics.diagnostic_correlation(run_id=123, phase_id=456):
            self.assertTrue(jobs.run_next_job())
            diagnostics.log_event('ollama.completed', 'assistant', fields={'operation': 'chat'})
        events = [json.loads(line) for line in (self.root / 'diagnostics' / 'events.jsonl').read_text().splitlines()]
        calls = [e for e in events if e['event_type'] == 'ollama.completed']
        self.assertEqual(calls[0]['job_id'], job.pk)
        self.assertNotIn('run_id', calls[0])
        self.assertNotIn('phase_id', calls[0])
        self.assertEqual((calls[1]['run_id'], calls[1]['phase_id']), (123, 456))

    def test_worker_console_reports_real_lock_blocked_recovery(self):
        run = self.create()
        with patch.object(auto, 'automated_run_job', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                jobs.run_next_job()
        job = VideoJob.objects.get(phase__run=run)
        output = io.StringIO()
        with jobs.job_execution_guard(self.project.pk, job.pk), \
             patch.object(jobs, 'log_event', diagnostics.log_event):
            call_command('run_video_worker', once=True, stdout=output)
        self.assertIn('run.recovery_started', output.getvalue())
        self.assertIn('run.recovery_blocked', output.getvalue())
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.RUNNING)


class WorkerMaintenanceTests(SimpleTestCase):
    def test_timer_uses_monotonic_interval_and_retries_failed_requests(self):
        from .management.commands import run_video_worker as worker

        class FakeStop:
            now = 100
            waits = []

            def is_set(self):
                return False

            def wait(self, delay):
                self.waits.append(delay)
                self.now += delay
                return len(self.waits) == 3

        stop = FakeStop()
        clock = SimpleNamespace(monotonic=lambda: stop.now)
        with patch.object(worker, 'time', clock), \
             patch.object(worker, 'diagnostic_retention_interval', return_value=10), \
             patch.object(worker, 'request_diagnostic_maintenance',
                          side_effect=[RuntimeError('secret'), False]) as request, \
             patch.object(worker, '_report_maintenance_error') as report:
            worker._maintenance_timer(stop)
        self.assertEqual(stop.waits, [10, 10, 10])
        self.assertEqual(request.call_count, 2)
        report.assert_called_once_with()

    def test_disabled_and_invalid_config_use_core_behavior_without_io(self):
        from apps.core import diagnostic_retention as retention
        from .management.commands import run_video_worker as worker

        settings = dict(
            DIAGNOSTICS_RETENTION_ROUTINE_HOURS=24, DIAGNOSTICS_RETENTION_WARNING_HOURS=72,
            DIAGNOSTICS_RETENTION_CRITICAL_HOURS=168, DIAGNOSTICS_RETENTION_INTERVAL_SECONDS=60,
            DIAGNOSTICS_RETENTION_TICK_BYTES=65536,
        )
        for enabled, warned in ((False, False), ('invalid', True)):
            with self.subTest(enabled=enabled), \
                 override_settings(DIAGNOSTICS_RETENTION_ENABLED=enabled, **settings), \
                 patch.object(retention.d, '_terminal_warn') as warning, \
                 patch.object(retention, 'maintain_diagnostics_tick') as tick:
                worker._maintenance_timer(threading.Event())
                tick.assert_not_called()
                self.assertEqual(warning.called, warned)

    def test_once_skips_retention_and_still_processes_one_poll(self):
        from .management.commands import run_video_worker as worker
        with patch.object(worker, 'diagnostic_event'), \
             patch.object(worker, '_safe_terminal', return_value=nullcontext()), \
             patch.object(worker, 'recover_interrupted_runs') as recover, \
             patch.object(worker, 'run_next_job', return_value=False) as poll, \
             patch.object(worker, 'diagnostic_retention_interval') as interval, \
             patch.object(worker, 'request_diagnostic_maintenance') as request:
            call_command('run_video_worker', once=True, stdout=io.StringIO())
        recover.assert_called_once_with()
        poll.assert_called_once_with()
        interval.assert_not_called()
        request.assert_not_called()

    def test_timer_start_failure_warns_and_worker_still_polls(self):
        from .management.commands import run_video_worker as worker
        original_thread = threading.Thread
        reporters = []

        class BadTimer:
            def start(self):
                raise RuntimeError('secret /private/path')

        def thread_factory(*args, **kwargs):
            if kwargs.get('name') == 'video-diagnostic-maintenance':
                return BadTimer()
            thread = original_thread(*args, **kwargs)
            reporters.append(thread)
            return thread

        with self.assertLogs(worker.__name__, level='WARNING') as logs, \
             patch.object(worker, 'diagnostic_event') as event, \
             patch.object(worker, '_safe_terminal', return_value=nullcontext()), \
             patch.object(worker, 'recover_interrupted_runs') as recover, \
             patch.object(worker, 'run_next_job', side_effect=[True, KeyboardInterrupt]) as poll, \
             patch.object(worker.threading, 'Thread', side_effect=thread_factory):
            call_command('run_video_worker', stdout=io.StringIO())
            for reporter in reporters:
                reporter.join(timeout=2)
                self.assertFalse(reporter.is_alive())
        self.assertEqual(logs.output, [
            f'WARNING:{worker.__name__}:Video diagnostic maintenance scheduling failed.',
        ])
        self.assertEqual(recover.call_count, 2)
        self.assertEqual(poll.call_count, 2)
        self.assertEqual([call.args[0] for call in event.call_args_list], ['worker.started', 'worker.completed'])

    def test_warning_thread_failure_uses_core_fallback_without_stopping_jobs(self):
        from .management.commands import run_video_worker as worker
        with patch.object(worker, 'diagnostic_event'), \
             patch.object(worker, '_safe_terminal', return_value=nullcontext()), \
             patch.object(worker, 'recover_interrupted_runs') as recover, \
             patch.object(worker, 'run_next_job', side_effect=KeyboardInterrupt) as poll, \
             patch.object(worker.threading, 'Thread', side_effect=RuntimeError('secret')), \
             patch.object(worker, '_terminal_warn') as warning:
            call_command('run_video_worker', stdout=io.StringIO())
        recover.assert_called_once_with()
        poll.assert_called_once_with()
        warning.assert_called_once_with()

    def test_blocked_warning_does_not_block_worker_polling(self):
        from .management.commands import run_video_worker as worker
        original_thread = threading.Thread
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()

        class BadTimer:
            def start(self):
                raise RuntimeError('secret')

        def thread_factory(*args, **kwargs):
            return BadTimer() if kwargs.get('name') == 'video-diagnostic-maintenance' else original_thread(*args, **kwargs)

        def blocked_warning():
            entered.set()
            try:
                release.wait(5)
            finally:
                finished.set()

        def poll():
            self.assertTrue(entered.wait(2))
            raise KeyboardInterrupt()

        try:
            with patch.object(worker, 'diagnostic_event'), \
                 patch.object(worker, '_safe_terminal', return_value=nullcontext()), \
                 patch.object(worker, 'recover_interrupted_runs') as recover, \
                 patch.object(worker, 'run_next_job', side_effect=poll), \
                 patch.object(worker, '_report_maintenance_error', side_effect=blocked_warning), \
                 patch.object(worker.threading, 'Thread', side_effect=thread_factory):
                call_command('run_video_worker', stdout=io.StringIO())
                self.assertFalse(finished.is_set())
            recover.assert_called_once_with()
        finally:
            release.set()
            self.assertTrue(finished.wait(2))

    def test_unexpected_core_failure_warns_without_exception_text(self):
        from .management.commands import run_video_worker as worker
        with patch.object(worker, 'diagnostic_retention_interval', side_effect=RuntimeError('secret /private')), \
             self.assertLogs(worker.__name__, level='WARNING') as logs:
            worker._maintenance_timer(threading.Event())
        self.assertEqual(logs.output, [
            f'WARNING:{worker.__name__}:Video diagnostic maintenance scheduling failed.',
        ])

    def test_timer_runs_during_blocking_job_and_shutdown_does_not_wait_for_retention(self):
        from .management.commands import run_video_worker as worker
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        calls = []

        def request():
            entered.set()
            try:
                release.wait(5)
            finally:
                finished.set()
            return True

        def poll():
            calls.append('poll')
            self.assertTrue(entered.wait(2))
            raise KeyboardInterrupt()

        try:
            with patch.object(worker, 'diagnostic_event') as event, \
                 patch.object(worker, '_safe_terminal', return_value=nullcontext()), \
                 patch.object(worker, 'recover_interrupted_runs'), \
                 patch.object(worker, 'run_next_job', side_effect=poll), \
                 patch.object(worker, 'diagnostic_retention_interval', return_value=.01), \
                 patch.object(worker, 'request_diagnostic_maintenance', side_effect=request):
                call_command('run_video_worker', stdout=io.StringIO())
                self.assertFalse(finished.is_set())
            self.assertEqual(calls, ['poll'])
            self.assertIn('worker.completed', [call.args[0] for call in event.call_args_list])
        finally:
            release.set()
            self.assertTrue(finished.wait(2))

    def test_worker_failure_is_still_reported_and_raised(self):
        from .management.commands import run_video_worker as worker
        with patch.object(worker, 'diagnostic_event') as event, \
             patch.object(worker, '_safe_terminal', return_value=nullcontext()), \
             patch.object(worker, 'recover_interrupted_runs', side_effect=RuntimeError('secret')), \
             patch.object(worker, 'diagnostic_retention_interval', return_value=60), \
             patch.object(worker, 'request_diagnostic_maintenance'):
            with self.assertRaises(RuntimeError):
                call_command('run_video_worker', stdout=io.StringIO())
        self.assertEqual([call.args[0] for call in event.call_args_list], ['worker.started', 'worker.failed'])


class ProcessDiagnosticTests(TransactionTestCase):
    @skipUnless(sys.platform == 'darwin', 'Darwin zombie-group signal semantics')
    def test_darwin_permission_exception_requires_pinned_sole_zombie(self):
        child = subprocess.Popen(
            [sys.executable, '-c', 'import time; time.sleep(10)'], start_new_session=True,
        )
        try:
            self.assertFalse(process_runner._darwin_exited_group_leader_only(child))
            os.kill(child.pid, signal.SIGTERM)
            deadline = time.monotonic() + 5
            while os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.01)
            self.assertIsNone(child.returncode)  # No poll/wait has released its PID.
            self.assertTrue(process_runner._darwin_exited_group_leader_only(child))
            exited = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            with patch.object(process_runner.os, 'waitid', side_effect=[None, exited]):
                self.assertTrue(process_runner._darwin_exited_group_leader_only(child))
            with patch('ctypes.CDLL') as library:
                # Two members (or a full buffer) never establishes sole ownership.
                library.return_value.proc_listpids.return_value = 8
                self.assertFalse(process_runner._darwin_exited_group_leader_only(child))
                library.return_value.proc_listpids.return_value = -1
                self.assertFalse(process_runner._darwin_exited_group_leader_only(child))
        finally:
            child.wait(timeout=5)
        self.assertFalse(process_runner._darwin_exited_group_leader_only(child))
        with self.assertRaises(ChildProcessError):
            os.waitpid(child.pid, os.WNOHANG)

    @skipUnless(os.name == 'posix', 'POSIX process-group permissions')
    def test_genuine_signal_permission_failure_is_not_cancel_acknowledgement(self):
        children, calls = [], []
        original_popen = subprocess.Popen
        denied = PermissionError('synthetic group signal denied')
        checks = [0]

        def start(*args, **kwargs):
            child = original_popen(*args, **kwargs)
            children.append(child)
            return child

        def send(pid, sig):
            self.assertEqual(pid, children[0].pid)
            if sig == signal.SIGKILL:
                raise denied
            # Keep the actual direct child alive to exercise a genuine denial.

        def cancel_check():
            checks[0] += 1
            return checks[0] > 1

        with patch.object(process_runner.subprocess, 'Popen', side_effect=start), \
             patch.object(process_runner.os, 'killpg', side_effect=send), \
             patch.object(process_runner, 'log_event', side_effect=lambda event, *a, **k: calls.append(event)):
            with self.assertRaises(process_runner.ProcessShutdownUnconfirmed) as caught:
                process_runner.run_process(
                    [sys.executable, '-c', 'import time; time.sleep(10)'],
                    cancel_check=cancel_check, grace_seconds=0, poll_seconds=.01,
                )
        # Retain the actual syscall error, but propagate a distinct outcome so
        # neither standalone nor guided handlers can acknowledge cancellation.
        self.assertIs(caught.exception.__cause__, denied)
        self.assertEqual(calls, ['process.started', 'process.failed'])
        self.assertIsNotNone(children[0].returncode)
        self.assertTrue(children[0].stderr.closed)
        if os.name == 'posix':
            with self.assertRaises(ChildProcessError):
                os.waitpid(children[0].pid, os.WNOHANG)

    def test_interrupt_logs_only_after_child_cleanup_and_reraises_same_exception(self):
        processes, calls = [], []
        original_popen = subprocess.Popen
        interrupt = KeyboardInterrupt('synthetic secret')
        checks = [0]

        def start(*args, **kwargs):
            child = original_popen(*args, **kwargs)
            processes.append(child)
            return child

        def cancel_check():
            checks[0] += 1
            if checks[0] > 1:
                raise interrupt
            return False

        def capture(event, component, **data):
            if event == 'process.cancelled':
                self.assertIsNotNone(processes[0].returncode)
                self.assertTrue(processes[0].stderr.closed)
                self.assertIs(data['exception'], interrupt)
            calls.append(event)

        with patch.object(process_runner.subprocess, 'Popen', side_effect=start), \
             patch.object(process_runner, 'log_event', side_effect=capture):
            with self.assertRaises(KeyboardInterrupt) as caught:
                process_runner.run_process(
                    [sys.executable, '-c', 'import time; time.sleep(10)'],
                    cancel_check=cancel_check, grace_seconds=0, poll_seconds=.01,
                )
        self.assertIs(caught.exception, interrupt)
        self.assertEqual(calls, ['process.started', 'process.cancelled'])

    def test_process_outcomes_and_fail_open(self):
        calls, children = [], []
        original_popen = subprocess.Popen

        def start(*args, **kwargs):
            child = original_popen(*args, **kwargs)
            children.append(child)
            return child

        def capture(event, component, **data):
            calls.append((event, data))

        with patch.object(process_runner, 'log_event', side_effect=capture), \
             patch.object(process_runner.subprocess, 'Popen', side_effect=start), \
             process_runner.process_diagnostic_context(project_id=1, job_id=2):
            process_runner.run_process([sys.executable, '-c', 'pass'], grace_seconds=0, poll_seconds=.01)
            with self.assertRaises(RuntimeError):
                process_runner.run_process([sys.executable, '-c', 'import sys; sys.stderr.write("SECRET"); sys.exit(1)'],
                                           grace_seconds=0, poll_seconds=.01)
            with self.assertRaises(RuntimeError):
                process_runner.run_process([sys.executable, '-c', 'import time; time.sleep(10)'],
                                           timeout=.05, grace_seconds=0, poll_seconds=.01)
            count = [0]
            def cancel():
                count[0] += 1
                return count[0] > 2
            with self.assertRaises(process_runner.ProcessCancelled):
                process_runner.run_process([sys.executable, '-c', 'import time; time.sleep(10)'],
                                           cancel_check=cancel, grace_seconds=0, poll_seconds=.01)
        self.assertEqual([name for name, _ in calls], [
            'process.started', 'process.completed', 'process.started', 'process.failed',
            'process.started', 'process.timed_out', 'process.started', 'process.cancelled',
        ])
        self.assertTrue(all(data['project_id'] == 1 and data['job_id'] == 2 for _, data in calls))
        with patch.object(process_runner, 'log_event', side_effect=RuntimeError('broken')):
            process_runner.run_process([sys.executable, '-c', 'pass'], grace_seconds=0, poll_seconds=.01)
        for child in children:
            with self.subTest(pid=child.pid):
                self.assertIsNotNone(child.returncode)
                self.assertTrue(child.stderr.closed)
                if os.name == 'posix':
                    with self.assertRaises(ChildProcessError):
                        os.waitpid(child.pid, os.WNOHANG)

    def test_process_diagnostics_do_not_include_argv_or_stderr(self):
        with tempfile.TemporaryDirectory(prefix='video-process-log-') as tmp, \
             override_settings(DIAGNOSTICS_DIR=tmp), \
             process_runner.process_diagnostic_context(project_id=1, job_id=2):
            with self.assertRaises(RuntimeError):
                process_runner.run_process(
                    [sys.executable, '-c', 'import sys; sys.stderr.write("SECRET-private-argv"); sys.exit(2)'],
                    grace_seconds=0, poll_seconds=.01,
                )
            text = (Path(tmp) / 'events.jsonl').read_text()
            self.assertNotIn('SECRET-private-argv', text)
            self.assertEqual([json.loads(line)['event_type'] for line in text.splitlines()],
                             ['process.started', 'process.failed'])
