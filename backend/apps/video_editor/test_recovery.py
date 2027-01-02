import hashlib
import json
import shutil
import subprocess
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import IntegrityError, close_old_connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone as django_timezone
from apps.core.owner_test_support import OwnerTestCase

from apps.assistant.services.ollama import OllamaChatResponse
from .models import AudioAnalysis, AudioCue, MediaAsset, Transcript, TranscriptSegment, VideoClip, VideoJob, VideoPairing, VideoProject
from .services.drafting import build_draft_chunks, draft_job
from .services.jobs import QueueConflict, enqueue_draft, enqueue_render
from .services.media import import_from_inbox, probe_media
from .services.pairing import suggest_facecam_pair
from .services.render import render_job


class RecoveryTests(OwnerTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.settings = override_settings(
            VIDEO_EDITOR_STORAGE_ROOT=self.root, VIDEO_EDITOR_INBOX=self.root / 'inbox',
        )
        self.settings.enable()
        self.addCleanup(self.settings.disable)
        self.project = VideoProject.objects.create(name='Synthetic recovery')
        self.game = self.asset('game.mp4', MediaAsset.GAMEPLAY)

    def asset(self, name, role):
        path = self.root / 'projects' / str(self.project.pk) / 'source' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())
        return MediaAsset.objects.create(
            project=self.project, role=role, original_filename=name,
            relative_path=path.relative_to(self.root).as_posix(),
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            duration_seconds=Decimal('900'), video_codec='h264', audio_codec='aac',
        )

    def clip(self, start=1, end=3, position=0):
        return VideoClip.objects.create(
            project=self.project, gameplay_asset=self.game,
            start_seconds=start, end_seconds=end, position=position,
        )

    def test_snapshot_survives_clip_pair_and_asset_edits(self):
        camera = self.asset('camera.mp4', MediaAsset.FACECAM)
        pair = VideoPairing.objects.create(
            gameplay_asset=self.game, facecam_asset=camera, sync_offset_ms=1234, confirmed=True,
        )
        clip = self.clip()
        job = enqueue_render(self.project)
        clip.delete()
        pair.sync_offset_ms = 9000
        pair.save()
        self.game.audio_codec = ''
        self.game.save(update_fields=['audio_codec'])
        calls = []

        def segment(ffmpeg, captured, facecam, offset, output):
            calls.append((captured.start_seconds, captured.end_seconds,
                          captured.gameplay_asset.audio_codec, facecam.pk, offset))
            output.write_bytes(b'segment')

        def concatenate(command):
            Path(command[-1]).write_bytes(b'final')

        with patch('apps.video_editor.services.render._ffmpeg_path', return_value='ffmpeg'), \
             patch('apps.video_editor.services.render._render_one_clip', side_effect=segment), \
             patch('apps.video_editor.services.render._run', side_effect=concatenate):
            render_job(job.pk)
        self.assertEqual(calls, [(Decimal('1'), Decimal('3'), 'aac', camera.pk, 1.234)])
        self.assertEqual(VideoJob.objects.get(pk=job.pk).status, VideoJob.COMPLETED)

    def test_snapshot_mutation_and_changed_source_fail_explicitly(self):
        self.clip()
        job = enqueue_render(self.project)
        job.render_snapshot['clips'][0]['end_seconds'] = '8'
        with self.assertRaises(ValidationError):
            job.save()
        VideoJob.objects.filter(pk=job.pk).update(render_snapshot=job.render_snapshot)
        with self.assertRaisesRegex(RuntimeError, 'checksum mismatch'):
            render_job(job.pk)

    def test_source_content_change_is_rejected(self):
        self.clip()
        job = enqueue_render(self.project)
        (self.root / self.game.relative_path).write_bytes(b'changed source')
        with self.assertRaisesRegex(RuntimeError, 'source content differs'):
            render_job(job.pk)

    def test_legacy_job_fails_without_reading_current_edit(self):
        self.clip()
        job = VideoJob.objects.create(project=self.project, job_type=VideoJob.RENDER)
        with self.assertRaisesRegex(RuntimeError, 'Legacy render'):
            render_job(job.pk)

    def test_unique_queue_conflicts_and_view_are_explicit(self):
        self.clip()
        enqueue_render(self.project)
        with self.assertRaises(QueueConflict):
            enqueue_render(self.project)
        enqueue_draft(self.game)
        with self.assertRaises(QueueConflict):
            enqueue_draft(self.game)
        VideoJob.objects.filter(job_type=VideoJob.RENDER).update(status=VideoJob.COMPLETED)
        with patch('apps.video_editor.views.enqueue_render', side_effect=QueueConflict('busy')):
            response = self.client.post(reverse('video_render_project', args=[self.project.pk]), follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'busy')

    def test_database_unique_error_is_translated(self):
        with patch('apps.video_editor.services.jobs.VideoJob.objects.create', side_effect=IntegrityError('race')):
            with self.assertRaises(QueueConflict):
                enqueue_draft(self.game)

    def test_autoapprove_rolls_back_when_another_render_is_active(self):
        transcript = Transcript.objects.create(asset=self.game, model_name='fake')
        TranscriptSegment.objects.create(
            transcript=transcript, start_seconds=1, end_seconds=2, text='synthetic speech',
        )
        VideoJob.objects.create(project=self.project, job_type=VideoJob.RENDER, status=VideoJob.RUNNING)
        job = enqueue_draft(self.game, auto_approve=True)
        VideoJob.objects.filter(pk=job.pk).update(
            status=VideoJob.RUNNING, worker_token='a' * 32, started_at=django_timezone.now(),
            lease_expires_at=django_timezone.now() + timedelta(minutes=5),
        )
        with patch('apps.video_editor.services.drafting.OllamaService') as service:
            service.return_value.get_model_capabilities.return_value = frozenset({'completion'})
            service.return_value.chat_messages.return_value = OllamaChatResponse(content=json.dumps({
                'suggestions': [{
                    'title': 'Synthetic', 'rationale': 'Test evidence.',
                    'start_seconds': 1, 'end_seconds': 2,
                }],
            }))
            with self.assertRaises(QueueConflict):
                draft_job(job.pk, worker_token='a' * 32)
        self.assertFalse(self.project.clips.exists())
        self.assertFalse(hasattr(job, 'draft'))

    def test_sparse_clip_positions_append_after_maximum(self):
        self.clip(position=8)
        response = self.client.post(reverse('video_add_clip', args=[self.project.pk]), {
            'gameplay_asset': self.game.pk, 'title': 'Next', 'start_seconds': '4', 'end_seconds': '5',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(list(self.project.clips.values_list('position', flat=True)), [8, 9])

    def test_cross_boundary_evidence_is_clipped_and_duplicated(self):
        transcript = Transcript.objects.create(asset=self.game, model_name='fake')
        TranscriptSegment.objects.create(
            transcript=transcript, start_seconds=299, end_seconds=601, text='spanning speech',
        )
        analysis = AudioAnalysis.objects.create(
            asset=self.game, loud_threshold_db=-12, quiet_threshold_db=-40, duration_seconds=900,
        )
        AudioCue.objects.create(analysis=analysis, kind=AudioCue.LOUD, start_seconds=299, end_seconds=301)
        chunks, _, _, _ = build_draft_chunks(self.project, self.game)
        payloads = [json.loads(chunk.content) for chunk in chunks]
        self.assertEqual(len(payloads), 3)
        tracks = [payload['tracks'][0] for payload in payloads]
        self.assertEqual(
            [(t['transcript'][0]['start_seconds'], t['transcript'][0]['end_seconds']) for t in tracks],
            [('299.000', '300'), ('300', '600'), ('600', '601.000')],
        )
        self.assertEqual([len(t['audio_cues']) for t in tracks], [1, 1, 0])
        self.assertEqual(tracks[1]['audio_cues'][0]['start_seconds'], '300')

    def test_embedded_timestamp_offset_is_untrusted_and_adjustable(self):
        self.game.recording_created_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.game.save(update_fields=['recording_created_at'])
        camera = self.asset('cam.mp4', MediaAsset.FACECAM)
        camera.recording_created_at = self.game.recording_created_at + timedelta(seconds=2, milliseconds=500)
        camera.save(update_fields=['recording_created_at'])
        suggestion = suggest_facecam_pair(self.game)
        self.assertEqual(suggestion['sync_offset_ms'], 2500)
        response = self.client.get(reverse('video_project_detail', args=[self.project.pk]))
        self.assertContains(response, 'Offset suggestion: 2500 ms')
        self.assertContains(response, 'Metadata')
        camera.recording_created_at += timedelta(days=2)
        camera.save(update_fields=['recording_created_at'])
        self.assertEqual(suggest_facecam_pair(self.game)['sync_offset_ms'], 0)

    def test_simultaneous_import_loser_cannot_delete_winner(self):
        inbox = self.root / 'inbox'
        inbox.mkdir()
        source = inbox / 'race.mp4'
        source.write_bytes(b'original')
        metadata = {'duration_seconds': Decimal('2'), 'video_codec': 'h264'}
        calls = []

        def probe(path):
            calls.append(path)
            if len(calls) == 1:
                import_from_inbox(self.project, source.name, MediaAsset.GAMEPLAY)
            return metadata

        with patch('apps.video_editor.services.media.probe_media', side_effect=probe):
            with self.assertRaises(ValidationError):
                import_from_inbox(self.project, source.name, MediaAsset.GAMEPLAY)
        imported = self.project.assets.get(original_filename=source.name)
        self.assertEqual((self.root / imported.relative_path).read_bytes(), b'original')
        self.assertEqual(source.read_bytes(), b'original')
        self.assertEqual(list((self.root / imported.relative_path).parent.glob('.video-import-*')), [])


class ConcurrentQueueTests(TransactionTestCase):
    def test_two_sqlite_render_requests_do_not_create_two_active_jobs(self):
        project = VideoProject.objects.create(name='Concurrent synthetic queue')
        asset = MediaAsset.objects.create(
            project=project, role=MediaAsset.GAMEPLAY, original_filename='synthetic.mp4',
            relative_path='synthetic.mp4', sha256='a' * 64,
            duration_seconds=10, video_codec='h264',
        )
        VideoClip.objects.create(project=project, gameplay_asset=asset, start_seconds=1, end_seconds=2)
        barrier = threading.Barrier(2)
        outcomes = []

        def enqueue():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                enqueue_render(project)
                outcomes.append('queued')
            except QueueConflict:
                outcomes.append('conflict')
            except Exception as exc:
                outcomes.append(f'unexpected: {exc}')
            finally:
                close_old_connections()

        threads = [threading.Thread(target=enqueue) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(len(outcomes), 2)
        self.assertTrue(all(result in ('queued', 'conflict') for result in outcomes), outcomes)
        self.assertLessEqual(outcomes.count('queued'), 1)
        if outcomes.count('queued') == 0:
            enqueue_render(project)  # SQLite can reject both contenders; a retry must succeed.
        self.assertEqual(VideoJob.objects.filter(project=project, status=VideoJob.QUEUED).count(), 1)


@skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg/FFprobe are unavailable')
class RealSyntheticRenderTests(TestCase):
    def test_generated_video_renders_and_decodes_without_changing_original(self):
        with tempfile.TemporaryDirectory(prefix="video-'synthetic-") as directory:
            root = Path(directory)
            inbox = root / 'inbox'
            inbox.mkdir()
            source = inbox / 'generated.mp4'
            subprocess.run([
                shutil.which('ffmpeg'), '-hide_banner', '-loglevel', 'error', '-y',
                '-f', 'lavfi', '-i', 'color=c=blue:s=64x64:r=10:d=1',
                '-f', 'lavfi', '-i', 'sine=frequency=440:duration=1',
                '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac',
                '-metadata', 'creation_time=2026-01-01T00:00:00Z', '-shortest', str(source),
            ], check=True, capture_output=True, timeout=60)
            original_hash = hashlib.sha256(source.read_bytes()).hexdigest()
            with override_settings(VIDEO_EDITOR_STORAGE_ROOT=root, VIDEO_EDITOR_INBOX=inbox):
                project = VideoProject.objects.create(name='Generated render')
                asset = import_from_inbox(project, source.name, MediaAsset.GAMEPLAY)
                self.assertEqual(asset.recording_created_at, datetime(2026, 1, 1, tzinfo=timezone.utc))
                VideoClip.objects.create(
                    project=project, gameplay_asset=asset,
                    start_seconds=Decimal('0.1'), end_seconds=Decimal('0.8'),
                )
                job = enqueue_render(project)
                render_job(job.pk)
                job.refresh_from_db()
                output = root / job.output_relative_path
                metadata = probe_media(output)
                self.assertEqual(job.status, VideoJob.COMPLETED)
                self.assertGreater(metadata['duration_seconds'], 0)
                self.assertTrue(metadata['video_codec'])
                self.assertTrue(metadata['audio_codec'])
                subprocess.run([
                    shutil.which('ffmpeg'), '-v', 'error', '-i', str(output),
                    '-f', 'null', '-',
                ], check=True, capture_output=True, timeout=60)
                self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), original_hash)
                self.assertEqual(hashlib.sha256((root / asset.relative_path).read_bytes()).hexdigest(), original_hash)
