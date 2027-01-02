import hashlib
import math
import os
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import uuid
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest import skipUnless
from unittest.mock import Mock, patch

from django.db import DatabaseError, connection
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from .models import MediaAsset, VideoClip, VideoJob, VideoProject, VideoRun, VideoRunPhase
from .services.jobs import (
    JobCancellationAcknowledged, cancellation_requested, enqueue_render,
    complete_phase, request_job_cancellation, run_next_job, transition_phase, transition_run,
)
from .services.process_runner import ProcessCancelled, run_process
from .services.render import _finalize_job_output, render_job
from .services.run_render import (
    RunClip, RunRenderSnapshot, RunSource, _resolve_snapshot, render_run_snapshot,
    render_video_run, run_output_path,
)


class ProcessRunnerTests(SimpleTestCase):
    def test_pre_cancel_never_starts_a_process(self):
        with patch('subprocess.Popen') as popen:
            with self.assertRaises(ProcessCancelled):
                run_process([sys.executable, '-c', 'pass'], cancel_check=lambda: True)
        popen.assert_not_called()

    def test_success_and_bounded_failure_diagnostic(self):
        run_process([sys.executable, '-c', 'pass'])
        with self.assertRaises(RuntimeError) as caught:
            run_process([sys.executable, '-c',
                         'import sys; sys.stderr.write("x"*1000000); sys.exit(7)'])
        self.assertLessEqual(len(str(caught.exception)), 3000)
        self.assertIn('xxx', str(caught.exception))

    def _assert_stopped(self, pid):
        if os.name == 'nt':
            return  # Actual Windows Job Object verification remains a target-PC check.
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        # A reparented grandchild may be an unreaped zombie until init reaps it;
        # that is stopped, not an executing child left by the supervisor.
        result = subprocess.run(
            ['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True, timeout=5,
        )
        self.assertTrue(result.stdout.strip().startswith('Z'), result.stdout)

    def _assert_reaped(self, process):
        # Inspect the exact owned Popen, not permission to signal a numeric PID
        # that could already have been reaped/reused by the operating system.
        self.assertIsNotNone(process.returncode)
        self.assertEqual(process.wait(timeout=0), process.returncode)
        if os.name == 'posix':
            with self.assertRaises(ChildProcessError):
                os.waitpid(process.pid, os.WNOHANG)

    def test_cancel_stops_and_reaps_direct_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / 'pid'
            code = (
                'import os,time,pathlib; '
                f'pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid())); time.sleep(60)'
            )
            with self.assertRaises(ProcessCancelled):
                run_process(
                    [sys.executable, '-c', code], cancel_check=pidfile.exists,
                    grace_seconds=.05, poll_seconds=.01,
                )
            self._assert_stopped(int(pidfile.read_text()))

    def test_timeout_and_callback_error_stop_owned_child(self):
        for callback_error in (False, True):
            with self.subTest(callback_error=callback_error), tempfile.TemporaryDirectory() as tmp:
                processes = []
                actual_popen = subprocess.Popen
                actual_killpg = getattr(os, 'killpg', None)

                def start(*args, **kwargs):
                    process = actual_popen(*args, **kwargs)
                    processes.append(process)
                    return process

                def signal_group(group, sig):
                    self.assertEqual(group, processes[0].pid)
                    if sig == 0:
                        raise PermissionError('Synthetic macOS process-group probe denial')
                    return actual_killpg(group, sig)

                pidfile = Path(tmp) / 'pid'
                code = (
                    'import os,time,pathlib; '
                    f'pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid())); time.sleep(60)'
                )

                def check():
                    if callback_error and pidfile.exists():
                        raise LookupError('synthetic polling failure')
                    return False

                with patch('apps.video_editor.services.process_runner.subprocess.Popen', side_effect=start), \
                        patch('apps.video_editor.services.process_runner.os.killpg',
                              side_effect=signal_group, create=True) as group_signal:
                    with self.assertRaisesRegex(
                        LookupError if callback_error else RuntimeError,
                        'synthetic polling failure' if callback_error else 'exceeded its time limit',
                    ):
                        run_process(
                            [sys.executable, '-c', code], cancel_check=check, timeout=.5,
                            grace_seconds=.05, poll_seconds=.01,
                        )
                self.assertEqual(len(processes), 1)
                child_pid = int(pidfile.read_text())

                if os.name == 'nt':
                    result = subprocess.run(
                        ['tasklist', '/FI', f'PID eq {child_pid}', '/NH'],
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    self.assertNotIn(str(child_pid), result.stdout)
                else:
                    self.assertEqual(child_pid, processes[0].pid)
                self._assert_reaped(processes[0])
                
                if os.name == 'posix':
                    self.assertEqual(
                        {call.args[1] for call in group_signal.call_args_list},
                        {signal.SIGTERM, signal.SIGKILL},
                    )

    @skipUnless(os.name == 'posix', 'POSIX process-group test')
    def test_term_ignoring_descendant_is_killed_after_parent_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / 'child'
            child_code = (
                'import signal,time,os,pathlib; signal.signal(signal.SIGTERM,signal.SIG_IGN); '
                f'pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid())); time.sleep(60)'
            )
            parent_code = (
                f'import subprocess,time; subprocess.Popen([{sys.executable!r},"-c",{child_code!r}]); '
                'time.sleep(60)'
            )
            with self.assertRaises(ProcessCancelled):
                run_process(
                    [sys.executable, '-c', parent_code], cancel_check=pidfile.exists,
                    grace_seconds=.05, poll_seconds=.01,
                )
            self._assert_stopped(int(pidfile.read_text()))

    @skipUnless(os.name == 'posix', 'POSIX process-group test')
    def test_successful_parent_cannot_leave_a_background_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / 'child'
            child_code = (
                'import time,os,pathlib; '
                f'pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid())); time.sleep(60)'
            )
            parent_code = (
                f'import subprocess,time,pathlib; subprocess.Popen([{sys.executable!r},"-c",{child_code!r}]); '
                f'p=pathlib.Path({str(pidfile)!r});\nwhile not p.exists(): time.sleep(.01)'
            )
            run_process([sys.executable, '-c', parent_code], grace_seconds=.05, poll_seconds=.01)
            self._assert_stopped(int(pidfile.read_text()))

    def test_invalid_limits(self):
        for value in (0, -1, float('nan'), float('inf')):
            with self.subTest(value=value), self.assertRaises(ValueError):
                run_process([sys.executable], timeout=value)


class RenderFixture:
    def setUp(self):
        super().setUp()
        self.temporary = tempfile.TemporaryDirectory(prefix='video-run-render-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        override = override_settings(
            VIDEO_EDITOR_STORAGE_ROOT=self.root, VIDEO_EDITOR_INBOX=self.root / 'inbox',
        )
        override.enable()
        self.addCleanup(override.disable)
        self.project = VideoProject.objects.create(name='Synthetic run rendering')
        self.source_dir = self.root / 'projects' / str(self.project.pk) / 'source'
        self.source_dir.mkdir(parents=True)
        self.run_id = uuid.uuid4()

    def fake_asset(self, name='source.mp4', role=MediaAsset.GAMEPLAY):
        path = self.source_dir / name
        path.write_bytes(b'generated fake media ' + name.encode())
        return MediaAsset.objects.create(
            project=self.project, role=role, original_filename=name,
            relative_path=path.relative_to(self.root).as_posix(),
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            duration_seconds=Decimal('2'), video_codec='h264', audio_codec='aac',
        )

    def snapshot(self, *clips, gameplay_gain=1, camera_gain=1):
        ids = {clip.gameplay_asset_id for clip in clips}
        ids.update(clip.facecam_asset_id for clip in clips if clip.facecam_asset_id is not None)
        sources = tuple(RunSource(asset.pk, asset.sha256)
                        for asset in MediaAsset.objects.filter(pk__in=ids).order_by('pk'))
        return RunRenderSnapshot(
            self.project.pk, sources, tuple(clips),
            Decimal(str(gameplay_gain)), Decimal(str(camera_gain)),
        )

    def fake_render(self, snapshot, **kwargs):
        def segment(ffmpeg, interval, assets, paths, gains, output, cancel_check):
            output.write_bytes(b'fake segment')
            return []

        def run(command, **kw):
            if command[-1] != '-':
                Path(command[-1]).write_bytes(b'complete synthetic output')

        with patch('apps.video_editor.services.run_render._ffmpeg_path', return_value='ffmpeg'), \
                patch('apps.video_editor.services.run_render._render_segment', side_effect=segment), \
                patch('apps.video_editor.services.run_render.run_process', side_effect=run):
            entry = kwargs.pop('entry', None)
            if entry:
                return entry()
            return render_run_snapshot(snapshot, run_id=self.run_id, attempt=1, **kwargs)

    def manual_job(self, *, graphics=None):
        asset = self.fake_asset()
        VideoClip.objects.create(
            project=self.project, gameplay_asset=asset,
            start_seconds=0, end_seconds=1,
        )
        return enqueue_render(self.project, graphics=graphics)

    def fake_manual(self, job, *, final_command=None):
        def segment(ffmpeg, clip, camera, offset, output, **kwargs):
            output.write_bytes(b'fake segment')

        def run(command, **kwargs):
            Path(command[-1]).write_bytes(b'complete manual output')
            if final_command:
                final_command()

        with patch('apps.video_editor.services.render._ffmpeg_path', return_value='ffmpeg'), \
                patch('apps.video_editor.services.render._render_one_clip', side_effect=segment), \
                patch('apps.video_editor.services.render._run', side_effect=run):
            render_job(job.pk)


class RunRenderContractTests(RenderFixture, TestCase):
    def _assert_staging_colocated_with_publication(self, render):
        actual_link = os.link
        publications = []

        def link(staged, output):
            staged, output = Path(staged), Path(output)
            self.assertEqual(staged.parent.parent, output.parent)
            self.assertEqual(staged.stat().st_dev, output.parent.stat().st_dev)
            publications.append((staged, output))
            actual_link(staged, output)

        with patch('apps.video_editor.services.render.os.link', side_effect=link):
            render()
        self.assertEqual(len(publications), 1)
        staged, output = publications[0]
        self.assertTrue(output.is_file())
        self.assertFalse(staged.parent.exists())

    def test_manual_staging_is_colocated_with_final_output(self):
        job = self.manual_job()
        self._assert_staging_colocated_with_publication(lambda: self.fake_manual(job))

    def test_run_staging_is_colocated_with_final_output(self):
        asset = self.fake_asset()
        snapshot = self.snapshot(RunClip(asset.pk, Decimal(0), Decimal(1)))
        self._assert_staging_colocated_with_publication(lambda: self.fake_render(snapshot))

    def test_canonical_output_and_bounded_attempts(self):
        output = run_output_path(self.project.pk, self.run_id, 3)
        self.assertEqual(
            output.relative_to(self.root).as_posix(),
            f'projects/{self.project.pk}/runs/{self.run_id}/attempt-3.mp4',
        )
        for attempt in (True, 0, -1, 1_000_001, '../source'):
            with self.subTest(attempt=attempt), self.assertRaises(ValueError):
                run_output_path(self.project.pk, self.run_id, attempt)
        with self.assertRaises(ValueError):
            run_output_path(self.project.pk, '../outside', 1)

    @skipUnless(os.name == 'posix', 'Symlink containment test')
    def test_output_rejects_escaping_symlink(self):
        runs = self.source_dir.parent / 'runs'
        with tempfile.TemporaryDirectory() as outside:
            runs.symlink_to(outside, target_is_directory=True)
            with self.assertRaises(ValueError):
                run_output_path(self.project.pk, self.run_id, 1)

    def test_validation_rejects_unbounded_or_untrusted_values_before_render(self):
        asset = self.fake_asset()
        snapshot = self.snapshot(RunClip(asset.pk, Decimal(0), Decimal(1)))
        invalid = (
            replace(snapshot, clips=()),
            replace(snapshot, clips=snapshot.clips * 501),
            replace(snapshot, gameplay_gain=Decimal('NaN')),
            replace(snapshot, gameplay_gain=Decimal('4.01')),
            replace(snapshot, camera_gain=-1),
            replace(snapshot, clips=(RunClip(asset.pk, Decimal('0.0001'), Decimal(1)),)),
            replace(snapshot, clips=(RunClip(asset.pk, Decimal(1), Decimal(1)),)),
            replace(snapshot, clips=(RunClip(asset.pk, Decimal(0), Decimal(3)),)),
            replace(snapshot, clips=(RunClip(True, Decimal(0), Decimal(1)),)),
            replace(snapshot, clips=(RunClip(asset.pk, Decimal(0), Decimal(1),
                                             facecam_offset_ms=43_200_001),)),
            replace(snapshot, sources=snapshot.sources * 2),
            replace(snapshot, project_id=uuid.uuid4()),
        )
        with patch('apps.video_editor.services.run_render.run_process') as runner:
            for value in invalid:
                with self.subTest(snapshot=value), self.assertRaises(ValueError):
                    _resolve_snapshot(value, None)
            runner.assert_not_called()

    def test_source_scope_role_path_and_content_are_revalidated(self):
        asset = self.fake_asset()
        snapshot = self.snapshot(RunClip(asset.pk, Decimal(0), Decimal(1)))
        path = self.root / asset.relative_path
        path.write_bytes(b'changed source')
        with self.assertRaisesRegex(ValueError, 'content changed'):
            _resolve_snapshot(snapshot, None)
        path.write_bytes(b'generated fake media source.mp4')
        asset.role = MediaAsset.FACECAM
        asset.save()
        with self.assertRaisesRegex(ValueError, 'gameplay role'):
            _resolve_snapshot(snapshot, None)
        asset.role = MediaAsset.GAMEPLAY
        asset.relative_path = '../outside.mp4'
        asset.save()
        with self.assertRaisesRegex(RuntimeError, 'outside managed storage'):
            _resolve_snapshot(snapshot, None)

    def test_exclusive_publication_preserves_original_and_prior_attempt(self):
        asset = self.fake_asset()
        snapshot = self.snapshot(RunClip(asset.pk, Decimal(0), Decimal(1)))
        original = (self.root / asset.relative_path).read_bytes()
        result = self.fake_render(snapshot)
        output = self.root / result.output_relative_path
        self.assertEqual(output.read_bytes(), b'complete synthetic output')
        with self.assertRaises(FileExistsError):
            self.fake_render(snapshot)
        self.assertEqual(output.read_bytes(), b'complete synthetic output')
        self.assertEqual((self.root / asset.relative_path).read_bytes(), original)
        self.assertFalse(list(output.parent.glob('.render-*')))
        other = run_output_path(self.project.pk, uuid.uuid4(), 1)
        self.assertNotEqual(other, output)

    def test_publication_competitor_is_never_overwritten_or_removed(self):
        asset = self.fake_asset()
        snapshot = self.snapshot(RunClip(asset.pk, Decimal(0), Decimal(1)))
        output = run_output_path(self.project.pk, self.run_id, 1)
        real_link = os.link

        def competing_link(source, destination):
            destination.write_bytes(b'competing completed attempt')
            return real_link(source, destination)

        with patch('apps.video_editor.services.run_render.os.link', side_effect=competing_link):
            with self.assertRaises(FileExistsError):
                self.fake_render(snapshot)
        self.assertEqual(output.read_bytes(), b'competing completed attempt')
        self.assertFalse(list(output.parent.glob('.render-*')))

    def test_finalization_failure_removes_only_new_artifact(self):
        asset = self.fake_asset()
        snapshot = self.snapshot(RunClip(asset.pk, Decimal(0), Decimal(1)))
        with self.assertRaisesRegex(DatabaseError, 'rollback'):
            self.fake_render(snapshot, finalize=lambda result: (_ for _ in ()).throw(
                DatabaseError('synthetic rollback')))
        output = run_output_path(self.project.pk, self.run_id, 1)
        self.assertFalse(output.exists())
        self.assertFalse(list(output.parent.glob('.render-*')))

    def test_cancel_after_publish_cleans_before_acknowledgement(self):
        asset = self.fake_asset()
        snapshot = self.snapshot(RunClip(asset.pk, Decimal(0), Decimal(1)))
        output = run_output_path(self.project.pk, self.run_id, 1)
        with self.assertRaises(JobCancellationAcknowledged):
            self.fake_render(snapshot, cancel_check=output.exists)
        self.assertFalse(output.exists())
        self.assertFalse(list(output.parent.glob('.render-*')))

    def test_artifact_size_limit_fails_without_publication(self):
        asset = self.fake_asset()
        snapshot = self.snapshot(RunClip(asset.pk, Decimal(0), Decimal(1)))
        with patch('apps.video_editor.services.run_render.MAX_RUN_ARTIFACT_BYTES', 4):
            with self.assertRaisesRegex(RuntimeError, 'oversized'):
                self.fake_render(snapshot)
        self.assertFalse(list(self.root.rglob('attempt-*.mp4')))
        self.assertFalse(list(self.root.rglob('.render-*')))

    def test_manual_cancel_at_final_publication_does_not_publish(self):
        job = self.manual_job()
        VideoJob.objects.filter(pk=job.pk).update(status=VideoJob.RUNNING)
        with self.assertRaises(JobCancellationAcknowledged):
            self.fake_manual(job, final_command=lambda: request_job_cancellation(self.project.pk, job.pk))
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.RUNNING)
        self.assertIsNotNone(job.cancel_requested_at)
        self.assertIsNone(job.output_sha256)
        self.assertFalse(list(self.root.rglob('highlights-*.mp4')))
        self.assertFalse(list(self.root.rglob('video-render-*')))

    def test_manual_success_never_overwrites_previous_output(self):
        job = self.manual_job()
        output = self.source_dir.parent / 'renders' / f'highlights-{job.pk}.mp4'
        output.parent.mkdir()
        output.write_bytes(b'previous output')
        with self.assertRaises(FileExistsError):
            self.fake_manual(job)
        self.assertEqual(output.read_bytes(), b'previous output')
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.QUEUED)
        self.assertFalse(job.output_relative_path)
        self.assertIsNone(job.output_sha256)

    def test_manual_pre_cancel_acknowledges_without_starting_work(self):
        job = self.manual_job()
        VideoJob.objects.filter(pk=job.pk).update(
            status=VideoJob.RUNNING, cancel_requested_at=timezone.now(),
        )
        with patch('apps.video_editor.services.render._render_job') as render:
            with self.assertRaises(JobCancellationAcknowledged):
                render_job(job.pk)
        render.assert_not_called()

    def test_worker_acknowledges_manual_cancel_and_releases_slot(self):
        job = self.manual_job()

        def cancel_render(job_id):
            request_job_cancellation(self.project.pk, job_id)
            render_job(job_id)

        with patch('apps.video_editor.services.jobs.render_job', side_effect=cancel_render):
            self.assertTrue(run_next_job())
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.CANCELLED)
        self.assertFalse(job.output_relative_path)

    @override_settings(VIDEO_EDITOR_EXTERNAL_GRAPHICS_ENABLED=True)
    def test_unsupervised_graphics_cancellation_is_never_acknowledged(self):
        job = self.manual_job(graphics={
            'intro': {'preset_id': 'remotion.pulse', 'duration_seconds': 1}, 'outro': None,
        })
        VideoJob.objects.filter(pk=job.pk).update(status=VideoJob.RUNNING)

        def cancel_graphic(**kwargs):
            request_job_cancellation(self.project.pk, job.pk)
            raise ProcessCancelled()

        with patch('apps.video_editor.services.render._ffmpeg_path', return_value='ffmpeg'), \
                patch('apps.video_editor.services.graphics.render_graphic', side_effect=cancel_graphic):
            with self.assertRaisesRegex(RuntimeError, 'graphics adapter cannot acknowledge'):
                render_job(job.pk)
        self.assertTrue(cancellation_requested(job.pk))
        self.assertFalse(list(self.root.rglob('video-render-*')))
        self.assertFalse(list(self.root.rglob('highlights-*.mp4')))


