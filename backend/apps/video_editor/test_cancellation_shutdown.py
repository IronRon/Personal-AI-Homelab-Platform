"""Owned synthetic children and committed job rows; no media/model/worker process."""
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path
from unittest import skipUnless
from unittest.mock import Mock, patch

from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone

from apps.core import diagnostics
from .models import VideoJob, VideoProject, VideoRun, VideoRunPhase
from .services import automated_run as auto, jobs, process_runner as runner, render


class ShutdownProcessTests(SimpleTestCase):
    @skipUnless(os.name == 'posix', 'POSIX child-reaping contract')
    def test_auto_reaping_configuration_fails_before_launch(self):
        with patch.object(runner.signal, 'getsignal', return_value=signal.SIG_IGN), \
             patch.object(runner.subprocess, 'Popen') as popen:
            with self.assertRaisesRegex(RuntimeError, 'default child reaping'):
                runner.run_process([sys.executable, '-c', 'pass'])
        popen.assert_not_called()

    def start(self, ready, processes):
        actual = subprocess.Popen

        def popen(*args, **kwargs):
            process = actual(*args, **kwargs)
            processes.append(process)
            return process

        code = f'import pathlib,time; pathlib.Path({str(ready)!r}).touch(); time.sleep(60)'
        return [sys.executable, '-c', code], popen

    def cleanup(self, processes):
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=2)
            if process.stderr and not process.stderr.closed:
                process.stderr.close()

    @skipUnless(os.name == 'posix', 'Sandboxed POSIX signal failure')
    def test_signal_failure_cannot_mask_cancellation_as_confirmed(self):
        with tempfile.TemporaryDirectory() as tmp:
            ready, processes = Path(tmp) / 'ready', []
            command, popen = self.start(ready, processes)
            try:
                with patch.object(runner.subprocess, 'Popen', side_effect=popen), \
                     patch.object(runner.os, 'killpg', side_effect=PermissionError('synthetic denial')), \
                     patch.object(runner, 'SHUTDOWN_SECONDS', .15):
                    with self.assertRaises(runner.ProcessShutdownUnconfirmed):
                        runner.run_process(command, cancel_check=ready.exists, grace_seconds=.01, poll_seconds=.01)
            finally:
                self.cleanup(processes)

    @skipUnless(os.name == 'posix', 'Sandboxed POSIX wait failure')
    def test_wait_failure_cannot_mask_cancellation_as_confirmed(self):
        with tempfile.TemporaryDirectory() as tmp:
            ready, processes = Path(tmp) / 'ready', []
            command, start = self.start(ready, processes)
            original_waits = []

            def popen(*args, **kwargs):
                process = start(*args, **kwargs)
                original_waits.append(process.wait)
                process.wait = Mock(side_effect=subprocess.TimeoutExpired('synthetic', .1))
                return process

            try:
                with patch.object(runner.subprocess, 'Popen', side_effect=popen), \
                     patch.object(runner, 'SHUTDOWN_SECONDS', .15):
                    with self.assertRaises(runner.ProcessShutdownUnconfirmed):
                        runner.run_process(command, cancel_check=ready.exists, grace_seconds=.01, poll_seconds=.01)
            finally:
                for process, wait in zip(processes, original_waits):
                    process.wait = wait
                self.cleanup(processes)

    @skipUnless(os.name == 'posix', 'Sandboxed POSIX descendant test')
    def test_leader_exit_does_not_confirm_a_surviving_descendant(self):
        with tempfile.TemporaryDirectory() as tmp:
            ready, processes = Path(tmp) / 'child', []
            child = (
                'import os,pathlib,signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); '
                f'pathlib.Path({str(ready)!r}).write_text(str(os.getpid())); time.sleep(60)'
            )
            parent = f'import subprocess,time; subprocess.Popen([{sys.executable!r}, "-c", {child!r}]); time.sleep(60)'
            actual_popen, actual_killpg = subprocess.Popen, os.killpg

            def popen(*args, **kwargs):
                process = actual_popen(*args, **kwargs)
                processes.append(process)
                return process

            def send(group, sig):
                if sig == signal.SIGKILL:
                    return  # Deliberately do not kill the surviving descendant.
                return actual_killpg(group, sig)

            try:
                with patch.object(runner.subprocess, 'Popen', side_effect=popen), \
                     patch.object(runner.os, 'killpg', side_effect=send), \
                     patch.object(runner, 'SHUTDOWN_SECONDS', .15):
                    with self.assertRaises(runner.ProcessShutdownUnconfirmed):
                        runner.run_process(
                            [sys.executable, '-c', parent], cancel_check=ready.exists,
                            grace_seconds=.01, poll_seconds=.01,
                        )
                self.assertIsNotNone(processes[0].returncode)
                os.kill(int(ready.read_text()), 0)  # Descendant really is still present.
            finally:
                if ready.exists():
                    try:
                        os.kill(int(ready.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                self.cleanup(processes)

    def test_windows_job_query_or_termination_failure_is_unconfirmed(self):
        # Windows API behavior is faked, not certified on this POSIX host.
        for failure in ('termination', 'accounting'):
            with self.subTest(failure=failure):
                process = Mock(pid=123, returncode=None, stderr=io.BytesIO())
                process.poll.return_value = None
                job = Mock(attached=True)
                job.stop.side_effect = RuntimeError(f'synthetic {failure} failure')
                started = []

                def popen(*args, **kwargs):
                    started.append(True)
                    return process

                with patch.object(runner.os, 'name', 'nt'), \
                     patch.object(runner, '_WindowsJob', return_value=job), \
                     patch.object(runner.subprocess, 'CREATE_NEW_PROCESS_GROUP', 512, create=True), \
                     patch.object(runner.subprocess, 'Popen', side_effect=popen):
                    with self.assertRaises(runner.ProcessShutdownUnconfirmed):
                        runner.run_process(['synthetic'], cancel_check=lambda: bool(started), grace_seconds=0)
                job.close.assert_called_once_with()


class ShutdownLifecycleTests(TransactionTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='video-shutdown-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'inbox').mkdir()
        (self.root / 'inbox' / 'synthetic.mp4').write_bytes(b'synthetic recording')
        settings = override_settings(
            VIDEO_EDITOR_STORAGE_ROOT=self.root, VIDEO_EDITOR_INBOX=self.root / 'inbox',
            DIAGNOSTICS_DIR=self.root / 'diagnostics',
        )
        settings.enable()
        self.addCleanup(settings.disable)
        self.project = VideoProject.objects.create(name='Synthetic')
        self.events = []
        logger = patch.object(jobs, 'log_event', side_effect=lambda event, *args, **kw: self.events.append((event, kw)))
        logger.start()
        self.addCleanup(logger.stop)
        heartbeat = patch.object(jobs, '_heartbeating', return_value=nullcontext())
        heartbeat.start()
        self.addCleanup(heartbeat.stop)

    def assert_pending(self, job):
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.RUNNING)
        self.assertIsNone(job.completed_at)
        self.assertTrue(job.worker_token)
        self.assertEqual(job.error_message, jobs.SHUTDOWN_UNCONFIRMED_MESSAGE)
        self.assertNotIn('job.cancelled', [event for event, _ in self.events])
        blocked = [kw for event, kw in self.events if event == 'process.failed']
        self.assertTrue(blocked)
        self.assertEqual(blocked[-1]['fields'], {'outcome': 'blocked'})

    def guided_job(self, key):
        run = auto.create_automated_run(
            self.project.pk, ['synthetic.mp4'], idempotency_key=key, create_authorized=True,
        )
        phase = run.phases.get(name='import')
        return run, phase, phase.jobs.get()

    @override_settings(VIDEO_EDITOR_EXTERNAL_GRAPHICS_ENABLED=True)
    def test_graphics_timeout_and_nonzero_after_cancel_remain_nonterminal(self):
        for error in (subprocess.TimeoutExpired('synthetic', .1), RuntimeError('SECRET /private/path nonzero')):
            with self.subTest(error=type(error).__name__):
                project = VideoProject.objects.create(name='Synthetic graphics')
                job = VideoJob.objects.create(project=project, job_type=VideoJob.RENDER)

                def adapter(**kwargs):
                    self.assertFalse(connection.in_atomic_block)
                    current = VideoJob.objects.get(pk=job.pk)
                    self.assertEqual(current.error_message, jobs.SHUTDOWN_UNCONFIRMED_MESSAGE)
                    self.assertEqual(jobs.request_job_cancellation(project.pk, job.pk), VideoJob.RUNNING)
                    raise error

                def body(job_id):
                    render._render_graphic(preset_id='synthetic', slot='intro', duration_seconds=1, output_path='unused')

                with patch.object(render, '_render_job', side_effect=body), \
                     patch('apps.video_editor.services.graphics.render_graphic', side_effect=adapter):
                    self.assertTrue(jobs.run_next_job())
                self.assert_pending(job)
                self.assertNotIn('SECRET', job.error_message)

    def test_normal_failure_before_external_graphics_remains_failed(self):
        job = VideoJob.objects.create(project=self.project, job_type=VideoJob.RENDER)
        with patch.object(render, '_render_job', side_effect=RuntimeError('synthetic normal failure')):
            self.assertTrue(jobs.run_next_job())
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.FAILED)
        self.assertIsNotNone(job.completed_at)

    def fail_child_shutdown(self, job_id):
        self.assertFalse(connection.in_atomic_block)
        ready = self.root / str(job_id)
        actual = subprocess.Popen
        processes = []

        def popen(*args, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            self.assertEqual(VideoJob.objects.get(pk=job_id).error_message, jobs.SHUTDOWN_UNCONFIRMED_MESSAGE)
            process = actual(*args, **kwargs)
            processes.append(process)
            return process

        def cancel():
            if ready.exists():
                jobs.request_job_cancellation(self.project.pk, job_id)
                return True
            return False

        code = f'import pathlib,time; pathlib.Path({str(ready)!r}).touch(); time.sleep(60)'
        try:
            with patch.object(runner.subprocess, 'Popen', side_effect=popen), \
                 patch.object(runner.os, 'killpg', side_effect=PermissionError('synthetic kill failure')), \
                 patch.object(runner, 'SHUTDOWN_SECONDS', .15):
                runner.run_process([sys.executable, '-c', code], cancel_check=cancel, grace_seconds=.01, poll_seconds=.01)
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=2)
                if not process.stderr.closed:
                    process.stderr.close()

    @skipUnless(os.name == 'posix', 'Sandboxed POSIX failure')
    def test_standalone_committed_marker_and_failed_shutdown_stay_pending(self):
        job = VideoJob.objects.create(project=self.project, job_type=VideoJob.TRANSCRIBE)
        with patch.object(jobs, 'transcribe_job', side_effect=self.fail_child_shutdown):
            self.assertTrue(jobs.run_next_job())
        self.assert_pending(job)

    @skipUnless(os.name == 'posix', 'Sandboxed POSIX failure')
    def test_guided_failed_shutdown_does_not_cancel_phase_cleanup_or_recover(self):
        run, phase, job = self.guided_job('synthetic')
        with patch.object(auto, 'suggest_filename_role', side_effect=lambda _: self.fail_child_shutdown(job.pk)), \
             patch.object(auto, '_cleanup_attempt') as cleanup:
            self.assertTrue(jobs.run_next_job())
        cleanup.assert_not_called()
        self.assert_pending(job)
        run.refresh_from_db()
        phase.refresh_from_db()
        self.assertEqual(run.status, VideoRun.RUNNING)
        self.assertEqual(phase.status, VideoRunPhase.RUNNING)
        with patch.object(auto, '_validate_inputs') as validate:
            self.assertFalse(auto.recover_interrupted_job(self.project.pk, job.pk))
        validate.assert_not_called()
        self.assert_pending(job)

    def test_committed_launch_marker_survives_interrupted_worker_and_blocks_recovery(self):
        run, phase, job = self.guided_job('interrupted')

        def interrupt(_):
            runner.mark_shutdown_pending()
            self.assertFalse(connection.in_atomic_block)
            raise KeyboardInterrupt()

        with patch.object(auto, 'suggest_filename_role', side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                jobs.run_next_job()
        job.refresh_from_db()
        self.assertEqual(job.error_message, jobs.SHUTDOWN_UNCONFIRMED_MESSAGE)
        self.assertFalse(auto.recover_interrupted_job(self.project.pk, job.pk))
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.RUNNING)

    def test_unconfirmed_outcome_never_overwrites_another_lease_or_terminal_state(self):
        for terminal in (False, True):
            with self.subTest(terminal=terminal):
                project = VideoProject.objects.create(name='Synthetic fence')
                job = VideoJob.objects.create(project=project, job_type=VideoJob.TRANSCRIBE)

                def moved(job_id):
                    VideoJob.objects.filter(pk=job_id).update(
                        worker_token='b' * 32, message='retained',
                        status=VideoJob.COMPLETED if terminal else VideoJob.RUNNING,
                    )
                    raise runner.ProcessShutdownUnconfirmed('synthetic uncertainty')

                with patch.object(jobs, 'transcribe_job', side_effect=moved):
                    self.assertTrue(jobs.run_next_job())
                job.refresh_from_db()
                self.assertEqual(job.worker_token, 'b' * 32)
                self.assertEqual(job.message, 'retained')
                self.assertEqual(job.status, VideoJob.COMPLETED if terminal else VideoJob.RUNNING)

    def test_masked_shutdown_error_keeps_committed_marker_and_safe_central_diagnostics(self):
        job = VideoJob.objects.create(project=self.project, job_type=VideoJob.TRANSCRIBE)

        def masked(job_id):
            runner.mark_shutdown_pending()
            jobs.request_job_cancellation(self.project.pk, job_id)
            raise OSError('SECRET /private/path cleanup masked shutdown')

        with patch.object(jobs, 'transcribe_job', side_effect=masked), \
             patch.object(jobs, 'log_event', diagnostics.log_event):
            self.assertTrue(jobs.run_next_job())
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.RUNNING)
        self.assertIsNone(job.completed_at)
        self.assertEqual(job.error_message, jobs.SHUTDOWN_UNCONFIRMED_MESSAGE)
        text = (self.root / 'diagnostics' / 'events.jsonl').read_text()
        events = [json.loads(line) for line in text.splitlines()]
        self.assertTrue(any(
            event['event_type'] == 'process.failed' and event['fields'].get('outcome') == 'blocked'
            for event in events
        ))
        self.assertNotIn('SECRET', text)
        self.assertNotIn('/private/path', text)

    def test_guided_masked_shutdown_error_cannot_terminalize_or_clean_attempt(self):
        run, phase, job = self.guided_job('masked')

        def masked(_):
            runner.mark_shutdown_pending()
            jobs.request_job_cancellation(self.project.pk, job.pk)
            raise OSError('synthetic masked shutdown')

        with patch.object(auto, 'suggest_filename_role', side_effect=masked), \
             patch.object(auto, '_cleanup_attempt') as cleanup:
            self.assertTrue(jobs.run_next_job())
        cleanup.assert_not_called()
        self.assert_pending(job)
        run.refresh_from_db()
        phase.refresh_from_db()
        self.assertEqual(run.status, VideoRun.RUNNING)
        self.assertEqual(phase.status, VideoRunPhase.RUNNING)

    def test_unconfirmed_candidates_do_not_starve_other_guided_recovery(self):
        eligible = None
        for index in range(22):
            run = VideoRun.objects.create(
                project=self.project, idempotency_key=f'fair-{index}',
                auto_authorized=True,
            )
            phase = VideoRunPhase.objects.create(run=run, name='import', position=0)
            eligible = VideoJob.objects.create(
                project=self.project, phase=phase, job_type=VideoJob.AUTO_RUN,
                status=VideoJob.RUNNING, worker_token='a' * 32,
                lease_expires_at=timezone.now() - timedelta(minutes=2),
                error_message=jobs.SHUTDOWN_UNCONFIRMED_MESSAGE if index < 21 else '',
            )
        with patch.object(auto, 'recover_interrupted_job', return_value=True) as recover:
            self.assertEqual(jobs.recover_interrupted_runs(limit=20), [eligible.pk])
        self.assertEqual(recover.call_args.args, (self.project.pk, eligible.pk))
