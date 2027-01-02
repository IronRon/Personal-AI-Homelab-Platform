import base64
import json
import tempfile
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from apps.core.owner_test_support import OwnerTestCase

from apps.assistant.services.ollama import OllamaChatResponse
from .models import (
    AudioAnalysis, AudioCue, MediaAsset, Transcript, TranscriptSegment,
    VideoClip, VideoDraft, VideoFrame, VideoJob, VideoPairing, VideoProject,
)
from .services.drafting import build_draft_chunks
from .services.jobs import enqueue_draft, enqueue_render, run_next_job
from .services.pairing import effective_pairing, suggest_facecam_pair
from .services.render import render_job


class VideoPairingWorkflowTests(OwnerTestCase):
    def setUp(self):
        self.project = VideoProject.objects.create(name='Pair project', facecam_sync_offset_ms=1200)

    def asset(self, role, name, duration='60'):
        return MediaAsset.objects.create(
            project=self.project, role=role, original_filename=name,
            relative_path=f'projects/{self.project.pk}/{name}', sha256='a' * 64,
            duration_seconds=Decimal(duration), video_codec='h264', audio_codec='aac',
        )

    def test_pair_suggestion_uses_filename_and_duration_not_import_time(self):
        gameplay = self.asset(MediaAsset.GAMEPLAY, 'session-07-gameplay.mp4')
        camera = self.asset(MediaAsset.FACECAM, 'session-07-facecam.mp4')
        self.asset(MediaAsset.FACECAM, 'unrelated-camera.mp4', '31')

        suggestion = suggest_facecam_pair(gameplay)

        self.assertEqual(suggestion['facecam_asset'], camera)
        self.assertEqual(suggestion['confidence'], VideoPairing.HIGH)
        self.assertEqual(suggestion['sync_offset_ms'], 0)
        self.assertIn('sync still needs verification', suggestion['rationale'])

    def test_user_saved_pair_and_offset_drive_effective_pairing(self):
        gameplay = self.asset(MediaAsset.GAMEPLAY, 'gameplay.mp4')
        camera = self.asset(MediaAsset.FACECAM, 'camera.mp4')
        response = self.client.post(
            reverse('video_update_gameplay_pairing', args=[self.project.pk, gameplay.pk]),
            {'facecam_asset': camera.pk, 'sync_offset_ms': '-1750'},
        )

        self.assertEqual(response.status_code, 302)
        pairing = VideoPairing.objects.get(gameplay_asset=gameplay)
        self.assertTrue(pairing.confirmed)
        detail = self.client.get(reverse('video_project_detail', args=[self.project.pk]))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, 'Saved user-confirmed pairing')
        result = effective_pairing(gameplay)
        self.assertEqual(result.facecam, camera)
        self.assertEqual(result.offset_ms, -1750)
        self.assertTrue(result.explicit)

    def test_legacy_projects_keep_global_facecam_and_offset(self):
        gameplay = self.asset(MediaAsset.GAMEPLAY, 'gameplay.mp4')
        camera = self.asset(MediaAsset.FACECAM, 'legacy-camera.mp4')

        result = effective_pairing(gameplay)

        self.assertEqual(result.facecam, camera)
        self.assertEqual(result.offset_ms, 1200)
        self.assertFalse(result.explicit)

    def test_pairing_view_rejects_cross_project_assets(self):
        gameplay = self.asset(MediaAsset.GAMEPLAY, 'gameplay.mp4')
        other = VideoProject.objects.create(name='Other')
        camera = MediaAsset.objects.create(
            project=other, role=MediaAsset.FACECAM, original_filename='other.mp4',
            relative_path='other.mp4', sha256='b' * 64,
        )

        self.client.post(
            reverse('video_update_gameplay_pairing', args=[self.project.pk, gameplay.pk]),
            {'facecam_asset': camera.pk, 'sync_offset_ms': 0},
        )

        self.assertFalse(VideoPairing.objects.exists())

    def test_batch_import_copies_selected_files_without_modifying_inbox(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / 'video'
            inbox = root / 'inbox'
            inbox.mkdir(parents=True)
            originals = {}
            for name in ('one.mp4', 'two.mp4'):
                data = f'synthetic-{name}'.encode()
                (inbox / name).write_bytes(data)
                originals[name] = data
            with override_settings(VIDEO_EDITOR_STORAGE_ROOT=root, VIDEO_EDITOR_INBOX=inbox):
                with patch('apps.video_editor.services.media.probe_media', return_value={
                    'duration_seconds': Decimal('12'),
                    'width': 64, 'height': 64, 'frame_rate': '30/1',
                    'video_codec': 'h264', 'audio_codec': 'aac',
                }):
                    response = self.client.post(
                        reverse('video_import_asset', args=[self.project.pk]),
                        {'inbox_filenames': ['one.mp4', 'two.mp4'], 'role': MediaAsset.GAMEPLAY},
                        follow=True,
                    )

            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.project.assets.filter(role=MediaAsset.GAMEPLAY).count(), 2)
            for name, data in originals.items():
                self.assertEqual((inbox / name).read_bytes(), data)
                asset = self.project.assets.get(original_filename=name)
                self.assertEqual((root / asset.relative_path).read_bytes(), data)