class ManualRenderCommitTests(RenderFixture, TransactionTestCase):
    def test_failed_commit_rolls_back_completion_and_removes_artifact(self):
        job = self.manual_job()
        staged = self.source_dir.parent / 'staged.mp4'
        staged.write_bytes(b'complete render')
        output = self.source_dir.parent / 'published.mp4'
        with patch.object(connection, 'commit', side_effect=DatabaseError('synthetic commit failure')):
            with self.assertRaises(DatabaseError):
                _finalize_job_output(job.pk, staged, output)
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.QUEUED)
        self.assertIsNone(job.output_sha256)
        self.assertFalse(job.output_relative_path)
        self.assertFalse(output.exists())
        self.assertEqual(staged.read_bytes(), b'complete render')

    def test_completion_wins_later_cancellation_without_changing_artifact(self):
        job = self.manual_job()
        self.fake_manual(job)
        self.assertEqual(request_job_cancellation(self.project.pk, job.pk), VideoJob.COMPLETED)
        job.refresh_from_db()
        self.assertIsNone(job.cancel_requested_at)
        self.assertEqual((self.root / job.output_relative_path).read_bytes(), b'complete manual output')
        self.assertEqual(
            job.output_sha256,
            hashlib.sha256((self.root / job.output_relative_path).read_bytes()).hexdigest(),
        )

    def test_checksum_is_streamed_in_bounded_chunks_before_link(self):
        job = self.manual_job()
        staged = self.source_dir.parent / 'staged.mp4'
        contents = b'bounded synthetic staged MP4' * 3
        staged.write_bytes(contents)
        expected = hashlib.sha256(contents).hexdigest()
        digest = Mock(wraps=hashlib.sha256())
        output = staged.with_name('published.mp4')
        actual_link = os.link

        def link(source, destination):
            # The entire checksum is known before any exclusive link is made.
            digest.hexdigest.assert_called_once_with()
            actual_link(source, destination)

        with patch('apps.video_editor.services.render.RENDER_HASH_CHUNK_BYTES', 8), \
                patch('apps.video_editor.services.render.hashlib.sha256', return_value=digest), \
                patch('apps.video_editor.services.render.os.link', side_effect=link):
            _finalize_job_output(job.pk, staged, output)
        self.assertGreater(len(digest.update.call_args_list), 1)
        self.assertTrue(all(0 < len(call.args[0]) <= 8 for call in digest.update.call_args_list))
        job.refresh_from_db()
        self.assertEqual(job.output_sha256, expected)
        self.assertEqual(output.read_bytes(), contents)

    def test_checksum_cancellation_does_not_publish_or_commit_completion(self):
        job = self.manual_job()
        VideoJob.objects.filter(pk=job.pk).update(status=VideoJob.RUNNING)
        staged = self.source_dir.parent / 'staged.mp4'
        staged.write_bytes(b'cancel during streamed checksum' * 3)
        output = staged.with_name('published.mp4')
        polls = 0

        def check():
            nonlocal polls
            polls += 1
            if polls == 2:
                request_job_cancellation(self.project.pk, job.pk)
            return cancellation_requested(job.pk)

        with patch('apps.video_editor.services.render.RENDER_HASH_CHUNK_BYTES', 8):
            with self.assertRaises(ProcessCancelled):
                _finalize_job_output(job.pk, staged, output, cancel_check=check)
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.RUNNING)
        self.assertIsNone(job.output_sha256)
        self.assertFalse(job.output_relative_path)
        self.assertFalse(output.exists())

    def test_changed_staging_cannot_be_blessed_by_an_earlier_checksum(self):
        job = self.manual_job()
        staged = self.source_dir.parent / 'staged.mp4'
        staged.write_bytes(b'original staged MP4')
        output = staged.with_name('published.mp4')
        with self.assertRaisesRegex(RuntimeError, 'staging changed before publication'):
            _finalize_job_output(
                job.pk, staged, output,
                validate_locked=lambda: staged.write_bytes(b'changed staged MP4 with different size'),
            )
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.QUEUED)
        self.assertIsNone(job.output_sha256)
        self.assertFalse(output.exists())

    def test_directory_sync_failure_rolls_back_checksum_and_removes_artifact(self):
        job = self.manual_job()
        staged = self.source_dir.parent / 'staged.mp4'
        staged.write_bytes(b'complete staged MP4')
        output = staged.with_name('published.mp4')
        with patch('apps.video_editor.services.render._sync_render_directory',
                   side_effect=OSError('synthetic directory sync failure')):
            with self.assertRaisesRegex(OSError, 'directory sync failure'):
                _finalize_job_output(job.pk, staged, output)
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.QUEUED)
        self.assertIsNone(job.output_sha256)
        self.assertFalse(output.exists())

    def test_concurrent_cancellation_wins_before_terminal_cas(self):
        # Separate connection/thread, not a stale model.save simulation.
        import threading
        from django.db import close_old_connections

        job = self.manual_job()
        VideoJob.objects.filter(pk=job.pk).update(status=VideoJob.RUNNING)
        errors = []

        def request():
            try:
                close_old_connections()
                request_job_cancellation(self.project.pk, job.pk)
            except BaseException as exc:
                errors.append(exc)
            finally:
                close_old_connections()

        def cancel():
            thread = threading.Thread(target=request)
            thread.start()
            thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])

        with self.assertRaises(JobCancellationAcknowledged):
            self.fake_manual(job, final_command=cancel)
        self.assertFalse(list(self.root.rglob('highlights-*.mp4')))


