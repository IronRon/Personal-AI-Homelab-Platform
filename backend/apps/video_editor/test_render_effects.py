import hashlib
import math
import shutil
import struct
import subprocess
import tempfile
from decimal import Decimal
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.test import TestCase, override_settings

from .models import MediaAsset, VideoClip, VideoJob, VideoPairing, VideoProject
from .services.jobs import enqueue_render
from .services.media import probe_media
from .services.render import render_job


PRESETS = {
    'intro': 'arcade',
    'outro': 'arcade',
    'bumper_seconds': 1,
    'transition': 'fade_black',
    'effect': 'vivid',
}


@skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg/FFprobe are unavailable')
class RenderEffectsFFmpegTests(TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.override = override_settings(
            VIDEO_EDITOR_STORAGE_ROOT=self.root,
            VIDEO_EDITOR_INBOX=self.root / 'inbox',
        )
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.project = VideoProject.objects.create(name='Synthetic effects project')
        self.source_dir = self.root / 'projects' / str(self.project.pk) / 'source'
        self.source_dir.mkdir(parents=True)

    def make_asset(self, name, color, duration, audio_frequency=None, role=MediaAsset.GAMEPLAY):
        path = self.source_dir / name
        command = [
            shutil.which('ffmpeg'), '-hide_banner', '-loglevel', 'error', '-y',
            '-f', 'lavfi', '-i', f'color=c={color}:s=160x90:r=30:d={duration}',
        ]
        if audio_frequency is not None:
            command += [
                '-f', 'lavfi', '-i',
                f'sine=frequency={audio_frequency}:sample_rate=48000:duration={duration}',
                '-map', '0:v:0', '-map', '1:a:0',
            ]
        else:
            command += ['-map', '0:v:0']
        command += [
            '-t', str(duration), '-c:v', 'libx264', '-preset', 'ultrafast',
            '-crf', '18', '-pix_fmt', 'yuv420p',
        ]
        if audio_frequency is not None:
            command += ['-c:a', 'aac']
        command.append(str(path))
        subprocess.run(command, check=True, capture_output=True, timeout=60)

        metadata = probe_media(path)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        asset = MediaAsset.objects.create(
            project=self.project,
            role=role,
            original_filename=name,
            relative_path=path.relative_to(self.root).as_posix(),
            file_size_bytes=path.stat().st_size,
            sha256=digest,
            **metadata,
        )
        return asset, digest

    def add_clip(self, asset, start, end, position=0):
        return VideoClip.objects.create(
            project=self.project,
            gameplay_asset=asset,
            start_seconds=Decimal(str(start)),
            end_seconds=Decimal(str(end)),
            position=position,
        )

    @staticmethod
    def pixel_at(path, time, x=960, y=540):
        result = subprocess.run([
            shutil.which('ffmpeg'), '-v', 'error', '-ss', str(time), '-i', str(path),
            '-frames:v', '1', '-vf', f'crop=1:1:{x}:{y},format=rgb24', '-f', 'rawvideo', '-',
        ], check=True, capture_output=True, timeout=60)
        if len(result.stdout) != 3:
            raise AssertionError('Could not decode the requested synthetic frame')
        return tuple(result.stdout)

    @staticmethod
    def audio_samples(path):
        result = subprocess.run([
            shutil.which('ffmpeg'), '-v', 'error', '-i', str(path), '-map', '0:a:0',
            '-vn', '-ac', '1', '-ar', '8000', '-f', 'f32le', '-',
        ], check=True, capture_output=True, timeout=60)
        usable_bytes = len(result.stdout) - len(result.stdout) % 4
        return struct.unpack(f'<{usable_bytes // 4}f', result.stdout[:usable_bytes])

    @staticmethod
    def rms(samples, start, end):
        first = max(0, int(start * 8000))
        last = min(len(samples), int(end * 8000))
        window = samples[first:last]
        if not window:
            raise AssertionError('Requested audio measurement window is empty')
        return math.sqrt(sum(sample * sample for sample in window) / len(window))

    def test_vivid_effect_is_independently_visible_against_default_render(self):
        asset, source_digest = self.make_asset('muted-color.mp4', '0x5080a0', 1.5)
        self.add_clip(asset, 0, 1)

        default_job = enqueue_render(self.project)
        render_job(default_job.pk)
        default_path = self.root / VideoJob.objects.get(pk=default_job.pk).output_relative_path

        vivid_job = enqueue_render(self.project, options={**PRESETS, 'intro': 'none', 'outro': 'none',
                                                         'transition': 'none'})
        render_job(vivid_job.pk)
        vivid_path = self.root / VideoJob.objects.get(pk=vivid_job.pk).output_relative_path

        baseline_pixel = self.pixel_at(default_path, 0.5)
        vivid_pixel = self.pixel_at(vivid_path, 0.5)
        self.assertGreater(sum(abs(a - b) for a, b in zip(baseline_pixel, vivid_pixel)), 10)
        self.assertEqual(hashlib.sha256((self.root / asset.relative_path).read_bytes()).hexdigest(),
                         source_digest)

    def test_bumpers_are_silent_and_clip_audio_is_continuous_across_edits(self):
        asset, source_digest = self.make_asset('continuous-tone.mp4', '0x5080a0', 3, 440)
        self.add_clip(asset, 0, 1, position=0)
        self.add_clip(asset, 2, 3, position=1)
        job = enqueue_render(self.project, options=PRESETS)
        render_job(job.pk)
        output = self.root / VideoJob.objects.get(pk=job.pk).output_relative_path
        samples = self.audio_samples(output)

        self.assertLess(self.rms(samples, 0.2, 0.8), 0.005)
        self.assertLess(self.rms(samples, 3.2, 3.8), 0.005)
        for start, end in ((1.2, 1.4), (1.9, 1.98), (2.02, 2.1), (2.6, 2.8)):
            with self.subTest(window=(start, end)):
                self.assertGreater(self.rms(samples, start, end), 0.04)
        before_join = self.rms(samples, 1.9, 1.98)
        after_join = self.rms(samples, 2.02, 2.1)
        self.assertLess(abs(before_join - after_join), 0.025)
        self.assertEqual(hashlib.sha256((self.root / asset.relative_path).read_bytes()).hexdigest(),
                         source_digest)

    def test_facecam_effect_and_fade_keep_source_timing_and_silence(self):
        gameplay, game_digest = self.make_asset('gameplay.mp4', '0x305070', 1.5)
        camera, camera_digest = self.make_asset(
            'facecam.mp4', 'white', 1.5, audio_frequency=880, role=MediaAsset.FACECAM,
        )
        VideoPairing.objects.create(
            gameplay_asset=gameplay, facecam_asset=camera, sync_offset_ms=500, confirmed=True,
        )
        self.add_clip(gameplay, 0, 1)
        job = enqueue_render(self.project, options={
            'intro': 'none', 'outro': 'none', 'bumper_seconds': 1,
            'transition': 'fade_black', 'effect': 'vivid',
        })
        render_job(job.pk)
        output = self.root / VideoJob.objects.get(pk=job.pk).output_relative_path

        start_pixel = self.pixel_at(output, 0.03, x=1000, y=500)
        middle_pixel = self.pixel_at(output, 0.5, x=1000, y=500)
        self.assertGreater(sum(middle_pixel), sum(start_pixel) + 35)
        before_camera = self.pixel_at(output, 0.4, x=1600, y=850)
        after_camera = self.pixel_at(output, 0.7, x=1600, y=850)
        self.assertGreater(sum(after_camera), sum(before_camera) + 100)

        samples = self.audio_samples(output)
        self.assertLess(self.rms(samples, 0.1, 0.9), 0.002)
        self.assertEqual(hashlib.sha256((self.root / gameplay.relative_path).read_bytes()).hexdigest(),
                         game_digest)
        self.assertEqual(hashlib.sha256((self.root / camera.relative_path).read_bytes()).hexdigest(),
                         camera_digest)

    def test_concat_failure_preserves_previous_output_and_cleans_staging(self):
        asset, _ = self.make_asset('failure-source.mp4', '0x5080a0', 1.5)
        self.add_clip(asset, 0, 1)
        job = enqueue_render(self.project)
        output = self.root / 'projects' / str(self.project.pk) / 'renders' / f'highlights-{job.pk}.mp4'
        output.parent.mkdir(parents=True)
        original_output = b'previous complete render'
        output.write_bytes(original_output)

        from .services import render as render_service
        actual_run = render_service._run

        def fail_final_concat(command, timeout=render_service.MAX_RENDER_COMMAND_SECONDS):
            if '-f' in command and command[command.index('-f') + 1] == 'concat':
                raise RuntimeError('synthetic final concat failure')
            return actual_run(command, timeout=timeout)

        with patch('apps.video_editor.services.render._run', side_effect=fail_final_concat):
            with self.assertRaisesRegex(RuntimeError, 'synthetic final concat failure'):
                render_job(job.pk)

        self.assertEqual(output.read_bytes(), original_output)
        self.assertFalse(any(path.name.startswith('video-render-')
                             for path in output.parent.iterdir()))
        self.assertEqual(VideoJob.objects.get(pk=job.pk).status, VideoJob.QUEUED)