class EditableClipWorkflowTests(OwnerTestCase):
    def setUp(self):
        self.project = VideoProject.objects.create(name='Editable clips')
        self.gameplay = MediaAsset.objects.create(
            project=self.project, role=MediaAsset.GAMEPLAY, original_filename='play.mp4',
            relative_path='play.mp4', sha256='c' * 64,
            duration_seconds=Decimal('120'), video_codec='h264',
        )

    def test_manual_clips_can_be_edited_and_reordered(self):
        first = VideoClip.objects.create(
            project=self.project, gameplay_asset=self.gameplay, title='First',
            start_seconds=1, end_seconds=5, position=0,
        )
        second = VideoClip.objects.create(
            project=self.project, gameplay_asset=self.gameplay, title='Second',
            start_seconds=10, end_seconds=15, position=1,
        )

        edit_response = self.client.post(
            reverse('video_edit_clip', args=[self.project.pk, first.pk]),
            {'gameplay_asset': self.gameplay.pk, 'title': 'Changed',
             'start_seconds': '2.5', 'end_seconds': '7'},
        )
        move_response = self.client.post(
            reverse('video_move_clip', args=[self.project.pk, second.pk, 'up']),
        )

        self.assertEqual(edit_response.status_code, 302)
        self.assertEqual(move_response.status_code, 302)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.title, first.start_seconds, first.end_seconds), (
            'Changed', Decimal('2.500'), Decimal('7.000'),
        ))
        self.assertEqual((second.position, first.position), (0, 1))
        detail = self.client.get(reverse('video_project_detail', args=[self.project.pk]))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, 'Move earlier')
        self.assertContains(detail, 'Save clip')


