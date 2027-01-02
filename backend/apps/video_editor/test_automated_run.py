"""Synthetic sources and deterministic providers only; no models or network."""
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager, ExitStack
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from unittest import skipUnless
from uuid import uuid4

from django.db import connection
from django.db.models.query import QuerySet
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext

from apps.assistant.services.ollama import OllamaChatResponse
from .models import (
    JobTerminalStateConflict, MediaAsset, Transcript, VideoClip, VideoDraft, VideoJob, VideoPairing,
    VideoProject, VideoRun, VideoRunPhase, WorkflowStateConflict,
)
from .services import automated_run as auto, jobs
from .services.audio_analysis import analyze_pcm
from .services.jobs import request_job_cancellation, run_next_job
from .services.process_runner import ProcessCancelled
from .services.run_render import RunRenderResult, run_output_path


class FakeVision:
    capabilities = frozenset({'completion', 'vision'})
    calls = []

    def __init__(self, **kwargs):
        assert kwargs['local_only'] is True

    def get_model_capabilities(self):
        return self.capabilities

    def chat_messages(self, messages, response_format=None):
        context = json.loads(messages[-1]['content'])
        self.calls.append(context)
        start = float(context['chunk_start'])
        end = min(start + 1, float(context['chunk_end']))
        return OllamaChatResponse(json.dumps({'suggestions': [{
            'source_asset_id': context['source_asset_id'],
            'start_seconds': start, 'end_seconds': end,
            'title': 'Synthetic highlight', 'rationale': 'Visible synthetic evidence.',
        }]}))


