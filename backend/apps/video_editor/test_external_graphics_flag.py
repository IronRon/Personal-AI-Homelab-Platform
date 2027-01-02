"""Default-off external graphics: synthetic DB and fixtures only."""
import hashlib
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase, override_settings
from django.urls import reverse

from apps.core.owner_test_support import OwnerTransactionTestCase
from .models import MediaAsset, VideoClip, VideoJob, VideoProject
from .services import graphics, jobs, render
from .services.render_options import ExternalGraphicsDisabled, GRAPHICS_DISABLED_MESSAGE


class DefaultGraphicsSettingTests(SimpleTestCase):
    def test_graphics_are_disabled_in_default_settings(self):
        self.assertIs(settings.VIDEO_EDITOR_EXTERNAL_GRAPHICS_ENABLED, False)


@override_settings(VIDEO_EDITOR_EXTERNAL_GRAPHICS_ENABLED=False)
class ExternalGraphicsFlagTests(OwnerTransactionTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='video-graphics-flag-')
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        override = override_settings(
            VIDEO_EDITOR_STORAGE_ROOT=root, VIDEO_EDITOR_INBOX=root / 'inbox',
            DIAGNOSTICS_DIR=root / 'diagnostics',
        )
        override.enable()
        self.addCleanup(override.disable)
        self.root = root
        self.project = VideoProject.objects.create(name='Synthetic')
        source = root / 'projects' / str(self.project.pk) / 'source' / 'source.mp4'
        source.parent.mkdir(parents=True)
        source.write_bytes(b'synthetic media')
        self.asset = MediaAsset.objects.create(
            project=self.project, role=MediaAsset.GAMEPLAY,
            original_filename='source.mp4', relative_path=source.relative_to(root).as_posix(),
            sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
            duration_seconds=10, video_codec='h264', audio_codec='aac',
        )
        VideoClip.objects.create(project=self.project, gameplay_asset=self.asset, start_seconds=0, end_seconds=2)
        self.options = {
            'intro': {'preset_id': 'remotion.pulse', 'duration_seconds': 1},
            'outro': None,
        }

    def test_enqueue_rejects_both_slots_without_a_job_or_revision(self):
        revision = self.project.workflow_revision
        for options in (self.options, {
            'intro': None, 'outro': {'preset_id': 'hyperframes.arcade', 'duration_seconds': 2},
        }):
            with self.subTest(options=options):
                with self.assertRaisesMessage(ExternalGraphicsDisabled, GRAPHICS_DISABLED_MESSAGE):
                    jobs.enqueue_render(self.project, graphics=options)
                with self.assertRaisesMessage(ExternalGraphicsDisabled, GRAPHICS_DISABLED_MESSAGE):
                    jobs.enqueue_draft(self.asset, graphics_options=options)
        self.project.refresh_from_db()
        self.assertEqual(self.project.workflow_revision, revision)
        self.assertFalse(VideoJob.objects.exists())

    def test_desktop_and_api_show_explicit_error_no_enqueue(self):
        desktop = reverse('video_render_project', args=[self.project.pk])
        payload = {'intro': 'none', 'outro': 'none', 'intro_graphic': 'remotion.pulse'}
        response = self.client.post(desktop, payload, follow=True)
        self.assertContains(response, GRAPHICS_DISABLED_MESSAGE)
        response = self.client.post(
            f'/api/v1/video/projects/{self.project.pk}/render/', payload, content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error']['code'], 'external_graphics_disabled')
        self.assertEqual(response.json()['error']['message'], GRAPHICS_DISABLED_MESSAGE)
        response = self.client.post(
            f'/api/v1/video/projects/{self.project.pk}/drafts/',
            {**payload, 'gameplay_asset': self.asset.pk}, content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error']['code'], 'external_graphics_disabled')
        with patch('apps.video_editor.views.build_draft_chunks') as chunks:
            response = self.client.post(
                reverse('video_generate_ollama_draft', args=[self.project.pk]),
                {**payload, 'gameplay_asset': self.asset.pk},
            )
        self.assertContains(response, GRAPHICS_DISABLED_MESSAGE)
        chunks.assert_not_called()
        self.assertFalse(VideoJob.objects.exists())

    def test_direct_entrypoints_and_private_launch_never_start_process(self):
        with patch('subprocess.run') as run, patch('subprocess.Popen') as popen, \
             patch.object(render, 'mark_shutdown_pending') as marker:
            with self.assertRaises(ExternalGraphicsDisabled):
                graphics.render_graphic(preset_id='remotion.pulse', slot='intro',
                                        duration_seconds=1, output_path=self.root / 'out.mp4')
            with self.assertRaises(ExternalGraphicsDisabled):
                graphics._run(['node'], 'Remotion', self.root, {})
            with self.assertRaises(ExternalGraphicsDisabled):
                render._render_graphic(preset_id='remotion.pulse', slot='intro',
                                       duration_seconds=1, output_path=self.root / 'out.mp4')
        run.assert_not_called()
        popen.assert_not_called()
        marker.assert_not_called()

    def test_stale_queued_render_fails_safely_before_any_ffmpeg_or_graphics(self):
        with override_settings(VIDEO_EDITOR_EXTERNAL_GRAPHICS_ENABLED=True):
            job = jobs.enqueue_render(self.project, graphics=self.options)
        with patch('subprocess.Popen') as popen, patch('subprocess.run') as run, \
             patch.object(render, '_ffmpeg_path') as ffmpeg, \
             patch.object(graphics, 'render_graphic') as graphic:
            self.assertTrue(jobs.run_next_job())
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.FAILED)
        self.assertEqual(job.error_message, GRAPHICS_DISABLED_MESSAGE)
        self.assertFalse(job.output_relative_path)
        popen.assert_not_called()
        run.assert_not_called()
        ffmpeg.assert_not_called()
        graphic.assert_not_called()
        response = self.client.get(f'/api/v1/video/projects/{self.project.pk}/jobs/{job.pk}/')
        self.assertEqual(response.json()['data']['error_code'], 'external_graphics_disabled')
        self.assertContains(self.client.get(reverse('video_project_detail', args=[self.project.pk])),
                            GRAPHICS_DISABLED_MESSAGE)

    def test_stale_draft_rejected_before_provider_or_evidence(self):
        with override_settings(VIDEO_EDITOR_EXTERNAL_GRAPHICS_ENABLED=True):
            job = jobs.enqueue_draft(self.asset, graphics_options=self.options)
        with patch('apps.video_editor.services.drafting.OllamaService') as provider, \
             patch('apps.video_editor.services.drafting.build_draft_chunks') as chunks:
            self.assertTrue(jobs.run_next_job())
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.FAILED)
        self.assertEqual(job.error_message, GRAPHICS_DISABLED_MESSAGE)
        provider.assert_not_called()
        chunks.assert_not_called()

    def test_ffmpeg_only_queue_and_guided_defaults_are_unaffected(self):
        job = jobs.enqueue_render(self.project, graphics=None)
        self.assertEqual(job.status, VideoJob.QUEUED)
        from .services.render_snapshot import load_render_snapshot_with_graphics
        self.assertIsNone(load_render_snapshot_with_graphics(job)[2]['intro'])
        from .services.automated_run import create_automated_run
        run = create_automated_run(
            self.project.pk, ['source.mp4'], idempotency_key='guided-default',
            create_authorized=True,
        )
        self.assertTrue(run.auto_authorized)

    def test_opt_in_retains_legacy_enqueue_without_certifying_shutdown(self):
        with override_settings(VIDEO_EDITOR_EXTERNAL_GRAPHICS_ENABLED=True):
            job = jobs.enqueue_render(self.project, graphics=self.options)
        self.assertEqual(job.render_snapshot['graphics']['intro']['preset_id'], 'remotion.pulse')