class PerSourceRenderWorkflowTests(OwnerTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.settings = override_settings(
            VIDEO_EDITOR_STORAGE_ROOT=self.root, VIDEO_EDITOR_INBOX=self.root / 'inbox',
        )
        self.settings.enable()
        self.addCleanup(self.settings.disable)
        self.project = VideoProject.objects.create(name='Render pair test')
        self.game_a = self._asset(MediaAsset.GAMEPLAY, 'game-a.mp4')
        self.game_b = self._asset(MediaAsset.GAMEPLAY, 'game-b.mp4')
        self.cam_a = self._asset(MediaAsset.FACECAM, 'cam-a.mp4')
        self.cam_b = self._asset(MediaAsset.FACECAM, 'cam-b.mp4')
        VideoPairing.objects.create(
            gameplay_asset=self.game_a, facecam_asset=self.cam_a,
            sync_offset_ms=500, confirmed=True,
        )
        VideoPairing.objects.create(
            gameplay_asset=self.game_b, facecam_asset=self.cam_b,
            sync_offset_ms=-900, confirmed=True,
        )
        VideoClip.objects.create(
            project=self.project, gameplay_asset=self.game_a, start_seconds=1,
            end_seconds=5, position=0,
        )
        VideoClip.objects.create(
            project=self.project, gameplay_asset=self.game_b, start_seconds=10,
            end_seconds=15, position=1,
        )

    def _asset(self, role, name):
        source = self.root / 'projects' / str(self.project.pk) / name
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b'synthetic media')
        return MediaAsset.objects.create(
            project=self.project, role=role, original_filename=name,
            relative_path=f'projects/{self.project.pk}/{name}', sha256='f' * 64,
            duration_seconds=Decimal('60'), video_codec='h264', audio_codec='aac',
        )

    @staticmethod
    def _write_segment(ffmpeg, clip, facecam, offset, output):
        output.write_bytes(b'synthetic segment')

    def test_render_uses_the_confirmed_facecam_pair_for_each_gameplay(self):
        job = enqueue_render(self.project)

        def fake_concat(command):
            Path(command[-1]).write_bytes(b'synthetic final mp4')

        with patch('apps.video_editor.services.render_snapshot._sha256', return_value='f' * 64), patch('apps.video_editor.services.render._ffmpeg_path', return_value='ffmpeg'):
            with patch(
                'apps.video_editor.services.render._render_one_clip',
                side_effect=self._write_segment,
            ) as render_clip:
                with patch('apps.video_editor.services.render._run', side_effect=fake_concat):
                    render_job(job.pk)

        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.COMPLETED)
        self.assertTrue((self.root / job.output_relative_path).is_file())
        calls = render_clip.call_args_list
        self.assertEqual([call.args[2] for call in calls], [self.cam_a, self.cam_b])
        self.assertEqual([call.args[3] for call in calls], [0.5, -0.9])

    def test_failed_render_does_not_publish_partial_final_output(self):
        job = enqueue_render(self.project)
        with patch('apps.video_editor.services.render_snapshot._sha256', return_value='f' * 64), patch('apps.video_editor.services.render._ffmpeg_path', return_value='ffmpeg'):
            with patch(
                'apps.video_editor.services.render._render_one_clip',
                side_effect=self._write_segment,
            ):
                with patch(
                    'apps.video_editor.services.render._run',
                    side_effect=RuntimeError('synthetic concat failure'),
                ):
                    run_next_job()

        job.refresh_from_db()
        final_path = self.root / 'projects' / str(self.project.pk) / 'renders' / f'highlights-{job.pk}.mp4'
        self.assertEqual(job.status, VideoJob.FAILED)
        self.assertEqual(job.error_message, (
            'This video job failed. Check local tools, model setup, source availability and storage, '
            'then queue it again. An administrator can inspect private diagnostics.'
        ))
        self.assertNotIn('synthetic concat failure', job.error_message)
        self.assertFalse(final_path.exists())
        self.assertFalse(job.output_relative_path)

    
    def test_render_download_is_project_scoped(self):
        output = self.root / 'projects' / str(self.project.pk) / 'renders' / 'result.mp4'
        output.parent.mkdir(parents=True)
        output.write_bytes(b'synthetic output')
        job = VideoJob.objects.create(
            project=self.project, job_type=VideoJob.RENDER, status=VideoJob.COMPLETED,
            output_relative_path=output.relative_to(self.root).as_posix(),
        )
        other = VideoProject.objects.create(name='Unrelated')

        url = reverse('video_download_render', args=[self.project.pk, job.pk])
        response = self.client.get(url)
        try:
            self.assertEqual(response.status_code, 200)
        finally:
            response.close()

        detail = self.client.get(reverse('video_project_detail', args=[self.project.pk]))
        try:
            self.assertEqual(detail.status_code, 200)
            self.assertContains(detail, 'renders/result.mp4')
        finally:
            detail.close()

        forbidden = self.client.get(reverse(
            'video_download_render', args=[other.pk, job.pk],
        ))
        try:
            self.assertEqual(forbidden.status_code, 404)
        finally:
            forbidden.close()



