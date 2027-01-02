import hashlib
import json
import shutil
import subprocess
import tempfile
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from apps.core.owner_test_support import OwnerTestCase

from apps.assistant.services.ollama import OllamaChatResponse
from .models import MediaAsset, Transcript, TranscriptSegment, VideoClip, VideoJob, VideoProject
from .services.drafting import draft_job
from .services.jobs import enqueue_draft, enqueue_render
from .services.media import import_from_inbox, probe_media
from .services.render import _render_one_clip, render_job
from .services.render_options import DEFAULT_RENDER_OPTIONS, validate_render_options
from .services.render_snapshot import load_render_snapshot, snapshot_hash


OPTIONS = {
    'intro': 'arcade', 'outro': 'arcade', 'bumper_seconds': 1,
    'transition': 'fade_black', 'effect': 'vivid',
}


class RenderPresetTests(OwnerTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.override = override_settings(
            VIDEO_EDITOR_STORAGE_ROOT=self.root, VIDEO_EDITOR_INBOX=self.root / 'inbox',
        )
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.project = VideoProject.objects.create(name='Synthetic preset project')
        path = self.root / 'synthetic.mp4'
        path.write_bytes(b'synthetic media')
        self.asset = MediaAsset.objects.create(
            project=self.project, role=MediaAsset.GAMEPLAY, original_filename=path.name,
            relative_path=path.name, sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            video_codec='h264', audio_codec='aac', duration_seconds=10,
        )
        self.clip = VideoClip.objects.create(
            project=self.project, gameplay_asset=self.asset, start_seconds=1, end_seconds=2,
        )

    def test_strict_options_reject_extra_unknown_and_unbounded_values(self):
        invalid = [
            dict(OPTIONS, effect='eq=bad;movie=other'),
            dict(OPTIONS, bumper_seconds=4),
            dict(OPTIONS, bumper_seconds=True),
            dict(OPTIONS, intro='arbitrary'),
            dict(OPTIONS, filter='injected'),
            {'intro': 'arcade'},
        ]
        for item in invalid:
            with self.subTest(item=item), self.assertRaises(ValueError):
                validate_render_options(item)
            with self.subTest(queue=item), self.assertRaises(ValueError):
                enqueue_render(self.project, options=item)
        self.assertFalse(VideoJob.objects.exists())

    def test_manual_ui_persists_selected_options_in_immutable_snapshot(self):
        detail = self.client.get(reverse('video_project_detail', args=[self.project.pk]))
        self.assertContains(detail, 'Optional FFmpeg presets')
        response = self.client.post(reverse('video_render_project', args=[self.project.pk]), OPTIONS)
        self.assertEqual(response.status_code, 302)
        job = VideoJob.objects.get(job_type=VideoJob.RENDER)
        self.assertEqual(job.render_snapshot['options'], OPTIONS)
        job.render_snapshot['options']['effect'] = 'none'
        with self.assertRaises(ValidationError):
            job.save()

    def test_ui_rejects_bad_options_and_short_fade_clip(self):
        response = self.client.post(reverse('video_render_project', args=[self.project.pk]), {
            **OPTIONS, 'effect': 'movie=evil',
        }, follow=True)
        self.assertContains(response, 'Choose valid render options')
        self.assertFalse(VideoJob.objects.exists())
        self.clip.end_seconds = Decimal('1.2')
        self.clip.save(update_fields=['end_seconds'])
        response = self.client.post(reverse('video_render_project', args=[self.project.pk]), OPTIONS, follow=True)
        self.assertContains(response, 'at least 0.5 seconds')
        self.assertFalse(VideoJob.objects.exists())

    def test_default_and_v1_snapshot_keep_original_render_command(self):
        job = enqueue_render(self.project)
        self.assertEqual(job.render_snapshot['options'], DEFAULT_RENDER_OPTIONS)
        clip = VideoClip.objects.select_related('gameplay_asset').get(pk=self.clip.pk)
        with patch('apps.video_editor.services.render._run') as run:
            _render_one_clip('ffmpeg', clip, None, 0, self.root / 'one.mp4')
            _render_one_clip('ffmpeg', clip, None, 0, self.root / 'one.mp4',
                             options=DEFAULT_RENDER_OPTIONS)
        self.assertEqual(run.call_args_list[0], run.call_args_list[1])

        old_snapshot = dict(job.render_snapshot)
        old_snapshot.pop('options')
        old_snapshot['version'] = 1
        VideoJob.objects.filter(pk=job.pk).update(
            render_snapshot=old_snapshot, render_snapshot_hash=snapshot_hash(old_snapshot),
        )
        job.refresh_from_db()
        clips, options = load_render_snapshot(job)
        self.assertEqual(len(clips), 1)
        self.assertEqual(options, DEFAULT_RENDER_OPTIONS)

    def test_draft_autoapproval_carries_options_to_render_snapshot(self):
        transcript = Transcript.objects.create(asset=self.asset, model_name='fake')
        TranscriptSegment.objects.create(
            transcript=transcript, start_seconds=1, end_seconds=2, text='synthetic evidence',
        )
        job = enqueue_draft(self.asset, auto_approve=True, render_options=OPTIONS)
        job.draft_render_options = dict(OPTIONS, effect='none')
        with self.assertRaises(ValidationError):
            job.save()
        job.refresh_from_db()
        VideoJob.objects.filter(pk=job.pk).update(
            status=VideoJob.RUNNING, worker_token='a' * 32, started_at=timezone.now(),
            lease_expires_at=timezone.now() + timedelta(minutes=5),
        )
        with patch('apps.video_editor.services.drafting.OllamaService') as service:
            service.return_value.get_model_capabilities.return_value = frozenset({'completion'})
            service.return_value.chat_messages.return_value = OllamaChatResponse(content=json.dumps({
                'suggestions': [{
                    'title': 'Synthetic', 'rationale': 'Synthetic evidence.',
                    'start_seconds': 2, 'end_seconds': 3,
                }],
            }))
            draft_job(job.pk, worker_token='a' * 32)
        render = VideoJob.objects.get(job_type=VideoJob.RENDER)
        self.assertEqual(render.render_snapshot['options'], OPTIONS)


@skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg/FFprobe are unavailable')
class RenderPresetFFmpegTests(TestCase):
    @staticmethod
    def pixel_at(path, time):
        result = subprocess.run([
            shutil.which('ffmpeg'), '-v', 'error', '-ss', str(time), '-i', str(path),
            '-frames:v', '1', '-vf', 'scale=1:1,format=rgb24', '-f', 'rawvideo', '-',
        ], check=True, capture_output=True, timeout=60)
        if len(result.stdout) != 3:
            raise AssertionError('Could not decode the requested synthetic frame')
        return tuple(result.stdout)

    def test_real_render_with_optional_cards_effect_and_fades(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inbox = root / 'inbox'
            inbox.mkdir()
            source = inbox / 'synthetic.mp4'
            subprocess.run([
                shutil.which('ffmpeg'), '-hide_banner', '-loglevel', 'error', '-y',
                '-f', 'lavfi', '-i', 'color=c=0x5080a0:s=64x64:r=30:d=2',
                '-f', 'lavfi', '-i', 'sine=frequency=440:duration=2',
                '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac',
                '-shortest', str(source),
            ], check=True, capture_output=True, timeout=60)
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            with override_settings(VIDEO_EDITOR_STORAGE_ROOT=root, VIDEO_EDITOR_INBOX=inbox):
                project = VideoProject.objects.create(name='Generated preset render')
                asset = import_from_inbox(project, source.name, MediaAsset.GAMEPLAY)
                VideoClip.objects.create(
                    project=project, gameplay_asset=asset,
                    start_seconds=Decimal('0'), end_seconds=Decimal('1'),
                )
                default = enqueue_render(project)
                render_job(default.pk)
                default.refresh_from_db()
                default_path = root / default.output_relative_path
                styled = enqueue_render(project, options=OPTIONS)
                render_job(styled.pk)
                styled.refresh_from_db()
                styled_path = root / styled.output_relative_path
                self.assertEqual(styled.status, VideoJob.COMPLETED)
                self.assertEqual(styled.render_snapshot['options'], OPTIONS)
                default_meta, styled_meta = probe_media(default_path), probe_media(styled_path)
                self.assertTrue(styled_meta['video_codec'] and styled_meta['audio_codec'])
                self.assertAlmostEqual(
                    float(styled_meta['duration_seconds'] - default_meta['duration_seconds']),
                    2.0, delta=0.25,
                )
                self.assertNotEqual(self.pixel_at(styled_path, 0.5), self.pixel_at(styled_path, 2.5))
                self.assertLess(sum(self.pixel_at(styled_path, 1.08)), sum(self.pixel_at(styled_path, 1.4)))
                self.assertNotEqual(self.pixel_at(default_path, 0.4), self.pixel_at(styled_path, 1.4))
                subprocess.run([
                    shutil.which('ffmpeg'), '-v', 'error', '-i', str(styled_path),
                    '-f', 'null', '-',
                ], check=True, capture_output=True, timeout=60)
                self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), digest)
                self.assertEqual(hashlib.sha256((root / asset.relative_path).read_bytes()).hexdigest(), digest)
