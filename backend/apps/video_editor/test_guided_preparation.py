import hashlib
import tempfile
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from threading import Event
from unittest.mock import patch

from django.db import OperationalError, close_old_connections, connection
from django.db.models.query import QuerySet
from django.test import TransactionTestCase, override_settings

from apps.video_editor.models import VideoCreatePreparation, VideoJob, VideoProject, VideoRun, VideoRunPhase
from apps.video_editor.services import automated_run as auto, create_preparation, jobs


class GuidedPreparationTests(TransactionTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='guided-preparation-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.inbox = self.root / 'inbox'
        self.inbox.mkdir()
        settings = override_settings(
            VIDEO_EDITOR_STORAGE_ROOT=self.root, VIDEO_EDITOR_INBOX=self.inbox,
            OLLAMA_MODEL='synthetic-model',
        )
        settings.enable()
        self.addCleanup(settings.disable)
        self.project = VideoProject.objects.create(name='Synthetic', target_duration_seconds=60)
        self.source = self.inbox / 'gameplay.mp4'
        self.source.write_bytes(b'original synthetic footage')

    def create(self, key='same-key', names=None):
        return auto.create_automated_run(
            self.project.pk, names or [self.source.name],
            idempotency_key=key, create_authorized=True,
        )

    def revision_source(self):
        source = VideoRun.objects.create(
            project=self.project, idempotency_key='completed-source',
            auto_authorized=True, request={'target_seconds': 60},
            audio_levels={'gameplay': '1', 'camera': '0.501187'},
        )
        VideoRun.objects.filter(pk=source.pk).update(status=VideoRun.COMPLETED)
        source.refresh_from_db()
        return source

    def revision(self, source, key='same-key'):
        # Isolate the key fence from unrelated completed-render metadata validation.
        with patch.object(auto, '_validate_completed_source_metadata'), \
             patch.object(auto, '_track_adjustments', return_value=([], [])), \
             patch.object(auto, '_track_pool', return_value=[]):
            return auto.create_track_revision(
                self.project.pk, source.pk, source.revision, idempotency_key=key,
                adjustments=[], render_authorized=True,
            )

    def test_create_reservation_blocks_concurrent_revision_without_orphan(self):
        source = self.revision_source()
        started, finish = Event(), Event()
        prepare = create_preparation.prepare_sources

        def slow(*args, **kwargs):
            started.set()
            if not finish.wait(10):
                raise AssertionError('test did not release preparation')
            return prepare(*args, **kwargs)

        def submit():
            close_old_connections()
            try:
                return self.create().pk
            finally:
                close_old_connections()

        with patch.object(create_preparation, 'prepare_sources', side_effect=slow) as copying:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(submit)
                try:
                    self.assertTrue(started.wait(10))
                    with self.assertRaisesRegex(jobs.QueueConflict, 'reserved for Guided Create'):
                        self.revision(source)
                finally:
                    finish.set()
                run_id = future.result(timeout=10)
            self.assertEqual(copying.call_count, 1)
        self.assertEqual(self.create().pk, run_id)
        self.assertEqual(VideoRun.objects.count(), 2)
        self.assertEqual(VideoCreatePreparation.objects.get().status, VideoCreatePreparation.COMMITTED)
        self.assertEqual(VideoJob.objects.count(), 1)

    def test_revision_wins_while_create_observes_sources(self):
        source = self.revision_source()
        started, finish = Event(), Event()
        capture = create_preparation.capture_sources

        def slow(*args, **kwargs):
            observations = capture(*args, **kwargs)
            started.set()
            if not finish.wait(10):
                raise AssertionError('test did not release observation')
            return observations

        def submit():
            close_old_connections()
            try:
                return self.create()
            finally:
                close_old_connections()

        with patch.object(create_preparation, 'capture_sources', side_effect=slow), \
             patch.object(create_preparation, 'prepare_sources', side_effect=AssertionError('unexpected copy')):
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(submit)
                try:
                    self.assertTrue(started.wait(10))
                    revision = self.revision(source)
                finally:
                    finish.set()
                with self.assertRaisesRegex(jobs.QueueConflict, 'reserved for a track revision'):
                    future.result(timeout=10)
        self.assertEqual(self.revision(source).pk, revision.pk)
        self.assertEqual(VideoRun.objects.count(), 2)
        self.assertFalse(VideoCreatePreparation.objects.exists())
        self.assertEqual(VideoJob.objects.count(), 1)

    def test_completed_replay_never_reads_or_copies_sources(self):
        real_prepare = create_preparation.prepare_sources

        def prepare(*args, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            return real_prepare(*args, **kwargs)

        with patch.object(create_preparation, 'prepare_sources', side_effect=prepare), \
             patch.object(auto, 'probe_media', side_effect=AssertionError('probe during request')), \
             patch.object(auto, 'OllamaService', side_effect=AssertionError('provider during request')):
            run = self.create()
        preparation = VideoCreatePreparation.objects.get(run=run)
        self.assertEqual(preparation.status, VideoCreatePreparation.COMMITTED)
        entry = run.request['prepared_sources'][0]
        self.assertEqual(entry['sha256'], hashlib.sha256(self.source.read_bytes()).hexdigest())
        self.assertEqual(self.source.read_bytes(), b'original synthetic footage')
        with patch.object(create_preparation, 'prepare_sources', side_effect=AssertionError('reprepared')):
            self.assertEqual(self.create().pk, run.pk)
        self.assertEqual(VideoRun.objects.count(), 1)
        self.assertEqual(VideoJob.objects.count(), 1)
        with self.assertRaises(auto.AutoRunError):
            self.create(names=['different.mp4'])

    def test_paths_and_drive_relative_names_rejected_before_io(self):
        for name in ('../outside.mp4', 'C:outside.mp4', r'..\outside.mp4', '.'):
            with self.subTest(name=name), \
                 patch.object(create_preparation, 'capture_sources', side_effect=AssertionError('source access')):
                with self.assertRaises(auto.AutoRunError):
                    self.create(key=name, names=[name])
        self.assertFalse(VideoCreatePreparation.objects.exists())

    def test_concurrent_same_key_is_retryable_then_replays_original(self):
        started, finish = Event(), Event()
        prepare = create_preparation.prepare_sources

        def slow(*args, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            started.set()
            if not finish.wait(10):
                raise AssertionError('test did not release preparation')
            return prepare(*args, **kwargs)

        def submit():
            close_old_connections()
            try:
                return self.create().pk
            finally:
                close_old_connections()

        with patch.object(create_preparation, 'prepare_sources', side_effect=slow) as copying:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(submit)
                try:
                    self.assertTrue(started.wait(10))
                    with self.assertRaises(jobs.QueueConflict):
                        self.create()
                    with self.assertRaises(auto.AutoRunError):
                        self.create(names=['different.mp4'])
                finally:
                    finish.set()
                run_id = future.result(timeout=10)
            self.assertEqual(copying.call_count, 1)
        self.assertEqual(self.create().pk, run_id)
        self.assertEqual(VideoRun.objects.count(), 1)
        self.assertEqual(VideoCreatePreparation.objects.count(), 1)

    def test_winner_commits_before_loser_source_observation_fails(self):
        capture = create_preparation.capture_sources

        def winner_then_missing(*args, **kwargs):
            with patch.object(create_preparation, 'capture_sources', wraps=capture):
                winner = self.create()
            self.source.unlink()
            self.assertTrue(VideoRun.objects.filter(pk=winner.pk).exists())
            raise FileNotFoundError('synthetic observation race')

        with patch.object(create_preparation, 'capture_sources', side_effect=winner_then_missing):
            replay = self.create()
        self.assertEqual(VideoRun.objects.get().pk, replay.pk)
        self.assertEqual(VideoJob.objects.count(), 1)

    def test_commit_between_run_and_reservation_lookup_replays_winner(self):
        first = QuerySet.first
        interleaved = False

        def finish_winner(queryset):
            nonlocal interleaved
            result = first(queryset)
            if queryset.model is VideoRun and result is None and not interleaved:
                interleaved = True
                self.create()
            return result

        with patch.object(QuerySet, 'first', finish_winner), \
             patch.object(create_preparation, 'prepare_sources',
                          wraps=create_preparation.prepare_sources) as prepare:
            replay = self.create()
        self.assertTrue(interleaved)
        self.assertEqual(prepare.call_count, 1)
        self.assertEqual(VideoRun.objects.get().pk, replay.pk)
        self.assertEqual(VideoJob.objects.count(), 1)

    def test_db_failure_after_staging_leaves_owned_files_and_no_run(self):
        with patch.object(auto, '_queue', side_effect=RuntimeError('synthetic queue rollback')):
            with self.assertRaisesRegex(RuntimeError, 'queue rollback'):
                self.create()
        preparation = VideoCreatePreparation.objects.get()
        self.assertEqual(preparation.status, VideoCreatePreparation.NEEDS_ATTENTION)
        self.assertFalse(VideoRun.objects.exists())
        self.assertFalse(VideoJob.objects.exists())
        staged = create_preparation._directory(self.project.pk, preparation.pk) / '00.mp4'
        self.assertEqual(staged.read_bytes(), self.source.read_bytes())
        with patch.object(create_preparation, 'prepare_sources', side_effect=AssertionError('reprepared')):
            with self.assertRaisesRegex(auto.CreateOutcomeUnknown, 'outcome is unknown'):
                self.create()
        self.assertTrue(staged.exists())

    def test_commit_failure_after_staging_preserves_claim_and_no_run(self):
        prepare = create_preparation.prepare_sources
        real_commit = connection.commit
        failed = False

        def fail_once():
            nonlocal failed
            if not failed:
                failed = True
                raise OperationalError('synthetic commit failure')
            return real_commit()

        commit_patch = patch.object(connection, 'commit', side_effect=fail_once)

        def start_failure(*args, **kwargs):
            entries = prepare(*args, **kwargs)
            commit_patch.start()
            return entries

        try:
            with patch.object(create_preparation, 'prepare_sources', side_effect=start_failure):
                with self.assertRaises(OperationalError):
                    self.create()
        finally:
            commit_patch.stop()
        preparation = VideoCreatePreparation.objects.get()
        self.assertEqual(preparation.status, VideoCreatePreparation.NEEDS_ATTENTION)
        self.assertFalse(VideoRun.objects.exists())
        self.assertTrue((create_preparation._directory(self.project.pk, preparation.pk) / '00.mp4').exists())

    def test_commit_succeeded_but_response_lost_replays_without_copy(self):
        prepare = create_preparation.prepare_sources
        real_commit = connection.commit
        failed = False

        def commit_then_fail():
            nonlocal failed
            real_commit()
            if not failed:
                failed = True
                raise OperationalError('synthetic ambiguous commit')

        commit_patch = patch.object(connection, 'commit', side_effect=commit_then_fail)

        def start_failure(*args, **kwargs):
            entries = prepare(*args, **kwargs)
            commit_patch.start()
            return entries

        try:
            with patch.object(create_preparation, 'prepare_sources', side_effect=start_failure):
                with self.assertRaises(OperationalError):
                    self.create()
        finally:
            commit_patch.stop()
        self.assertEqual(VideoCreatePreparation.objects.get().status, VideoCreatePreparation.COMMITTED)
        with patch.object(create_preparation, 'prepare_sources', side_effect=AssertionError('reprepared')):
            run = self.create()
        self.assertEqual(VideoRun.objects.count(), 1)
        self.assertEqual(VideoJob.objects.filter(phase__run=run).count(), 1)

    def test_partial_stage_requires_operator_and_preserves_attempt_files(self):
        def partial(project_id, preparation_id, filenames, fallbacks):
            directory = create_preparation._directory(project_id, preparation_id)
            directory.mkdir(parents=True)
            (directory / '00.mp4').write_bytes(b'partial')
            raise OSError('synthetic disk failure')

        with patch.object(create_preparation, 'prepare_sources', side_effect=partial):
            with self.assertRaises(auto.AutoRunError):
                self.create()
        preparation = VideoCreatePreparation.objects.get()
        self.assertEqual(preparation.status, VideoCreatePreparation.FAILED)
        self.assertEqual((create_preparation._directory(self.project.pk, preparation.pk) / '00.mp4').read_bytes(),
                         b'partial')
        self.assertEqual(self.source.read_bytes(), b'original synthetic footage')
        with self.assertRaisesRegex(auto.CreateRecoveryRequired, 'recovery_required'):
            self.create()

    def test_confirmed_failure_survives_restart_and_a_new_explicit_key_keeps_staging(self):
        def partial(project_id, preparation_id, filenames, observations):
            directory = create_preparation._directory(project_id, preparation_id)
            directory.mkdir(parents=True)
            (directory / '00.mp4').write_bytes(b'partial')
            raise OSError('synthetic disk failure')

        with patch.object(create_preparation, 'prepare_sources', side_effect=partial):
            with self.assertRaises(auto.AutoRunError):
                self.create()
        preparation = VideoCreatePreparation.objects.get()
        staged = create_preparation._directory(self.project.pk, preparation.pk) / '00.mp4'
        close_old_connections()
        with self.assertRaisesRegex(auto.CreateRecoveryRequired, 'recovery_required'):
            self.create()
        with self.assertRaises(auto.AutoRunError):
            self.create(names=['different.mp4'])
        run = self.create(key='new-explicit-key')
        self.assertEqual(staged.read_bytes(), b'partial')
        self.assertEqual(VideoRun.objects.count(), 1)
        self.assertEqual(VideoCreatePreparation.objects.count(), 2)
        self.assertNotEqual(run.create_preparation.pk, preparation.pk)
        with self.assertRaisesRegex(auto.CreateRecoveryRequired, 'recovery_required'):
            self.create()

    def test_database_failure_recording_failure_keeps_unknown_claim(self):
        fence = auto._auto_fence
        calls = 0

        def fail_second(project_id):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OperationalError('synthetic database outage')
            return fence(project_id)

        with patch.object(auto, '_auto_fence', side_effect=fail_second), \
             patch.object(create_preparation, 'prepare_sources', side_effect=OSError('synthetic copy failure')):
            with self.assertRaisesRegex(OperationalError, 'database outage'):
                self.create()
        preparation = VideoCreatePreparation.objects.get()
        self.assertEqual(preparation.status, VideoCreatePreparation.PREPARING)
        close_old_connections()
        with patch.object(create_preparation, 'prepare_sources', side_effect=AssertionError('reprepared')):
            with self.assertRaisesRegex(jobs.QueueConflict, 'outcome is unknown'):
                self.create()
        self.assertFalse(VideoRun.objects.exists())

    def test_interrupted_claim_without_live_lock_is_not_automatically_recovered(self):
        inputs = {'filenames': [self.source.name], 'roles': {}, 'target_seconds': None,
                  'audio_levels': {'gameplay': '1', 'camera': '0.501187'}}
        with create_preparation.claim_lock(self.project.pk, 'same-key') as (_, _, identity):
            preparation = VideoCreatePreparation.objects.create(
                project=self.project, idempotency_key='same-key', caller_inputs=inputs,
                request={}, lock_device=str(identity.st_dev), lock_inode=str(identity.st_ino),
                baseline_sha256='0' * 64,
            )
            directory = create_preparation._directory(self.project.pk, preparation.pk)
            directory.mkdir(parents=True)
            (directory / '00.mp4').write_bytes(b'interrupted attempt')
        # A released lock or old claim alone does not establish a safe takeover.
        with patch.object(create_preparation, 'prepare_sources', side_effect=AssertionError('reprepared')):
            with self.assertRaises(jobs.QueueConflict):
                self.create()
        preparation.refresh_from_db()
        self.assertEqual(preparation.status, VideoCreatePreparation.PREPARING)
        self.assertEqual((directory / '00.mp4').read_bytes(), b'interrupted attempt')
        self.assertFalse(VideoRun.objects.exists())

    def test_replaced_lock_cannot_commit_or_allow_second_preparation(self):
        original = create_preparation.prepare_sources

        def replace_lock(*args, **kwargs):
            entries = original(*args, **kwargs)
            lock = next((self.root / 'projects' / str(self.project.pk) / 'create-locks').glob('*.lock'))
            lock.rename(lock.with_suffix('.retained'))
            lock.write_bytes(b'replacement inode')
            with self.assertRaises(jobs.QueueConflict):
                self.create()
            return entries

        with patch.object(create_preparation, 'prepare_sources', side_effect=replace_lock):
            with self.assertRaises(auto.AutoRunError):
                self.create()
        preparation = VideoCreatePreparation.objects.get()
        self.assertEqual(preparation.status, VideoCreatePreparation.FAILED)
        self.assertFalse(VideoRun.objects.exists())
        self.assertTrue((create_preparation._directory(self.project.pk, preparation.pk) / '00.mp4').exists())

    def test_source_replacement_during_preparation_fails_without_overwriting(self):
        original = create_preparation._open_source
        replaced = False

        def replace_before_open(path):
            nonlocal replaced
            if not replaced:
                replaced = True
                path.rename(self.inbox / 'old-original.mp4')
                path.write_bytes(b'different synthetic footage')
            return original(path)

        with patch.object(create_preparation, '_open_source', side_effect=replace_before_open):
            with self.assertRaises(auto.AutoRunError):
                self.create()
        self.assertEqual((self.inbox / 'old-original.mp4').read_bytes(), b'original synthetic footage')
        self.assertEqual(self.source.read_bytes(), b'different synthetic footage')
        self.assertFalse(VideoRun.objects.exists())
        self.assertEqual(VideoCreatePreparation.objects.get().status, VideoCreatePreparation.FAILED)

    def test_source_replacement_after_observation_before_copy_fails(self):
        original = create_preparation.prepare_sources

        def replace_before_copy(*args, **kwargs):
            self.source.rename(self.inbox / 'observed-original.mp4')
            self.source.write_bytes(b'replacement before copy')
            return original(*args, **kwargs)

        with patch.object(create_preparation, 'prepare_sources', side_effect=replace_before_copy):
            with self.assertRaises(auto.AutoRunError):
                self.create()
        self.assertEqual((self.inbox / 'observed-original.mp4').read_bytes(), b'original synthetic footage')
        self.assertEqual(self.source.read_bytes(), b'replacement before copy')
        self.assertFalse(VideoRun.objects.exists())
        self.assertEqual(VideoCreatePreparation.objects.get().status, VideoCreatePreparation.FAILED)

    def test_change_after_copy_before_commit_prevents_enqueue(self):
        original = create_preparation.prepare_sources

        def mutate_after_copy(*args, **kwargs):
            manifest = original(*args, **kwargs)
            self.source.write_bytes(b'changed after copy')
            return manifest

        with patch.object(create_preparation, 'prepare_sources', side_effect=mutate_after_copy):
            with self.assertRaises(auto.AutoRunError):
                self.create()
        self.assertFalse(VideoRun.objects.exists())
        self.assertEqual(VideoCreatePreparation.objects.get().status, VideoCreatePreparation.FAILED)

    def test_db_drift_during_preparation_rolls_back_enqueue(self):
        prepare = create_preparation.prepare_sources

        def change_project(*args, **kwargs):
            sources = prepare(*args, **kwargs)
            VideoProject.objects.filter(pk=self.project.pk).update(target_duration_seconds=99)
            return sources

        with patch.object(create_preparation, 'prepare_sources', side_effect=change_project):
            with self.assertRaises(auto.AutoRunError):
                self.create()
        self.assertFalse(VideoRun.objects.exists())
        self.assertFalse(VideoJob.objects.exists())
        self.assertEqual(VideoCreatePreparation.objects.get().status, VideoCreatePreparation.FAILED)
        with patch.object(create_preparation, 'prepare_sources', side_effect=AssertionError('reprepared')):
            with self.assertRaisesRegex(auto.CreateRecoveryRequired, 'recovery_required'):
                self.create()
        with self.assertRaisesRegex(jobs.QueueConflict, 'reserved for Guided Create'):
            self.revision(self.revision_source())

    def test_queued_drift_fails_before_probe_or_model(self):
        run = self.create()
        VideoProject.objects.filter(pk=self.project.pk).update(target_duration_seconds=99)
        with patch.object(auto, 'probe_media') as probe, patch.object(auto, 'OllamaService') as provider:
            self.assertTrue(jobs.run_next_job())
        probe.assert_not_called()
        provider.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, VideoRun.AWAITING_DECISION)
        self.assertIn('changed after Create', run.safe_error)
        self.assertFalse(self.project.clips.exists())
        self.assertFalse(VideoJob.objects.filter(project=self.project, job_type=VideoJob.RENDER).exists())

    def test_prepared_source_tamper_fails_before_probe_or_model(self):
        run = self.create()
        preparation = VideoCreatePreparation.objects.get(run=run)
        (create_preparation._directory(self.project.pk, preparation.pk) / '00.mp4').write_bytes(b'tampered')
        with patch.object(auto, 'probe_media') as probe, patch.object(auto, 'OllamaService') as provider:
            self.assertTrue(jobs.run_next_job())
        probe.assert_not_called()
        provider.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, VideoRun.AWAITING_DECISION)
        self.assertFalse(self.project.clips.exists())

    def test_imported_asset_metadata_drift_is_not_excluded_from_fence(self):
        run = self.create()
        metadata = {'duration_seconds': Decimal('60.000'), 'video_codec': 'h264', 'audio_codec': ''}
        with patch.object(auto, 'probe_media', return_value=metadata):
            self.assertTrue(jobs.run_next_job())
        run.refresh_from_db()
        self.assertEqual(run.phases.get(name='import').status, 'completed', run.safe_error)
        asset = self.project.assets.get()
        type(asset).objects.filter(pk=asset.pk).update(relative_path='other/synthetic.mp4')
        with patch.object(auto, 'OllamaService') as provider:
            self.assertTrue(jobs.run_next_job())
        provider.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, VideoRun.AWAITING_DECISION)
        self.assertIn('imported source', run.safe_error)
        self.assertFalse(self.project.clips.exists())

    def test_legacy_queued_run_fails_safely_before_import(self):
        run = VideoRun.objects.create(
            project=self.project, idempotency_key='legacy',
            request={'filenames': [self.source.name], 'roles': {}}, auto_authorized=True,
        )
        phase = VideoRunPhase.objects.create(run=run, name='import', position=0)
        auto._queue(run, phase)
        with patch.object(auto, 'probe_media') as probe, patch.object(auto, 'OllamaService') as provider:
            self.assertTrue(jobs.run_next_job())
        probe.assert_not_called()
        provider.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, VideoRun.AWAITING_DECISION)
        self.assertIn('no valid enqueue-time consent manifest', run.safe_error)
        self.assertFalse(self.project.assets.exists())