class ChunkedDraftWorkflowTests(OwnerTestCase):
    def setUp(self):
        self.project = VideoProject.objects.create(name='Chunked draft', target_duration_seconds=90)
        self.gameplay = MediaAsset.objects.create(
            project=self.project, role=MediaAsset.GAMEPLAY, original_filename='game.mp4',
            relative_path='game.mp4', sha256='d' * 64,
            duration_seconds=Decimal('1200'), video_codec='h264', audio_codec='aac',
        )
        transcript = Transcript.objects.create(asset=self.gameplay, model_name='fake')
        for timestamp in (Decimal('10'), Decimal('310'), Decimal('610'), Decimal('910')):
            TranscriptSegment.objects.create(
                transcript=transcript, start_seconds=timestamp,
                end_seconds=timestamp + 1, text='evidence ' * 500,
            )

    def test_complete_source_evidence_is_split_into_bounded_chunks(self):
        chunks, segments, warnings, pairing = build_draft_chunks(self.project, self.gameplay)

        self.assertEqual(len(chunks), 4)
        self.assertEqual(len(segments), 4)
        self.assertTrue(any('No audio cues' in warning for warning in warnings))
        self.assertIsNone(pairing.facecam)
        self.assertTrue(all(len(chunk.content.encode('utf-8')) <= 12000 for chunk in chunks))
        self.assertGreater(sum(len(chunk.content.encode('utf-8')) for chunk in chunks), 12000)
        self.assertIn('910', chunks[-1].content)

    def test_oversized_single_chunk_fails_without_truncating(self):
        transcript = self.gameplay.transcript
        transcript.segments.all().delete()
        TranscriptSegment.objects.create(
            transcript=transcript, start_seconds=1, end_seconds=2, text='x' * 13000,
        )

        with self.assertRaisesRegex(ValueError, 'no evidence was truncated'):
            build_draft_chunks(self.project, self.gameplay)

    def test_facecam_transcript_and_audio_use_saved_pair_offset(self):
        camera = MediaAsset.objects.create(
            project=self.project, role=MediaAsset.FACECAM, original_filename='camera.mp4',
            relative_path='camera.mp4', sha256='e' * 64,
            duration_seconds=Decimal('1200'), video_codec='h264', audio_codec='aac',
        )
        VideoPairing.objects.create(
            gameplay_asset=self.gameplay, facecam_asset=camera, sync_offset_ms=2500,
            confidence=VideoPairing.HIGH, confirmed=True,
        )
        transcript = Transcript.objects.create(asset=camera, model_name='fake')
        TranscriptSegment.objects.create(
            transcript=transcript, start_seconds=Decimal('3'), end_seconds=Decimal('4'),
            text='camera speech',
        )
        analysis = AudioAnalysis.objects.create(
            asset=camera, loud_threshold_db=-12, quiet_threshold_db=-40,
            duration_seconds=1200,
        )
        AudioCue.objects.create(
            analysis=analysis, kind=AudioCue.LOUD, start_seconds=3, end_seconds=4,
        )

        chunks, segments, _, _ = build_draft_chunks(self.project, self.gameplay)
        context = ''.join(chunk.content for chunk in chunks)

        self.assertIn('"start_seconds":"5.500"', context)
        self.assertIn('"end_seconds":"6.500"', context)
        self.assertTrue(any(segment.start_seconds == Decimal('5.5') for segment in segments))

    def test_capability_failure_creates_no_partial_draft_or_render(self):
        job = enqueue_draft(self.gameplay, auto_approve=True)
        with patch('apps.video_editor.services.drafting.OllamaService') as service:
            service.return_value.get_model_capabilities.return_value = None
            run_next_job()

        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.FAILED)
        self.assertFalse(VideoDraft.objects.exists())
        self.assertFalse(VideoClip.objects.exists())
        self.assertFalse(VideoJob.objects.filter(job_type=VideoJob.RENDER).exists())
        service.return_value.chat_messages.assert_not_called()

    def test_auto_approval_applies_complete_plan_and_queues_render(self):
        job = enqueue_draft(self.gameplay, auto_approve=True)
        with patch('apps.video_editor.services.drafting.OllamaService') as service:
            service.return_value.get_model_capabilities.return_value = frozenset({'completion'})
            results = [OllamaChatResponse(content=json.dumps({
                'suggestions': [{
                    'title': 'Candidate', 'start_seconds': 10, 'end_seconds': 15,
                    'rationale': 'Supported by transcript evidence.',
                }],
            }))]
            results.extend(
                OllamaChatResponse(content='{"suggestions":[]}')
                for _ in range(3)
            )
            service.return_value.chat_messages.side_effect = results
            self.assertTrue(run_next_job())

        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.COMPLETED)
        self.assertTrue(job.auto_approve)
        self.assertEqual(self.project.clips.count(), 1)
        self.assertIsNotNone(VideoDraft.objects.get(job=job).suggestions.get().applied_clip_id)
        render = VideoJob.objects.get(job_type=VideoJob.RENDER)
        self.assertEqual(render.status, VideoJob.QUEUED)

        with patch('apps.video_editor.services.jobs.render_job') as render_worker:
            self.assertTrue(run_next_job())
            render_worker.assert_called_once_with(render.pk)

    def test_later_invalid_chunk_leaves_no_draft_clips_or_render(self):
        job = enqueue_draft(self.gameplay, auto_approve=True)
        responses = [
            OllamaChatResponse(content=json.dumps({'suggestions': [{
                'title': 'Valid first', 'start_seconds': 10, 'end_seconds': 15,
                'rationale': 'Evidence.',
            }]})),
            OllamaChatResponse(content=json.dumps({'suggestions': [{
                'title': 'Out of chunk', 'start_seconds': 10, 'end_seconds': 15,
                'rationale': 'Invalid evidence.',
            }]})),
        ]
        with patch('apps.video_editor.services.drafting.OllamaService') as service:
            service.return_value.get_model_capabilities.return_value = frozenset({'completion'})
            service.return_value.chat_messages.side_effect = responses
            run_next_job()

        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.FAILED)
        self.assertFalse(VideoDraft.objects.exists())
        self.assertFalse(VideoClip.objects.exists())
        self.assertFalse(VideoJob.objects.filter(job_type=VideoJob.RENDER).exists())

    def test_vision_requires_capability_and_sends_only_bounded_base64_images(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            job = VideoJob.objects.create(
                project=self.project, asset=self.gameplay, job_type=VideoJob.EXTRACT_FRAMES,
                status=VideoJob.COMPLETED,
            )
            frame_dir = root / 'projects' / str(self.project.pk) / 'frames' / str(self.gameplay.pk) / str(job.pk)
            frame_dir.mkdir(parents=True)
            jpeg = b'\xff\xd8synthetic-jpeg\xff\xd9'
            (frame_dir / '0001.jpg').write_bytes(jpeg)
            VideoFrame.objects.create(
                asset=self.gameplay, job=job, timestamp_seconds=10,
                relative_path=(frame_dir / '0001.jpg').relative_to(root).as_posix(),
            )
            with override_settings(VIDEO_EDITOR_STORAGE_ROOT=root):
                draft_job = enqueue_draft(self.gameplay, include_vision=True)
                with patch('apps.video_editor.services.drafting.OllamaService') as service:
                    service.return_value.get_model_capabilities.return_value = frozenset({'completion'})
                    run_next_job()
                draft_job.refresh_from_db()
                self.assertEqual(draft_job.status, VideoJob.FAILED)
                service.return_value.chat_messages.assert_not_called()
                self.assertFalse(VideoDraft.objects.exists())

                draft_job = enqueue_draft(self.gameplay, include_vision=True)
                with patch('apps.video_editor.services.drafting.OllamaService') as service:
                    service.return_value.get_model_capabilities.return_value = frozenset({
                        'completion', 'vision',
                    })
                    service.return_value.chat_messages.return_value = OllamaChatResponse(
                        content='{"suggestions":[]}',
                    )
                    run_next_job()
                    message = service.return_value.chat_messages.call_args_list[0].args[0][1]
                self.assertEqual(draft_job.refresh_from_db(), None)
                self.assertEqual(draft_job.status, VideoJob.COMPLETED)
                self.assertEqual(message['images'], [base64.b64encode(jpeg).decode('ascii')])
                self.assertNotIn(str(frame_dir), json.dumps(message))