class AutomatedRunTests(TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='video-auto-fakes-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.inbox = self.root / 'inbox'
        self.inbox.mkdir()
        override = override_settings(
            VIDEO_EDITOR_STORAGE_ROOT=self.root, VIDEO_EDITOR_INBOX=self.inbox,
            OLLAMA_MODEL='fake-local-vision', VIDEO_EDITOR_WHISPER_MODEL='fake-cached',
        )
        override.enable()
        self.addCleanup(override.disable)
        self.project = VideoProject.objects.create(name='Synthetic auto', target_duration_seconds=10)
        self.atomic_depth = len(connection.atomic_blocks)
        self.other = VideoProject.objects.create(name='Other synthetic')
        FakeVision.calls = []
        self.provider = patch.object(auto, 'OllamaService', FakeVision)
        self.provider.start()
        self.addCleanup(self.provider.stop)
        self.probe = patch.object(auto, 'probe_media', side_effect=self.metadata)
        self.probe.start()
        self.addCleanup(self.probe.stop)
        frames = patch.object(auto, 'extract_source_frame', side_effect=self.frame)
        frames.start()
        self.addCleanup(frames.stop)
        renderer = patch.object(auto, 'render_video_run', side_effect=self.render)
        renderer.start()
        self.addCleanup(renderer.stop)
        self.created = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.duration = Decimal('10.000')
        self.audio = ''

    def metadata(self, path):
        data = Path(path).read_bytes()
        seconds = 100 if b'second' in data else 0
        return {
            'duration_seconds': self.duration, 'video_codec': 'h264', 'audio_codec': self.audio,
            'recording_created_at': self.created + timedelta(seconds=seconds) if self.created else None,
        }

    def frame(self, source, timestamp, output, *, cancel_check):
        auto.check_cancelled(cancel_check)
        output.write_bytes(b'\xff\xd8synthetic-jpeg')

    def render(self, run, job, *, snapshot_adapter, attempt, validate_consent_locked=None,
               validate_consent_unlocked=None):
        # TestCase adds its own transactions; dispatch must add none here.
        self.assertEqual(len(connection.atomic_blocks), self.atomic_depth)
        snapshot = snapshot_adapter(run)
        self.assertTrue(snapshot.clips)
        self.assertEqual(snapshot.camera_gain, Decimal(run.audio_levels['camera']))
        self.assertEqual(snapshot.gameplay_gain, Decimal(run.audio_levels['gameplay']))
        path = run_output_path(run.project_id, run.pk, attempt)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'fake MP4 publication')
        relative = path.relative_to(self.root).as_posix()
        self.assertEqual(VideoJob.objects.filter(
            pk=job.pk, status=VideoJob.RUNNING, cancel_requested_at__isnull=True,
        ).update(status=VideoJob.COMPLETED, output_relative_path=relative,
                 output_sha256=hashlib.sha256(path.read_bytes()).hexdigest()), 1)
        return RunRenderResult(relative, ())

    def source(self, name='gameplay.mp4', data=b'first synthetic source'):
        (self.inbox / name).write_bytes(data)
        return name

    def create(self, names=None, key='create-1', **kwargs):
        return auto.create_automated_run(
            self.project.pk, names or [self.source()], idempotency_key=key,
            create_authorized=True, **kwargs,
        )

    def work(self, count=1):
        for _ in range(count):
            self.assertTrue(run_next_job())

    def fresh(self, run):
        run.refresh_from_db()
        return run

    def until_idle(self, run):
        for _ in range(12):
            if not auto._active(run).exists():
                return self.fresh(run)
            self.work()
        self.fail('Workflow failed to release worker.')

    def prepared(self, names=None):
        run = self.create(names)
        self.work(2)
        self.assertEqual(self.fresh(run).status, VideoRun.RUNNING)
        self.assertEqual(run.phases.get(name='sources').status, VideoRunPhase.COMPLETED)
        return run

    @contextmanager
    def no_media_work(self):
        with ExitStack() as stack:
            for name in (
                '_content_sha256', '_validate_inputs', '_checkpoint', '_validate_completed_source',
                '_read_artifact', 'resolve_asset_path', 'probe_media', 'storage_root',
                'inbox_path', 'run_output_path',
            ):
                stack.enter_context(patch.object(auto, name, side_effect=AssertionError(
                    f'Request performed media work: {name}',
                )))
            yield

    def test_create_requires_explicit_one_run_authorization_and_is_idempotent(self):
        name = self.source()
        self.project.review_mode = VideoProject.REVIEW_AUTOMATIC
        self.project.save()
        with self.assertRaises(auto.AutoRunError):
            auto.create_automated_run(self.project.pk, [name], idempotency_key='no')
        run = self.create([name])
        self.assertEqual(self.create([name]).pk, run.pk)
        self.assertEqual(VideoJob.objects.count(), 1)
        self.assertIsNone(VideoJob.objects.get().progress)
        self.assertIsNone(run.progress)
        with self.assertRaises(auto.AutoRunError):
            self.create([name], target_duration_seconds=20)
        self.assertFalse(self.other.runs.exists())

    def test_ambiguous_filename_pauses_before_copy_and_resumes_once(self):
        name = self.source('gameplay-camera.mp4')
        run = self.create([name])
        self.work()
        self.assertEqual(self.fresh(run).status, VideoRun.AWAITING_DECISION)
        self.assertEqual(run.decision['kind'], 'roles')
        self.assertFalse(self.project.assets.exists())
        self.assertFalse(auto._active(run).exists())
        revision = run.revision
        self.assertFalse(auto.resolve_run_decision(self.project.pk, run.pk, revision - 1, {name: 'gameplay'}))
        self.assertTrue(auto.resolve_run_decision(self.project.pk, run.pk, revision, {name: 'gameplay'}))
        self.assertFalse(auto.resolve_run_decision(self.project.pk, run.pk, revision, {name: 'gameplay'}))
        self.work()
        self.assertEqual(self.project.assets.count(), 1)
        self.assertEqual((self.inbox / name).read_bytes(), b'first synthetic source')
        copied = self.project.assets.get()
        self.assertEqual((self.root / copied.relative_path).read_bytes(), (self.inbox / name).read_bytes())

    def test_unknown_order_pauses_and_rejects_foreign_or_duplicate_sources(self):
        self.created = None
        run = self.create([self.source(), self.source('gameplay-second.mp4', b'second')])
        self.work(2)
        self.assertEqual(self.fresh(run).decision['kind'], 'sources')
        proposal = run.decision['proposal']
        self.assertFalse(auto._active(run).exists())
        bad = {**proposal, 'order': proposal['order'][:1] * 2}
        with self.assertRaises(auto.AutoRunError):
            auto.resolve_run_decision(self.project.pk, run.pk, run.revision, bad)
        proposal['order'].reverse()
        self.assertTrue(auto.resolve_run_decision(self.project.pk, run.pk, run.revision, proposal))
        self.work()
        self.assertEqual(self.fresh(run).pairing_snapshot['order'], proposal['order'])

    def test_pairing_offset_sign_evidence_and_uncertain_camera_confirmation(self):
        games = [self.source(), self.source('gameplay-second.mp4', b'second')]
        camera = self.source('camera.mp4')
        run = self.create([*games, camera])
        self.work(2)
        self.assertEqual(self.fresh(run).status, VideoRun.AWAITING_DECISION)
        self.assertIn('never proves', run.decision['evidence']['warning'])
        proposal = run.decision['proposal']
        proposal['pairs'][0]['offset_ms'] = 500
        camera_id = self.project.assets.get(role=MediaAsset.FACECAM).pk
        proposal['pairs'][0]['facecam_asset_id'] = camera_id
        proposal['pairs'][1] = {
            'gameplay_asset_id': proposal['order'][1], 'facecam_asset_id': None, 'offset_ms': 0,
        }
        self.assertTrue(auto.resolve_run_decision(self.project.pk, run.pk, run.revision, proposal))
        self.work()
        self.assertEqual(self.fresh(run).pairing_snapshot['pairs'][0]['offset_ms'], 500)
        self.assertFalse(VideoPairing.objects.exists())

    def test_unique_metadata_pair_proceeds_but_cross_gameplay_conflicts_pause(self):
        run = self.create([self.source(), self.source('camera.mp4')])
        self.work(2)
        self.assertEqual(self.fresh(run).status, VideoRun.RUNNING)
        self.assertIsNotNone(run.pairing_snapshot['pairs'][0]['facecam_asset_id'])
        game = self.project.assets.get(role=MediaAsset.GAMEPLAY)
        camera = self.project.assets.get(role=MediaAsset.FACECAM)
        duplicate = MediaAsset.objects.create(
            project=self.project, role=MediaAsset.GAMEPLAY, original_filename='extra.mp4',
            relative_path='extra.mp4', sha256='a' * 64, duration_seconds=10,
            recording_created_at=game.recording_created_at,
        )
        run.input_snapshot.append(auto._captured(duplicate))
        uncertain, _, evidence = auto._source_proposal(run)
        self.assertTrue(uncertain)
        self.assertEqual(len(evidence['pairing']), 2)
        foreign = MediaAsset.objects.create(
            project=self.other, role=MediaAsset.FACECAM, relative_path='foreign.mp4',
            original_filename='foreign.mp4', sha256='b' * 64,
        )
        answer = {'order': [game.pk, duplicate.pk], 'pairs': [
            {'gameplay_asset_id': game.pk, 'facecam_asset_id': foreign.pk, 'offset_ms': 0},
            {'gameplay_asset_id': duplicate.pk, 'facecam_asset_id': camera.pk, 'offset_ms': 0},
        ]}
        with self.assertRaises(auto.AutoRunError):
            auto._validate_source_answer(run, answer)

    def test_vision_completion_preflight_fails_before_expensive_analysis(self):
        run = self.prepared()
        with patch.object(FakeVision, 'capabilities', frozenset({'completion'})), \
             patch.object(auto, '_analyze') as analysis, \
             patch.object(jobs, 'log_event') as event, \
             self.captureOnCommitCallbacks(execute=True):
            self.work()
        analysis.assert_not_called()
        self.assertEqual(self.fresh(run).status, VideoRun.AWAITING_DECISION)
        self.assertIn('completion and vision', run.safe_error)
        self.assertEqual(run.phases.get(name='preflight').status, VideoRunPhase.FAILED)
        self.assertFalse(auto._active(run).exists())
        failed = [call.kwargs for call in event.call_args_list if call.args[0] == 'job.failed']
        self.assertEqual(failed[0]['fields'], {'error_category': 'unsupported_capability'})

    def test_unknown_capabilities_are_not_classified_as_unsupported(self):
        run = self.prepared()
        with patch.object(FakeVision, 'capabilities', None), \
             patch.object(jobs, 'log_event') as event, self.captureOnCommitCallbacks(execute=True):
            self.work()
        failed = [call.kwargs for call in event.call_args_list if call.args[0] == 'job.failed']
        self.assertIsNone(failed[0]['fields'])
        self.assertEqual(self.fresh(run).status, VideoRun.AWAITING_DECISION)

    def test_no_audio_visual_evidence_can_complete_without_mutating_editor(self):
        name = self.source()
        managed = self.root / 'managed-synthetic.mp4'
        managed.write_bytes((self.inbox / name).read_bytes())
        asset = MediaAsset.objects.create(
            project=self.project, role=MediaAsset.GAMEPLAY, original_filename=name,
            relative_path=managed.relative_to(self.root).as_posix(),
            sha256=hashlib.sha256(managed.read_bytes()).hexdigest(),
            file_size_bytes=managed.stat().st_size, **self.metadata(managed),
        )
        clip = VideoClip.objects.create(
            project=self.project, gameplay_asset=asset, start_seconds=1, end_seconds=2,
        )
        run = self.prepared([name])
        old = self.root / 'old.mp4'
        old.write_bytes(b'previous export')
        with patch.object(auto, 'transcribe_recording') as speech, patch.object(auto, 'analyze_recording') as audio:
            self.until_idle(run)
        speech.assert_not_called()
        audio.assert_not_called()
        self.assertEqual(self.fresh(run).status, VideoRun.COMPLETED, run.safe_error)
        self.assertEqual(list(self.project.clips.values_list('pk', flat=True)), [clip.pk])
        self.assertFalse(Transcript.objects.exists())
        self.assertFalse(VideoDraft.objects.exists())
        self.assertEqual(old.read_bytes(), b'previous export')
        self.assertTrue(any('no audio' in w for w in run.warnings))
        self.assertTrue(any('flexible aim' in w for w in run.warnings))
        status = auto.get_automated_run_status(self.project.pk, run.pk)
        self.assertNotIn('recorded_sample_coverage', status)
        self.assertNotIn('sources', status)
        self.assertTrue(run.phases.get(name='analysis').warnings)
        self.assertTrue(status['flags']['has_recorded_output'])
        self.assertNotIn('outputs', status)
        output = run.phases.get(name='render').jobs.get(job_type=VideoJob.RENDER)
        self.assertTrue((self.root / output.output_relative_path).is_file())

    def test_project_change_during_inference_does_not_publish_plan_or_render(self):
        run = self.create()
        self.work(4)  # import, sources, preflight, analysis
        self.assertEqual(self.fresh(run).status, VideoRun.RUNNING)
        original = FakeVision.chat_messages

        def mutate(provider, *args, **kwargs):
            VideoProject.objects.filter(pk=self.project.pk).update(target_duration_seconds=99)
            return original(provider, *args, **kwargs)

        with patch.object(FakeVision, 'chat_messages', autospec=True, side_effect=mutate):
            self.work()
        self.assertEqual(self.fresh(run).status, VideoRun.AWAITING_DECISION)
        self.assertIn('changed after Create', run.safe_error)
        self.assertEqual(run.clip_snapshot, [])
        self.assertFalse(run.phases.get(name='render').jobs.exists())

    def test_silent_audio_still_transcribes_retains_quiet_cues_and_warns(self):
        self.audio = 'aac'
        run = self.prepared()
        with patch.object(auto, 'analyze_recording', return_value=(
            [('quiet', Decimal(0), self.duration)], self.duration,
        )), patch.object(auto, 'transcribe_recording', return_value=('', [])) as speech:
            self.until_idle(run)
        speech.assert_called_once()
        self.assertEqual(self.fresh(run).status, VideoRun.COMPLETED)
        self.assertTrue(any('quiet throughout' in w for w in run.warnings))
        checkpoint = run.phases.get(name='analysis').checkpoint
        evidence = auto._read_artifact(run, checkpoint)
        self.assertEqual(evidence['tracks'][0]['cues'][0]['kind'], 'quiet')
        self.assertEqual(evidence['tracks'][0]['transcript'], [])

    def test_multisource_draft_uses_exact_sources_and_chronology(self):
        # Deliberately submit reverse order: embedded metadata, not request order.
        names = [self.source('gameplay-second.mp4', b'second'), self.source()]
        run = self.prepared(names)
        self.until_idle(run)
        self.assertEqual(self.fresh(run).status, VideoRun.COMPLETED, run.safe_error)
        self.assertEqual([c['source_asset_id'] for c in run.clip_snapshot], run.pairing_snapshot['order'])
        self.assertEqual(len(FakeVision.calls), 2)
        self.assertTrue(all(call['tracks'][0]['asset_id'] == call['source_asset_id'] for call in FakeVision.calls))

    def test_invalid_multisource_draft_fails_without_storing_or_rendering(self):
        run = self.prepared()

        def wrong(*args, **kwargs):
            return OllamaChatResponse(json.dumps({'suggestions': [{
                'source_asset_id': 999999, 'start_seconds': 0, 'end_seconds': 1,
                'title': 'Wrong source', 'rationale': 'Not evidenced.',
            }]}))

        self.work(2)
        with patch.object(FakeVision, 'chat_messages', side_effect=wrong):
            self.work()
        self.assertEqual(self.fresh(run).clip_snapshot, [])
        self.assertEqual(run.phases.get(name='draft').status, VideoRunPhase.FAILED)
        self.assertFalse(VideoJob.objects.filter(job_type=VideoJob.RENDER).exists())

    def test_model_validation_categories_do_not_emit_provider_failure(self):
        for index, (content, category) in enumerate((
            ('{ private invalid', 'invalid_model_json'),
            ('{"suggestions": "private"}', 'plan_validation'),
        )):
            with self.subTest(category=category):
                run = self.create([self.source(f'gameplay-{index}.mp4')], key=f'category-{index}')
                self.work(2)
                self.work(2)
                with patch.object(FakeVision, 'chat_messages', return_value=OllamaChatResponse(content)), \
                     patch.object(jobs, 'log_event') as event, \
                     self.captureOnCommitCallbacks(execute=True):
                    self.work()
                calls = [(call.args[0], call.kwargs) for call in event.call_args_list]
                failures = [data for name, data in calls if name == 'job.failed']
                self.assertEqual(len(failures), 1)
                self.assertEqual(failures[0]['fields'], {'error_category': category})
                self.assertNotIn('ollama.failed', [name for name, _ in calls])
                self.assertNotIn('private', str(self.fresh(run).safe_error))

    def test_plan_rejects_ranges_order_unknown_keys_and_bad_numbers(self):
        run = self.prepared([self.source(), self.source('gameplay-second.mp4', b'second')])
        first, second = run.pairing_snapshot['order']
        clip = {'source_asset_id': first, 'start_seconds': 0, 'end_seconds': 1, 'title': 'T', 'rationale': 'R'}
        self.assertEqual(auto.validate_run_plan(run, [clip]), [clip])
        for bad in (
            [{**clip, 'end_seconds': 11}], [{**clip, 'start_seconds': -1}],
            [{**clip, 'start_seconds': float('nan')}], [{**clip, 'command': 'not permitted'}],
            [{**clip, 'source_asset_id': second}, clip], [clip, clip], [],
        ):
            with self.subTest(bad=bad), self.assertRaises((auto.AutoRunError, ValueError)):
                auto.validate_run_plan(run, bad)

    def test_sampling_covers_entire_four_hours_and_caps_are_aggregate(self):
        asset = SimpleNamespace(pk=1, duration_seconds=Decimal('14400'), video_codec='h264')
        coverage = auto.coverage_plan([asset])
        cells = coverage[0]['cells']
        self.assertLessEqual(len(cells), 200)
        self.assertEqual(Decimal(cells[0]['start']), 0)
        self.assertEqual(Decimal(cells[-1]['end']), 14400)
        for left, right in zip(cells, cells[1:]):
            self.assertEqual(left['end'], right['start'])
        with self.assertRaisesRegex(auto.AutoRunError, 'aggregate'):
            auto.coverage_plan([asset, asset])
        too_many_chunks = [SimpleNamespace(pk=i, duration_seconds=Decimal('301'), video_codec='h264')
                           for i in range(25)]
        with self.assertRaisesRegex(auto.AutoRunError, '48'):
            auto.coverage_plan(too_many_chunks)

    def test_actual_payload_caps_fail_without_truncating_or_partial_analysis(self):
        run = self.prepared()
        self.work()

        def oversized(source, timestamp, output, **kwargs):
            output.write_bytes(b'x' * (auto.MAX_VISION_FRAME_BYTES + 1))

        with patch.object(auto, 'extract_source_frame', side_effect=oversized):
            self.work()
        self.assertEqual(self.fresh(run).status, VideoRun.AWAITING_DECISION)
        phase = run.phases.get(name='analysis')
        self.assertIsNone(phase.checkpoint)
        self.assertFalse(list((self.root / 'projects' / str(self.project.pk) / 'runs' / str(run.pk)).glob('evidence-*')))
        self.assertIn('image-size limit', run.safe_error)

    def test_context_limit_and_no_evidence_fail_visibly(self):
        run = self.prepared()
        self.work(2)
        with patch.object(auto, 'MAX_CONTEXT_BYTES', 10):
            self.work()
        self.assertEqual(self.fresh(run).status, VideoRun.AWAITING_DECISION)
        self.assertIn('nothing was truncated', run.safe_error)
        self.assertFalse(run.clip_snapshot)

    def test_retry_revalidates_checkpoints_and_uses_new_attempt(self):
        run = self.prepared()
        with patch.object(FakeVision, 'capabilities', frozenset({'completion'})):
            self.work()
        revision = self.fresh(run).revision
        self.assertTrue(auto.retry_automated_run(self.project.pk, run.pk, revision))
        self.assertFalse(auto.retry_automated_run(self.project.pk, run.pk, revision))
        self.until_idle(run)
        self.assertEqual(self.fresh(run).status, VideoRun.COMPLETED, run.safe_error)
        self.assertEqual(run.phases.get(name='preflight').jobs.count(), 3)

    def test_retry_refuses_tampered_source_or_evidence(self):
        run = self.prepared()
        self.work(2)
        with patch.object(FakeVision, 'chat_messages', side_effect=RuntimeError('/private/raw provider error')):
            self.work()
        self.fresh(run)
        self.assertNotIn('/private', run.safe_error)
        phase = run.phases.get(name='analysis')
        artifact = auto._attempt_dir(run, phase.checkpoint['job_id']) / 'evidence.json'
        artifact.write_bytes(b'corrupted')
        self.assertTrue(auto.retry_automated_run(self.project.pk, run.pk, run.revision))
        self.work()
        self.assertEqual(self.fresh(run).status, VideoRun.AWAITING_DECISION)
        self.assertFalse(auto._active(run).exists())

    def test_queued_cancel_is_terminal_without_import_or_dispatch(self):
        run = self.create()
        self.assertTrue(auto.cancel_automated_run(self.project.pk, run.pk, run.revision))
        self.assertEqual(self.fresh(run).status, VideoRun.CANCELLED)
        self.assertFalse(run_next_job())
        self.assertFalse(self.project.assets.exists())
        self.assertFalse(auto.retry_automated_run(self.project.pk, run.pk, run.revision))

    def test_running_cancel_cleans_partial_frames_and_never_queues_draft(self):
        run = self.prepared()
        self.work()

        def cancel(source, timestamp, output, *, cancel_check):
            output.write_bytes(b'\xff\xd8partial synthetic image')
            job = auto._active(run).get()
            self.assertEqual(request_job_cancellation(self.project.pk, job.pk), VideoJob.RUNNING)
            auto.check_cancelled(cancel_check)

        with patch.object(auto, 'extract_source_frame', side_effect=cancel):
            self.work()
        self.assertEqual(self.fresh(run).status, VideoRun.CANCELLED)
        self.assertEqual(run.phases.get(name='analysis').status, VideoRunPhase.CANCELLED)
        self.assertIsNone(run.phases.get(name='analysis').checkpoint)
        self.assertFalse(auto._active(run).exists())
        self.assertFalse(list((self.root / 'projects' / str(self.project.pk) / 'runs' / str(run.pk)).glob('evidence-*')))

    def test_cancel_at_phase_completion_cas_does_not_apply_partial_plan(self):
        run = self.prepared()
        self.work(2)
        original = QuerySet.update
        triggered = []

        def race(query, **values):
            if values.get('message') == 'Automated phase completed.' and not triggered:
                triggered.append(True)
                job = auto._active(run).get()
                request_job_cancellation(self.project.pk, job.pk)
            return original(query, **values)

        with patch.object(QuerySet, 'update', race):
            self.work()
        self.assertEqual(self.fresh(run).status, VideoRun.CANCELLED)
        self.assertEqual(run.clip_snapshot, [])
        self.assertFalse(VideoJob.objects.filter(phase__run=run, job_type=VideoJob.RENDER).exists())

    def test_no_completed_run_until_mp4_exists_and_previous_output_is_preserved(self):
        run = self.prepared()
        self.work(3)

        def missing(run, job, **kwargs):
            VideoJob.objects.filter(pk=job.pk).update(status=VideoJob.COMPLETED)
            return RunRenderResult('missing.mp4', ())

        old = self.root / 'existing.mp4'
        old.write_bytes(b'existing')
        with patch.object(auto, 'render_video_run', side_effect=missing):
            self.work()
        self.assertNotEqual(self.fresh(run).status, VideoRun.COMPLETED)
        self.assertEqual(run.phases.get(name='render').status, VideoRunPhase.FAILED)
        self.assertEqual(old.read_bytes(), b'existing')

    def test_separate_run_outputs_and_identical_managed_asset_reuse(self):
        run = self.create()
        self.until_idle(run)
        self.assertEqual(self.fresh(run).status, VideoRun.COMPLETED)
        output = run.phases.get(name='render').jobs.get().output_relative_path
        another = self.create([self.source('gameplay-new.mp4')], key='create-2')
        self.until_idle(another)
        self.assertEqual(self.fresh(another).status, VideoRun.COMPLETED)
        self.assertNotEqual(output, another.phases.get(name='render').jobs.get().output_relative_path)
        duplicate = self.create(['gameplay.mp4'], key='create-3')
        with patch.object(auto, '_import_claimed') as importer:
            self.until_idle(duplicate)
        importer.assert_not_called()
        self.assertEqual(self.fresh(duplicate).status, VideoRun.COMPLETED, duplicate.safe_error)
        self.assertEqual(duplicate.input_snapshot, run.input_snapshot)
        self.assertNotEqual(output, duplicate.phases.get(name='render').jobs.get().output_relative_path)
        self.assertEqual((self.root / output).read_bytes(), b'fake MP4 publication')

    def test_failed_import_retains_verified_copies_for_safe_retry_not_partial_run_data(self):
        first, second = self.source(), self.source('gameplay-second.mp4', b'second')
        original = auto._import_claimed

        def fail(run, job, name, role, check, selected, entry):
            if name == second:
                raise RuntimeError('synthetic import failure')
            return original(run, job, name, role, check, selected, entry)

        run = self.create([first, second])
        with patch.object(auto, '_import_claimed', side_effect=fail):
            self.work()
        self.assertEqual(self.fresh(run).status, VideoRun.AWAITING_DECISION)
        self.assertEqual(self.project.assets.count(), 1)
        self.assertEqual(run.input_snapshot, [])
        self.assertTrue((self.inbox / first).is_file())
        self.assertEqual(len(list((self.root / 'projects' / str(self.project.pk) / 'source').glob('*.mp4'))), 1)
        self.assertTrue(auto.retry_automated_run(self.project.pk, run.pk, run.revision))
        self.until_idle(run)
        self.assertEqual(run.status, VideoRun.COMPLETED, run.safe_error)
        self.assertEqual(self.project.assets.count(), 2)

    def test_audio_iteration_cancellation_does_not_return_partial_cues(self):
        with self.assertRaises(ProcessCancelled):
            analyze_pcm(io.BytesIO(b'\0' * 64000), Decimal(1), Decimal(-12), Decimal(-40),
                        cancel_check=lambda: True)

    def test_existing_job_cancel_api_terminalizes_queued_run(self):
        run = self.create()
        job = auto._active(run).get()
        self.assertEqual(request_job_cancellation(self.project.pk, job.pk), VideoJob.CANCELLED)
        self.assertEqual(self.fresh(run).status, VideoRun.CANCELLED)
        self.assertFalse(run_next_job())

    def test_retry_reuses_published_mp4_without_a_second_render_attempt(self):
        run = self.prepared()
        self.work(3)
        real_complete = auto._complete
        raised = []

        def fail_after_publication(run, phase, job, checkpoint, updates, warnings):
            if phase.name == 'render' and not raised:
                raised.append(True)
                raise RuntimeError('synthetic orchestration failure after durable publication')
            return real_complete(run, phase, job, checkpoint, updates, warnings)

        with patch.object(auto, '_complete', side_effect=fail_after_publication):
            self.work()
        self.assertEqual(self.fresh(run).status, VideoRun.AWAITING_DECISION)
        phase = run.phases.get(name='render')
        job = phase.jobs.get()
        self.assertEqual(job.status, VideoJob.COMPLETED)
        output = self.root / job.output_relative_path
        before = output.read_bytes()
        with patch.object(auto, 'render_video_run') as renderer:
            self.assertTrue(auto.retry_automated_run(self.project.pk, run.pk, run.revision))
            self.work()
        renderer.assert_not_called()
        self.assertEqual(self.fresh(run).status, VideoRun.COMPLETED)
        self.assertEqual(phase.jobs.filter(job_type=VideoJob.RENDER).count(), 1)
        self.assertEqual(output.read_bytes(), before)

    def test_empty_model_result_never_approves_or_queues_render(self):
        run = self.prepared()
        self.work(2)
        with patch.object(FakeVision, 'chat_messages', return_value=OllamaChatResponse('{"suggestions":[]}')):
            self.work()
        self.assertEqual(self.fresh(run).status, VideoRun.AWAITING_DECISION)
        self.assertFalse(run.clip_snapshot)
        self.assertFalse(run.phases.get(name='render').jobs.exists())

    def test_missing_frame_checkpoint_blocks_retry_and_source_change_blocks_resume(self):
        run = self.prepared()
        self.work(2)
        with patch.object(FakeVision, 'chat_messages', side_effect=RuntimeError('synthetic')):
            self.work()
        self.fresh(run)
        analysis = run.phases.get(name='analysis')
        directory = auto._attempt_dir(run, analysis.checkpoint['job_id'])
        next(directory.glob('*.jpg')).unlink()
        self.assertTrue(auto.retry_automated_run(self.project.pk, run.pk, run.revision))
        self.work()
        self.fresh(run)
        asset = self.project.assets.get()
        (self.root / asset.relative_path).write_bytes(b'changed source')
        self.assertTrue(auto.retry_automated_run(self.project.pk, run.pk, run.revision))
        self.work()
        self.assertEqual(self.fresh(run).status, VideoRun.AWAITING_DECISION)

    def test_speech_iteration_has_cooperative_cancel_and_no_partial_return(self):
        from .services.transcription import transcribe_recording
        cancelled = []

        class FakeWhisper:
            def __init__(self, *args, **kwargs):
                assert kwargs['local_files_only'] is True

            def transcribe(self, *args, **kwargs):
                def segments():
                    yield SimpleNamespace(start=0, end=1, text='synthetic first')
                    cancelled.append(True)
                    yield SimpleNamespace(start=1, end=2, text='synthetic second')
                return segments(), SimpleNamespace(language='en')

        with patch.dict('sys.modules', {'faster_whisper': SimpleNamespace(WhisperModel=FakeWhisper)}):
            with self.assertRaises(ProcessCancelled):
                transcribe_recording(Path('synthetic.mp4'), 'fake-cached', cancel_check=lambda: bool(cancelled))

    def test_audio_decode_uses_supervisor_and_checks_full_coverage(self):
        from .services.audio_analysis import analyze_recording

        def decode(command, *, cancel_check, **kwargs):
            self.assertFalse(cancel_check())
            Path(command[-1]).write_bytes(b'\0' * 64000 * 3)

        with patch('apps.video_editor.services.audio_analysis._executable', return_value='fake-ffmpeg'), \
             patch('apps.video_editor.services.audio_analysis.run_process', side_effect=decode):
            cues, duration = analyze_recording(
                Path('synthetic.mp4'), Decimal(3), Decimal(-12), Decimal(-40), cancel_check=lambda: False,
            )
            self.assertEqual(duration, 3)
            self.assertEqual(cues, [('quiet', Decimal(0), Decimal('3.000'))])
            with self.assertRaisesRegex(RuntimeError, 'full recording'):
                analyze_recording(
                    Path('synthetic.mp4'), Decimal(4), Decimal(-12), Decimal(-40), cancel_check=lambda: False,
                )

    def test_cancellable_frame_api_supervises_child_and_rejects_unmanaged_output(self):
        from .services.frames import extract_source_frame
        run = self.prepared()
        asset = self.project.assets.get()
        output = self.root / 'sample.jpg'

        def decode(command, *, cancel_check, **kwargs):
            auto.check_cancelled(cancel_check)
            Path(command[-1]).write_bytes(b'\xff\xd8synthetic JPEG')

        with patch('apps.video_editor.services.frames._executable', return_value='fake-ffmpeg'), \
             patch('apps.video_editor.services.frames.run_process', side_effect=decode) as supervisor:
            extract_source_frame(asset, Decimal(0), output, cancel_check=lambda: False)
            self.assertTrue(output.exists())
            self.assertEqual(supervisor.call_count, 1)
            with self.assertRaises(ProcessCancelled):
                extract_source_frame(asset, Decimal(0), self.root / 'cancelled.jpg', cancel_check=lambda: True)
            self.assertFalse((self.root / 'cancelled.jpg').exists())
            with self.assertRaises(ValueError):
                extract_source_frame(asset, Decimal(0), self.root.parent / 'unmanaged.jpg', cancel_check=lambda: False)

    def test_subsecond_silent_media_and_sampling_remain_bounded(self):
        cues, duration = analyze_pcm(
            io.BytesIO(b'\0' * 6400), Decimal('.100'), Decimal(-12), Decimal(-40),
            quiet_min_seconds=0,
        )
        self.assertEqual(cues, [('quiet', Decimal(0), Decimal('.100'))])
        self.assertEqual(duration, Decimal('.100'))
        coverage = auto.coverage_plan([
            SimpleNamespace(pk=1, duration_seconds=Decimal('.001'), video_codec='h264'),
        ])
        self.assertEqual(coverage[0]['cells'], [{'start': '0', 'end': '0.001', 'sample': '0'}])

    def completed(self, names=None, **kwargs):
        run = self.create(names, **kwargs)
        self.until_idle(run)
        self.assertEqual(run.status, VideoRun.COMPLETED, run.safe_error)
        return run

    def controls(self, run):
        return [
            {key: track[key] for key in ('clip_index', 'included', 'start_seconds', 'end_seconds')}
            for track in auto.get_run_tracks(self.project.pk, run.pk)['tracks']
        ]

    def revision(self, source, changes=None, key='track-revision-1', **kwargs):
        return auto.create_track_revision(
            self.project.pk, source.pk, source.revision, idempotency_key=key,
            adjustments=self.controls(source) if changes is None else changes,
            render_authorized=True, **kwargs,
        )

    def interrupted_analysis(self):
        run = self.prepared()
        self.work()
        with patch.object(auto, '_analyze', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                run_next_job()
        run.refresh_from_db()
        phase = run.phases.get(name='analysis')
        job = phase.jobs.get()
        self.assertEqual(job.status, VideoJob.RUNNING)
        self.assertEqual(phase.status, VideoRunPhase.RUNNING)
        self.assertTrue(job.worker_token)
        return run, phase, job

    def test_subthreshold_speech_and_quiet_cues_both_reach_drafting(self):
        from .services.edit_plans import TranscriptSegment
        self.audio = 'aac'
        run = self.prepared()
        text = 'Synthetic intelligible speech below the quiet threshold.'
        with patch.object(auto, 'analyze_recording', return_value=(
            [('quiet', Decimal(0), self.duration)], self.duration,
        )), patch.object(auto, 'transcribe_recording', return_value=(
            'en', [TranscriptSegment(Decimal('.100'), Decimal('1'), text)],
        )) as speech:
            self.until_idle(run)
        speech.assert_called_once()
        self.assertEqual(self.fresh(run).status, VideoRun.COMPLETED, run.safe_error)
        evidence = auto._read_artifact(run, run.phases.get(name='analysis').checkpoint)
        self.assertEqual(evidence['tracks'][0]['transcript'][0]['text'], text)
        self.assertEqual(evidence['tracks'][0]['cues'][0]['kind'], 'quiet')
        self.assertEqual(FakeVision.calls[-1]['tracks'][0]['transcript'][0]['text'], text)
        self.assertFalse(Transcript.objects.exists())

    def test_same_basename_changed_inbox_fails_without_recopied_or_replaced_media(self):
        source = self.completed()
        asset = self.project.assets.get()
        managed = self.root / asset.relative_path
        original = managed.read_bytes()
        output = self.root / source.phases.get(name='render').jobs.get().output_relative_path
        before = output.read_bytes()
        (self.inbox / asset.original_filename).write_bytes(b'different synthetic footage')
        run = self.create([asset.original_filename], key='different-inbox')
        with patch.object(auto, '_import_claimed') as importer:
            self.until_idle(run)
        importer.assert_not_called()
        self.assertEqual(run.status, VideoRun.AWAITING_DECISION)
        self.assertIn('differs from the managed source', run.safe_error)
        self.assertEqual(self.project.assets.count(), 1)
        self.assertEqual(managed.read_bytes(), original)
        self.assertEqual(output.read_bytes(), before)

    def test_reuse_rejects_tampered_managed_file_and_reuses_without_inbox(self):
        source = self.completed()
        asset = self.project.assets.get()
        (self.inbox / asset.original_filename).unlink()
        rerun = self.create([asset.original_filename], key='managed-only')
        self.until_idle(rerun)
        self.assertEqual(rerun.status, VideoRun.COMPLETED, rerun.safe_error)
        self.assertEqual(rerun.input_snapshot, source.input_snapshot)
        managed = self.root / asset.relative_path
        managed.write_bytes(b'changed managed source')
        with self.assertRaises(auto.AutoRunError):
            self.create([asset.original_filename], key='tampered-managed')
        self.assertEqual(managed.read_bytes(), b'changed managed source')
        self.assertEqual(self.project.assets.count(), 1)

    def test_create_saves_explicit_gains_and_rejects_later_in_place_gain_changes(self):
        run = self.create(audio_levels={'gameplay': '.75', 'camera': 0})
        self.assertEqual(run.audio_levels, {'gameplay': '0.75', 'camera': '0'})
        self.assertEqual(run.request['audio_levels'], run.audio_levels)
        run.audio_levels = {'gameplay': '4', 'camera': '4'}
        with self.assertRaises(WorkflowStateConflict):
            run.save(update_fields=['audio_levels'])
        run.refresh_from_db()
        self.until_idle(run)
        self.assertEqual(run.status, VideoRun.COMPLETED, run.safe_error)
        for gain in (-1, 4.001, float('nan'), float('inf'), True, {}, '.0000001'):
            with self.subTest(gain=gain), self.assertRaises(auto.AutoRunError):
                auto.validate_audio_levels({'gameplay': gain, 'camera': 1})

    def test_track_revision_trims_excludes_and_mixes_without_ai_or_source_mutation(self):
        source = self.completed([self.source(), self.source('gameplay-second.mp4', b'second')])
        before_revision = source.revision
        before_plan = json.loads(json.dumps(source.clip_snapshot))
        old_job = source.phases.get(name='render').jobs.get()
        old_output = self.root / old_job.output_relative_path
        old_hash = hashlib.sha256(old_output.read_bytes()).hexdigest()
        changes = self.controls(source)
        changes[0].update(start_seconds='.250', end_seconds='.750')
        changes[1]['included'] = False
        run = self.revision(source, changes, audio_levels={'gameplay': 2, 'camera': '.25'})
        with patch.object(auto, 'OllamaService') as provider, \
             patch.object(auto, '_analyze') as analysis:
            self.until_idle(run)
        provider.assert_not_called()
        analysis.assert_not_called()
        self.assertEqual(run.status, VideoRun.COMPLETED, run.safe_error)
        self.assertEqual(len(run.clip_snapshot), 1)
        self.assertEqual(run.clip_snapshot[0]['start_seconds'], '0.250')
        self.assertEqual(run.clip_snapshot[0]['end_seconds'], '0.750')
        self.assertEqual(run.audio_levels, {'gameplay': '2', 'camera': '0.25'})
        source.refresh_from_db()
        self.assertEqual(source.revision, before_revision)
        self.assertEqual(source.clip_snapshot, before_plan)
        self.assertEqual(hashlib.sha256(old_output.read_bytes()).hexdigest(), old_hash)
        new_output = run.phases.get(name='render').jobs.get().output_relative_path
        self.assertNotEqual(new_output, old_job.output_relative_path)
        controls = auto.get_run_tracks(self.project.pk, run.pk)
        self.assertEqual(len(controls['tracks']), 2)
        self.assertFalse(controls['tracks'][1]['included'])
        self.assertNotIn('output_relative_path', json.dumps(controls))
        self.assertNotIn(str(self.root), json.dumps(controls))
        self.assertFalse(VideoClip.objects.exists())

    def test_track_revision_explicit_authorization_idempotency_scope_and_stale_revision(self):
        source = self.completed()
        changes = self.controls(source)
        with self.assertRaises(auto.AutoRunError):
            auto.create_track_revision(
                self.project.pk, source.pk, source.revision, idempotency_key='no-auth', adjustments=changes,
            )
        run = self.revision(source, changes)
        self.assertEqual(self.revision(source, changes).pk, run.pk)
        self.assertEqual(run.phases.get(name='track_revision').jobs.count(), 1)
        with self.assertRaises(auto.AutoRunError):
            self.revision(source, changes, audio_levels={'gameplay': 3, 'camera': 0})
        with self.assertRaises(auto.AutoRunError):
            auto.create_track_revision(
                self.project.pk, source.pk, source.revision - 1, idempotency_key='stale',
                adjustments=changes, render_authorized=True,
            )
        with self.assertRaises(VideoRun.DoesNotExist):
            auto.get_run_tracks(self.other.pk, source.pk)
        with self.assertRaises(VideoRun.DoesNotExist):
            auto.create_track_revision(
                self.other.pk, source.pk, source.revision, idempotency_key='foreign',
                adjustments=changes, render_authorized=True,
            )

    def test_invalid_track_controls_fail_closed_before_creating_a_run(self):
        source = self.completed()
        changes = self.controls(source)
        clip = changes[0]
        initial_count = VideoRun.objects.count()
        invalid = [
            [], [clip, clip], [{**clip, 'clip_index': 1}], [{**clip, 'included': 'false'}],
            [{**clip, 'start_seconds': -1}], [{**clip, 'end_seconds': 2}],
            [{**clip, 'start_seconds': 1, 'end_seconds': 1}],
            [{**clip, 'start_seconds': float('nan')}], [{**clip, 'end_seconds': '.00001'}],
            [{**clip, 'included': False}], [{**clip, 'source_asset_id': 999}],
            [{**clip, 'path': '/untrusted/path.mp4'}],
        ]
        for index, value in enumerate(invalid):
            with self.subTest(index=index), self.assertRaises((auto.AutoRunError, ValueError)):
                self.revision(source, value, key=f'invalid-tracks-{index}')
        self.assertEqual(VideoRun.objects.count(), initial_count)

    def test_revision_of_revision_can_restore_excluded_generated_track(self):
        source = self.completed([self.source(), self.source('gameplay-second.mp4', b'second')])
        changes = self.controls(source)
        changes[1]['included'] = False
        first = self.revision(source, changes)
        self.until_idle(first)
        revised = self.controls(first)
        revised[1]['included'] = True
        second = self.revision(first, revised, key='revision-2')
        self.until_idle(second)
        self.assertEqual(second.status, VideoRun.COMPLETED, second.safe_error)
        self.assertEqual(len(second.clip_snapshot), 2)
        self.assertEqual(source.clip_snapshot, first.request['track_pool'])

    def test_track_revision_refuses_missing_export_or_changed_source(self):
        source = self.completed()
        changes = self.controls(source)
        output = self.root / source.phases.get(name='render').jobs.get().output_relative_path
        output.unlink()
        revision = self.revision(source, changes)
        self.until_idle(revision)
        self.assertEqual(revision.status, VideoRun.AWAITING_DECISION)
        self.assertFalse(revision.phases.get(name='render').jobs.exists())
        self.assertEqual(VideoRun.objects.count(), 2)

    def test_interrupt_before_phase_start_is_recovered_and_explicitly_retryable(self):
        run = self.create()
        with patch.object(auto, 'automated_run_job', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                run_next_job()
        job = VideoJob.objects.get(phase__run=run)
        self.assertEqual(job.status, VideoJob.RUNNING)
        self.assertEqual(jobs.recover_interrupted_runs(self.project.pk), [job.pk])
        self.assertEqual(self.fresh(run).status, VideoRun.AWAITING_DECISION)
        self.assertTrue(run.decision['retryable'])
        self.assertTrue(auto.retry_automated_run(self.project.pk, run.pk, run.revision))
        self.until_idle(run)
        self.assertEqual(run.status, VideoRun.COMPLETED, run.safe_error)
        self.assertEqual(run.phases.get(name='import').jobs.count(), 3)

    def test_stale_analysis_recovery_revalidates_checkpoints_and_fences_old_attempt(self):
        run, phase, job = self.interrupted_analysis()
        old_revision, old_token = phase.revision, job.worker_token
        self.assertEqual(jobs.recover_interrupted_runs(self.project.pk), [job.pk])
        self.assertEqual(self.fresh(run).decision['kind'], 'retry')
        self.assertTrue(run.decision['interrupted'])
        self.assertFalse(jobs.heartbeat_job(job.pk, old_token))
        job.status = VideoJob.COMPLETED
        with self.assertRaises(JobTerminalStateConflict):
            job.save(update_fields=['status'])
        self.assertFalse(jobs.complete_phase(
            self.project.pk, phase.pk, old_revision, {}, lambda _: True,
        ))
        self.assertEqual(jobs.recover_interrupted_runs(self.project.pk), [])
        self.assertTrue(auto.retry_automated_run(self.project.pk, run.pk, run.revision))
        self.until_idle(run)
        self.assertEqual(run.status, VideoRun.COMPLETED, run.safe_error)
        self.assertEqual(phase.jobs.count(), 3)

    def test_expired_heartbeat_does_not_reclaim_live_execution_lock(self):
        run, phase, job = self.interrupted_analysis()
        old = auto.timezone.now() - timedelta(seconds=300)
        VideoJob.objects.filter(pk=job.pk).update(heartbeat_at=old, lease_expires_at=old)
        with jobs.job_execution_guard(self.project.pk, job.pk) as acquired:
            self.assertTrue(acquired)
            self.assertFalse(auto.recover_interrupted_job(self.project.pk, job.pk))
            self.assertEqual(self.fresh(run).status, VideoRun.RUNNING)
            self.assertTrue(jobs.heartbeat_job(job.pk, job.worker_token))
        self.assertFalse(auto.recover_interrupted_job(self.project.pk, job.pk))
        self.assertEqual(phase.jobs.get().status, VideoJob.RUNNING)

    def test_heartbeat_renewal_between_scan_and_recovery_cannot_be_stale(self):
        run, phase, job = self.interrupted_analysis()
        real_guard = jobs.job_execution_guard

        @contextmanager
        def renewed(project_id, job_id):
            with real_guard(project_id, job_id) as acquired:
                self.assertTrue(jobs.heartbeat_job(job_id, job.worker_token))
                yield acquired

        with patch.object(jobs, 'job_execution_guard', renewed):
            self.assertEqual(jobs.recover_interrupted_runs(self.project.pk), [])
        self.assertEqual(self.fresh(run).status, VideoRun.RUNNING)
        self.assertEqual(phase.jobs.get().status, VideoJob.RUNNING)

    def test_recovery_with_invalid_checkpoint_blocks_retry_and_does_not_guess_success(self):
        run, phase, job = self.interrupted_analysis()
        asset = self.project.assets.get()
        (self.root / asset.relative_path).write_bytes(b'tampered synthetic source')
        self.assertTrue(auto.recover_interrupted_job(self.project.pk, job.pk))
        self.assertEqual(self.fresh(run).decision['kind'], 'recovery_blocked')
        self.assertFalse(run.decision['retryable'])
        self.assertFalse(auto.retry_automated_run(self.project.pk, run.pk, run.revision))
        self.assertFalse(auto._active(run).exists())
        self.assertNotEqual(run.status, VideoRun.COMPLETED)

    def test_recovery_keeps_cancellation_intent_visible_without_auto_retry(self):
        run, phase, job = self.interrupted_analysis()
        request_job_cancellation(self.project.pk, job.pk)
        self.assertTrue(auto.recover_interrupted_job(self.project.pk, job.pk))
        self.assertTrue(self.fresh(run).decision['cancel_was_requested'])
        self.assertFalse(auto._active(run).exists())
        self.assertTrue(auto.cancel_automated_run(self.project.pk, run.pk, run.revision))
        self.assertEqual(self.fresh(run).status, VideoRun.CANCELLED)

    def test_crash_after_mp4_publication_recovers_without_second_render(self):
        source = self.prepared()
        self.work(3)
        original = auto._complete

        def interrupt(run, phase, *args):
            if phase.name == 'render':
                raise KeyboardInterrupt()
            return original(run, phase, *args)

        with patch.object(auto, '_complete', side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                run_next_job()
        job = source.phases.get(name='render').jobs.get()
        self.assertEqual(job.status, VideoJob.COMPLETED)
        output = self.root / job.output_relative_path
        before = output.read_bytes()
        self.assertTrue(auto.recover_interrupted_job(self.project.pk, job.pk))
        self.fresh(source)
        with patch.object(auto, 'render_video_run') as renderer:
            self.assertTrue(auto.retry_automated_run(self.project.pk, source.pk, source.revision))
            self.work()
        renderer.assert_not_called()
        self.assertEqual(self.fresh(source).status, VideoRun.COMPLETED)
        self.assertEqual(output.read_bytes(), before)
        self.assertEqual(source.phases.get(name='render').jobs.filter(job_type=VideoJob.RENDER).count(), 1)

    def test_legacy_unleased_job_is_not_guessed_dead(self):
        run, phase, job = self.interrupted_analysis()
        VideoJob.objects.filter(pk=job.pk).update(worker_token='', heartbeat_at=None, lease_expires_at=None)
        self.assertEqual(jobs.recover_interrupted_runs(self.project.pk), [])
        self.assertEqual(self.fresh(run).status, VideoRun.RUNNING)

    def test_status_and_tracks_are_read_only_bounded_allowlists_without_media_work(self):
        source = self.completed()
        source.request.update({'secret': 'never-return-this', 'model': 'private-model',
                               'path': '/private/source'})
        source.decision = {'kind': 'roles', 'proposal': '/private/proposal', 'evidence': 'never-return-this'}
        source.warnings = ['界' * 1000] * 40 + [{'secret': 'never-return-this'}]
        # Deliberately inject legacy/untrusted extras without relaxing model guards.
        VideoRun.objects.filter(pk=source.pk).update(
            request=source.request, decision=source.decision, warnings=source.warnings,
        )
        with self.no_media_work(), patch.object(auto, 'lock_project', side_effect=AssertionError('GET locked project')):
            with CaptureQueriesContext(connection) as queries:
                status = auto.get_automated_run_status(self.project.pk, source.pk)
                tracks = auto.get_run_tracks(self.project.pk, source.pk)
        self.assertTrue(all(query['sql'].lstrip().upper().startswith('SELECT') for query in queries))
        self.assertEqual(set(status), {
            'id', 'status', 'revision', 'message', 'progress', 'warnings', 'error',
            'created_at', 'started_at', 'completed_at', 'decision', 'flags', 'phases',
        })
        self.assertEqual(set(status['decision']), {
            'kind', 'message', 'phase_id', 'retryable', 'interrupted', 'cancel_was_requested',
        })
        self.assertLessEqual(len(status['warnings']), 32)
        self.assertTrue(all(len(item.encode()) <= 500 for item in status['warnings']))
        self.assertLessEqual(len(json.dumps(status, ensure_ascii=False).encode()), 192 * 1024)
        self.assertEqual(set(tracks), {
            'run_id', 'revision', 'audio_levels', 'tracks', 'output_job_ids', 'flags',
        })
        self.assertEqual(set(tracks['tracks'][0]), {
            'clip_index', 'included', 'start_seconds', 'end_seconds', 'source_asset_id', 'title',
            'filename', 'source_duration_seconds', 'trim_min_seconds', 'trim_max_seconds',
            'facecam_asset_id', 'facecam_offset_ms',
        })
        payload = json.dumps([status, tracks])
        for secret in ('never-return-this', 'private-model', '/private/', 'sha256', 'relative_path', 'snapshot'):
            self.assertNotIn(secret, payload)

    def test_decision_details_scope_and_awaiting_state_gate(self):
        run = self.create([self.source('gameplay-camera.mp4')])
        with self.no_media_work():
            self.assertIsNone(auto.get_run_decision_details(self.project.pk, run.pk))
            with self.assertRaises(VideoRun.DoesNotExist):
                auto.get_run_decision_details(self.other.pk, run.pk)
            with self.assertRaises(VideoRun.DoesNotExist):
                auto.get_run_decision_details(self.project.pk, '00000000-0000-0000-0000-000000000000')
        self.work()
        self.fresh(run)
        with self.no_media_work(), patch.object(auto, 'lock_project', side_effect=AssertionError('GET locked project')):
            details = auto.get_run_decision_details(self.project.pk, run.pk)
        self.assertEqual(details['kind'], 'roles')
        self.assertEqual(details['revision'], run.revision)
        self.assertTrue(auto.resolve_run_decision(
            self.project.pk, run.pk, details['revision'], {details['filenames'][0]: MediaAsset.GAMEPLAY},
        ))
        self.assertIsNone(auto.get_run_decision_details(self.project.pk, run.pk))
        self.fresh(run)
        self.assertTrue(auto.cancel_automated_run(self.project.pk, run.pk, run.revision))
        self.assertIsNone(auto.get_run_decision_details(self.project.pk, run.pk))

    def test_role_details_allowlist_and_answer_options_are_read_only(self):
        names = [self.source('gameplay-camera.mp4'), self.source('gameplay.mp4'), self.source('notes.mp4')]
        run = self.create(names, roles={'notes.mp4': MediaAsset.OTHER})
        self.work()
        with self.no_media_work(), CaptureQueriesContext(connection) as queries:
            details = auto.get_run_decision_details(self.project.pk, run.pk)
        self.assertTrue(all(query['sql'].lstrip().upper().startswith('SELECT') for query in queries))
        self.assertEqual(set(details), {
            'run_id', 'revision', 'kind', 'prompt', 'filenames', 'roles', 'sources',
            'pairs', 'pairing_evidence', 'pairing_evidence_omitted', 'chronology',
            'warnings', 'answer_options',
        })
        self.assertEqual(details['filenames'], names)
        self.assertEqual(set(details['roles'][0]), {
            'selection_index', 'proposed_role', 'requires_confirmation', 'confidence', 'reason',
        })
        self.assertEqual([row['proposed_role'] for row in details['roles']], [None, 'gameplay', 'other'])
        self.assertEqual([row['confidence'] for row in details['roles']], ['uncertain', 'filename_hint', 'user_selected'])
        self.assertTrue(details['roles'][0]['requires_confirmation'])
        self.assertIn('both', details['roles'][0]['reason'])
        self.assertEqual(details['answer_options']['role_values'], ['gameplay', 'facecam', 'other'])
        self.assertEqual(details['answer_options']['actions'], ['resolve', 'cancel'])
        self.assertEqual(details['sources'], [])
        self.assertIsNone(details['chronology'])

    def decision_sources(self):
        names = [self.source(), self.source('gameplay-second.mp4', b'second'), self.source('camera.mp4')]

        def metadata(path):
            value = self.metadata(path)
            if Path(path).name == 'camera.mp4':
                value['recording_created_at'] += timedelta(milliseconds=500)
            return value

        run = self.create(names)
        with patch.object(auto, 'probe_media', side_effect=metadata):
            self.work(2)
        self.assertEqual(self.fresh(run).status, VideoRun.AWAITING_DECISION)
        self.assertEqual(run.decision['kind'], 'sources')
        return run

    def test_source_decision_details_expose_cached_timing_evidence_and_correction_options(self):
        run = self.decision_sources()
        with self.no_media_work(), CaptureQueriesContext(connection) as queries:
            details = auto.get_run_decision_details(self.project.pk, run.pk)
        self.assertTrue(all(query['sql'].lstrip().upper().startswith('SELECT') for query in queries))
        games = details['answer_options']['gameplay_asset_ids']
        camera = details['answer_options']['facecam_asset_ids'][0]
        metadata = {row['asset_id']: row for row in details['sources']}
        self.assertEqual(set(metadata[games[0]]), {
            'asset_id', 'filename', 'filename_truncated', 'role', 'embedded_timestamp', 'duration_seconds',
        })
        self.assertEqual(metadata[games[0]]['embedded_timestamp'], self.created.isoformat())
        self.assertEqual(Decimal(metadata[games[0]]['duration_seconds']), self.duration)
        evidence = next(row for row in details['pairing_evidence'] if row['gameplay_asset_id'] == games[0])
        self.assertEqual(set(evidence), {
            'gameplay_asset_id', 'facecam_asset_id', 'overlap_seconds', 'offset_ms', 'reason',
        })
        self.assertEqual(evidence['facecam_asset_id'], camera)
        self.assertEqual(evidence['offset_ms'], 500)
        self.assertEqual(Decimal(evidence['overlap_seconds']), Decimal('9.5'))
        self.assertIn('overlap', evidence['reason'])
        self.assertEqual(details['pairs'][0]['confidence'], 'medium')
        self.assertEqual(details['chronology']['candidate_order'], games)
        self.assertTrue(details['chronology']['reason'])
        options = details['answer_options']
        self.assertTrue(options['allow_unpaired'])
        self.assertTrue(options['allow_reorder'])
        self.assertTrue(options['require_all_gameplay_once'])
        self.assertEqual((options['offset_ms_min'], options['offset_ms_max']), (-43_200_000, 43_200_000))
        answer = {'order': list(reversed(games)), 'pairs': [
            {'gameplay_asset_id': games[0], 'facecam_asset_id': None, 'offset_ms': 0},
            {'gameplay_asset_id': games[1], 'facecam_asset_id': camera, 'offset_ms': -500},
        ]}
        self.assertTrue(auto.resolve_run_decision(self.project.pk, run.pk, details['revision'], answer))
        self.assertIsNone(auto.get_run_decision_details(self.project.pk, run.pk))

    def test_decision_details_never_return_raw_evidence_paths_hashes_or_secret_text(self):
        run = self.decision_sources()
        for project in (self.project, self.other):
            MediaAsset.objects.create(
                project=project, role=MediaAsset.FACECAM, original_filename='unselected-secret.mp4',
                relative_path=f'/private/unselected-secret-{project.pk}', sha256='f' * 64,
            )
        run.decision.update(evidence={'secret': '/private/never-return-this'}, error='raw exception never-return-this')
        run.request.update(secret='never-return-this', model='private-model')
        VideoRun.objects.filter(pk=run.pk).update(request=run.request, decision=run.decision, safe_error='raw exception never-return-this')
        source = self.project.assets.filter(role=MediaAsset.GAMEPLAY).first()
        MediaAsset.objects.filter(pk=source.pk).update(
            original_filename='/private/nested/gameplay.mp4', relative_path='/private/never-return-this',
        )
        with self.no_media_work():
            details = auto.get_run_decision_details(self.project.pk, run.pk)
        payload = json.dumps(details)
        for secret in ('never-return-this', '/private/', 'private-model', 'unselected-secret', 'sha256', source.sha256, 'snapshot', 'relative_path', 'exception'):
            self.assertNotIn(secret, payload)
        self.assertEqual(next(row for row in details['sources'] if row['asset_id'] == source.pk)['filename'], 'gameplay.mp4')
        self.assertEqual(len(details['answer_options']['facecam_asset_ids']), 1)

    def test_decision_details_reject_foreign_captured_assets_and_unsafe_role_filenames(self):
        run = self.decision_sources()
        foreign = MediaAsset.objects.create(
            project=self.other, role=MediaAsset.FACECAM, original_filename='foreign.mp4',
            relative_path='foreign.mp4', sha256='e' * 64,
        )
        foreign.refresh_from_db()
        VideoRun.objects.filter(pk=run.pk).update(input_snapshot=[*run.input_snapshot, auto._captured(foreign)])
        with self.no_media_work(), self.assertRaises(auto.AutoRunError):
            auto.get_run_decision_details(self.project.pk, run.pk)
        VideoRun.objects.filter(pk=run.pk).update(
            decision={'kind': 'roles'}, request={'filenames': ['/private/recording.mp4'], 'roles': {}},
        )
        with self.no_media_work(), self.assertRaises(auto.AutoRunError):
            auto.get_run_decision_details(self.project.pk, run.pk)

    def test_decision_details_report_unknown_chronology_and_shared_camera_conflict(self):
        self.created = None
        run = self.create([self.source(), self.source('gameplay-second.mp4', b'second'), self.source('camera.mp4')])
        self.work(2)
        self.fresh(run)
        # Model a previously cached shared-camera proposal; no evidence string is trusted.
        camera = self.project.assets.get(role=MediaAsset.FACECAM).pk
        for pair in run.decision['proposal']['pairs']:
            pair['facecam_asset_id'] = camera
        VideoRun.objects.filter(pk=run.pk).update(decision=run.decision)
        with self.no_media_work():
            details = auto.get_run_decision_details(self.project.pk, run.pk)
        self.assertTrue(details['chronology']['requires_confirmation'])
        self.assertEqual(details['chronology']['confidence'], 'uncertain')
        self.assertIn('timestamp', details['chronology']['reason'])
        self.assertTrue(all(row['embedded_timestamp'] is None for row in details['sources']))
        self.assertTrue(all(row['overlap_seconds'] is None and row['offset_ms'] is None for row in details['pairing_evidence']))
        for pair in details['pairs']:
            self.assertTrue(pair['requires_confirmation'])
            self.assertEqual(pair['confidence'], 'low')
            self.assertTrue(any('multiple gameplay' in reason for reason in pair['reasons']))

    def test_decision_details_cap_global_pair_evidence_without_hiding_allowed_choices(self):
        assets = []
        for index in range(48):
            assets.append(MediaAsset.objects.create(
                project=self.project, role=MediaAsset.GAMEPLAY if index < 24 else MediaAsset.FACECAM,
                original_filename=f'synthetic-source-{index}.mp4',
                relative_path=f'decision-evidence-{uuid4().hex}-{index}.mp4',
                sha256=f'{index + 1:064x}', duration_seconds=self.duration,
                recording_created_at=self.created, video_codec='h264',
            ))
        assets = list(self.project.assets.order_by('pk'))
        for asset in assets:
            self.source(asset.original_filename, b'synthetic decision fixture')
        run = self.create([asset.original_filename for asset in assets])
        run.input_snapshot = [auto._captured(asset) for asset in assets]
        _, proposal, _ = auto._source_proposal(run)
        run.decision = {'kind': 'sources', 'proposal': proposal}
        run.save(update_fields=['input_snapshot', 'decision'])
        VideoJob.objects.filter(phase__run=run).update(status=VideoJob.COMPLETED)
        self.assertTrue(jobs.transition_run(self.project.pk, run.pk, run.revision, VideoRun.AWAITING_DECISION))
        with self.no_media_work():
            details = auto.get_run_decision_details(self.project.pk, run.pk)
        self.assertEqual(len(details['sources']), 48)
        self.assertEqual(len(details['pairs']), 24)
        self.assertEqual(len(details['pairing_evidence']), 50)
        self.assertEqual(details['pairing_evidence_omitted'], 24 * 24 - 50)
        self.assertEqual({row['gameplay_asset_id'] for row in details['pairing_evidence']},
                         set(details['answer_options']['gameplay_asset_ids']))
        self.assertEqual(len(details['answer_options']['facecam_asset_ids']), 24)
        self.assertLessEqual(len(json.dumps(details, ensure_ascii=False).encode()), 64 * 1024)

    def test_role_details_fit_bounded_json_with_maximum_unicode_display_names(self):
        names = ['💠' * 240 + f'{index}.mp4' for index in range(48)]
        # Historical DB-only decision DTOs may contain names too long for the
        # host filesystem; no source access is needed to display them.
        run = VideoRun.objects.create(project=self.project, idempotency_key='legacy-display',
                                      request={'filenames': names, 'roles': {}},
                                      auto_authorized=True, decision={'kind': 'roles'})
        self.assertTrue(jobs.transition_run(self.project.pk, run.pk, run.revision, VideoRun.AWAITING_DECISION))
        with self.no_media_work():
            details = auto.get_run_decision_details(self.project.pk, run.pk)
        self.assertEqual(details['filenames'], names)
        self.assertEqual(len(details['roles']), 48)
        self.assertLessEqual(len(json.dumps(details, ensure_ascii=False, separators=(',', ':')).encode()), 64 * 1024)

    def test_retry_decision_details_use_code_authored_prompt_not_exception_text(self):
        run = self.prepared()
        with patch.object(FakeVision, 'capabilities', frozenset({'completion'})):
            self.work()
        self.fresh(run)
        VideoRun.objects.filter(pk=run.pk).update(safe_error='/private/raw-exception-secret')
        with self.no_media_work():
            details = auto.get_run_decision_details(self.project.pk, run.pk)
        self.assertEqual(details['kind'], 'retry')
        self.assertEqual(details['answer_options']['actions'], ['retry', 'cancel'])
        self.assertEqual(details['sources'], [])
        self.assertNotIn('raw-exception-secret', json.dumps(details))

    def test_status_edit_eligibility_requires_checksum_and_validated_checkpoint_metadata(self):
        run = self.completed()
        job = run.phases.get(name='render').jobs.get(job_type=VideoJob.RENDER)
        phase = run.phases.get(name='render')
        with self.no_media_work():
            self.assertTrue(auto.get_automated_run_status(self.project.pk, run.pk)['flags']['can_edit_tracks'])
        for checksum in (None, '', 'not-a-checksum'):
            with self.subTest(checksum=checksum):
                VideoJob.objects.filter(pk=job.pk).update(output_sha256=checksum)
                with self.no_media_work():
                    status = auto.get_automated_run_status(self.project.pk, run.pk)
                self.assertFalse(status['flags']['can_edit_tracks'])
                self.assertTrue(status['flags']['has_recorded_output'])
        VideoJob.objects.filter(pk=job.pk).update(output_sha256=job.output_sha256)
        for changes in (
            {'checkpoint': None}, {'checkpoint_validated_at': None},
            {'checkpoint': {'job_id': job.pk, 'output': job.output_relative_path, 'sha256': 'invalid'}},
        ):
            with self.subTest(changes=changes):
                VideoRunPhase.objects.filter(pk=phase.pk).update(**changes)
                with self.no_media_work():
                    self.assertFalse(auto.get_automated_run_status(self.project.pk, run.pk)['flags']['can_edit_tracks'])
                VideoRunPhase.objects.filter(pk=phase.pk).update(
                    checkpoint=phase.checkpoint, checkpoint_validated_at=phase.checkpoint_validated_at,
                )
        with self.no_media_work():
            self.assertTrue(auto.get_automated_run_status(self.project.pk, run.pk)['flags']['can_edit_tracks'])

    def test_track_submit_queues_validation_without_media_io_and_worker_rejects_tamper(self):
        source = self.completed()
        changes = self.controls(source)
        asset = self.project.assets.get()
        (self.root / asset.relative_path).write_bytes(b'tampered source')
        with self.no_media_work():
            auto.get_run_tracks(self.project.pk, source.pk)
            revised = self.revision(source, changes)
            status = auto.get_automated_run_status(self.project.pk, revised.pk)
        self.assertEqual(status['status'], VideoRun.QUEUED)
        self.until_idle(revised)
        self.assertEqual(revised.status, VideoRun.AWAITING_DECISION)
        self.assertFalse(revised.phases.get(name='render').jobs.exists())
        self.assertEqual(self.fresh(source).status, VideoRun.COMPLETED)

    def test_retry_submit_defers_validation_and_worker_rejects_missing_content(self):
        source = self.prepared()
        with patch.object(FakeVision, 'capabilities', frozenset({'completion'})):
            self.work()
        self.fresh(source)
        (self.root / self.project.assets.get().relative_path).unlink()
        with self.no_media_work():
            self.assertTrue(auto.retry_automated_run(self.project.pk, source.pk, source.revision))
            status = auto.get_automated_run_status(self.project.pk, source.pk)
        self.assertTrue(status['flags']['validation_pending'])
        self.assertIsNone(status['progress'])
        with patch.object(auto, 'render_video_run') as renderer:
            self.work()
        renderer.assert_not_called()
        self.assertEqual(self.fresh(source).status, VideoRun.AWAITING_DECISION)
        self.assertFalse(auto._active(source).exists())
        self.assertIsNone(source.phases.get(name='preflight').checkpoint)

    def test_worker_validation_never_hashes_or_reads_artifacts_under_project_transaction(self):
        real_hash, real_read = auto._content_sha256, auto._read_artifact
        calls = []

        def guarded(function):
            def invoke(*args, **kwargs):
                self.assertEqual(len(connection.atomic_blocks), self.atomic_depth)
                calls.append(function.__name__)
                return function(*args, **kwargs)
            return invoke

        with patch.object(auto, '_content_sha256', side_effect=guarded(real_hash)), \
                patch.object(auto, '_read_artifact', side_effect=guarded(real_read)):
            interrupted, _, job = self.interrupted_analysis()
            self.assertTrue(auto.recover_interrupted_job(self.project.pk, job.pk))
            self.fresh(interrupted)
            self.assertTrue(auto.retry_automated_run(self.project.pk, interrupted.pk, interrupted.revision))
            self.until_idle(interrupted)
            revised = self.revision(interrupted, self.controls(interrupted))
            self.until_idle(revised)
        self.assertEqual(revised.status, VideoRun.COMPLETED, revised.safe_error)
        self.assertEqual(interrupted.status, VideoRun.COMPLETED, interrupted.safe_error)
        self.assertIn('_content_sha256', calls)
        self.assertIn('_read_artifact', calls)

    def test_heartbeat_renewed_during_unlocked_recovery_validation_prevents_reclaim(self):
        run, phase, job = self.interrupted_analysis()
        original = auto._validate_inputs

        def renewed(*args, **kwargs):
            self.assertEqual(len(connection.atomic_blocks), self.atomic_depth)
            result = original(*args, **kwargs)
            self.assertTrue(jobs.heartbeat_job(job.pk, job.worker_token))
            return result

        with patch.object(auto, '_validate_inputs', side_effect=renewed):
            self.assertFalse(auto.recover_interrupted_job(self.project.pk, job.pk))
        self.assertEqual(self.fresh(run).status, VideoRun.RUNNING)
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.RUNNING)
        self.assertTrue(job.worker_token)

    def test_cancel_during_revision_source_validation_applies_no_checkpoint_or_render(self):
        source = self.completed()
        revised = self.revision(source, self.controls(source))
        original = auto._validate_completed_source

        def cancel(parent, cancel_check=None):
            active = auto._active(revised).get()
            self.assertEqual(request_job_cancellation(self.project.pk, active.pk), VideoJob.RUNNING)
            return original(parent, cancel_check)

        with patch.object(auto, '_validate_completed_source', side_effect=cancel):
            self.work()
        self.assertEqual(self.fresh(revised).status, VideoRun.CANCELLED)
        self.assertIsNone(revised.phases.get(name='track_revision').checkpoint)
        self.assertFalse(revised.phases.get(name='render').jobs.exists())
        self.assertEqual(self.fresh(source).status, VideoRun.COMPLETED)

    def orphan_import(self):
        run = self.create()
        with patch.object(MediaAsset.objects, 'create', side_effect=KeyboardInterrupt('synthetic crash before asset insert')):
            with self.assertRaises(KeyboardInterrupt):
                run_next_job()
        job = run.phases.get(name='import').jobs.get()
        destination = self.root / 'projects' / str(self.project.pk) / 'source' / 'gameplay.mp4'
        self.assertTrue(destination.is_file())
        self.assertFalse(self.project.assets.exists())
        return run, job, destination

    def test_import_crash_after_publication_before_asset_commit_reconciles_owned_inode(self):
        run, job, destination = self.orphan_import()
        identity = destination.stat().st_ino
        original = (self.inbox / 'gameplay.mp4').read_bytes()
        self.assertTrue(auto.recover_interrupted_job(self.project.pk, job.pk))
        self.fresh(run)
        self.assertTrue(auto.retry_automated_run(self.project.pk, run.pk, run.revision))
        self.until_idle(run)
        self.assertEqual(run.status, VideoRun.COMPLETED, run.safe_error)
        self.assertEqual(self.project.assets.count(), 1)
        self.assertEqual(destination.stat().st_ino, identity)
        self.assertEqual(destination.read_bytes(), original)
        self.assertEqual((self.inbox / 'gameplay.mp4').read_bytes(), original)

    def test_matching_unowned_destination_without_receipt_is_not_adopted_or_deleted(self):
        filename = self.source()
        destination = self.root / 'projects' / str(self.project.pk) / 'source' / filename
        destination.parent.mkdir(parents=True)
        destination.write_bytes((self.inbox / filename).read_bytes())
        identity = destination.stat().st_ino
        run = self.create([filename])
        self.work()
        self.assertEqual(self.fresh(run).status, VideoRun.AWAITING_DECISION)
        self.assertIn('unowned', run.safe_error)
        self.assertEqual(destination.stat().st_ino, identity)
        self.assertFalse(self.project.assets.exists())

    def test_receipt_does_not_authorize_replaced_matching_destination_inode(self):
        run, job, destination = self.orphan_import()
        contents = destination.read_bytes()
        destination.unlink()
        destination.write_bytes(contents)
        replacement_identity = destination.stat().st_ino
        self.assertTrue(auto.recover_interrupted_job(self.project.pk, job.pk))
        self.fresh(run)
        self.assertTrue(auto.retry_automated_run(self.project.pk, run.pk, run.revision))
        self.until_idle(run)
        self.assertEqual(run.status, VideoRun.AWAITING_DECISION)
        self.assertIn('attempt-owned inode', run.safe_error)
        self.assertEqual(destination.stat().st_ino, replacement_identity)
        self.assertEqual(destination.read_bytes(), contents)
        self.assertFalse(self.project.assets.exists())

    def test_receipt_reconciliation_rejects_changed_owned_content(self):
        run, job, destination = self.orphan_import()
        original = (self.inbox / 'gameplay.mp4').read_bytes()
        destination.write_bytes(b'changed claimed inode')
        self.assertTrue(auto.recover_interrupted_job(self.project.pk, job.pk))
        self.fresh(run)
        self.assertTrue(auto.retry_automated_run(self.project.pk, run.pk, run.revision))
        self.until_idle(run)
        self.assertEqual(run.status, VideoRun.AWAITING_DECISION)
        self.assertFalse(self.project.assets.exists())
        self.assertEqual(destination.read_bytes(), b'changed claimed inode')
        self.assertEqual((self.inbox / 'gameplay.mp4').read_bytes(), original)

    def published_unfinished(self):
        run = self.prepared()
        self.work(3)
        with patch.object(auto, '_complete', side_effect=RuntimeError('synthetic crash after publication')):
            self.work()
        self.fresh(run)
        self.assertEqual(run.status, VideoRun.AWAITING_DECISION)
        job = run.phases.get(name='render').jobs.get(job_type=VideoJob.RENDER)
        self.assertEqual(job.status, VideoJob.COMPLETED)
        return run, job

    def test_retry_never_blesses_a_nonempty_modified_published_mp4(self):
        run, job = self.published_unfinished()
        path = self.root / job.output_relative_path
        path.write_bytes(b'nonempty altered MP4')
        with self.no_media_work():
            self.assertTrue(auto.retry_automated_run(self.project.pk, run.pk, run.revision))
        with patch.object(auto, 'render_video_run') as renderer:
            self.work()
        renderer.assert_not_called()
        self.assertEqual(self.fresh(run).status, VideoRun.AWAITING_DECISION)
        self.assertIsNone(run.phases.get(name='render').checkpoint)
        self.assertEqual(path.read_bytes(), b'nonempty altered MP4')
        self.assertEqual(VideoJob.objects.get(pk=job.pk).output_sha256, job.output_sha256)

    def test_retry_refuses_nonempty_publication_without_recorded_sha256(self):
        run, job = self.published_unfinished()
        VideoJob.objects.filter(pk=job.pk).update(output_sha256=None)
        self.assertTrue(auto.retry_automated_run(self.project.pk, run.pk, run.revision))
        self.work()
        self.assertEqual(self.fresh(run).status, VideoRun.AWAITING_DECISION)
        self.assertIsNone(run.phases.get(name='render').checkpoint)
        self.assertTrue((self.root / job.output_relative_path).is_file())

    def test_revision_submit_does_not_hash_export_but_worker_refuses_changed_export(self):
        source = self.completed()
        output = source.phases.get(name='render').jobs.get(job_type=VideoJob.RENDER)
        path = self.root / output.output_relative_path
        path.write_bytes(b'altered completed export')
        with self.no_media_work():
            auto.get_run_tracks(self.project.pk, source.pk)
            revised = self.revision(source, self.controls(source))
        self.until_idle(revised)
        self.assertEqual(revised.status, VideoRun.AWAITING_DECISION)
        self.assertFalse(revised.phases.get(name='render').jobs.exists())
        self.assertEqual(self.fresh(source).status, VideoRun.COMPLETED)
        self.assertEqual(path.read_bytes(), b'altered completed export')

    def test_recovered_track_dto_returns_render_job_not_validation_job(self):
        run, job = self.published_unfinished()
        self.assertTrue(auto.retry_automated_run(self.project.pk, run.pk, run.revision))
        self.work()
        self.assertEqual(self.fresh(run).status, VideoRun.COMPLETED, run.safe_error)
        self.assertEqual(auto.get_run_tracks(self.project.pk, run.pk)['output_job_ids'], [job.pk])

    def test_heartbeat_runs_during_blocking_work_and_stops_before_lock_release(self):
        renewed = threading.Event()
        with patch.object(jobs, 'HEARTBEAT_SECONDS', .01), \
             patch.object(jobs, 'heartbeat_job', side_effect=lambda *args: renewed.set() or True) as heartbeat:
            with jobs._heartbeating(123456, 'synthetic-owner'):
                self.assertTrue(renewed.wait(2))
            heartbeat.assert_called_with(123456, 'synthetic-owner')
        self.assertFalse(any(t.name == 'video-heartbeat-123456' for t in threading.enumerate()))

    def test_worker_command_scans_recovery_before_polling_without_starting_real_work(self):
        from django.core.management import call_command
        prefix = 'apps.video_editor.management.commands.run_video_worker.'
        calls = []
        with patch(prefix + 'recover_interrupted_runs', side_effect=lambda: calls.append('recover')), \
             patch(prefix + 'run_next_job', side_effect=lambda: calls.append('poll') or False):
            call_command('run_video_worker', once=True, stdout=io.StringIO())
        self.assertEqual(calls, ['recover', 'poll'])

    def test_stale_model_save_cannot_erase_renewed_lease_or_change_owner(self):
        run, phase, job = self.interrupted_analysis()
        stale = VideoJob.objects.get(pk=job.pk)
        future = auto.timezone.now() + timedelta(seconds=30)
        self.assertTrue(jobs.heartbeat_job(job.pk, job.worker_token, now=future))
        stale.message = 'Retained synthetic progress message'
        stale.save()
        fresh = VideoJob.objects.get(pk=job.pk)
        self.assertEqual(fresh.heartbeat_at, future)
        self.assertEqual(fresh.lease_expires_at, future + timedelta(seconds=jobs.LEASE_SECONDS))
        stale.worker_token = 'not-the-owner'
        with self.assertRaises(JobTerminalStateConflict):
            stale.save()

    @skipUnless(os.name == 'posix', 'POSIX process-death file-lock verification')
    def test_process_death_releases_execution_guard_before_stale_recovery(self):
        run, phase, job = self.interrupted_analysis()
        lockfile = self.root / '.worker-leases' / str(self.project.pk) / f'{job.pk}.lock'
        ready = self.root / 'lock-holder-ready'
        code = (
            'import fcntl,sys,time,pathlib; '
            'held=open(sys.argv[1],"r+b"); fcntl.flock(held,fcntl.LOCK_EX); '
            'pathlib.Path(sys.argv[2]).write_text("ready"); time.sleep(60)'
        )
        process = subprocess.Popen([sys.executable, '-c', code, str(lockfile), str(ready)])
        try:
            deadline = time.monotonic() + 5
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(ready.exists())
            self.assertFalse(auto.recover_interrupted_job(self.project.pk, job.pk))
            process.terminate()
            process.wait(timeout=5)
            self.assertTrue(auto.recover_interrupted_job(self.project.pk, job.pk))
            self.assertEqual(self.fresh(run).decision['kind'], 'retry')
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


@skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'Synthetic FFmpeg check needs installed executables')
class SyntheticAutomatedRunTests(TransactionTestCase):
    def test_silent_generated_media_to_real_mp4_with_fake_local_vision(self):
        from .services.media import probe_media
        with tempfile.TemporaryDirectory(prefix='video-auto-synthetic-') as tmp:
            root = Path(tmp).resolve()
            inbox = root / 'inbox'
            inbox.mkdir()
            source = inbox / 'gameplay-generated.mp4'
            subprocess.run([
                shutil.which('ffmpeg'), '-hide_banner', '-loglevel', 'error', '-nostdin', '-n',
                '-f', 'lavfi', '-i', 'color=c=blue:s=64x64:r=10:d=2',
                '-f', 'lavfi', '-i', 'anullsrc=r=16000:cl=stereo',
                '-t', '2', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac',
                '-metadata', 'creation_time=2026-01-01T00:00:00Z', str(source),
            ], check=True, capture_output=True, timeout=30)
            original_hash = hashlib.sha256(source.read_bytes()).hexdigest()
            with override_settings(
                VIDEO_EDITOR_STORAGE_ROOT=root, VIDEO_EDITOR_INBOX=inbox,
                OLLAMA_MODEL='fake-local-vision',
            ), patch.object(auto, 'OllamaService', FakeVision), \
                 patch.object(auto, 'transcribe_recording', return_value=('', [])) as speech:
                project = VideoProject.objects.create(name='Generated two-second source')
                run = auto.create_automated_run(
                    project.pk, [source.name], idempotency_key='generated-create',
                    create_authorized=True, target_duration_seconds=1,
                )
                for _ in range(6):
                    self.assertTrue(run_next_job())
                    run.refresh_from_db()
                    if _ == 5:
                        published = VideoJob.objects.get(phase__run=run, job_type=VideoJob.RENDER)
                        self.assertRegex(
                            published.output_sha256 or '', r'^[0-9a-f]{64}$',
                            'Renderer publication must atomically record VideoJob.output_sha256.',
                        )
                    self.assertEqual(run.status, VideoRun.COMPLETED if _ == 5 else VideoRun.RUNNING,
                                     run.safe_error)
                self.assertFalse(run_next_job())
                self.assertTrue(auto.get_automated_run_status(project.pk, run.pk)['flags']['can_edit_tracks'])
                speech.assert_called_once()
                render_job = VideoJob.objects.get(phase__run=run, job_type=VideoJob.RENDER)
                output = root / render_job.output_relative_path
                self.assertTrue(output.is_file())
                metadata = probe_media(output)
                self.assertEqual(metadata['video_codec'], 'h264')
                self.assertEqual(metadata['audio_codec'], 'aac')
                self.assertEqual(metadata['width'], 1920)
                self.assertEqual(metadata['height'], 1080)
                self.assertAlmostEqual(float(metadata['duration_seconds']), 1, delta=.15)
                self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), original_hash)
                self.assertEqual(project.assets.get().sha256, original_hash)
                self.assertTrue(any('quiet throughout' in warning for warning in run.warnings))
                prior_export_hash = hashlib.sha256(output.read_bytes()).hexdigest()
                controls = auto.get_run_tracks(project.pk, run.pk)
                change = {
                    key: controls['tracks'][0][key]
                    for key in ('clip_index', 'included', 'start_seconds', 'end_seconds')
                }
                change.update(start_seconds='.250', end_seconds='.750')
                revision = auto.create_track_revision(
                    project.pk, run.pk, run.revision, idempotency_key='generated-revision',
                    adjustments=[change], audio_levels={'gameplay': '.5', 'camera': 0},
                    render_authorized=True,
                )
                with patch.object(auto, 'OllamaService', side_effect=AssertionError('No AI for track revisions')):
                    self.assertTrue(run_next_job())
                    self.assertTrue(run_next_job())
                revision.refresh_from_db()
                self.assertEqual(revision.status, VideoRun.COMPLETED, revision.safe_error)
                revised_job = revision.phases.get(name='render').jobs.get()
                revised_output = root / revised_job.output_relative_path
                self.assertNotEqual(revised_output, output)
                revised_metadata = probe_media(revised_output)
                self.assertAlmostEqual(float(revised_metadata['duration_seconds']), .5, delta=.15)
                self.assertEqual(hashlib.sha256(output.read_bytes()).hexdigest(), prior_export_hash)
                self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), original_hash)
                speech.assert_called_once()
