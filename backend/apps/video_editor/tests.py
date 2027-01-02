import hashlib
import io
import json
import shutil
import struct
import subprocess
import tempfile
import wave
from decimal import Decimal
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from apps.core.owner_test_support import OwnerTestCase

from .forms import VideoClipForm
from apps.assistant.services.ollama import OllamaChatResponse, OllamaConnectionError

from .models import AudioAnalysis, AudioCue, MediaAsset, Transcript, TranscriptSegment as StoredSegment, VideoClip, VideoDraft, VideoFrame, VideoJob, VideoProject
from .services.edit_plans import (
    EditPlan,
    EditPlanValidationError,
    EditSuggestion,
    TranscriptSegment,
    build_stub_edit_plan,
    validate_preset_configuration,
)
from .services.media import import_from_inbox
from .services.frames import _extract_frame, frame_timestamps
from .services.audio_analysis import analyze_pcm, analyze_recording
from .services.drafting import build_draft_context, parse_draft
from .services.jobs import run_next_job


class VideoProjectViewTests(OwnerTestCase):
    def test_project_list_loads(self):
        response = self.client.get(reverse('video_project_list'))
        self.assertEqual(response.status_code, 200)

    def test_create_project_redirects_to_detail(self):
        response = self.client.post(reverse('video_project_create'), {
            'name': 'Gaming highlights',
            'description': 'Test edit',
            'target_duration_seconds': 1800,
            'review_mode': VideoProject.REVIEW_BOTH,
        })
        self.assertEqual(response.status_code, 302)
        project = VideoProject.objects.get(name='Gaming highlights')
        self.assertEqual(response.url, reverse('video_project_detail', args=[project.pk]))

    def test_project_detail_shows_import_and_clip_sections(self):
        project = VideoProject.objects.create(name='Test project')
        response = self.client.get(reverse('video_project_detail', args=[project.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Import recordings')
        self.assertContains(response, 'Build your highlight reel')

    def test_sync_offset_is_saved(self):
        project = VideoProject.objects.create(name='Sync test')
        response = self.client.post(reverse('video_update_sync', args=[project.pk]), {
            'facecam_sync_offset_ms': '1250',
        })
        self.assertEqual(response.status_code, 302)
        project.refresh_from_db()
        self.assertEqual(project.facecam_sync_offset_ms, 1250)


class VideoClipTests(OwnerTestCase):
    def setUp(self):
        self.project = VideoProject.objects.create(name='Clip test')
        self.asset = MediaAsset.objects.create(
            project=self.project,
            role=MediaAsset.GAMEPLAY,
            original_filename='gameplay.mp4',
            relative_path='projects/test/source/gameplay.mp4',
            sha256='a' * 64,
            duration_seconds=Decimal('600.000'),
            video_codec='h264',
            width=1920,
            height=1080,
        )

    def test_valid_clip_can_be_added(self):
        form = VideoClipForm({
            'gameplay_asset': self.asset.pk,
            'title': 'Good moment',
            'start_seconds': '125.500',
            'end_seconds': '148.000',
        }, project=self.project)
        self.assertTrue(form.is_valid(), form.errors)
        clip = form.save(commit=False)
        clip.project = self.project
        clip.save()
        self.assertEqual(clip.duration_seconds, Decimal('22.500'))

    def test_clip_end_must_be_after_start(self):
        form = VideoClipForm({
            'gameplay_asset': self.asset.pk,
            'title': 'Invalid',
            'start_seconds': '100',
            'end_seconds': '100',
        }, project=self.project)
        self.assertFalse(form.is_valid())
        self.assertIn('end_seconds', form.errors)

    def test_clip_cannot_exceed_source_duration(self):
        form = VideoClipForm({
            'gameplay_asset': self.asset.pk,
            'title': 'Too long',
            'start_seconds': '590',
            'end_seconds': '610',
        }, project=self.project)
        self.assertFalse(form.is_valid())
        self.assertIn('end_seconds', form.errors)

    def test_render_request_creates_queued_job(self):
        VideoClip.objects.create(
            project=self.project,
            gameplay_asset=self.asset,
            start_seconds=Decimal('10'),
            end_seconds=Decimal('20'),
        )
        response = self.client.post(reverse('video_render_project', args=[self.project.pk]))
        self.assertEqual(response.status_code, 302)
        job = VideoJob.objects.get(project=self.project)
        self.assertEqual(job.status, VideoJob.QUEUED)


class MediaImportTests(TestCase):
    def test_import_copies_file_and_records_probe_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / 'video_editor'
            inbox = root / 'inbox'
            inbox.mkdir(parents=True)
            source = inbox / 'sample.mp4'
            source.write_bytes(b'test video bytes')
            project = VideoProject.objects.create(name='Import test')
            with override_settings(VIDEO_EDITOR_STORAGE_ROOT=root, VIDEO_EDITOR_INBOX=inbox):
                with patch('apps.video_editor.services.media.probe_media', return_value={
                    'duration_seconds': Decimal('42.500'),
                    'width': 1920,
                    'height': 1080,
                    'frame_rate': '60/1',
                    'video_codec': 'h264',
                    'audio_codec': 'aac',
                }):
                    asset = import_from_inbox(project, 'sample.mp4', MediaAsset.GAMEPLAY)
                copied = root / asset.relative_path
                self.assertTrue(copied.is_file())
                self.assertEqual(copied.read_bytes(), source.read_bytes())
                self.assertEqual(asset.duration_seconds, Decimal('42.500'))
                self.assertEqual(asset.sha256, hashlib.sha256(source.read_bytes()).hexdigest())

    def test_import_rejects_path_outside_inbox(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / 'video_editor'
            inbox = root / 'inbox'
            inbox.mkdir(parents=True)
            outside = Path(temp_dir) / 'outside.mp4'
            outside.write_bytes(b'not in inbox')
            project = VideoProject.objects.create(name='Path test')
            with override_settings(VIDEO_EDITOR_STORAGE_ROOT=root, VIDEO_EDITOR_INBOX=inbox):
                with self.assertRaises(Exception):
                    import_from_inbox(project, '../outside.mp4', MediaAsset.GAMEPLAY)


class EditPlanTests(TestCase):
    def setUp(self):
        self.project = VideoProject.objects.create(name='Draft test')
        self.asset = MediaAsset.objects.create(
            project=self.project,
            role=MediaAsset.GAMEPLAY,
            original_filename='gameplay.mp4',
            relative_path='projects/draft/source/gameplay.mp4',
            sha256='b' * 64,
            duration_seconds=Decimal('60.000'),
        )

    def test_stub_providers_create_deterministic_synthetic_plan(self):
        first = build_stub_edit_plan(self.asset, 1800)
        second = build_stub_edit_plan(self.asset, 1800)

        self.assertTrue(first.is_stub)
        self.assertEqual(first, second)
        self.assertEqual(len(first.transcript_segments), 2)
        self.assertEqual(len(first.suggestions), 2)
        self.assertIn('Synthetic', first.transcript_segments[0].text)
        self.assertEqual(first.suggestions[0].preset.preset_id, 'overlay.lower_third')

    def test_edit_plan_rejects_suggestion_outside_source_duration(self):
        suggestion = EditSuggestion(
            suggestion_id='outside',
            source_asset_id=self.asset.pk,
            title='Invalid range',
            start_seconds=Decimal('55'),
            end_seconds=Decimal('61'),
            rationale='Out of range',
            preset_id='overlay.lower_third',
            preset_parameters={
                'duration_seconds': Decimal('3'),
                'placement': 'bottom-left',
            },
        )

        with self.assertRaises(EditPlanValidationError):
            EditPlan(
                source_asset_id=self.asset.pk,
                source_name=self.asset.original_filename,
                source_duration_seconds=Decimal('60'),
                target_duration_seconds=1800,
                transcript_segments=(),
                suggestions=(suggestion,),
                provider_name='test',
            )

    def test_edit_plan_rejects_malformed_target_and_collections(self):
        with self.assertRaises(EditPlanValidationError):
            EditPlan(
                source_asset_id=self.asset.pk,
                source_name=self.asset.original_filename,
                source_duration_seconds=Decimal('60'),
                target_duration_seconds='1800',
                transcript_segments=(),
                suggestions=(),
                provider_name='test',
            )
        with self.assertRaises(EditPlanValidationError):
            EditPlan(
                source_asset_id=self.asset.pk,
                source_name=self.asset.original_filename,
                source_duration_seconds=Decimal('60'),
                target_duration_seconds=1800,
                transcript_segments=None,
                suggestions=(),
                provider_name='test',
            )

    def test_preset_rejects_unknown_parameters_and_out_of_range_values(self):
        with self.assertRaises(EditPlanValidationError):
            validate_preset_configuration('overlay.lower_third', {
                'duration_seconds': Decimal('3'),
                'placement': 'bottom-left',
                'raw_filter': 'arbitrary',
            })
        with self.assertRaises(EditPlanValidationError):
            validate_preset_configuration('overlay.lower_third', {
                'duration_seconds': Decimal('30'),
                'placement': 'bottom-left',
            })


class StubDraftViewTests(OwnerTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        settings_override = override_settings(
            VIDEO_EDITOR_STORAGE_ROOT=root,
            VIDEO_EDITOR_INBOX=root / 'inbox',
        )
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        self.project = VideoProject.objects.create(name='Offline draft test')
        self.asset = MediaAsset.objects.create(
            project=self.project,
            role=MediaAsset.GAMEPLAY,
            original_filename='gameplay.mp4',
            relative_path='projects/offline/source/gameplay.mp4',
            sha256='c' * 64,
            duration_seconds=Decimal('60.000'),
        )

    @override_settings(
        DEBUG=True,
        VIDEO_EDITOR_STUB_MODE=True,
    )
    def test_stub_draft_can_be_reviewed_and_added_without_model_calls(self):
        response = self.client.post(
            reverse('video_generate_stub_draft', args=[self.project.pk]),
        )
        self.assertEqual(response.status_code, 302)

        response = self.client.get(response.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Synthetic transcript')
        self.assertContains(response, 'does not inspect your recording')
        self.assertContains(response, 'Preset suggestion: Lower third')

        response = self.client.post(
            reverse('video_add_stub_suggestion', args=[self.project.pk, 0]),
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.project.clips.count(), 1)
        self.assertEqual(self.project.clips.first().title, 'Demo highlight 1')

    @override_settings(
        DEBUG=True,
        VIDEO_EDITOR_STUB_MODE=False,
    )
    def test_stub_routes_are_unavailable_when_stub_mode_is_disabled(self):
        response = self.client.post(
            reverse('video_generate_stub_draft', args=[self.project.pk]),
        )
        self.assertEqual(response.status_code, 404)

    @override_settings(
        DEBUG=False,
        VIDEO_EDITOR_STUB_MODE=True,
    )
    def test_stub_routes_are_unavailable_outside_debug_mode(self):
        response = self.client.post(
            reverse('video_generate_stub_draft', args=[self.project.pk]),
        )
        self.assertEqual(response.status_code, 404)


class TranscriptionTests(OwnerTestCase):
    def setUp(self):
        self.project = VideoProject.objects.create(name='Transcription test')
        self.asset = MediaAsset.objects.create(
            project=self.project,
            role=MediaAsset.FACECAM,
            original_filename='camera.mp4',
            relative_path='projects/transcription/camera.mp4',
            sha256='d' * 64,
            duration_seconds=Decimal('90.000'),
            audio_codec='aac',
        )

    def test_queue_and_process_transcription_then_download_source_srt(self):
        response = self.client.post(reverse('video_transcribe_asset', args=[self.project.pk, self.asset.pk]))
        self.assertEqual(response.status_code, 302)
        job = VideoJob.objects.get(asset=self.asset)
        self.assertEqual(job.status, VideoJob.QUEUED)
        self.client.post(reverse('video_transcribe_asset', args=[self.project.pk, self.asset.pk]))
        self.assertEqual(VideoJob.objects.filter(asset=self.asset).count(), 1)

        segments = [
            TranscriptSegment(Decimal('1.250'), Decimal('2.750'), 'Hello there'),
            TranscriptSegment(Decimal('62.001'), Decimal('63.500'), 'Second line'),
        ]
        with patch('apps.video_editor.services.transcription.resolve_asset_path', return_value=Path('camera.mp4')):
            with patch('apps.video_editor.services.transcription.transcribe_recording', return_value=('en', segments)):
                self.assertTrue(run_next_job())
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.COMPLETED)
        self.assertEqual(self.asset.transcript.segments.count(), 2)
        response = self.client.get(reverse('video_download_transcript_srt', args=[self.project.pk, self.asset.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.content.decode(),
            '1\n00:00:01,250 --> 00:00:02,750\nHello there\n\n'
            '2\n00:01:02,001 --> 00:01:03,500\nSecond line\n',
        )
        response = self.client.get(reverse('video_project_detail', args=[self.project.pk]))
        self.assertContains(response, 'Download SRT captions')
        self.assertContains(response, 'View transcript')
        self.assertContains(response, '1.250s')
        self.assertContains(response, 'Hello there')
        self.assertContains(response, 'Second line')

    def test_transcript_display_handles_no_speech_and_escapes_text(self):
        transcript = Transcript.objects.create(asset=self.asset, language='en', model_name='test')
        url = reverse('video_project_detail', args=[self.project.pk])
        self.assertContains(self.client.get(url), 'No speech was detected.')
        StoredSegment.objects.create(
            transcript=transcript, start_seconds=3, end_seconds=4, text='<script>test</script>',
        )
        StoredSegment.objects.create(
            transcript=transcript, start_seconds=1, end_seconds=2, text='Earlier speech',
        )
        response = self.client.get(url)
        self.assertContains(response, '&lt;script&gt;test&lt;/script&gt;')
        self.assertNotContains(response, '<script>test</script>')
        content = response.content.decode()
        self.assertLess(content.index('Earlier speech'), content.index('&lt;script&gt;test&lt;/script&gt;'))
        self.assertContains(response, '1.000s – 2.000s')
        self.assertNotContains(response, 'No speech was detected.')

    def test_failed_retranscription_preserves_previous_transcript(self):
        transcript = Transcript.objects.create(asset=self.asset, language='en', model_name='old')
        StoredSegment.objects.create(
            transcript=transcript, start_seconds=1, end_seconds=2, text='Previous speech',
        )
        job = VideoJob.objects.create(project=self.project, asset=self.asset, job_type=VideoJob.TRANSCRIBE)
        with patch('apps.video_editor.services.transcription.resolve_asset_path', return_value=Path('camera.mp4')):
            with patch('apps.video_editor.services.transcription.transcribe_recording', side_effect=RuntimeError('model missing')):
                run_next_job()
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.FAILED)
        self.assertEqual(job.error_message, (
            'This video job failed. Check local tools, model setup, source availability and storage, '
            'then queue it again. An administrator can inspect private diagnostics.'
        ))
        self.assertNotIn('model missing', job.error_message)
        self.assertEqual(self.asset.transcript.segments.get().text, 'Previous speech')

    def test_source_is_project_scoped_and_requires_audio(self):
        other = VideoProject.objects.create(name='Other')
        self.assertEqual(
            self.client.post(reverse('video_transcribe_asset', args=[other.pk, self.asset.pk])).status_code,
            404,
        )
        self.asset.audio_codec = ''
        self.asset.save(update_fields=['audio_codec'])
        self.client.post(reverse('video_transcribe_asset', args=[self.project.pk, self.asset.pk]))
        self.assertFalse(VideoJob.objects.filter(asset=self.asset).exists())
        self.assertEqual(
            self.client.get(reverse('video_download_transcript_srt', args=[self.project.pk, self.asset.pk])).status_code,
            404,
        )

    def test_rejects_transcript_segment_past_source_end(self):
        job = VideoJob.objects.create(project=self.project, asset=self.asset, job_type=VideoJob.TRANSCRIBE)
        segments = [TranscriptSegment(Decimal('89'), Decimal('91'), 'Too long')]
        with patch('apps.video_editor.services.transcription.resolve_asset_path', return_value=Path('camera.mp4')):
            with patch('apps.video_editor.services.transcription.transcribe_recording', return_value=('en', segments)):
                run_next_job()
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.FAILED)
        self.assertFalse(Transcript.objects.filter(asset=self.asset).exists())


class FrameExtractionTests(OwnerTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        settings_override = override_settings(
            VIDEO_EDITOR_STORAGE_ROOT=self.root,
            VIDEO_EDITOR_INBOX=self.root / 'inbox',
        )
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        self.project = VideoProject.objects.create(name='Frame test')
        self.asset = MediaAsset.objects.create(
            project=self.project, role=MediaAsset.GAMEPLAY,
            original_filename='game.mp4', relative_path='source/game.mp4',
            sha256='e' * 64, duration_seconds=Decimal('21.000'), video_codec='h264',
        )
        source = self.root / self.asset.relative_path
        source.parent.mkdir(parents=True)
        source.write_bytes(b'fake video')
        self.url = reverse('video_extract_frames', args=[self.project.pk, self.asset.pk])

    @staticmethod
    def write_frame(ffmpeg, source, timestamp, output):
        output.write_bytes(f'frame {timestamp}'.encode())

    def process_job(self, extractor=None):
        with patch('apps.video_editor.services.frames._executable', return_value='ffmpeg'):
            with patch('apps.video_editor.services.frames._extract_frame', side_effect=extractor or self.write_frame):
                with self.captureOnCommitCallbacks(execute=True):
                    self.assertTrue(run_next_job())

    def test_queue_extract_view_and_replace_frames(self):
        self.client.post(self.url, {'interval_seconds': '10'})
        self.client.post(self.url, {'interval_seconds': '10'})
        self.assertEqual(VideoJob.objects.count(), 1)
        self.process_job()
        job = VideoJob.objects.get()
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.COMPLETED)
        frames = list(self.asset.frames.all())
        self.assertEqual([frame.timestamp_seconds for frame in frames], [0, 10, 20])
        response = self.client.get(reverse('video_project_detail', args=[self.project.pk]))
        self.assertContains(response, 'View frames (3)')
        image_url = reverse('video_view_frame', args=[self.project.pk, self.asset.pk, frames[0].pk])
        response = self.client.get(image_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b''.join(response.streaming_content), b'frame 0')
        other = VideoProject.objects.create(name='Other')
        self.assertEqual(self.client.get(reverse(
            'video_view_frame', args=[other.pk, self.asset.pk, frames[0].pk],
        )).status_code, 404)

        old_directory = (self.root / frames[0].relative_path).parent
        self.client.post(self.url, {'interval_seconds': '20'})
        self.process_job()
        self.assertEqual(list(self.asset.frames.values_list('timestamp_seconds', flat=True)), [0, 20])
        self.assertFalse(old_directory.exists())
        self.assertEqual(self.client.get(image_url).status_code, 404)

    def test_failed_replacement_preserves_old_frames(self):
        self.client.post(self.url, {'interval_seconds': '10'})
        self.process_job()
        old_frames = list(self.asset.frames.all())
        self.client.post(self.url, {'interval_seconds': '20'})
        self.process_job(extractor=RuntimeError('frame failed'))
        self.assertEqual(list(self.asset.frames.all()), old_frames)
        self.assertTrue(all((self.root / frame.relative_path).is_file() for frame in old_frames))
        job = VideoJob.objects.filter(job_type=VideoJob.EXTRACT_FRAMES).latest('id')
        self.assertEqual(job.status, VideoJob.FAILED)
        self.assertEqual(job.error_message, (
            'This video job failed. Check local tools, model setup, source availability and storage, '
            'then queue it again. An administrator can inspect private diagnostics.'
        ))
        self.assertNotIn('frame failed', job.error_message)

    def test_database_failure_preserves_previous_set_and_removes_new_files(self):
        self.client.post(self.url, {'interval_seconds': '10'})
        self.process_job()
        old_frames = list(self.asset.frames.all())
        self.client.post(self.url, {'interval_seconds': '20'})
        with patch('apps.video_editor.services.frames.VideoFrame.objects.bulk_create', side_effect=RuntimeError('save failed')):
            self.process_job()
        self.assertEqual(list(self.asset.frames.all()), old_frames)
        self.assertTrue(all((self.root / frame.relative_path).is_file() for frame in old_frames))
        job = VideoJob.objects.latest('id')
        self.assertEqual(job.status, VideoJob.FAILED)
        self.assertFalse((self.root / 'projects' / str(self.project.pk) / 'frames' / str(self.asset.pk) / str(job.pk)).exists())

    def test_frame_view_rejects_paths_outside_asset_directory(self):
        job = VideoJob.objects.create(project=self.project, asset=self.asset, job_type=VideoJob.EXTRACT_FRAMES)
        frame = VideoFrame.objects.create(
            asset=self.asset, job=job, timestamp_seconds=0, relative_path=self.asset.relative_path,
        )
        response = self.client.get(reverse('video_view_frame', args=[self.project.pk, self.asset.pk, frame.pk]))
        self.assertEqual(response.status_code, 404)

    def test_interval_limits_and_recording_validation(self):
        self.asset.duration_seconds = Decimal('200.000')
        self.assertEqual(len(frame_timestamps(self.asset, 1)), 200)
        self.asset.duration_seconds = Decimal('200.001')
        self.asset.save(update_fields=['duration_seconds'])
        response = self.client.post(self.url, {'interval_seconds': '1'}, follow=True)
        self.assertContains(response, 'maximum of 200')
        self.assertFalse(VideoJob.objects.exists())
        self.client.post(self.url, {'interval_seconds': '0'})
        self.assertFalse(VideoJob.objects.exists())
        self.asset.video_codec = ''
        self.asset.save(update_fields=['video_codec'])
        response = self.client.post(self.url, {'interval_seconds': '10'}, follow=True)
        self.assertContains(response, 'no video stream')
        self.assertFalse(VideoJob.objects.exists())
        other = VideoProject.objects.create(name='Other')
        self.assertEqual(self.client.post(reverse(
            'video_extract_frames', args=[other.pk, self.asset.pk],
        ), {'interval_seconds': '10'}).status_code, 404)

    @skipUnless(shutil.which('ffmpeg'), 'FFmpeg is not installed')
    def test_extracts_a_real_frame_from_synthetic_video(self):
        source = self.root / 'synthetic.mp4'
        subprocess.run([
            shutil.which('ffmpeg'), '-nostdin', '-hide_banner', '-loglevel', 'error',
            '-f', 'lavfi', '-i', 'color=red:s=64x64:r=10:d=2',
            '-c:v', 'mpeg4', str(source),
        ], check=True, capture_output=True)
        output = self.root / 'frame.jpg'
        _extract_frame(shutil.which('ffmpeg'), source, Decimal('1'), output)
        self.assertTrue(output.read_bytes().startswith(b'\xff\xd8'))


class AudioAnalysisTests(OwnerTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        settings_override = override_settings(
            VIDEO_EDITOR_STORAGE_ROOT=self.root, VIDEO_EDITOR_INBOX=self.root / 'inbox',
        )
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        self.project = VideoProject.objects.create(name='Audio test')
        self.asset = MediaAsset.objects.create(
            project=self.project, role=MediaAsset.GAMEPLAY,
            original_filename='game.mp4', relative_path='source/game.mp4',
            sha256='f' * 64, duration_seconds=Decimal('3.500'), audio_codec='aac',
        )
        source = self.root / self.asset.relative_path
        source.parent.mkdir(parents=True)
        source.write_bytes(b'fake video')
        self.url = reverse('video_analyze_audio', args=[self.project.pk, self.asset.pk])
        self.thresholds = {'loud_threshold_db': '-12', 'quiet_threshold_db': '-40'}

    @staticmethod
    def sample_audio():
        return (
            struct.pack('<h', 0) * (16000 * 2 * 2)
            + struct.pack('<h', 20000) * (16000 * 2)
            + struct.pack('<h', 0) * (8000 * 2)
        )

    def test_detects_peaks_and_quiet_sections_with_source_times(self):
        cues, duration = analyze_pcm(
            io.BytesIO(self.sample_audio()), Decimal('3.500'), Decimal('-12'), Decimal('-40'),
        )
        self.assertEqual(duration, Decimal('3.500'))
        self.assertEqual(cues, [
            (AudioCue.QUIET, Decimal('0'), Decimal('2.000')),
            (AudioCue.LOUD, Decimal('2.000'), Decimal('3.000')),
        ])

    def test_thresholds_change_which_cues_are_detected(self):
        samples = struct.pack('<h', 1000) * (16000 * 2 * 2)
        default, _ = analyze_pcm(io.BytesIO(samples), Decimal('2'), Decimal('-12'), Decimal('-40'))
        adjusted, _ = analyze_pcm(io.BytesIO(samples), Decimal('2'), Decimal('-40'), Decimal('-50'))
        self.assertEqual(default, [])
        self.assertEqual(adjusted, [(AudioCue.LOUD, Decimal('0'), Decimal('2.000'))])

    def test_reports_cue_limit_instead_of_truncating(self):
        audio = (
            struct.pack('<h', 20000) * (16000 * 2)
            + struct.pack('<h', 0) * (16000 * 2)
        ) * 3
        with patch('apps.video_editor.services.audio_analysis.MAX_CUES', 2):
            with self.assertRaisesRegex(RuntimeError, 'exceeded the limit'):
                analyze_pcm(io.BytesIO(audio), Decimal('6'), Decimal('-12'), Decimal('-40'))

    def test_queue_persist_display_and_failed_reanalysis(self):
        self.client.post(self.url, self.thresholds)
        self.client.post(self.url, self.thresholds)
        self.assertEqual(VideoJob.objects.count(), 1)
        cues = [(AudioCue.LOUD, Decimal('1'), Decimal('2'))]
        with patch('apps.video_editor.services.audio_analysis.analyze_recording', return_value=(cues, Decimal('3.5'))):
            self.assertTrue(run_next_job())
        job = VideoJob.objects.get()
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.COMPLETED)
        analysis = AudioAnalysis.objects.get(asset=self.asset)
        self.assertEqual(analysis.cues.get().kind, AudioCue.LOUD)
        response = self.client.get(reverse('video_project_detail', args=[self.project.pk]))
        self.assertContains(response, 'View audio cues (1)')
        self.assertContains(response, 'Loud peak')
        self.assertContains(response, '1.000s – 2.000s')

        self.client.post(self.url, {'loud_threshold_db': '-10', 'quiet_threshold_db': '-45'})
        with patch('apps.video_editor.services.audio_analysis.analyze_recording', side_effect=RuntimeError('decode failed')):
            self.assertTrue(run_next_job())
        job = VideoJob.objects.latest('id')
        self.assertEqual(job.status, VideoJob.FAILED)
        self.assertEqual(job.error_message, (
            'This video job failed. Check local tools, model setup, source availability and storage, '
            'then queue it again. An administrator can inspect private diagnostics.'
        ))
        self.assertNotIn('decode failed', job.error_message)
        analysis.refresh_from_db()
        self.assertEqual(analysis.loud_threshold_db, Decimal('-12'))
        self.assertEqual(analysis.cues.get().start_seconds, Decimal('1'))

    def test_validates_thresholds_and_scopes_assets_to_project(self):
        response = self.client.post(self.url, {
            'loud_threshold_db': '-40', 'quiet_threshold_db': '-12',
        }, follow=True)
        self.assertContains(response, 'quiet threshold must be lower')
        self.client.post(self.url, {'loud_threshold_db': '1', 'quiet_threshold_db': '-40'})
        self.assertFalse(VideoJob.objects.exists())
        other = VideoProject.objects.create(name='Other')
        self.assertEqual(self.client.post(reverse(
            'video_analyze_audio', args=[other.pk, self.asset.pk],
        ), self.thresholds).status_code, 404)
        self.asset.audio_codec = ''
        self.asset.save(update_fields=['audio_codec'])
        response = self.client.post(self.url, self.thresholds, follow=True)
        self.assertContains(response, 'no audio stream')
        self.assertFalse(VideoJob.objects.exists())

    def test_database_failure_does_not_replace_previous_analysis(self):
        old = AudioAnalysis.objects.create(
            asset=self.asset, loud_threshold_db=-12, quiet_threshold_db=-40, duration_seconds=3,
        )
        AudioCue.objects.create(analysis=old, kind=AudioCue.QUIET, start_seconds=0, end_seconds=2)
        self.client.post(self.url, {'loud_threshold_db': '-10', 'quiet_threshold_db': '-45'})
        cues = [(AudioCue.LOUD, Decimal('1'), Decimal('2'))]
        with patch('apps.video_editor.services.audio_analysis.analyze_recording', return_value=(cues, Decimal('3.5'))):
            with patch('apps.video_editor.services.audio_analysis.AudioCue.objects.bulk_create', side_effect=RuntimeError('save failed')):
                self.assertTrue(run_next_job())
        old.refresh_from_db()
        self.assertEqual(old.loud_threshold_db, Decimal('-12'))
        self.assertEqual(old.cues.get().kind, AudioCue.QUIET)
        self.assertEqual(VideoJob.objects.get().status, VideoJob.FAILED)

    @skipUnless(shutil.which('ffmpeg'), 'FFmpeg is not installed')
    def test_ffmpeg_analyzes_synthetic_audio(self):
        source = self.root / 'synthetic.wav'
        with wave.open(str(source), 'wb') as output:
            output.setnchannels(2)
            output.setsampwidth(2)
            output.setframerate(16000)
            output.writeframes(self.sample_audio())
        cues, duration = analyze_recording(source, Decimal('3.500'), Decimal('-12'), Decimal('-40'))
        self.assertEqual(duration, Decimal('3.500'))
        self.assertEqual(cues, [
            (AudioCue.QUIET, Decimal('0'), Decimal('2.000')),
            (AudioCue.LOUD, Decimal('2.000'), Decimal('3.000')),
        ])

    @skipUnless(shutil.which('ffmpeg'), 'FFmpeg is not installed')
    def test_ffmpeg_preserves_delayed_audio_source_timestamps(self):
        source = self.root / 'delayed.mkv'
        subprocess.run([
            shutil.which('ffmpeg'), '-nostdin', '-hide_banner', '-loglevel', 'error',
            '-f', 'lavfi', '-i', 'color=black:s=64x64:r=10:d=4',
            '-itsoffset', '2.5', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=1',
            '-filter:a', 'volume=6', '-c:v', 'mpeg4', '-c:a', 'aac', '-t', '4',
            str(source),
        ], check=True, capture_output=True)
        cues, duration = analyze_recording(source, Decimal('4'), Decimal('-12'), Decimal('-40'))
        self.assertIn((AudioCue.QUIET, Decimal('0'), Decimal('2.000')), cues)
        self.assertTrue(any(kind == AudioCue.LOUD and start == Decimal('2.000') for kind, start, end in cues))
        self.assertGreater(duration, Decimal('3'))


@override_settings(OLLAMA_BASE_URL='http://localhost:11434', OLLAMA_MODEL='qwen3.5:4b')
class OllamaDraftTests(OwnerTestCase):
    def setUp(self):
        self.project = VideoProject.objects.create(name='AI draft', facecam_sync_offset_ms=2500)
        self.asset = MediaAsset.objects.create(
            project=self.project, role=MediaAsset.GAMEPLAY, original_filename='game.mp4',
            relative_path='projects/draft-real/game.mp4', sha256='1' * 64,
            duration_seconds=Decimal('60'), video_codec='h264', audio_codec='aac',
        )
        self.camera = MediaAsset.objects.create(
            project=self.project, role=MediaAsset.FACECAM, original_filename='camera.mp4',
            relative_path='projects/draft-real/camera.mp4', sha256='2' * 64,
            duration_seconds=Decimal('60'), video_codec='h264', audio_codec='aac',
        )
        self.transcript = Transcript.objects.create(asset=self.camera, model_name='test')
        StoredSegment.objects.create(
            transcript=self.transcript, start_seconds=3, end_seconds=4, text='Synthetic spoken evidence',
        )
        analysis = AudioAnalysis.objects.create(
            asset=self.asset, loud_threshold_db=-12, quiet_threshold_db=-40, duration_seconds=60,
        )
        AudioCue.objects.create(analysis=analysis, kind=AudioCue.LOUD, start_seconds=8, end_seconds=9)
        self.url = reverse('video_generate_ollama_draft', args=[self.project.pk])

    def test_context_aligns_camera_speech_and_discloses_missing_analysis(self):
        payload, segments, warnings = build_draft_context(self.project, self.asset)
        context = json.loads(payload)
        self.assertEqual(context['tracks'][1]['transcript'][0]['start_seconds'], '5.500')
        self.assertEqual(context['tracks'][1]['transcript'][0]['end_seconds'], '6.500')
        self.assertEqual(context['tracks'][0]['audio_cues'][0]['kind'], 'loud')
        self.assertEqual(segments[0].start_seconds, Decimal('5.5'))
        self.assertTrue(any('No transcript' in warning for warning in warnings))
        self.assertTrue(any('No audio cues' in warning for warning in warnings))

    def test_context_clips_facecam_speech_to_the_gameplay_start(self):
        self.project.facecam_sync_offset_ms = -3500
        payload, _, _ = build_draft_context(self.project, self.asset)
        speech = json.loads(payload)['tracks'][1]['transcript'][0]
        self.assertEqual(speech['start_seconds'], '0')
        self.assertEqual(speech['end_seconds'], '0.500')

    @override_settings(OLLAMA_MODEL='synthetic-review-model')
    @patch('apps.video_editor.services.drafting.OllamaService')
    def test_fake_ollama_draft_is_reviewed_before_it_can_be_added(self, mock_service):
        mock_service.return_value.get_model_capabilities.return_value = frozenset({'completion'})
        mock_service.return_value.chat_messages.return_value = OllamaChatResponse(content=json.dumps({
            'suggestions': [{
                'title': 'A candidate', 'start_seconds': 5, 'end_seconds': 10,
                'rationale': 'The spoken evidence suggests a moment to review.',
            }],
        }))
        self.client.post(self.url, {'gameplay_asset': self.asset.pk})
        self.client.post(self.url, {'gameplay_asset': self.asset.pk})
        self.assertEqual(VideoJob.objects.filter(job_type=VideoJob.DRAFT).count(), 1)
        self.assertTrue(run_next_job())
        job = VideoJob.objects.get(job_type=VideoJob.DRAFT)
        self.assertEqual(job.status, VideoJob.COMPLETED)
        mock_service.assert_called_once_with(local_only=True, model='synthetic-review-model')
        sent = mock_service.return_value.chat_messages.call_args
        self.assertIn('Synthetic spoken evidence', sent.args[0][1]['content'])
        self.assertIn('response_format', sent.kwargs)
        self.assertEqual(self.project.clips.count(), 0)
        draft = VideoDraft.objects.get(job=job)
        self.assertEqual(draft.model_name, 'synthetic-review-model')
        suggestion = draft.suggestions.get()
        response = self.client.get(reverse('video_project_detail', args=[self.project.pk]))
        self.assertContains(response, 'A candidate')
        self.assertContains(response, 'No audio cues')
        self.assertContains(response, 'for="id_ollama_draft_gameplay_asset"')
        add_url = reverse('video_add_draft_suggestion', args=[self.project.pk, suggestion.pk])
        self.client.post(add_url)
        self.client.post(add_url)
        self.assertEqual(self.project.clips.count(), 1)
        clip = self.project.clips.get()
        self.assertEqual((clip.start_seconds, clip.end_seconds), (Decimal('5'), Decimal('10')))
        other = VideoProject.objects.create(name='Other')
        self.assertEqual(self.client.post(reverse(
            'video_add_draft_suggestion', args=[other.pk, suggestion.pk],
        )).status_code, 404)

    def test_missing_transcript_and_oversized_context_are_explicit(self):
        self.transcript.delete()
        response = self.client.post(self.url, {'gameplay_asset': self.asset.pk}, follow=True)
        self.assertContains(response, 'Transcribe gameplay or synced facecam speech')
        self.assertFalse(VideoJob.objects.exists())
        transcript = Transcript.objects.create(asset=self.asset, model_name='test')
        StoredSegment.objects.create(
            transcript=transcript, start_seconds=1, end_seconds=2, text='x' * 13000,
        )
        response = self.client.post(self.url, {'gameplay_asset': self.asset.pk}, follow=True)
        self.assertContains(response, 'analysis chunk exceeds the 12000-byte context limit')
        self.assertFalse(VideoJob.objects.exists())

    def test_malformed_and_unsafe_model_responses_are_rejected(self):
        _, transcript, _ = build_draft_context(self.project, self.asset)
        invalid = [
            'not json',
            '{"suggestions":[{"title":"x","start_seconds":2,"end_seconds":61,"rationale":"x"}]}',
            '{"suggestions":[{"title":"x","start_seconds":2,"end_seconds":-1e900,"rationale":"x"}]}',
            '{"suggestions":[{"title":"x","start_seconds":2,"end_seconds":4,"rationale":"x","command":"x"}]}',
            '{"suggestions":[{"title":"x","start_seconds":"2","end_seconds":4,"rationale":"x"}]}',
        ]
        for response in invalid:
            with self.subTest(response=response), self.assertRaises(EditPlanValidationError):
                parse_draft(response, self.asset, 1800, transcript, 'fake')

    @patch('apps.video_editor.services.drafting.OllamaService')
    def test_untrusted_title_is_escaped_in_review(self, mock_service):
        mock_service.return_value.get_model_capabilities.return_value = frozenset({'completion'})
        mock_service.return_value.chat_messages.return_value = OllamaChatResponse(content=json.dumps({
            'suggestions': [{
                'title': '<script>test</script>', 'start_seconds': 1,
                'end_seconds': 2, 'rationale': 'Review this.',
            }],
        }))
        self.client.post(self.url, {'gameplay_asset': self.asset.pk})
        self.assertTrue(run_next_job())
        response = self.client.get(reverse('video_project_detail', args=[self.project.pk]))
        self.assertContains(response, '&lt;script&gt;test&lt;/script&gt;')
        self.assertNotContains(response, '<script>test</script>')

    @patch('apps.video_editor.services.drafting.OllamaService')
    def test_invalid_ollama_output_fails_without_creating_clips_or_draft(self, mock_service):
        mock_service.return_value.get_model_capabilities.return_value = frozenset({'completion'})
        mock_service.return_value.chat_messages.return_value = OllamaChatResponse(
            content='{"suggestions":[{"title":"x","start_seconds":2,"end_seconds":61,"rationale":"x"}]}',
        )
        self.client.post(self.url, {'gameplay_asset': self.asset.pk})
        self.assertTrue(run_next_job())
        self.assertEqual(VideoJob.objects.get().status, VideoJob.FAILED)
        self.assertFalse(VideoDraft.objects.exists())
        self.assertFalse(VideoClip.objects.exists())

    @patch('apps.video_editor.services.drafting.OllamaService')
    def test_connection_failure_is_visible_and_does_not_create_draft(self, mock_service):
        mock_service.return_value.get_model_capabilities.return_value = frozenset({'completion'})
        mock_service.return_value.chat_messages.side_effect = OllamaConnectionError('Ollama is unavailable.')
        self.client.post(self.url, {'gameplay_asset': self.asset.pk})
        self.assertTrue(run_next_job())
        job = VideoJob.objects.get()
        self.assertEqual(job.status, VideoJob.FAILED)
        self.assertEqual(job.error_message, (
            'This video job failed. Check local tools, model setup, source availability and storage, '
            'then queue it again. An administrator can inspect private diagnostics.'
        ))
        self.assertNotIn('Ollama is unavailable', job.error_message)
        self.assertFalse(VideoDraft.objects.exists())

    @patch('apps.video_editor.services.drafting.OllamaService.get_model_capabilities', return_value=frozenset({'completion'}))
    @patch('apps.assistant.services.ollama.build_opener')
    def test_full_request_with_fake_local_transport(self, mock_build_opener, mock_capabilities):
        model_output = json.dumps({'suggestions': [{
            'title': 'Moment', 'start_seconds': 5, 'end_seconds': 10, 'rationale': 'Review.',
        }]})
        mock_build_opener.return_value.open.return_value.__enter__.return_value.read.return_value = (
            json.dumps({'message': {'content': model_output}}).encode()
        )
        self.client.post(self.url, {'gameplay_asset': self.asset.pk})
        self.assertTrue(run_next_job())
        self.assertEqual(VideoJob.objects.get().status, VideoJob.COMPLETED)
        request = mock_build_opener.return_value.open.call_args.args[0]
        payload = json.loads(request.data)
        self.assertEqual(request.full_url, 'http://localhost:11434/api/chat')
        self.assertEqual(payload['model'], 'qwen3.5:4b')
        self.assertEqual(payload['format']['type'], 'object')
        self.assertNotIn('tools', payload)
        self.assertEqual(VideoDraft.objects.get().suggestions.count(), 1)