class PersistedRunRenderTests(RenderFixture, TransactionTestCase):
    def make_run(self):
        asset = self.fake_asset()
        run = VideoRun.objects.create(
            project=self.project, idempotency_key='synthetic-render',
            clip_snapshot=[{'source': asset.pk, 'from': 0, 'to': 1}],
            audio_levels={'game': .5, 'camera': 1},
        )
        phase = VideoRunPhase.objects.create(run=run, name='render', position=1)
        self.assertTrue(transition_run(self.project.pk, run.pk, run.revision, VideoRun.RUNNING))
        self.assertTrue(transition_phase(
            self.project.pk, phase.pk, phase.revision, VideoRunPhase.RUNNING,
        ))
        job = VideoJob.objects.create(
            project=self.project, phase=phase, job_type=VideoJob.RENDER,
            status=VideoJob.RUNNING,
        )
        return asset, run, phase, job

    def adapt(self, run):
        self.assertTrue(run.clip_snapshot)
        self.assertEqual(run.audio_levels, {'game': .5, 'camera': 1})
        clip = run.clip_snapshot[0]
        return self.snapshot(
            RunClip(clip['source'], Decimal(clip['from']), Decimal(clip['to'])),
            gameplay_gain=run.audio_levels['game'], camera_gain=run.audio_levels['camera'],
        )

    def call_entry(self, run, job, adapter=None):
        return self.fake_render(None, entry=lambda: render_video_run(
            run, job, snapshot_adapter=adapter or self.adapt, attempt=1,
        ))

    def test_adapts_persisted_fields_and_returns_only_after_job_commit(self):
        _, run, phase, job = self.make_run()
        # Caller instance is stale/untrusted; persisted data must be reloaded.
        run.clip_snapshot = [{'path': '/untrusted/from/request'}]
        result = self.call_entry(run, job)
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.COMPLETED)
        self.assertEqual(job.output_relative_path, result.output_relative_path)
        self.assertEqual((self.root / result.output_relative_path).read_bytes(),
                         b'complete synthetic output')
        self.assertEqual(
            job.output_sha256,
            hashlib.sha256((self.root / result.output_relative_path).read_bytes()).hexdigest(),
        )
        self.assertEqual(request_job_cancellation(self.project.pk, job.pk), VideoJob.COMPLETED)
        run.refresh_from_db()
        phase.refresh_from_db()
        self.assertEqual(run.status, VideoRun.RUNNING)  # pipeline-owned completion
        self.assertEqual(phase.status, VideoRunPhase.RUNNING)

    def test_phase_and_project_scoping_are_required(self):
        _, run, phase, job = self.make_run()
        other = VideoRun.objects.create(project=self.project, idempotency_key='other')
        with self.assertRaisesRegex(ValueError, 'phase must belong'):
            self.call_entry(other, job)
        with self.assertRaisesRegex(ValueError, 'adapted snapshot'):
            self.call_entry(run, job, lambda current: replace(self.adapt(current), project_id=uuid.uuid4()))
        VideoRunPhase.objects.filter(pk=phase.pk).update(status=VideoRunPhase.CANCELLED)
        with self.assertRaisesRegex(ValueError, 'must be running'):
            self.call_entry(run, job)
        self.assertFalse(list(self.root.rglob('attempt-*.mp4')))

    def test_cancellation_during_adapter_prevents_any_publication(self):
        _, run, _, job = self.make_run()

        def cancel(current):
            request_job_cancellation(self.project.pk, job.pk)
            return self.adapt(current)

        with self.assertRaises(JobCancellationAcknowledged):
            self.call_entry(run, job, cancel)
        self.assertFalse(list(self.root.rglob('attempt-*.mp4')))
        self.assertFalse(list(self.root.rglob('.render-*')))

    def test_run_change_during_render_prevents_publication(self):
        _, run, _, job = self.make_run()

        def mutate(current):
            snapshot = self.adapt(current)
            current.audio_levels = {'changed': True}
            current.save(update_fields=['audio_levels'])
            return snapshot

        with self.assertRaisesRegex(RuntimeError, 'changed during rendering'):
            self.call_entry(run, job, mutate)
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.RUNNING)
        self.assertIsNone(job.output_sha256)
        self.assertFalse(list(self.root.rglob('attempt-*.mp4')))
        self.assertFalse(list(self.root.rglob('.render-*')))

    def test_consent_recheck_failure_rolls_back_output_publication(self):
        _, run, _, job = self.make_run()

        def reject(current):
            self.assertTrue(connection.in_atomic_block)
            self.assertEqual(current.pk, run.pk)
            raise RuntimeError('synthetic consent drift')

        with self.assertRaisesRegex(RuntimeError, 'consent drift'):
            self.fake_render(None, entry=lambda: render_video_run(
                run, job, snapshot_adapter=self.adapt, attempt=1,
                validate_consent_locked=reject,
            ))
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.RUNNING)
        self.assertFalse(job.output_relative_path)
        self.assertFalse(list(self.root.rglob('attempt-*.mp4')))

    def test_automatic_run_cannot_render_without_consent_rechecks(self):
        _, run, _, job = self.make_run()
        VideoRun.objects.filter(pk=run.pk).update(auto_authorized=True)
        with self.assertRaisesRegex(ValueError, 'requires both consent'):
            self.call_entry(run, job)
        self.assertFalse(list(self.root.rglob('attempt-*.mp4')))

    def test_source_recheck_runs_outside_transaction_before_publication(self):
        _, run, _, job = self.make_run()

        def reject():
            self.assertFalse(connection.in_atomic_block)
            raise RuntimeError('synthetic source drift')

        with self.assertRaisesRegex(RuntimeError, 'source drift'):
            self.fake_render(None, entry=lambda: render_video_run(
                run, job, snapshot_adapter=self.adapt, attempt=1,
                validate_consent_unlocked=reject,
            ))
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.RUNNING)
        self.assertFalse(list(self.root.rglob('attempt-*.mp4')))

    def test_commit_failure_removes_artifact_and_preserves_job(self):
        _, run, _, job = self.make_run()
        with patch.object(connection, 'commit', side_effect=DatabaseError('synthetic rollback')):
            with self.assertRaises(DatabaseError):
                self.call_entry(run, job)
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.RUNNING)
        self.assertIsNone(job.output_sha256)
        self.assertFalse(job.output_relative_path)
        self.assertFalse(list(self.root.rglob('attempt-*.mp4')))

    def test_recovery_rejects_tampered_absent_or_unchecksummed_render(self):
        from .services import automated_run as auto

        asset, run, phase, job = self.make_run()
        asset.refresh_from_db()
        run.refresh_from_db()
        run.input_snapshot = [auto._captured(asset)]
        run.save(update_fields=['input_snapshot'])
        result = self.fake_render(None, entry=lambda: render_video_run(
            run, job, snapshot_adapter=self.adapt, attempt=job.pk,
        ))
        job.refresh_from_db()
        output = self.root / result.output_relative_path
        contents = output.read_bytes()
        self.assertEqual(job.output_sha256, hashlib.sha256(contents).hexdigest())
        checkpoint = {
            'job_id': job.pk, 'output': result.output_relative_path,
            'sha256': job.output_sha256,
        }
        phase.refresh_from_db()
        self.assertTrue(complete_phase(
            self.project.pk, phase.pk, phase.revision, checkpoint, auto._validator(run, 'render'),
        ))
        self.assertEqual(auto._checkpoint(run, 'render'), checkpoint)

        output.write_bytes(b'nonempty altered MP4')
        with self.assertRaisesRegex(ValueError, 'Checkpoint validation failed'):
            auto._checkpoint(run, 'render')
        job.refresh_from_db()
        self.assertEqual(job.output_sha256, checkpoint['sha256'])

        output.unlink()
        with self.assertRaisesRegex(ValueError, 'Checkpoint validation failed'):
            auto._checkpoint(run, 'render')

        output.write_bytes(contents)
        VideoJob.objects.filter(pk=job.pk).update(output_sha256=None)
        with self.assertRaisesRegex(ValueError, 'Checkpoint validation failed'):
            auto._checkpoint(run, 'render')
        job.refresh_from_db()
        self.assertIsNone(job.output_sha256)  # validation must not retroactively bless it


@skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg/FFprobe are unavailable')
class RunRenderFFmpegTests(RenderFixture, TestCase):
    def make_asset(self, name, color, frequency=None, role=MediaAsset.GAMEPLAY, amplitude=.12):
        path = self.source_dir / name
        command = [
            shutil.which('ffmpeg'), '-v', 'error', '-nostdin', '-n',
            '-f', 'lavfi', '-i', f'color=c={color}:s=160x90:r=30:d=1.6',
        ]
        if frequency:
            command += ['-f', 'lavfi', '-i',
                        f'aevalsrc={amplitude}*sin(2*PI*{frequency}*t):s=48000:d=1.6']
        command += ['-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p']
        if frequency:
            command += ['-c:a', 'aac']
        command += ['-t', '1.6', str(path)]
        subprocess.run(command, check=True, capture_output=True, timeout=30)
        return MediaAsset.objects.create(
            project=self.project, role=role, original_filename=name,
            relative_path=path.relative_to(self.root).as_posix(),
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(), video_codec='h264',
            audio_codec='aac' if frequency else '', duration_seconds=Decimal('1.6'),
        )

    def render(self, snapshot, attempt=1, **kwargs):
        result = render_run_snapshot(
            snapshot, run_id=self.run_id, attempt=attempt, **kwargs,
        )
        return self.root / result.output_relative_path, result.warnings

    @staticmethod
    def samples(path, *, stereo=False):
        result = subprocess.run([
            shutil.which('ffmpeg'), '-v', 'error', '-i', str(path),
            '-vn', '-ac', '2' if stereo else '1',
            '-ar', '48000' if stereo else '8000', '-f', 'f32le', '-',
        ], check=True, capture_output=True, timeout=30)
        return struct.unpack(f'<{len(result.stdout) // 4}f', result.stdout)

    @staticmethod
    def amplitude(samples, frequency, start, end):
        window = samples[int(start * 8000):int(end * 8000)]
        n = len(window)
        return 2 * abs(sum(
            x * complex(math.cos(2 * math.pi * frequency * i / 8000),
                        math.sin(2 * math.pi * frequency * i / 8000))
            for i, x in enumerate(window)
        )) / n

    @staticmethod
    def pixel(path, when, x=960, y=540):
        result = subprocess.run([
            shutil.which('ffmpeg'), '-v', 'error', '-ss', str(when), '-i', str(path),
            '-frames:v', '1', '-vf', f'crop=1:1:{x}:{y},format=rgb24',
            '-f', 'rawvideo', '-',
        ], check=True, capture_output=True, timeout=30)
        if len(result.stdout) != 3:
            raise AssertionError('No decoded frame')
        return tuple(result.stdout)

    def test_multi_source_video_and_both_audio_tracks_share_positive_offset(self):
        game = self.make_asset('game.mp4', 'blue', 400)
        camera = self.make_asset('camera.mp4', 'white', 800, MediaAsset.FACECAM)
        second = self.make_asset('second.mp4', 'red', 1200)
        snapshot = self.snapshot(
            RunClip(game.pk, Decimal('0.2'), Decimal('1.2'), camera.pk, 600),
            RunClip(second.pk, Decimal('0.2'), Decimal('0.8')),
            gameplay_gain=.5, camera_gain=1,
        )
        output, warnings = self.render(snapshot)
        self.assertEqual(warnings, ())
        samples = self.samples(output)
        self.assertGreater(self.amplitude(samples, 400, .1, .3), .025)
        self.assertLess(self.amplitude(samples, 800, .1, .3), .005)
        self.assertGreater(self.amplitude(samples, 800, .6, .9), .06)
        self.assertGreater(self.amplitude(samples, 800, .6, .9),
                           self.amplitude(samples, 400, .6, .9) * 1.6)
        self.assertGreater(self.amplitude(samples, 1200, 1.2, 1.5), .04)
        self.assertLess(self.amplitude(samples, 800, 1.2, 1.5), .005)
        self.assertLess(sum(self.pixel(output, .2, 1600, 850)), 400)
        self.assertGreater(sum(self.pixel(output, .7, 1600, 850)), 650)
        red = self.pixel(output, 1.3)
        self.assertGreater(red[0], red[2] + 100)
        for source in snapshot.sources:
            asset = MediaAsset.objects.get(pk=source.asset_id)
            self.assertEqual(hashlib.sha256((self.root / asset.relative_path).read_bytes()).hexdigest(),
                             source.sha256)

    def test_negative_offset_and_camera_end_apply_to_video_and_audio(self):
        game = self.make_asset('silent-game.mp4', 'blue')
        camera = self.make_asset('early-camera.mp4', 'white', 800, MediaAsset.FACECAM)
        # Camera ends at gameplay 0.6s. The clip begins at gameplay .2s,
        # so both camera video and audio must stop at edited-output .4s.
        snapshot = self.snapshot(RunClip(game.pk, Decimal('.2'), Decimal('1.2'), camera.pk, -1000))
        output, warnings = self.render(snapshot)
        self.assertTrue(any('no audio stream' in item for item in warnings))
        samples = self.samples(output)
        self.assertGreater(self.amplitude(samples, 800, .1, .3), .05)
        self.assertLess(self.amplitude(samples, 800, .6, .9), .002)
        self.assertGreater(sum(self.pixel(output, .2, 1600, 850)), 650)
        self.assertLess(sum(self.pixel(output, .7, 1600, 850)), 400)

    def test_gains_and_limiter_prevent_clipping(self):
        game = self.make_asset('loud-game.mp4', 'blue', 400, amplitude=.7)
        camera = self.make_asset('loud-camera.mp4', 'white', 800, MediaAsset.FACECAM, amplitude=.7)
        clip = RunClip(game.pk, Decimal(0), Decimal(1), camera.pk)
        output, _ = self.render(self.snapshot(clip, gameplay_gain=4, camera_gain=4))
        # Check actual stereo channel peaks, not an additional mono downmix
        # (which can add +3dB and is not the encoded output).
        samples = self.samples(output, stereo=True)[19200:76800]
        self.assertLess(max(abs(x) for x in samples), 1.0)
        self.assertGreater(max(abs(x) for x in samples), .7)
        quiet, _ = self.render(self.snapshot(clip, gameplay_gain=0, camera_gain=0), attempt=2)
        self.assertLess(max(abs(x) for x in self.samples(quiet)), .002)
        self.assertTrue(output.exists())

    def test_missing_audio_uses_available_track_or_silence_with_warning(self):
        game = self.make_asset('no-game-audio.mp4', 'blue')
        camera = self.make_asset('only-camera-audio.mp4', 'white', 800, MediaAsset.FACECAM)
        output, warnings = self.render(self.snapshot(
            RunClip(game.pk, Decimal(0), Decimal(1), camera.pk)))
        self.assertTrue(any(f'Source {game.pk} has no audio' in item for item in warnings))
        self.assertGreater(self.amplitude(self.samples(output), 800, .2, .8), .05)
        silent, warnings = self.render(
            self.snapshot(RunClip(game.pk, Decimal(0), Decimal(1))), attempt=2)
        self.assertTrue(any('uses silence' in item for item in warnings))
        self.assertLess(max(abs(x) for x in self.samples(silent)), .002)
        camera_silent = self.make_asset('no-camera-audio.mp4', 'white', role=MediaAsset.FACECAM)
        audible_game = self.make_asset('only-game-audio.mp4', 'blue', 400)
        game_only, warnings = self.render(self.snapshot(
            RunClip(audible_game.pk, Decimal(0), Decimal(1), camera_silent.pk)), attempt=3)
        self.assertTrue(any(f'Source {camera_silent.pk} has no audio' in item for item in warnings))
        self.assertGreater(self.amplitude(self.samples(game_only), 400, .2, .8), .05)

    def test_no_camera_overlap_is_visible_warning_not_unaligned_audio(self):
        game = self.make_asset('game-no-overlap.mp4', 'blue')
        camera = self.make_asset('camera-no-overlap.mp4', 'white', 800, MediaAsset.FACECAM)
        output, warnings = self.render(self.snapshot(
            RunClip(game.pk, Decimal(0), Decimal(1), camera.pk, 2000)))
        self.assertTrue(any('no overlap' in item for item in warnings))
        self.assertLess(max(abs(x) for x in self.samples(output)), .002)

    def test_real_ffmpeg_cancel_cleans_staging_and_keeps_earlier_attempt(self):
        game = self.make_asset('cancel-source.mp4', 'blue', 400)
        snapshot = self.snapshot(RunClip(game.pk, Decimal(0), Decimal(1)))
        earlier, _ = self.render(snapshot)
        previous = earlier.read_bytes()
        real_popen = subprocess.Popen
        processes = []

        def record(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process

        with patch('apps.video_editor.services.process_runner.subprocess.Popen', side_effect=record):
            with self.assertRaises(JobCancellationAcknowledged):
                self.render(snapshot, attempt=2, cancel_check=lambda: bool(processes))
        self.assertTrue(processes)
        self.assertTrue(all(process.poll() is not None for process in processes))
        self.assertEqual(earlier.read_bytes(), previous)
        self.assertFalse((earlier.parent / 'attempt-2.mp4').exists())
        self.assertFalse(list(earlier.parent.glob('.render-*')))

    def test_real_invalid_media_failure_keeps_earlier_output_and_cleans_staging(self):
        game = self.make_asset('valid-first.mp4', 'blue', 400)
        earlier, _ = self.render(self.snapshot(RunClip(game.pk, Decimal(0), Decimal(1))))
        previous = earlier.read_bytes()
        invalid = self.fake_asset('invalid-media.mp4')
        with self.assertRaises(RuntimeError):
            self.render(self.snapshot(RunClip(invalid.pk, Decimal(0), Decimal(1))), attempt=2)
        self.assertEqual(earlier.read_bytes(), previous)
        self.assertFalse((earlier.parent / 'attempt-2.mp4').exists())
        self.assertFalse(list(earlier.parent.glob('.render-*')))
