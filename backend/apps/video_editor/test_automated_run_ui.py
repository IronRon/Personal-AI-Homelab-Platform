"""Guided UI integration with synthetic files and local fakes only."""
import hashlib
import json
import tempfile
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.test import Client, TestCase, override_settings
from django.urls import reverse

from apps.assistant.services.ollama import OllamaChatResponse
from .models import VideoJob, VideoProject, VideoRun
from .services import automated_run as auto
from .services.jobs import run_next_job
from .services.run_render import RunRenderResult, run_output_path


class FakeVision:
    def __init__(self, **kwargs):
        assert kwargs['local_only']

    def get_model_capabilities(self):
        return {'completion', 'vision'}

    def chat_messages(self, messages, response_format=None):
        context = json.loads(messages[-1]['content'])
        return OllamaChatResponse(json.dumps({'suggestions': [{
            'source_asset_id': context['source_asset_id'],
            'start_seconds': 0, 'end_seconds': 1,
            'title': 'Synthetic highlight', 'rationale': 'Synthetic evidence.',
        }]}))


class GuidedRunUITests(TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='guided-ui-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.inbox = self.root / 'inbox'
        self.inbox.mkdir()
        settings = override_settings(
            VIDEO_EDITOR_STORAGE_ROOT=self.root, VIDEO_EDITOR_INBOX=self.inbox,
            OLLAMA_MODEL='fake-local-vision', VIDEO_EDITOR_WHISPER_MODEL='fake-cached',
        )
        settings.enable()
        self.addCleanup(settings.disable)
        self.project = VideoProject.objects.create(name='Guided project', target_duration_seconds=10)
        self.other = VideoProject.objects.create(name='Other project')

    def url(self, name, run=None, **kwargs):
        values = {'project_id': self.project.pk, **kwargs}
        if run is not None:
            values['run_id'] = run.pk
        return reverse(name, kwargs=values)

    def source(self, name):
        (self.inbox / name).write_bytes(b'synthetic recording')
        return name

    def create(self, names):
        return auto.create_automated_run(
            self.project.pk, names, idempotency_key=str(uuid4()), create_authorized=True,
        )

    def metadata(self, path):
        return {
            'duration_seconds': Decimal('10.000'), 'video_codec': 'h264', 'audio_codec': '',
            'recording_created_at': datetime(2026, 1, 1, tzinfo=timezone.utc),
        }

    def frame(self, source, timestamp, output, *, cancel_check):
        output.write_bytes(b'\xff\xd8synthetic frame')

    def render(self, run, job, *, snapshot_adapter, attempt):
        snapshot_adapter(run)
        output = run_output_path(run.project_id, run.pk, attempt)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b'synthetic MP4')
        relative = output.relative_to(self.root).as_posix()
        VideoJob.objects.filter(pk=job.pk).update(
            status=VideoJob.COMPLETED, output_relative_path=relative,
            output_sha256=hashlib.sha256(b'synthetic MP4').hexdigest(),
        )
        return RunRenderResult(relative, ())

    def completed_run(self):
        run = self.create([self.source('gameplay.mp4')])
        with (
            patch.object(auto, 'probe_media', side_effect=self.metadata),
            patch.object(auto, 'extract_source_frame', side_effect=self.frame),
            patch.object(auto, 'render_video_run', side_effect=self.render),
            patch.object(auto, 'OllamaService', FakeVision),
        ):
            for _ in range(6):
                self.assertTrue(run_next_job())
        run.refresh_from_db()
        self.assertEqual(run.status, VideoRun.COMPLETED, run.safe_error)
        return run

    def test_create_requires_post_csrf_and_explicit_authorizes_once(self):
        name = self.source('gameplay.mp4')
        url = self.url('video_guided_runs')
        with patch.object(auto, 'OllamaService', side_effect=AssertionError('model called')):
            response = self.client.get(url)
        self.assertContains(response, name)
        self.assertContains(response, 'completion and vision')
        csrf = Client(enforce_csrf_checks=True)
        self.assertEqual(csrf.post(url, {}).status_code, 403)
        key = str(uuid4())
        data = {'recordings': [name], 'target_seconds': '10', 'idempotency_key': key}
        first = self.client.post(url, data)
        second = self.client.post(url, data)
        self.assertEqual(first.status_code, 302)
        self.assertEqual(first['Location'], second['Location'])
        run = self.project.runs.get()
        self.assertTrue(run.auto_authorized)
        self.assertEqual(run.phases.count(), 6)
        self.assertFalse(self.other.runs.exists())
        self.assertEqual(self.client.post(url, {**data, 'recordings': ['../foreign.mp4']}).status_code, 200)
        self.assertEqual(self.project.runs.count(), 1)

    def test_roles_prompt_only_ambiguous_and_submits_all_roles(self):
        run = self.create([self.source('gameplay.mp4'), self.source('gameplay-camera.mp4')])
        self.assertTrue(run_next_job())
        run.refresh_from_db()
        self.assertEqual(run.status, VideoRun.AWAITING_DECISION)
        response = self.client.get(self.url('video_guided_run', run))
        self.assertContains(response, 'Role for gameplay-camera.mp4')
        self.assertNotContains(response, 'Role for gameplay.mp4')
        self.assertContains(response, 'Refresh status')
        self.assertContains(response, 'guided-status.js')
        self.assertContains(response, 'data-status-url=')
        self.assertContains(response, 'id="guided-decision"')
        self.assertContains(response, f'name="revision" value="{run.revision}"')
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        decision_url = self.url('video_guided_decision', run)
        self.assertEqual(self.client.get(decision_url).status_code, 405)
        response = self.client.post(decision_url, {'revision': run.revision - 1, 'role_1': 'facecam'})
        self.assertContains(response, 'The run changed')
        response = self.client.post(decision_url, {'revision': run.revision, 'role_1': 'facecam'})
        self.assertEqual(response.status_code, 302)
        run.refresh_from_db()
        self.assertEqual(run.decision['answer'], {'gameplay.mp4': 'gameplay', 'gameplay-camera.mp4': 'facecam'})

    def test_pairing_chronology_evidence_and_scoped_answer(self):
        run = self.create([self.source('gameplay.mp4'), self.source('gameplay-two.mp4'), self.source('camera.mp4')])
        with patch.object(auto, 'probe_media', side_effect=self.metadata):
            self.assertTrue(run_next_job())
            self.assertTrue(run_next_job())
        run.refresh_from_db()
        details = auto.get_run_decision_details(self.project.pk, run.pk)
        self.assertEqual(details['kind'], 'sources')
        response = self.client.get(self.url('video_guided_run', run))
        self.assertContains(response, 'Chronology evidence')
        self.assertContains(response, 'Pairing evidence')
        self.assertContains(response, 'camera starts later')
        games = details['answer_options']['gameplay_asset_ids']
        camera = details['answer_options']['facecam_asset_ids'][0]
        data = {'revision': run.revision}
        for position, pk in enumerate(games, 1):
            data.update({f'order_{pk}': 3 - position, f'camera_{pk}': str(camera),
                         f'offset_{pk}': 500})
        bad = {**data, f'camera_{games[0]}': '99999999'}
        self.assertEqual(self.client.post(self.url('video_guided_decision', run), bad).status_code, 200)
        self.assertEqual(self.client.post(self.url('video_guided_decision', run), data).status_code, 302)
        run.refresh_from_db()
        self.assertEqual(run.decision['answer']['order'], list(reversed(games)))
        self.assertEqual(run.decision['answer']['pairs'][0]['offset_ms'], 500)

    def test_status_allowlist_scope_and_post_actions(self):
        run = self.create([self.source('gameplay.mp4')])
        VideoRun.objects.filter(pk=run.pk).update(input_snapshot=[{'secret': '/private/path'}])
        response = self.client.get(self.url('video_guided_run_status', run))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('/private/path', response.content.decode())
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(set(response.json()), {
            'id', 'status', 'revision', 'message', 'progress', 'warnings', 'error',
            'created_at', 'started_at', 'completed_at', 'decision', 'flags', 'phases',
        })
        foreign = reverse('video_guided_run_status', kwargs={'project_id': self.other.pk, 'run_id': run.pk})
        self.assertEqual(self.client.get(foreign).status_code, 404)
        for name in ('video_guided_run', 'video_guided_tracks', 'video_guided_download'):
            foreign = reverse(name, kwargs={'project_id': self.other.pk, 'run_id': run.pk})
            self.assertEqual(self.client.get(foreign).status_code, 404)
        foreign = reverse('video_guided_action', kwargs={
            'project_id': self.other.pk, 'run_id': run.pk, 'action': 'cancel',
        })
        self.assertEqual(self.client.post(foreign, {'revision': run.revision}).status_code, 404)
        cancel = self.url('video_guided_action', run, action='cancel')
        self.assertEqual(self.client.get(cancel).status_code, 405)
        self.assertEqual(self.client.post(cancel, {'revision': run.revision}).status_code, 302)
        run.refresh_from_db()
        self.assertEqual(run.status, VideoRun.CANCELLED)
        self.assertEqual(self.client.post(self.url('video_guided_action', run, action='retry'),
                                          {'revision': run.revision}).status_code, 302)
        run.refresh_from_db()
        self.assertEqual(run.status, VideoRun.CANCELLED)

    def test_retry_queues_background_validation_and_stale_cancel_is_rejected(self):
        run = self.create([self.source('gameplay.mp4')])
        with patch.object(auto, 'probe_media', side_effect=self.metadata):
            self.assertTrue(run_next_job())
            self.assertTrue(run_next_job())
        with patch.object(auto, '_provider', side_effect=auto.AutoRunError(
            'Check the local model and retry.',
        )):
            self.assertTrue(run_next_job())
        run.refresh_from_db()
        self.assertEqual(run.status, VideoRun.AWAITING_DECISION)
        page = self.client.get(self.url('video_guided_run', run))
        self.assertContains(page, 'Check the local model and retry.')
        self.assertContains(page, 'Retry with background validation')
        cancel = self.url('video_guided_action', run, action='cancel')
        self.client.post(cancel, {'revision': run.revision - 1})
        run.refresh_from_db()
        self.assertEqual(run.status, VideoRun.AWAITING_DECISION)
        retry = self.url('video_guided_action', run, action='retry')
        self.assertEqual(Client(enforce_csrf_checks=True).post(retry, {'revision': run.revision}).status_code, 403)
        with patch.object(auto, '_content_sha256', side_effect=AssertionError('retry read media')):
            self.assertEqual(self.client.post(retry, {'revision': run.revision}).status_code, 302)
        run.refresh_from_db()
        self.assertEqual(run.status, VideoRun.RUNNING)
        self.assertTrue(auto.get_automated_run_status(self.project.pk, run.pk)['flags']['validation_pending'])

    def test_no_js_status_and_safe_failure_messages(self):
        run = self.create([self.source('gameplay.mp4')])
        with patch.object(auto, 'OllamaService', side_effect=AssertionError('model called')):
            page = self.client.get(self.url('video_guided_run', run))
        self.assertContains(page, 'Refresh status')
        self.assertContains(page, '<progress id="guided-progress" max="100"></progress>')
        self.assertContains(page, 'guided-status.js')
        self.assertContains(page, 'data-status-url=')
        with patch.object(auto, 'get_run_decision_details', side_effect=auto.AutoRunError('/private/secret')):
            page = self.client.get(self.url('video_guided_run', run))
        self.assertContains(page, 'Decision details are unavailable')
        self.assertNotContains(page, '/private/secret')
        with patch('apps.video_editor.views.list_inbox_files', side_effect=OSError('/private/secret')):
            response = self.client.get(self.url('video_guided_runs'))
        self.assertEqual(response.status_code, 503)
        self.assertNotContains(response, '/private/secret', status_code=503)

    def test_terminal_pages_keep_manual_refresh_without_polling(self):
        run = self.create([self.source('gameplay.mp4')])
        for state in (VideoRun.COMPLETED, VideoRun.FAILED, VideoRun.CANCELLED):
            with self.subTest(state=state):
                VideoRun.objects.filter(pk=run.pk).update(status=state)
                response = self.client.get(self.url('video_guided_run', run))
                self.assertContains(response, 'Refresh status')
                self.assertNotContains(response, 'guided-status.js')
                self.assertNotContains(response, 'data-status-url=')
                self.assertNotContains(response, 'id="guided-cancel"')

    def test_tracks_revision_and_download_integrity(self):
        run = self.completed_run()
        url = self.url('video_guided_tracks', run)
        with patch.object(auto, '_content_sha256', side_effect=AssertionError('GET read media')):
            response = self.client.get(url)
        self.assertContains(response, 'Synthetic highlight')
        self.assertContains(response, 'Linear amplitude')
        self.assertContains(response, 'source seconds')
        key = str(uuid4())
        data = {
            'revision': run.revision, 'idempotency_key': key,
            'gameplay_gain': '0.75', 'camera_gain': '0.25',
            'include_0': 'on', 'start_0': '0.250', 'end_0': '1.000',
        }
        with patch.object(auto, '_content_sha256', side_effect=AssertionError('POST read media')):
            response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        revised = self.project.runs.exclude(pk=run.pk).get()
        self.assertEqual(revised.audio_levels, {'gameplay': '0.75', 'camera': '0.25'})
        self.assertEqual(revised.request['adjustments'][0]['start_seconds'], '0.250')
        self.assertEqual(self.client.post(url, data)['Location'], response['Location'])
        self.assertEqual(self.project.runs.count(), 2)
        download = self.url('video_guided_download', run)
        response = self.client.get(download)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b''.join(response.streaming_content), b'synthetic MP4')
        job = run.phases.get(name='render').jobs.get(job_type=VideoJob.RENDER)
        output = self.root / job.output_relative_path
        output.write_bytes(b'tampered')
        self.assertEqual(self.client.get(download).status_code, 404)
        self.assertEqual(self.client.get(reverse('video_guided_download', kwargs={
            'project_id': self.other.pk, 'run_id': run.pk,
        })).status_code, 404)
        VideoJob.objects.filter(pk=job.pk).update(output_sha256=None)
        self.assertEqual(self.client.get(download).status_code, 404)
        VideoJob.objects.filter(pk=job.pk).update(
            output_sha256=hashlib.sha256(b'tampered').hexdigest(), output_relative_path='../outside.mp4',
        )
        self.assertEqual(self.client.get(download).status_code, 404)
        VideoJob.objects.filter(pk=job.pk).update(output_relative_path=job.output_relative_path)
        output.unlink()
        target = self.root / 'other.mp4'
        target.write_bytes(b'tampered')
        try:
            output.symlink_to(target)
        except OSError as exc:
            if getattr(exc, 'winerror', None) != 1314:
                raise
        else:
            self.assertEqual(self.client.get(download).status_code, 404)

    def test_invalid_track_controls_are_visible_and_do_not_create_run(self):
        run = self.completed_run()
        response = self.client.post(self.url('video_guided_tracks', run), {
            'revision': run.revision, 'idempotency_key': str(uuid4()),
            'gameplay_gain': '4.1', 'camera_gain': '0.25',
            'include_0': 'on', 'start_0': '0.9', 'end_0': '0.2',
        })
        self.assertContains(response, 'Please correct these errors')
        self.assertContains(response, 'End must be after start.')
        self.assertContains(response, 'aria-invalid="true"')
        self.assertEqual(self.project.runs.count(), 1)
