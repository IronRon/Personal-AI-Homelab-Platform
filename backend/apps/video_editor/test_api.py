from decimal import Decimal
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
import hashlib
import sqlite3
import tempfile
from pathlib import Path
from threading import Barrier
from unittest.mock import patch
from contextlib import ExitStack
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import OperationalError, close_old_connections, connection
from django.middleware.csrf import get_token
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import include, path
from django.utils import timezone
from rest_framework.decorators import api_view
from rest_framework.response import Response

from apps.video_editor.models import AudioAnalysis, AudioCue, DraftSuggestion, MediaAsset, Transcript, TranscriptSegment, VideoClip, VideoCreatePreparation, VideoDraft, VideoFrame, VideoJob, VideoPairing, VideoProject, VideoRun
from apps.video_editor.services import automated_run, jobs
from apps.video_editor.services import drafting
from apps.assistant.services.ollama import OllamaChatResponse
from apps.core.models import APIIdempotencyRecord
from apps.video_editor.services.run_render import run_output_path
from apps.video_editor.services.render_options import GRAPHICS_DISABLED_MESSAGE
from apps.video_editor.views import _supports_secure_downloads

@api_view(['GET'])
def csrf_token(request):
    return Response({'token': get_token(request._request)})


urlpatterns = [
    path('api/v1/video/', include('apps.video_editor.api.urls')),
    path('token/', csrf_token),
]


@override_settings(ROOT_URLCONF=__name__, HOMELAB_OWNER_USERNAME='video-owner')
class VideoAPITests(TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='video-api-fixture-')
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        inbox = root / 'inbox'
        inbox.mkdir()
        (inbox / 'synthetic.mp4').write_bytes(b'synthetic API fixture')
        local = override_settings(VIDEO_EDITOR_STORAGE_ROOT=root, VIDEO_EDITOR_INBOX=inbox)
        local.enable()
        self.addCleanup(local.disable)
        self.owner = get_user_model().objects.create_user(username='video-owner', password='synthetic')
        self.other = get_user_model().objects.create_user(username='other', password='synthetic')
        self.project = VideoProject.objects.create(name='Synthetic')
        self.second = VideoProject.objects.create(name='Other project')
        self.asset = MediaAsset.objects.create(
            project=self.project, role='gameplay', original_filename='synthetic.mp4',
            relative_path='projects/synthetic/source/synthetic.mp4', sha256='a' * 64,
            duration_seconds=Decimal('60.000'), video_codec='h264', audio_codec='aac',
        )
        self.base = f'/api/v1/video/projects/{self.project.pk}/'
        self.client.force_login(self.owner)

    def post_json(self, url, payload):
        return self.client.post(url, payload, content_type='application/json')

    def write_json(self, method, url, payload, *, key=None, client=None):
        return getattr(client or self.client, method.lower())(
            url, payload, content_type='application/json', HTTP_IDEMPOTENCY_KEY=key or str(uuid4()),
        )

    def test_authentication_and_csrf(self):
        anonymous = Client()
        self.assertIn(anonymous.get(self.base).status_code, (401, 403))
        denied = Client()
        denied.force_login(self.other)
        self.assertEqual(denied.get(self.base).status_code, 403)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        self.assertEqual(client.post(self.base + 'render/', {}, content_type='application/json').status_code, 403)
        token = client.get('/token/').json()['token']
        response = client.post(self.base + 'render/', {}, content_type='application/json', HTTP_X_CSRFTOKEN=token)
        self.assertNotEqual(response.status_code, 403)

    def test_projects_and_scoped_assets_do_not_disclose_paths(self):
        response = self.client.get('/api/v1/video/projects/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['data']), 2)
        response = self.client.get(self.base + 'assets/')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('relative_path', response.content.decode())
        self.assertNotIn('sha256', response.content.decode())
        response = self.write_json('post', '/api/v1/video/projects/', {
            'name': 'New', 'review_mode': 'manual', 'target_duration_seconds': 60,
        })
        self.assertEqual(response.status_code, 201)
        response = self.write_json('patch', self.base, {'name': 'Renamed', 'revision': 0})
        self.assertEqual(response.status_code, 200)
        self.project.refresh_from_db()
        self.assertEqual(self.project.name, 'Renamed')
        self.assertEqual(self.post_json(self.base + 'assets/', {}).status_code, 405)

    def test_project_replay_conflict_authorization_and_csrf(self):
        url = '/api/v1/video/projects/'
        payload = {'name': 'Replay project', 'review_mode': 'manual', 'target_duration_seconds': 60}
        key = str(uuid4())
        first = self.write_json('post', url, payload, key=key)
        replay = self.write_json('post', url, payload, key=key)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(replay.content, first.content)
        self.assertEqual(VideoProject.objects.filter(name='Replay project').count(), 1)
        self.assertEqual(self.write_json('post', url, {**payload, 'name': 'Changed'}, key=key).status_code, 409)
        self.assertEqual(self.write_json('patch', self.base, {'revision': 0, 'name': 'Changed'},
                                         key=key).status_code, 409)
        self.assertEqual(self.client.post(url, payload, content_type='application/json').status_code, 400)
        self.assertEqual(self.client.post(url, payload, content_type='application/json',
                                          HTTP_IDEMPOTENCY_KEY='bad key').status_code, 400)
        anonymous = Client()
        self.assertIn(self.write_json('post', url, payload, key=key, client=anonymous).status_code, (401, 403))
        denied = Client()
        denied.force_login(self.other)
        self.assertEqual(self.write_json('post', url, payload, key=key, client=denied).status_code, 403)
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.owner)
        self.assertEqual(self.write_json('post', url, payload, key=key, client=browser).status_code, 403)
        token = browser.get('/token/').json()['token']
        replay = browser.post(url, payload, content_type='application/json',
                              HTTP_IDEMPOTENCY_KEY=key, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(replay.content, first.content)

    def test_clip_create_delete_replay_and_scoping(self):
        url = self.base + 'clips/'
        payload = {'revision': 0, 'gameplay_asset': self.asset.pk, 'start_seconds': 1, 'end_seconds': 2}
        key = str(uuid4())
        first = self.write_json('post', url, payload, key=key)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(self.write_json('post', url, payload, key=key).content, first.content)
        self.assertEqual(VideoClip.objects.count(), 1)
        self.assertEqual(self.write_json('post', url, {**payload, 'end_seconds': 3}, key=key).status_code, 409)
        self.assertEqual(self.write_json('post', url, payload).status_code, 409)
        clip_id = first.json()['data']['id']
        wrong = f'/api/v1/video/projects/{self.second.pk}/clips/{clip_id}/'
        self.assertEqual(self.write_json('patch', wrong, {'revision': 0, 'title': 'wrong'}).status_code, 404)
        self.assertEqual(self.write_json('delete', wrong, {'revision': 0}).status_code, 404)
        missing = f'/api/v1/video/projects/{uuid4()}/clips/{clip_id}/'
        self.assertEqual(self.write_json('delete', missing, {'revision': 0}).status_code, 404)
        key = str(uuid4())
        removed = self.write_json('delete', url + f'{clip_id}/', {'revision': 1}, key=key)
        self.assertEqual(removed.status_code, 200)
        self.assertEqual(self.write_json('delete', url + f'{clip_id}/', {'revision': 1}, key=key).content,
                         removed.content)
        self.assertFalse(VideoClip.objects.exists())
        self.assertEqual(self.write_json('delete', url + f'{clip_id}/', {'revision': 2}).status_code, 404)

    def test_fenced_mutations_reject_stale_and_preserve_noop_revision(self):
        camera = MediaAsset.objects.create(
            project=self.project, role='facecam', original_filename='camera.mp4',
            relative_path='projects/synthetic/source/camera.mp4', sha256='b' * 64,
        )
        clip = VideoClip.objects.create(project=self.project, gameplay_asset=self.asset,
                                        start_seconds=1, end_seconds=2)
        pairing = self.base + f'assets/{self.asset.pk}/pairing/'
        actions = [
            ('patch', self.base, {'revision': 0, 'name': 'Updated'}),
            ('patch', self.base + 'settings/', {'revision': 1, 'facecam_sync_offset_ms': 100}),
            ('put', pairing, {'revision': 2, 'facecam_asset': camera.pk, 'sync_offset_ms': 50}),
            ('patch', self.base + f'clips/{clip.pk}/', {'revision': 3, 'title': 'New'}),
        ]
        for method, url, payload in actions:
            with self.subTest(url=url):
                key = str(uuid4())
                result = self.write_json(method, url, payload, key=key)
                self.assertEqual(result.status_code, 200)
                self.assertEqual(self.write_json(method, url, payload, key=key).content, result.content)
                self.assertEqual(self.write_json(method, url, payload).status_code, 409)
                noop = self.write_json(method, url, {**payload, 'revision': payload['revision'] + 1})
                self.assertEqual(noop.status_code, 200)
                self.assertEqual(noop.json()['data']['revision'], payload['revision'] + 1)
        self.project.refresh_from_db()
        self.assertEqual(self.project.workflow_revision, 4)

    def test_maximum_revision_allows_noop_but_rejects_mutation(self):
        maximum = 9223372036854775807
        VideoProject.objects.filter(pk=self.project.pk).update(workflow_revision=maximum)
        noop = self.write_json('patch', self.base, {'revision': maximum, 'name': self.project.name})
        self.assertEqual(noop.status_code, 200)
        self.assertEqual(self.write_json('patch', self.base, {'revision': maximum, 'name': 'Changed'}).status_code,
                         409)
        self.project.refresh_from_db()
        self.assertEqual((self.project.name, self.project.workflow_revision), ('Synthetic', maximum))

    def test_invalid_revision_and_validation_failure_do_not_commit(self):
        for revision in (None, True, '0', -1, 9223372036854775808):
            with self.subTest(revision=revision):
                result = self.write_json('patch', self.base, {'revision': revision, 'name': 'Changed'})
                self.assertEqual(result.status_code, 400)
        endpoint = self.base + f'assets/{self.asset.pk}/pairing/'
        with patch.object(VideoPairing, 'full_clean', side_effect=[None, DjangoValidationError('private')]):
            result = self.write_json('put', endpoint, {'revision': 0, 'facecam_asset': None, 'sync_offset_ms': 0})
        self.assertEqual(result.status_code, 400)
        self.assertNotIn('private', result.content.decode())
        self.project.refresh_from_db()
        self.assertEqual(self.project.workflow_revision, 0)
        self.assertFalse(VideoPairing.objects.exists())

    def test_failed_clip_save_rolls_back_revision_and_key(self):
        payload = {'revision': 0, 'gameplay_asset': self.asset.pk, 'start_seconds': 1, 'end_seconds': 2}
        key = str(uuid4())
        with patch.object(VideoClip, 'save', side_effect=RuntimeError('synthetic private failure')):
            result = self.write_json('post', self.base + 'clips/', payload, key=key)
        self.assertEqual(result.status_code, 500)
        self.assertNotIn('private', result.content.decode())
        self.project.refresh_from_db()
        self.assertEqual(self.project.workflow_revision, 0)
        self.assertFalse(VideoClip.objects.exists())
        self.assertEqual(self.write_json('post', self.base + 'clips/', payload, key=key).status_code, 201)

    def test_idempotent_callbacks_register_no_on_commit_hooks(self):
        with patch('django.db.transaction.on_commit', side_effect=AssertionError('unexpected commit callback')):
            created = self.write_json('post', self.base + 'clips/', {
                'revision': 0, 'gameplay_asset': self.asset.pk, 'start_seconds': 1, 'end_seconds': 2,
            })
            self.assertEqual(created.status_code, 201)
            clip_id = created.json()['data']['id']
            self.assertEqual(self.write_json('patch', self.base + f'clips/{clip_id}/',
                                             {'revision': 1, 'included': False}).status_code, 200)
            self.assertEqual(self.write_json('delete', self.base + f'clips/{clip_id}/',
                                             {'revision': 2}).status_code, 200)

    def test_clips_validate_source_time_and_cross_project(self):
        payload = {'gameplay_asset': self.asset.pk, 'start_seconds': '1.000', 'end_seconds': '10.000'}
        response = self.write_json('post', self.base + 'clips/', {**payload, 'revision': 0})
        self.assertEqual(response.status_code, 201)
        clip_id = response.json()['data']['id']
        bad = self.write_json('post', self.base + 'clips/', {**payload, 'revision': 1, 'end_seconds': '61'})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.json()['error']['code'], 'validation_error')
        wrong = f'/api/v1/video/projects/{self.second.pk}/'
        self.assertEqual(self.write_json('post', wrong + 'clips/', {**payload, 'revision': 0}).status_code, 400)
        self.assertEqual(self.client.get(wrong + f'clips/{clip_id}/').status_code, 404)
        patched = self.write_json('patch', self.base + f'clips/{clip_id}/', {'included': False, 'revision': 1})
        self.assertEqual(patched.status_code, 200)
        self.assertFalse(self.client.get(self.base + f'clips/{clip_id}/').json()['data']['included'])
        self.assertEqual(self.write_json('delete', self.base + f'clips/{clip_id}/', {'revision': 2}).status_code, 200)

    def test_analysis_queue_is_scoped_and_rejects_duplicate_active_jobs(self):
        response = self.post_json(self.base + f'assets/{self.asset.pk}/frames/', {'interval_seconds': 10})
        self.assertEqual(response.status_code, 202)
        job_id = response.json()['data']['id']
        response = self.post_json(self.base + f'assets/{self.asset.pk}/frames/', {'interval_seconds': 10})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(VideoJob.objects.filter(job_type=VideoJob.EXTRACT_FRAMES).count(), 1)
        wrong = f'/api/v1/video/projects/{self.second.pk}/'
        self.assertEqual(self.client.get(wrong + f'jobs/{job_id}/').status_code, 404)
        self.assertEqual(self.post_json(wrong + f'assets/{self.asset.pk}/transcribe/', {}).status_code, 404)
        self.assertEqual(self.post_json(self.base + f'assets/{self.asset.pk}/frames/',
                                        {'interval_seconds': 0}).status_code, 400)
        self.assertEqual(self.post_json(self.base + f'assets/{self.asset.pk}/audio/',
                                        {'loud_threshold_db': -40, 'quiet_threshold_db': -12}).status_code, 400)

    def test_job_status_masks_internal_fields(self):
        job = VideoJob.objects.create(project=self.project, asset=self.asset, job_type=VideoJob.TRANSCRIBE,
                                      message='/private/path', error_message='secret provider response',
                                      worker_token='private-token')
        result = self.client.get(self.base + f'jobs/{job.pk}/').content.decode()
        for secret in ('private/path', 'secret provider', 'private-token', 'relative_path'):
            self.assertNotIn(secret, result)

    def test_job_detail_active_progress_timestamps_and_no_output(self):
        started = timezone.now()
        job = VideoJob.objects.create(
            project=self.project, asset=self.asset, job_type=VideoJob.TRANSCRIBE,
            status=VideoJob.RUNNING, progress=37, started_at=started,
            message='/private/source.mp4', error_message='private provider payload',
            output_relative_path='/private/output.mp4', output_sha256='a' * 64,
        )
        url = self.base + f'jobs/{job.pk}/'
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        result = response.json()['data']
        self.assertEqual((result['id'], result['status'], result['progress']), (job.pk, 'running', 37))
        self.assertEqual(result['asset_id'], self.asset.pk)
        self.assertIsNone(result['run_id'])
        self.assertIsNotNone(result['created_at'])
        self.assertEqual(result['started_at'], started.isoformat().replace('+00:00', 'Z'))
        self.assertIsNone(result['completed_at'])
        self.assertIsNone(result['error_code'])
        self.assertFalse(result['cancellation_available'])
        self.assertFalse(result['cancel_requested'])
        self.assertFalse(result['output_available'])
        self.assertIsNone(result['output'])
        for secret in ('/private/', 'provider payload', 'relative_path', 'sha256', 'a' * 64):
            self.assertNotIn(secret, response.content.decode())
        VideoJob.objects.filter(pk=job.pk).update(progress=None, cancel_requested_at=started)
        result = self.client.get(url).json()['data']
        self.assertIsNone(result['progress'])
        self.assertTrue(result['cancel_requested'])
        self.assertFalse(result['cancellation_available'])
        wrong = f'/api/v1/video/projects/{self.second.pk}/jobs/{job.pk}/'
        self.assertEqual(self.client.get(wrong).status_code, 404)

    def test_job_detail_failed_errors_are_exact_allowlist_only(self):
        completed = timezone.now()
        job = VideoJob.objects.create(
            project=self.project, job_type=VideoJob.RENDER, status=VideoJob.FAILED,
            completed_at=completed,
        )
        url = self.base + f'jobs/{job.pk}/'
        for message, code in (
            (GRAPHICS_DISABLED_MESSAGE, 'external_graphics_disabled'),
            (jobs.LEGACY_JOB_FAILURE_MESSAGE, 'job_failed'),
            (GRAPHICS_DISABLED_MESSAGE + ' /private/provider', None),
            ('/private/source.mp4: secret provider response', None),
            ('', None),
        ):
            with self.subTest(code=code, message=message):
                VideoJob.objects.filter(pk=job.pk).update(error_message=message)
                response = self.client.get(url)
                result = response.json()['data']
                self.assertEqual(result['error_code'], code)
                self.assertEqual(result['completed_at'], completed.isoformat().replace('+00:00', 'Z'))
                self.assertFalse(result['output_available'])
                self.assertFalse(result['cancellation_available'])
                for secret in ('/private/', 'provider response', 'error_message', 'diagnostics'):
                    self.assertNotIn(secret, response.content.decode())
        VideoJob.objects.filter(pk=job.pk).update(status=VideoJob.COMPLETED,
                                                 error_message=GRAPHICS_DISABLED_MESSAGE)
        self.assertIsNone(self.client.get(url).json()['data']['error_code'])

    def test_job_detail_completed_output_is_verified_and_downloadable(self):
        payload = b'synthetic rendered output'
        digest = hashlib.sha256(payload).hexdigest()
        job = VideoJob.objects.create(
            project=self.project, job_type=VideoJob.RENDER, status=VideoJob.COMPLETED,
            progress=100, completed_at=timezone.now(), output_sha256=digest,
        )
        output = (settings.VIDEO_EDITOR_STORAGE_ROOT / 'projects' / str(self.project.pk)
                  / 'renders' / f'highlights-{job.pk}.mp4')
        output.parent.mkdir(parents=True)
        output.write_bytes(payload)
        relative = output.relative_to(settings.VIDEO_EDITOR_STORAGE_ROOT).as_posix()
        VideoJob.objects.filter(pk=job.pk).update(output_relative_path=relative)
        url = self.base + f'jobs/{job.pk}/'
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        result = response.json()['data']
        secure_downloads = _supports_secure_downloads()
        self.assertEqual(result['output_available'], secure_downloads)
        self.assertFalse(result['cancellation_available'])

        download_url = self.base + f'jobs/{job.pk}/download/'

        if secure_downloads:
            self.assertEqual(result['output'], {
                'filename': f'highlights-{job.pk}.mp4', 'content_type': 'video/mp4',
                'size_bytes': len(payload), 'download_url': download_url,
            })

            download = self.client.get(download_url)
            self.assertEqual(download.status_code, 200)
            try:
                self.assertEqual(b''.join(download.streaming_content), payload)
            finally:
                download.close()
        else:
            self.assertIsNone(result['output'])

        # macOS can resolve a lexical /tmp path through /private/tmp.
        for secret in (str(output), str(output.resolve()), relative, digest, 'relative_path', 'sha256'):
            self.assertNotIn(secret, response.content.decode())
        with patch('apps.video_editor.api.views._standalone_render_download',
                   side_effect=AssertionError('Job lists must not hash output')):
            self.assertEqual(self.client.get(self.base + 'jobs/').status_code, 200)
        with patch('apps.video_editor.views._supports_secure_downloads', return_value=False):
            self.assertFalse(self.client.get(url).json()['data']['output_available'])
        for fields in (
            {'output_relative_path': '../private.mp4'},
            {'output_relative_path': relative, 'output_sha256': 'b' * 64},
            {'output_sha256': 'invalid-private-hash'},
            {'output_sha256': None},
            {'output_sha256': digest, 'status': VideoJob.RUNNING},
            {'status': VideoJob.COMPLETED, 'job_type': VideoJob.TRANSCRIBE},
        ):
            VideoJob.objects.filter(pk=job.pk).update(**fields)
            result = self.client.get(url).json()['data']
            self.assertFalse(result['output_available'])
            self.assertIsNone(result['output'])
        VideoJob.objects.filter(pk=job.pk).update(job_type=VideoJob.RENDER)
        for contents in (b'changed output', b''):
            output.write_bytes(contents)
            self.assertFalse(self.client.get(url).json()['data']['output_available'])
        output.unlink()
        self.assertFalse(self.client.get(url).json()['data']['output_available'])
        elsewhere = settings.VIDEO_EDITOR_STORAGE_ROOT / 'private.mp4'
        elsewhere.write_bytes(payload)

        try:
            output.symlink_to(elsewhere)
        except OSError:
            # Creating symlinks may require elevated privileges on Windows.
            pass
        else:
            self.assertFalse(self.client.get(url).json()['data']['output_available'])

    def test_job_detail_cancellation_availability_matches_standalone_action(self):
        job = VideoJob.objects.create(project=self.project, asset=self.asset, job_type=VideoJob.TRANSCRIBE)
        url = self.base + f'jobs/{job.pk}/'
        self.assertTrue(self.client.get(url).json()['data']['cancellation_available'])
        self.assertEqual(self.post_json(url + 'cancel/', {}).status_code, 200)
        result = self.client.get(url).json()['data']
        self.assertEqual(result['status'], VideoJob.CANCELLED)
        self.assertTrue(result['cancel_requested'])
        self.assertFalse(result['cancellation_available'])
        self.assertIsNotNone(result['completed_at'])
        for status in (VideoJob.RUNNING, VideoJob.FAILED, VideoJob.COMPLETED):
            VideoJob.objects.filter(pk=job.pk).update(status=status, cancel_requested_at=None)
            self.assertFalse(self.client.get(url).json()['data']['cancellation_available'])
            self.assertEqual(self.post_json(url + 'cancel/', {}).status_code, 409)
        VideoJob.objects.filter(pk=job.pk).update(status=VideoJob.QUEUED, job_type=VideoJob.AUTO_RUN)
        self.assertFalse(self.client.get(url).json()['data']['cancellation_available'])
        self.assertEqual(self.post_json(url + 'cancel/', {}).status_code, 409)

    def test_render_failures_are_safe(self):
        with patch.object(jobs, 'enqueue_render', side_effect=ValueError('/private/path')):
            result = self.post_json(self.base + 'render/', {})
        self.assertEqual(result.status_code, 400)
        self.assertNotIn('/private/path', result.content.decode())
        with patch.object(jobs, 'enqueue_render', side_effect=jobs.QueueConflict('private')):
            result = self.post_json(self.base + 'render/', {})
        self.assertEqual(result.status_code, 409)
        self.assertNotIn('private', result.content.decode())

    def test_draft_boolean_consent_requires_actual_json_booleans(self):
        with patch('apps.video_editor.services.drafting.build_draft_chunks') as preflight:
            for field in ('auto_approve', 'include_vision', 'include_graphics'):
                for value in ('no', 'true', 'false', 0, 1, None, [], {}):
                    with self.subTest(field=field, value=value):
                        response = self.post_json(self.base + 'drafts/', {
                            'gameplay_asset': self.asset.pk, field: value,
                        })
                        self.assertEqual(response.status_code, 400)
                        self.assertFalse(VideoJob.objects.exists())
            response = self.post_json(self.base + 'drafts/', {
                'gameplay_asset': self.asset.pk, 'auto_approve': True,
            })
            preflight.assert_not_called()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['error']['code'], 'auto_approval_unavailable')
        self.assertFalse(VideoJob.objects.exists())
        self.assertFalse(VideoClip.objects.exists())

    def test_auto_approval_repeated_or_stale_request_never_creates_work(self):
        old = VideoJob.objects.create(project=self.project, asset=self.asset, job_type=VideoJob.DRAFT,
                                      status=VideoJob.COMPLETED)
        VideoClip.objects.create(project=self.project, gameplay_asset=self.asset, start_seconds=1, end_seconds=2)
        payload = {'gameplay_asset': self.asset.pk, 'auto_approve': True}
        with patch.object(jobs, 'enqueue_draft') as enqueue:
            for _ in range(2):
                result = self.post_json(self.base + 'drafts/', payload)
                self.assertEqual(result.status_code, 409)
                self.assertEqual(result.json()['error']['code'], 'auto_approval_unavailable')
            enqueue.assert_not_called()
        self.assertEqual(list(VideoJob.objects.values_list('pk', flat=True)), [old.pk])
        self.assertEqual(VideoClip.objects.count(), 1)
        self.assertFalse(VideoJob.objects.filter(job_type=VideoJob.RENDER).exists())

    def test_clip_order_is_absolute_revision_fenced_and_scoped(self):
        first = VideoClip.objects.create(project=self.project, gameplay_asset=self.asset,
                                         start_seconds=1, end_seconds=2, position=0)
        second = VideoClip.objects.create(project=self.project, gameplay_asset=self.asset,
                                          start_seconds=3, end_seconds=4, position=1)
        original = self.client.get(self.base + 'clips/').json()
        revision = original['revision']
        url = self.base + 'clips/order/'
        payload = {'revision': revision, 'clip_ids': [second.pk, first.pk]}
        key = str(uuid4())
        result = self.write_json('put', url, payload, key=key)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()['data']['revision'], revision + 1)
        lost = self.write_json('put', url, payload, key=key)
        self.assertEqual(lost.content, result.content)
        self.assertEqual(self.write_json('put', url, payload).status_code, 409)
        self.assertEqual(list(self.project.clips.values_list('pk', flat=True)), [second.pk, first.pk])
        wrong = f'/api/v1/video/projects/{self.second.pk}/clips/order/'
        self.assertEqual(self.write_json('put', wrong, {'revision': 0, 'clip_ids': [first.pk, second.pk]}).status_code, 400)
        self.assertEqual(self.write_json('put', url, {'revision': revision + 1, 'clip_ids': [first.pk, first.pk]}).status_code, 400)
        self.assertEqual(self.write_json('put', url, {'revision': revision + 1, 'clip_ids': [first.pk]}).status_code, 400)
        self.project.refresh_from_db()
        self.assertEqual(self.project.workflow_revision, revision + 1)
        self.assertEqual(self.write_json('patch', self.base + f'clips/{first.pk}/',
                                         {'included': False, 'revision': revision + 1}).status_code, 200)
        self.assertEqual(self.write_json('put', url, {'revision': revision + 1, 'clip_ids': [first.pk, second.pk]}).status_code, 409)
        self.assertEqual(list(self.project.clips.values_list('pk', flat=True)), [second.pk, first.pk])

    def test_clip_pages_require_the_first_revision_across_a_concurrent_reorder(self):
        VideoClip.objects.bulk_create([
            VideoClip(project=self.project, gameplay_asset=self.asset, start_seconds=1,
                      end_seconds=2, position=index) for index in range(52)
        ])
        other_client = Client()
        other_client.force_login(self.owner)
        url = self.base + 'clips/'
        first = self.client.get(url).json()
        cursor, revision = first['next'], first['revision']
        self.assertEqual(len(first['data']), 50)
        second = self.client.get(url, {'after': cursor, 'revision': revision})
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(second.json()['data']), 2)
        unchanged_ids = list(self.project.clips.values_list('pk', flat=True))
        noop = self.write_json('put', url + 'order/', {'revision': revision, 'clip_ids': unchanged_ids},
                               client=other_client)
        self.assertEqual(noop.status_code, 200)
        self.assertEqual(noop.json()['data']['revision'], revision)
        self.assertEqual(self.client.get(url, {'after': cursor, 'revision': revision}).status_code, 200)
        self.assertEqual(self.client.get(url, {'after': cursor}).status_code, 400)
        self.assertEqual(self.client.get(url, {'after': cursor, 'revision': 'invalid'}).status_code, 400)
        tampered = cursor[:-1] + ('a' if cursor[-1] != 'a' else 'b')
        self.assertEqual(self.client.get(url, {'after': tampered, 'revision': revision}).status_code, 400)
        ids = list(self.project.clips.order_by('-position').values_list('pk', flat=True))
        reorder = self.write_json('put', url + 'order/', {'revision': revision, 'clip_ids': ids},
                                  client=other_client)
        self.assertEqual(reorder.status_code, 200)
        for requested_revision in (revision, revision + 1):
            page = self.client.get(url, {'after': cursor, 'revision': requested_revision})
            self.assertEqual(page.status_code, 409)
        self.assertEqual(self.write_json('put', url + 'order/', {'revision': revision, 'clip_ids': ids[::-1]}).status_code, 409)
        self.assertEqual(list(self.project.clips.values_list('pk', flat=True)), ids)
        denied = Client()
        denied.force_login(self.other)
        self.assertEqual(denied.get(url, {'after': cursor, 'revision': revision}).status_code, 403)
        wrong = f'/api/v1/video/projects/{self.second.pk}/clips/'
        self.assertEqual(self.client.get(wrong, {'after': cursor, 'revision': revision}).status_code, 400)

    def test_clip_listing_traverses_more_than_reorder_limit(self):
        VideoClip.objects.bulk_create([
            VideoClip(project=self.project, gameplay_asset=self.asset, start_seconds=1,
                      end_seconds=2, position=index // 3) for index in range(552)
        ])
        url = self.base + 'clips/'
        expected = list(self.project.clips.values_list('pk', flat=True))
        seen, cursor, revision = [], None, None
        while True:
            params = {'after': cursor, 'revision': revision} if cursor else {}
            response = self.client.get(url, params)
            self.assertEqual(response.status_code, 200)
            page = response.json()
            if revision is None:
                revision = page['revision']
            self.assertEqual(page['revision'], revision)
            self.assertLessEqual(len(page['data']), 50)
            seen.extend(item['id'] for item in page['data'])
            cursor = page['next']
            if not cursor:
                break
        self.assertEqual(seen, expected)
        self.assertEqual(len(set(seen)), 552)
        self.assertEqual(self.write_json('put', url + 'order/', {'revision': revision, 'clip_ids': seen}).status_code, 400)
        oversized = self.write_json('put', url + 'order/', {'revision': revision, 'clip_ids': seen[:500]})
        self.assertEqual(oversized.status_code, 409)
        self.assertIn('500 clips', oversized.json()['error']['message'])
        empty = self.client.get(f'/api/v1/video/projects/{self.second.pk}/clips/').json()
        self.assertEqual(empty['data'], [])
        self.assertIsNone(empty['next'])

    def test_noop_reorder_preserves_revision_and_noncontiguous_positions(self):
        first = VideoClip.objects.create(project=self.project, gameplay_asset=self.asset,
                                         start_seconds=1, end_seconds=2, position=5)
        second = VideoClip.objects.create(project=self.project, gameplay_asset=self.asset,
                                          start_seconds=2, end_seconds=3, position=10)
        url = self.base + 'clips/order/'
        payload = {'revision': 0, 'clip_ids': [first.pk, second.pk]}
        for _ in range(2):
            response = self.write_json('put', url, payload)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['data']['revision'], 0)
        self.project.refresh_from_db()
        self.assertEqual(self.project.workflow_revision, 0)
        self.assertEqual(list(self.project.clips.values_list('position', flat=True)), [5, 10])
        changed = self.write_json('put', url, {'revision': 0, 'clip_ids': [second.pk, first.pk]})
        self.assertEqual(changed.json()['data']['revision'], 1)
        self.assertEqual(self.write_json('put', url, payload).status_code, 409)

    def test_clip_page_rejects_change_during_its_read(self):
        clip = VideoClip.objects.create(project=self.project, gameplay_asset=self.asset,
                                        start_seconds=1, end_seconds=2)
        project_filter = VideoProject.objects.filter

        def interleave_change(*args, **kwargs):
            VideoClip.objects.filter(pk=clip.pk).update(position=1)
            project_filter(pk=self.project.pk).update(workflow_revision=1)
            return project_filter(*args, **kwargs)

        with patch.object(VideoProject.objects, 'filter', side_effect=interleave_change):
            response = self.client.get(self.base + 'clips/')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['error']['code'], 'state_conflict')

    def test_queued_cancel_is_scoped_idempotent_and_does_not_cancel_running(self):
        job = VideoJob.objects.create(project=self.project, asset=self.asset, job_type=VideoJob.TRANSCRIBE)
        url = self.base + f'jobs/{job.pk}/cancel/'
        wrong = f'/api/v1/video/projects/{self.second.pk}/jobs/{job.pk}/cancel/'
        self.assertEqual(self.post_json(wrong, {}).status_code, 404)
        self.assertEqual(self.post_json(url, {}).json()['data']['status'], 'cancelled')
        self.assertEqual(self.post_json(url, {}).status_code, 200)
        running = VideoJob.objects.create(project=self.project, asset=self.asset, job_type=VideoJob.ANALYZE_AUDIO,
                                          status=VideoJob.RUNNING)
        self.assertEqual(self.post_json(self.base + f'jobs/{running.pk}/cancel/', {}).status_code, 409)
        running.refresh_from_db()
        self.assertIsNone(running.cancel_requested_at)
        guided = automated_run.create_automated_run(
            self.project.pk, ['synthetic.mp4'], idempotency_key=str(uuid4()),
            target_duration_seconds=60, create_authorized=True,
        )
        guided_job = guided.phases.get(name='import').jobs.get()
        result = self.client.get(self.base + f'jobs/{guided_job.pk}/').json()['data']
        self.assertEqual(result['run_id'], str(guided.pk))
        self.assertFalse(result['cancellation_available'])
        self.assertFalse(result['output_available'])
        self.assertEqual(self.post_json(self.base + f'jobs/{guided_job.pk}/cancel/', {}).status_code, 409)
        guided_job.refresh_from_db()
        self.assertEqual(guided_job.status, VideoJob.QUEUED)

    def test_new_mutations_require_owner_and_csrf(self):
        job = VideoJob.objects.create(project=self.project, asset=self.asset, job_type=VideoJob.TRANSCRIBE)
        url = self.base + f'jobs/{job.pk}/cancel/'
        other = Client()
        other.force_login(self.other)
        self.assertEqual(other.post(url, {}, content_type='application/json').status_code, 403)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.owner)
        self.assertEqual(csrf.post(url, {}, content_type='application/json').status_code, 403)
        self.assertEqual(csrf.put(self.base + 'clips/order/', {'revision': 0, 'clip_ids': []},
                                  content_type='application/json').status_code, 403)
        self.assertEqual(csrf.post(self.base + 'drafts/', {'gameplay_asset': self.asset.pk, 'auto_approve': True},
                                   content_type='application/json').status_code, 403)
        token = csrf.get('/token/').json()['token']
        response = csrf.post(url, {}, content_type='application/json', HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 200)

    def completed_synthetic_run(self):
        run = automated_run.create_automated_run(
            self.project.pk, ['synthetic.mp4'], idempotency_key=str(uuid4()),
            target_duration_seconds=60, create_authorized=True,
        )
        run.phases.get(name='import').jobs.update(status=VideoJob.COMPLETED)
        captured = automated_run._captured(self.asset)
        pair = {'order': [self.asset.pk], 'pairs': [{
            'gameplay_asset_id': self.asset.pk, 'facecam_asset_id': None, 'offset_ms': 0,
        }]}
        plan = [{'source_asset_id': self.asset.pk, 'start_seconds': '1', 'end_seconds': '10',
                 'title': 'Synthetic', 'rationale': 'Synthetic evidence'}]
        VideoRun.objects.filter(pk=run.pk).update(
            status=VideoRun.COMPLETED, input_snapshot=[captured], pairing_snapshot=pair, clip_snapshot=plan,
        )
        draft = run.phases.get(name='draft')
        draft_job = VideoJob.objects.create(project=self.project, phase=draft, job_type=VideoJob.AUTO_RUN,
                                            status=VideoJob.COMPLETED)
        type(draft).objects.filter(pk=draft.pk).update(
            status='completed', checkpoint_validated_at=timezone.now(),
            checkpoint={'job_id': draft_job.pk, 'sha256': 'd' * 64, 'size': 1},
        )
        render = run.phases.get(name='render')
        render_job = VideoJob.objects.create(project=self.project, phase=render, job_type=VideoJob.RENDER,
                                             status=VideoJob.COMPLETED, output_sha256='e' * 64)
        relative = f'projects/{self.project.pk}/runs/{run.pk}/attempt-{render_job.pk}.mp4'
        VideoJob.objects.filter(pk=render_job.pk).update(output_relative_path=relative)
        type(render).objects.filter(pk=render.pk).update(
            status='completed', checkpoint_validated_at=timezone.now(),
            checkpoint={'job_id': render_job.pk, 'output': relative, 'sha256': 'e' * 64},
        )
        return run

    def test_track_revision_is_scoped_confirmed_and_idempotent(self):
        run = self.completed_synthetic_run()
        clip = VideoClip.objects.create(project=self.project, gameplay_asset=self.asset,
                                        start_seconds=1, end_seconds=2)
        self.project.refresh_from_db()
        initial_project_revision = self.project.workflow_revision
        url = self.base + f'runs/{run.pk}/tracks/'
        wrong = f'/api/v1/video/projects/{self.second.pk}/runs/{run.pk}/tracks/'
        payload = {'revision': 0, 'idempotency_key': str(uuid4()), 'confirm': True,
                   'audio_levels': {'gameplay': '1', 'camera': '0.5'},
                   'adjustments': [{'clip_index': 0, 'included': True,
                                    'start_seconds': '2', 'end_seconds': '9'}]}
        with patch.object(automated_run, '_content_sha256', side_effect=AssertionError('media read')), \
             patch.object(automated_run, 'OllamaService', side_effect=AssertionError('provider called')):
            controls = self.client.get(url)
            self.assertEqual(controls.status_code, 200)
            self.assertEqual(controls.json()['data']['tracks'][0]['trim_min_seconds'], '1')
            self.assertEqual(self.client.get(wrong).status_code, 404)
            self.assertEqual(self.post_json(wrong, payload).status_code, 404)
            self.assertEqual(self.post_json(url, {**payload, 'confirm': False}).status_code, 400)
            self.assertEqual(self.post_json(url, {**payload, 'confirm': 'true'}).status_code, 400)
            first = self.post_json(url, payload)
            self.project.refresh_from_db()
            self.assertEqual(self.project.workflow_revision, initial_project_revision + 1)
            second = self.post_json(url, payload)
            self.assertEqual(first.status_code, 202)
            self.assertEqual(second.status_code, 202)
            self.assertEqual(self.post_json(url, payload).status_code, 202)
            self.project.refresh_from_db()
            self.assertEqual(self.project.workflow_revision, initial_project_revision + 1)
            reordered = self.write_json('put', self.base + 'clips/order/', {
                'revision': initial_project_revision + 1, 'clip_ids': [clip.pk],
            })
            self.assertEqual(reordered.status_code, 200)
            self.assertEqual(first.json()['data']['id'], second.json()['data']['id'])
            self.assertEqual(VideoRun.objects.count(), 2)
            altered = self.post_json(url, {**payload, 'audio_levels': {'gameplay': '0.8', 'camera': '0.5'}})
            self.assertEqual(altered.status_code, 409)
            self.assertEqual(altered.json()['error']['code'], 'idempotency_conflict')
            reserved = self.post_json(url, {**payload, 'idempotency_key': run.idempotency_key})
            self.assertEqual(reserved.status_code, 409)
            self.assertEqual(reserved.json()['error']['code'], 'idempotency_conflict')
            create_conflict = self.post_json(self.base + 'runs/', {
                'recordings': ['synthetic.mp4'], 'idempotency_key': payload['idempotency_key'],
                'target_seconds': 60, 'confirm': True,
            })
            self.assertEqual(create_conflict.status_code, 409)
            self.assertEqual(create_conflict.json()['error']['code'], 'idempotency_conflict')
            self.assertEqual(VideoRun.objects.count(), 2)
            self.assertEqual(self.post_json(url, {**payload, 'revision': 1}).status_code, 409)
            invalid = {**payload, 'idempotency_key': str(uuid4()),
                       'adjustments': [{'clip_index': 0, 'included': True,
                                        'start_seconds': '0', 'end_seconds': '9'}]}
            self.assertEqual(self.post_json(url, invalid).status_code, 409)
            self.assertEqual(self.post_json(url, {**payload, 'revision': True}).status_code, 400)
            self.assertEqual(VideoRun.objects.count(), 2)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.owner)
        self.assertEqual(csrf.post(url, payload, content_type='application/json').status_code, 403)
        other = Client()
        other.force_login(self.other)
        self.assertEqual(other.get(url).status_code, 403)
        self.assertEqual(other.post(url, payload, content_type='application/json').status_code, 403)

    def test_guided_status_masks_persisted_messages_and_errors(self):
        run = automated_run.create_automated_run(
            self.project.pk, ['synthetic.mp4'], idempotency_key=str(uuid4()),
            target_duration_seconds=60, create_authorized=True,
        )
        VideoJob.objects.filter(phase__run=run).update(message='/private/path TOKEN_987')
        VideoRun.objects.filter(pk=run.pk).update(safe_error='/private/run TOKEN_987',
                                                   warnings=['/private/warn TOKEN_987'])
        run.phases.update(safe_error='/private/phase TOKEN_987', warnings=['/private/warn TOKEN_987'])
        response = self.client.get(self.base + f'runs/{run.pk}/')
        self.assertEqual(response.status_code, 200)
        for secret in ('/private', 'TOKEN_987'):
            self.assertNotIn(secret, response.content.decode())

    def test_completed_and_existing_analysis_cannot_be_replaced_by_retry(self):
        for operation, job_type, payload in (
            ('transcribe', VideoJob.TRANSCRIBE, {}),
            ('frames', VideoJob.EXTRACT_FRAMES, {'interval_seconds': 10}),
            ('audio', VideoJob.ANALYZE_AUDIO, {'loud_threshold_db': -12, 'quiet_threshold_db': -40}),
        ):
            with self.subTest(operation=operation):
                VideoJob.objects.create(project=self.project, asset=self.asset, job_type=job_type,
                                        status=VideoJob.COMPLETED)
                response = self.post_json(self.base + f'assets/{self.asset.pk}/{operation}/', payload)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(VideoJob.objects.filter(asset=self.asset, job_type=job_type).count(), 1)

    def test_failed_analysis_cannot_be_requeued_without_durable_key(self):
        VideoJob.objects.create(project=self.project, asset=self.asset, job_type=VideoJob.TRANSCRIBE,
                                status=VideoJob.FAILED)
        response = self.post_json(self.base + f'assets/{self.asset.pk}/transcribe/', {})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['error']['code'], 'replacement_unavailable')
        self.assertEqual(VideoJob.objects.count(), 1)

    def test_existing_results_without_jobs_also_block_replacement(self):
        Transcript.objects.create(asset=self.asset, model_name='fake')
        AudioAnalysis.objects.create(asset=self.asset, loud_threshold_db=-12, quiet_threshold_db=-40,
                                     duration_seconds=60)
        self.assertEqual(self.post_json(self.base + f'assets/{self.asset.pk}/transcribe/', {}).status_code, 409)
        self.assertEqual(self.post_json(self.base + f'assets/{self.asset.pk}/audio/', {
            'loud_threshold_db': -12, 'quiet_threshold_db': -40,
        }).status_code, 409)

    def test_graphics_only_options_accept_omitted_cards(self):
        for slot, graphic in (('intro', 'remotion.pulse'), ('outro', 'hyperframes.arcade')):
            with self.subTest(slot=slot):
                fake_job = VideoJob(project=self.project, pk=900, job_type=VideoJob.RENDER)
                with patch.object(jobs, 'enqueue_render', return_value=fake_job) as enqueue:
                    response = self.post_json(self.base + 'render/', {slot + '_graphic': graphic})
                self.assertEqual(response.status_code, 202)
                self.assertEqual(enqueue.call_args.kwargs['options'][slot], 'none')
                self.assertEqual(enqueue.call_args.kwargs['graphics'][slot]['preset_id'], graphic)
                fake_draft = VideoJob(project=self.project, asset=self.asset, pk=901, job_type=VideoJob.DRAFT)
                with patch.object(jobs, 'enqueue_draft', return_value=fake_draft) as enqueue:
                    response = self.post_json(self.base + 'drafts/', {
                        'gameplay_asset': self.asset.pk, slot + '_graphic': graphic,
                    })
                self.assertEqual(response.status_code, 202)
                self.assertEqual(enqueue.call_args.kwargs['render_options'][slot], 'none')
                self.assertEqual(enqueue.call_args.kwargs['graphics_options'][slot]['preset_id'], graphic)

    def test_operational_errors_distinguish_sqlite_busy_from_database_failure(self):
        sqlite_error = sqlite3.OperationalError('locked synthetic')
        sqlite_error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        busy = OperationalError('private busy')
        busy.__cause__ = sqlite_error
        failed = OperationalError('private database failure')
        for exc, expected, code in ((busy, 409, 'idempotency_busy'), (failed, 503, 'database_unavailable')):
            with self.subTest(code=code):
                with patch('apps.video_editor.api.views.fenced_project', side_effect=exc):
                    response = self.write_json('patch', self.base, {'name': 'updated', 'revision': 0})
                self.assertEqual(response.status_code, expected)
                self.assertEqual(response.json()['error']['code'], code)
                self.assertNotIn('private', response.content.decode())
        wrapped = jobs.QueueConflict('private conflict')
        wrapped.__cause__ = failed
        with patch.object(jobs, 'enqueue_render', side_effect=wrapped):
            with self.assertLogs('apps.video_editor.api.views', level='WARNING') as logs:
                response = self.post_json(self.base + 'render/', {})
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('private', response.content.decode())
        self.assertNotIn('private', ' '.join(logs.output))

    def test_audio_duration_limits_match_workers(self):
        for duration in (None, Decimal('0'), Decimal('14400.001')):
            self.asset.duration_seconds = duration
            self.asset.save(update_fields=['duration_seconds'])
            for operation, payload in (
                ('transcribe', {}),
                ('audio', {'loud_threshold_db': -12, 'quiet_threshold_db': -40}),
            ):
                with self.subTest(duration=duration, operation=operation):
                    response = self.post_json(self.base + f'assets/{self.asset.pk}/{operation}/', payload)
                    self.assertEqual(response.status_code, 400)
                    self.assertFalse(VideoJob.objects.exists())
        self.asset.duration_seconds = Decimal('14400')
        self.asset.save(update_fields=['duration_seconds'])
        self.assertEqual(self.post_json(self.base + f'assets/{self.asset.pk}/transcribe/', {}).status_code, 202)
        self.assertEqual(self.post_json(self.base + f'assets/{self.asset.pk}/audio/', {
            'loud_threshold_db': -12, 'quiet_threshold_db': -40,
        }).status_code, 202)

    def test_guided_run_idempotency_scope_and_cancel(self):
        payload = {'recordings': ['synthetic.mp4'], 'idempotency_key': str(uuid4()),
                   'target_seconds': 60, 'confirm': True}
        first = self.post_json(self.base + 'runs/', payload)
        self.project.refresh_from_db()
        self.assertEqual(self.project.workflow_revision, 1)
        second = self.post_json(self.base + 'runs/', payload)
        self.project.refresh_from_db()
        self.assertEqual(self.project.workflow_revision, 1)
        self.assertEqual(first.status_code, 202)
        self.assertEqual(first.json()['data']['id'], second.json()['data']['id'])
        self.assertEqual(VideoRun.objects.count(), 1)
        changed = self.post_json(self.base + 'runs/', {**payload, 'target_seconds': 61})
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(changed.json()['error']['code'], 'idempotency_conflict')
        self.project.refresh_from_db()
        self.assertEqual(self.project.workflow_revision, 1)
        run_id = first.json()['data']['id']
        wrong = f'/api/v1/video/projects/{self.second.pk}/runs/{run_id}/'
        self.assertEqual(self.client.get(wrong).status_code, 404)
        self.assertEqual(self.post_json(wrong + 'cancel/', {'revision': 0}).status_code, 404)
        cancelled = self.post_json(self.base + f'runs/{run_id}/cancel/', {'revision': 0})
        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(cancelled.json()['data']['status'], 'cancelled')
        self.assertEqual(self.post_json(self.base + f'runs/{run_id}/cancel/', {'revision': 0}).status_code, 409)

    def test_guided_preparation_without_local_owner_is_unknown_without_copy(self):
        key = str(uuid4())
        payload = {'recordings': ['synthetic.mp4'], 'idempotency_key': key,
                   'target_seconds': 60, 'confirm': True}
        VideoCreatePreparation.objects.create(
            project=self.project, idempotency_key=key,
            caller_inputs={'filenames': ['synthetic.mp4'], 'roles': {}, 'target_seconds': 60,
                           'audio_levels': {'gameplay': '1', 'camera': '0.501187'}},
            request={}, lock_device='1', lock_inode='1', baseline_sha256='0' * 64,
        )
        with patch.object(automated_run.create_preparation, 'prepare_sources',
                          side_effect=AssertionError('reprepared')):
            result = self.post_json(self.base + 'runs/', payload)
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json()['error']['code'], 'preparation_outcome_unknown')
        self.assertNotIn('Retry-After', result)
        self.assertEqual(self.post_json(self.base + 'runs/', {**payload, 'target_seconds': 61}).status_code, 409)
        self.assertFalse(VideoRun.objects.exists())

    def test_guided_create_replays_captured_model_after_server_defaults_change(self):
        payload = {'recordings': ['synthetic.mp4'], 'idempotency_key': str(uuid4()),
                   'target_seconds': 60, 'confirm': True}
        with override_settings(OLLAMA_MODEL='original-fake'):
            first = self.post_json(self.base + 'runs/', payload)
        self.assertEqual(first.status_code, 202)
        job_id = VideoJob.objects.get().pk
        with override_settings(OLLAMA_MODEL='different-fake'):
            replay = self.post_json(self.base + 'runs/', payload)
            self.assertEqual(replay.status_code, 202)
            self.assertEqual(replay.json()['data']['id'], first.json()['data']['id'])
            self.assertEqual(self.post_json(self.base + 'runs/', {**payload, 'target_seconds': 61}).status_code, 409)
            self.assertEqual(self.post_json(self.base + 'runs/', {**payload, 'model': 'explicit'}).status_code, 400)
        self.assertEqual(VideoRun.objects.get().request['model'], 'original-fake')
        self.assertEqual(VideoJob.objects.get().pk, job_id)
        self.project.refresh_from_db()
        self.assertEqual(self.project.workflow_revision, 1)

    def test_guided_create_omitted_target_replay_ignores_changed_default(self):
        key = str(uuid4())
        with override_settings(OLLAMA_MODEL='original-fake'):
            run = automated_run.create_automated_run(
                self.project.pk, ['synthetic.mp4'], idempotency_key=key, create_authorized=True,
            )
        VideoProject.objects.filter(pk=self.project.pk).update(target_duration_seconds=61)
        with override_settings(OLLAMA_MODEL=None):
            replay = automated_run.create_automated_run(
                self.project.pk, ['synthetic.mp4'], idempotency_key=key, create_authorized=True,
            )
            self.assertEqual(replay.pk, run.pk)
            with self.assertRaises(automated_run.AutoRunError):
                automated_run.create_automated_run(
                    self.project.pk, ['synthetic.mp4'], idempotency_key=key,
                    create_authorized=True, target_duration_seconds=61,
                )
        self.assertEqual(replay.request, run.request)
        self.project.refresh_from_db()
        self.assertEqual(self.project.workflow_revision, 1)

    def test_guided_replay_validates_target_types_before_key_lookup(self):
        payload = {'recordings': ['synthetic.mp4'], 'idempotency_key': str(uuid4()),
                   'target_seconds': 1, 'confirm': True}
        first = self.post_json(self.base + 'runs/', payload)
        self.assertEqual(first.status_code, 202)
        for target in (True, False, '1', 0, -1, 14401):
            with self.subTest(target=target):
                self.assertEqual(self.post_json(self.base + 'runs/', {
                    **payload, 'target_seconds': target,
                }).status_code, 400)
        self.assertEqual(self.post_json(self.base + 'runs/', payload).status_code, 202)
        self.assertEqual(VideoRun.objects.count(), 1)
        self.assertEqual(VideoJob.objects.count(), 1)
        self.project.refresh_from_db()
        self.assertEqual(self.project.workflow_revision, 1)

    def test_legacy_replay_rejects_unknown_explicit_or_omitted_target_origins(self):
        for original_target in (None, 60):
            with self.subTest(original_target=original_target):
                key = str(uuid4())
                run = automated_run.create_automated_run(
                    self.project.pk, ['synthetic.mp4'], idempotency_key=key,
                    create_authorized=True, target_duration_seconds=original_target,
                )
                request = dict(run.request)
                request.pop('caller_inputs')
                VideoRun.objects.filter(pk=run.pk).update(request=request)
                self.project.refresh_from_db()
                revision = self.project.workflow_revision
                with override_settings(OLLAMA_MODEL='changed-fake'):
                    for replay_target in (None, 60):
                        with self.assertRaises(automated_run.AutoRunError):
                            automated_run.create_automated_run(
                                self.project.pk, ['synthetic.mp4'], idempotency_key=key,
                                create_authorized=True, target_duration_seconds=replay_target,
                            )
                self.project.refresh_from_db()
                self.assertEqual(self.project.workflow_revision, revision)
                run.refresh_from_db()
                self.assertEqual(run.request, request)

    def test_invalid_guided_inputs_and_unsupported_transfer(self):
        payload = {'recordings': ['../synthetic.mp4'], 'idempotency_key': 'x',
                   'target_seconds': 60, 'confirm': True}
        self.assertEqual(self.post_json(self.base + 'runs/', payload).status_code, 400)
        self.assertEqual(self.post_json(self.base + 'runs/', {**payload, 'confirm': False}).status_code, 400)
        self.assertEqual(self.client.get(self.base + f'assets/{self.asset.pk}/download/').status_code, 405)
        self.assertEqual(self.post_json(self.base + f'assets/{self.asset.pk}/upload/', {}).status_code, 404)

    def test_analysis_results_and_ordered_edit(self):
        transcript = Transcript.objects.create(asset=self.asset, model_name='fake')
        TranscriptSegment.objects.create(transcript=transcript, start_seconds=1, end_seconds=2, text='synthetic')
        earlier = TranscriptSegment.objects.create(
            transcript=transcript, start_seconds=Decimal('0.5'), end_seconds=1, text='earlier',
        )
        response = self.client.get(self.base + f'assets/{self.asset.pk}/transcript/')
        self.assertEqual([item['text'] for item in response.json()['data']], ['earlier', 'synthetic'])
        response = self.client.get(self.base + f'assets/{self.asset.pk}/transcript/?after={earlier.pk}')
        self.assertEqual(response.json()['data'][0]['text'], 'synthetic')
        transcript.segments.update(text='x' * 8193)
        oversized = self.client.get(self.base + f'assets/{self.asset.pk}/transcript/')
        self.assertEqual(oversized.status_code, 409)
        self.assertNotIn('x' * 100, oversized.content.decode())
        wrong = f'/api/v1/video/projects/{self.second.pk}/assets/{self.asset.pk}/transcript/'
        self.assertEqual(self.client.get(wrong).status_code, 404)
        first = VideoClip.objects.create(project=self.project, gameplay_asset=self.asset,
                                         start_seconds=1, end_seconds=2, position=5)
        second = VideoClip.objects.create(project=self.project, gameplay_asset=self.asset,
                                          start_seconds=2, end_seconds=3, position=0)
        page = self.client.get(self.base + 'clips/').json()
        results = page['data']
        self.assertEqual([item['id'] for item in results], [second.pk, first.pk])

    def test_draft_preflight_and_active_conflict(self):
        with patch('apps.video_editor.services.drafting.build_draft_chunks') as preflight:
            result = self.post_json(self.base + 'drafts/', {'gameplay_asset': self.asset.pk})
            self.assertEqual(result.status_code, 202)
            self.assertEqual(result.json()['data']['evidence_validation'], 'deferred_to_worker')
            job = VideoJob.objects.get(pk=result.json()['data']['id'])
            self.assertFalse(job.auto_approve)
            self.assertEqual(self.post_json(self.base + 'drafts/', {'gameplay_asset': self.asset.pk}).status_code,
                             409)
            preflight.assert_not_called()

    def test_decision_and_retry_reject_stale_run(self):
        payload = {'recordings': ['synthetic.mp4'], 'idempotency_key': str(uuid4()),
                   'target_seconds': 60, 'confirm': True}
        run_id = self.post_json(self.base + 'runs/', payload).json()['data']['id']
        base = self.base + f'runs/{run_id}/'
        self.assertIsNone(self.client.get(base + 'decision/').json()['data'])
        self.assertEqual(self.post_json(base + 'decision/', {'revision': 0, 'answer': {}}).status_code, 409)
        self.assertEqual(self.post_json(base + 'retry/', {'revision': 0}).status_code, 409)

    def test_pairing_and_offset_remain_project_scoped(self):
        camera = MediaAsset.objects.create(
            project=self.project, role='facecam', original_filename='camera.mp4',
            relative_path='projects/synthetic/source/camera.mp4', sha256='b' * 64,
        )
        foreign_camera = MediaAsset.objects.create(
            project=self.second, role='facecam', original_filename='foreign.mp4',
            relative_path='projects/other/source/foreign.mp4', sha256='c' * 64,
        )
        endpoint = self.base + f'assets/{self.asset.pk}/pairing/'
        bad = self.write_json('put', endpoint, {'facecam_asset': foreign_camera.pk, 'sync_offset_ms': 100, 'revision': 0})
        self.assertEqual(bad.status_code, 400)
        accepted = self.write_json('put', endpoint, {'facecam_asset': camera.pk, 'sync_offset_ms': 100, 'revision': 0})
        self.assertEqual(accepted.status_code, 200)
        pairing = self.client.get(endpoint).json()['data']
        self.assertEqual(pairing['sync_offset_ms'], 100)
        self.assertTrue(pairing['confirmed'])
        offset = self.write_json('patch', self.base + 'settings/', {'facecam_sync_offset_ms': -250, 'revision': 1})
        self.assertEqual(offset.status_code, 200)
        self.assertEqual(self.client.get(self.base + 'settings/').json()['data']['facecam_sync_offset_ms'], -250)
        bad_offset = self.write_json('patch', self.base + 'settings/', {'facecam_sync_offset_ms': 43200001, 'revision': 2})
        self.assertEqual(bad_offset.status_code, 400)

    def test_guided_download_verifies_scope_path_and_hash(self):
        run = automated_run.create_automated_run(
            self.project.pk, ['synthetic.mp4'], idempotency_key=str(uuid4()),
            target_duration_seconds=60, create_authorized=True,
        )
        VideoRun.objects.filter(pk=run.pk).update(status=VideoRun.COMPLETED)
        phase = run.phases.get(name='render')
        type(phase).objects.filter(pk=phase.pk).update(status='completed')
        job = VideoJob.objects.create(project=self.project, phase=phase, job_type=VideoJob.RENDER,
                                      status=VideoJob.COMPLETED, output_sha256=hashlib.sha256(b'fake').hexdigest())
        with tempfile.TemporaryDirectory() as root:
            root = Path(root).resolve()
            with override_settings(VIDEO_EDITOR_STORAGE_ROOT=root):
                output = run_output_path(self.project.pk, run.pk, job.pk)
                output.parent.mkdir(parents=True)
                output.write_bytes(b'fake')
                VideoJob.objects.filter(pk=job.pk).update(output_relative_path=output.relative_to(root).as_posix())
                url = self.base + f'runs/{run.pk}/download/'
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(b''.join(response.streaming_content), b'fake')
                response.close()
                wrong = f'/api/v1/video/projects/{self.second.pk}/runs/{run.pk}/download/'
                self.assertEqual(self.client.get(wrong).status_code, 404)
                output.write_bytes(b'changed')
                self.assertEqual(self.client.get(url).status_code, 404)
                VideoJob.objects.filter(pk=job.pk).update(output_relative_path='../outside.mp4')
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_suggestion_application_is_idempotent_and_scoped(self):
        job = VideoJob.objects.create(project=self.project, asset=self.asset, job_type=VideoJob.DRAFT,
                                      status=VideoJob.COMPLETED)
        draft = VideoDraft.objects.create(job=job, model_name='fake', target_duration_seconds=60,
                                          facecam_sync_offset_ms=0)
        suggestion = DraftSuggestion.objects.create(draft=draft, position=0, title='Synthetic',
                                                     rationale='Synthetic', start_seconds=1, end_seconds=2)
        endpoint = self.base + f'drafts/{draft.pk}/suggestions/{suggestion.pk}/apply/'
        key = str(uuid4())
        first = self.write_json('post', endpoint, {'revision': 0}, key=key)
        second = self.write_json('post', endpoint, {'revision': 0}, key=key)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()['data']['id'], second.json()['data']['id'])
        self.assertEqual(VideoClip.objects.count(), 1)
        self.assertEqual(self.write_json('post', endpoint, {'revision': 0}).status_code, 409)
        noop = self.write_json('post', endpoint, {'revision': 1})
        self.assertEqual(noop.status_code, 200)
        self.assertEqual(noop.json()['data']['revision'], 1)
        wrong_apply = f'/api/v1/video/projects/{self.second.pk}/drafts/{draft.pk}/suggestions/{suggestion.pk}/apply/'
        self.assertEqual(self.write_json('post', wrong_apply, {'revision': 0}).status_code, 404)
        wrong = f'/api/v1/video/projects/{self.second.pk}/drafts/{draft.pk}/suggestions/'
        self.assertEqual(self.client.get(wrong).status_code, 404)


@override_settings(ROOT_URLCONF=__name__, HOMELAB_OWNER_USERNAME='video-owner')
class VideoConcurrencyTests(TransactionTestCase):
    def test_concurrent_idempotent_clip_create_retries_one_committed_response(self):
        owner = get_user_model().objects.create_user(username='video-owner', password='synthetic')
        project = VideoProject.objects.create(name='Synthetic concurrent clip')
        asset = MediaAsset.objects.create(
            project=project, role='gameplay', original_filename='synthetic.mp4',
            relative_path='projects/synthetic/source/synthetic.mp4', sha256='a' * 64,
            duration_seconds=Decimal('60.000'),
        )
        clients = [Client(), Client()]
        for client in clients:
            client.force_login(owner)
        url = f'/api/v1/video/projects/{project.pk}/clips/'
        key = str(uuid4())
        payload = {'revision': 0, 'gameplay_asset': asset.pk, 'start_seconds': 1, 'end_seconds': 2}
        barrier = Barrier(2)

        def create(index):
            close_old_connections()
            barrier.wait(timeout=10)
            try:
                response = clients[index].post(url, payload, content_type='application/json',
                                               HTTP_IDEMPOTENCY_KEY=key)
                return response.status_code, response.content
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(create, range(2)))
        self.assertIn(201, [status for status, _ in results])
        self.assertTrue(all(status in (201, 409) for status, _ in results))
        recovered = clients[0].post(url, payload, content_type='application/json', HTTP_IDEMPOTENCY_KEY=key)
        self.assertEqual(recovered.status_code, 201)
        for status, content in results:
            if status == 201:
                self.assertEqual(content, recovered.content)
        self.assertEqual(VideoClip.objects.filter(project=project).count(), 1)
        project.refresh_from_db()
        self.assertEqual(project.workflow_revision, 1)

@override_settings(ROOT_URLCONF=__name__, HOMELAB_OWNER_USERNAME='video-owner')
class VideoQueueReplayTests(TransactionTestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(username='video-owner', password='synthetic')
        self.project = VideoProject.objects.create(name='Synthetic replay')
        self.asset = MediaAsset.objects.create(
            project=self.project, role='gameplay', original_filename='synthetic.mp4',
            relative_path='synthetic.mp4', sha256='a' * 64,
            duration_seconds=60, video_codec='h264', audio_codec='aac',
        )
        self.base = f'/api/v1/video/projects/{self.project.pk}/'
        self.clients = [Client(), Client()]
        for client in self.clients:
            client.force_login(self.owner)

    def writes(self):
        return (
            (self.base + f'assets/{self.asset.pk}/transcribe/', {}),
            (self.base + f'assets/{self.asset.pk}/frames/', {'interval_seconds': 10}),
            (self.base + f'assets/{self.asset.pk}/audio/', {
                'loud_threshold_db': -12, 'quiet_threshold_db': -40,
            }),
            (self.base + 'drafts/', {'gameplay_asset': self.asset.pk}),
        )

    def post(self, url, payload, key, client=None):
        return (client or self.clients[0]).post(
            url, payload, content_type='application/json', HTTP_IDEMPOTENCY_KEY=key,
        )

    def test_all_four_committed_enqueues_replay_original_dto_after_job_completion(self):
        self.assertIn('apps.core.api.middleware.APIErrorMiddleware', settings.MIDDLEWARE)
        callbacks = []
        def diagnose(event, component, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            self.assertTrue(VideoJob.objects.filter(pk=kwargs['job_id']).exists())
            self.assertTrue(APIIdempotencyRecord.objects.filter(status_code=202).exists())
            callbacks.append(kwargs['job_id'])
        with patch.object(jobs, 'log_event', side_effect=diagnose):
            for url, payload in self.writes():
                key = str(uuid4())
                first = self.post(url, payload, key)
                self.assertEqual(first.status_code, 202)
                job_id = first.json()['data']['id']
                VideoJob.objects.filter(pk=job_id).update(status=VideoJob.COMPLETED)
                replay = self.post(url, payload, key, client=self.clients[1])
                self.assertEqual(replay.content, first.content)
                self.assertEqual(replay.json()['data']['status'], VideoJob.QUEUED)
                polled = self.clients[1].get(self.base + f'jobs/{job_id}/')
                self.assertEqual(polled.json()['data']['status'], VideoJob.COMPLETED)
        self.assertEqual(len(callbacks), 4)
        self.assertEqual(VideoJob.objects.count(), 4)
        self.assertEqual(APIIdempotencyRecord.objects.count(), 4)
        self.project.refresh_from_db()
        self.assertEqual(self.project.workflow_revision, 4)

    def test_diagnostic_failure_after_commit_cannot_report_failed_enqueue(self):
        def fail(*args, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            self.assertEqual(APIIdempotencyRecord.objects.get().status_code, 202)
            self.assertEqual(VideoJob.objects.count(), 1)
            raise RuntimeError('synthetic diagnostic unavailable')
        url, payload = self.writes()[0]
        key = str(uuid4())
        with patch.object(jobs, 'log_event', side_effect=fail) as callback:
            first = self.post(url, payload, key)
            replay = self.post(url, payload, key)
        self.assertEqual(first.status_code, 202)
        self.assertEqual(replay.content, first.content)
        self.assertEqual(callback.call_count, 1)

    def test_receipt_failure_rolls_back_job_revision_and_diagnostic(self):
        url, payload = self.writes()[0]
        key = str(uuid4())
        with patch.object(APIIdempotencyRecord, 'save', side_effect=RuntimeError('synthetic receipt failure')):
            with patch.object(jobs, 'log_event') as callback:
                result = self.post(url, payload, key)
        self.assertEqual(result.status_code, 500)
        callback.assert_not_called()
        self.assertFalse(VideoJob.objects.exists())
        self.assertFalse(APIIdempotencyRecord.objects.exists())
        self.project.refresh_from_db()
        self.assertEqual(self.project.workflow_revision, 0)
        self.assertEqual(self.post(url, payload, key).status_code, 202)

    def test_nested_manual_draft_enqueue_rolls_back_with_failed_receipt(self):
        url, payload = self.writes()[3]
        key = str(uuid4())
        with patch.object(APIIdempotencyRecord, 'save', side_effect=RuntimeError('synthetic receipt failure')):
            with patch.object(jobs, 'log_event') as callback:
                result = self.post(url, payload, key)
        self.assertEqual(result.status_code, 500)
        callback.assert_not_called()
        self.assertFalse(VideoJob.objects.exists())
        self.assertFalse(APIIdempotencyRecord.objects.exists())
        self.project.refresh_from_db()
        self.assertEqual(self.project.workflow_revision, 0)
        self.assertEqual(self.post(url, payload, key).status_code, 202)

    def test_manual_draft_active_conflict_does_not_commit_receipt_or_revision(self):
        url, payload = self.writes()[3]
        first = self.post(url, payload, str(uuid4()))
        self.assertEqual(first.status_code, 202)
        conflict = self.post(url, payload, str(uuid4()))
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(APIIdempotencyRecord.objects.count(), 1)
        self.assertEqual(VideoJob.objects.count(), 1)
        self.project.refresh_from_db()
        self.assertEqual(self.project.workflow_revision, 1)

    def test_keyed_and_unkeyed_invalid_media_leave_revision_unchanged(self):
        for url, payload in self.writes()[:3]:
            with self.subTest(url=url):
                MediaAsset.objects.filter(pk=self.asset.pk).update(
                    video_codec='' if url.endswith('/frames/') else 'h264',
                    audio_codec='', duration_seconds=60,
                )
                for key in (None, str(uuid4())):
                    result = (self.clients[0].post(url, payload, content_type='application/json') if key is None
                              else self.post(url, payload, key))
                    self.assertEqual(result.status_code, 400)
                    self.project.refresh_from_db()
                    self.assertEqual(self.project.workflow_revision, 0)
                    self.assertFalse(APIIdempotencyRecord.objects.exists())
                    self.assertFalse(VideoJob.objects.exists())

    def test_keyed_and_unkeyed_active_conflicts_leave_revision_unchanged(self):
        for (url, payload), job_type in zip(self.writes(), (
            VideoJob.TRANSCRIBE, VideoJob.EXTRACT_FRAMES, VideoJob.ANALYZE_AUDIO, VideoJob.DRAFT,
        )):
            with self.subTest(job_type=job_type):
                job = VideoJob.objects.create(project=self.project, asset=self.asset, job_type=job_type)
                for key in (None, str(uuid4())):
                    result = (self.clients[0].post(url, payload, content_type='application/json') if key is None
                              else self.post(url, payload, key))
                    self.assertEqual(result.status_code, 409)
                    self.project.refresh_from_db()
                    self.assertEqual(self.project.workflow_revision, 0)
                    self.assertFalse(APIIdempotencyRecord.objects.exists())
                    self.assertEqual(VideoJob.objects.count(), 1)
                job.delete()

    def test_keyed_and_unkeyed_replacement_conflicts_leave_revision_unchanged(self):
        for (url, payload), job_type in zip(self.writes()[:3], (
            VideoJob.TRANSCRIBE, VideoJob.EXTRACT_FRAMES, VideoJob.ANALYZE_AUDIO,
        )):
            job = VideoJob.objects.create(project=self.project, asset=self.asset,
                                          job_type=job_type, status=VideoJob.COMPLETED)
            for key in (None, str(uuid4())):
                result = (self.clients[0].post(url, payload, content_type='application/json') if key is None
                          else self.post(url, payload, key))
                self.assertEqual(result.status_code, 409)
                self.project.refresh_from_db()
                self.assertEqual(self.project.workflow_revision, 0)
                self.assertFalse(APIIdempotencyRecord.objects.exists())
                self.assertEqual(VideoJob.objects.count(), 1)
            job.delete()

    def test_key_payload_operation_and_project_conflicts_are_honest(self):
        url, payload = self.writes()[1]
        key = str(uuid4())
        self.assertEqual(self.post(url, payload, key).status_code, 202)
        self.assertEqual(self.post(url, {'interval_seconds': 20}, key).status_code, 409)
        other_url, other_payload = self.writes()[0]
        self.assertEqual(self.post(other_url, other_payload, key).status_code, 409)
        other = VideoProject.objects.create(name='Other')
        wrong = f'/api/v1/video/projects/{other.pk}/assets/{self.asset.pk}/frames/'
        self.assertEqual(self.post(wrong, payload, key).status_code, 409)
        self.assertEqual(self.post(wrong, payload, str(uuid4())).status_code, 404)
        self.assertEqual(APIIdempotencyRecord.objects.count(), 1)
        self.assertEqual(VideoJob.objects.count(), 1)

    def test_active_and_replacement_conflicts_roll_back_new_receipts(self):
        url, payload = self.writes()[0]
        key = str(uuid4())
        first = self.post(url, payload, key)
        self.assertEqual(first.status_code, 202)
        self.assertEqual(self.post(url, payload, str(uuid4())).status_code, 409)
        VideoJob.objects.update(status=VideoJob.COMPLETED)
        blocked = self.post(url, payload, str(uuid4()))
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.json()['error']['code'], 'replacement_unavailable')
        self.assertEqual(self.post(url, payload, key).content, first.content)
        self.assertEqual(APIIdempotencyRecord.objects.count(), 1)
        self.project.refresh_from_db()
        self.assertEqual(self.project.workflow_revision, 1)

    def test_authentication_csrf_and_invalid_keys_precede_replay(self):
        url, payload = self.writes()[0]
        key = str(uuid4())
        first = self.post(url, payload, key)
        self.assertEqual(first.status_code, 202)
        self.assertIn(self.post(url, payload, key, client=Client()).status_code, (401, 403))
        other = get_user_model().objects.create_user(username='not-owner', password='synthetic')
        client = Client()
        client.force_login(other)
        self.assertEqual(self.post(url, payload, key, client=client).status_code, 403)
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.owner)
        self.assertEqual(self.post(url, payload, key, client=browser).status_code, 403)
        token = browser.get('/token/').json()['token']
        replay = browser.post(url, payload, content_type='application/json',
                              HTTP_IDEMPOTENCY_KEY=key, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(replay.content, first.content)
        self.assertEqual(self.post(url, payload, '').status_code, 400)
        self.assertEqual(self.post(url, payload, 'bad key').status_code, 400)
        self.assertEqual(APIIdempotencyRecord.objects.count(), 1)

    def test_invalid_input_does_not_leave_receipt_or_job(self):
        url, _ = self.writes()[1]
        key = str(uuid4())
        self.assertEqual(self.post(url, {'interval_seconds': 0}, key).status_code, 400)
        self.assertFalse(APIIdempotencyRecord.objects.exists())
        self.assertFalse(VideoJob.objects.exists())
        self.assertEqual(self.post(url, {'interval_seconds': 10}, key).status_code, 202)

    def test_wrapped_queue_conflicts_preserve_database_classification_and_rollback(self):
        native = sqlite3.OperationalError('synthetic locked')
        native.sqlite_errorcode = sqlite3.SQLITE_BUSY
        busy = OperationalError('synthetic busy')
        busy.__cause__ = native
        unavailable = OperationalError('synthetic unavailable')
        for cause, status in ((None, 409), (busy, 409), (unavailable, 503)):
            with self.subTest(status=status, cause=cause):
                exc = jobs.QueueConflict('private synthetic queue failure')
                exc.__cause__ = cause
                with patch.object(jobs, 'enqueue_draft', side_effect=exc):
                    result = self.post(self.base + 'drafts/', {'gameplay_asset': self.asset.pk}, str(uuid4()))
                self.assertEqual(result.status_code, status)
                self.assertNotIn('private synthetic', result.content.decode())
                self.assertFalse(APIIdempotencyRecord.objects.exists())
                self.assertFalse(VideoJob.objects.exists())
                self.project.refresh_from_db()
                self.assertEqual(self.project.workflow_revision, 0)

    def test_audited_enqueues_do_not_execute_external_or_file_work(self):
        with ExitStack() as stack:
            for target in (
                'apps.video_editor.services.drafting.OllamaService',
                'apps.video_editor.services.drafting.build_draft_chunks',
                'apps.video_editor.services.media._sha256',
                'apps.video_editor.services.media.resolve_asset_path',
                'apps.video_editor.services.media.probe_media',
                'apps.video_editor.services.jobs.capture_render_snapshot',
                'apps.video_editor.services.jobs.run_next_job',
            ):
                stack.enter_context(patch(target, side_effect=AssertionError('unexpected external work')))
            for url, payload in self.writes():
                self.assertEqual(self.post(url, payload, str(uuid4())).status_code, 202)

    def test_render_key_is_rejected_instead_of_promising_unsupported_replay(self):
        with patch.object(jobs, 'enqueue_render') as enqueue:
            result = self.post(self.base + 'render/', {}, str(uuid4()))
        self.assertEqual(result.status_code, 409)
        enqueue.assert_not_called()
        self.assertFalse(APIIdempotencyRecord.objects.exists())

    def test_two_owner_sessions_race_same_key_and_recover_one_committed_job(self):
        url, payload = self.writes()[1]
        key = str(uuid4())
        barrier = Barrier(2)
        def submit(index):
            close_old_connections()
            barrier.wait(timeout=10)
            try:
                result = self.post(url, payload, key, client=self.clients[index])
                return result.status_code, result.content
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, (0, 1)))
        self.assertIn(202, [status for status, _ in results])
        self.assertTrue(all(status in (202, 409) for status, _ in results))
        replay = self.post(url, payload, key, client=self.clients[1])
        self.assertEqual(replay.status_code, 202)
        self.assertTrue(all(body == replay.content for status, body in results if status == 202))
        self.assertEqual(VideoJob.objects.count(), 1)
        self.assertEqual(APIIdempotencyRecord.objects.count(), 1)
        self.project.refresh_from_db()
        self.assertEqual(self.project.workflow_revision, 1)


class DesktopDraftEvidenceTests(TransactionTestCase):
    def setUp(self):
        self.project = VideoProject.objects.create(name='Synthetic draft', target_duration_seconds=60)
        self.asset = MediaAsset.objects.create(
            project=self.project, role='gameplay', original_filename='synthetic.mp4',
            relative_path='synthetic.mp4', sha256='a' * 64,
            duration_seconds=Decimal('60'), video_codec='h264',
        )
        self.transcript = Transcript.objects.create(asset=self.asset, model_name='fake')
        self.segment = TranscriptSegment.objects.create(
            transcript=self.transcript, start_seconds=1, end_seconds=2, text='Synthetic evidence',
        )
        self.analysis = AudioAnalysis.objects.create(
            asset=self.asset, duration_seconds=60, loud_threshold_db=-12, quiet_threshold_db=-40,
        )
        self.cue = AudioCue.objects.create(analysis=self.analysis, kind='loud', start_seconds=1, end_seconds=2)
        self.clip = VideoClip.objects.create(project=self.project, gameplay_asset=self.asset,
                                            title='User edit', start_seconds=10, end_seconds=11)
        self.job = jobs.enqueue_draft(self.asset, auto_approve=True)
        VideoJob.objects.filter(pk=self.job.pk).update(
            status=VideoJob.RUNNING, worker_token='a' * 32, started_at=timezone.now(),
            lease_expires_at=timezone.now() + timedelta(minutes=5),
        )
        self.job.refresh_from_db()

    def execute(self, mutate=None):
        def respond(*args, **kwargs):
            self.assertFalse(connection.in_atomic_block, 'Transaction spans provider call')
            if mutate:
                mutate()
            return OllamaChatResponse(content='{"suggestions":[{"title":"Candidate",'
                                      '"start_seconds":1,"end_seconds":2,"rationale":"Evidence"}]}')
        with patch.object(drafting, 'OllamaService') as service:
            def capabilities():
                self.assertFalse(connection.in_atomic_block, 'Transaction spans capability request')
                return frozenset({'completion'})
            service.return_value.get_model_capabilities.side_effect = capabilities
            service.return_value.chat_messages.side_effect = respond
            jobs._execute_claimed_job(self.job, self.job.worker_token)
        self.job.refresh_from_db()
        return service

    def assert_stale(self, mutate):
        # Some cases create extra evidence after setUp. Queue after that setup
        # so the tested mutation really happens during provider inference.
        self.job.delete()
        self.job = jobs.enqueue_draft(self.asset, auto_approve=True)
        VideoJob.objects.filter(pk=self.job.pk).update(
            status=VideoJob.RUNNING, worker_token='a' * 32, started_at=timezone.now(),
            lease_expires_at=timezone.now() + timedelta(minutes=5),
        )
        self.job.refresh_from_db()
        service = self.execute(mutate)
        service.return_value.chat_messages.assert_called()
        self.assertEqual(self.job.status, VideoJob.FAILED)
        self.assertNotIn('Synthetic evidence', self.job.error_message)
        self.assertFalse(VideoDraft.objects.filter(job=self.job).exists())
        self.assertEqual(self.project.clips.count(), 1)
        self.assertFalse(self.project.jobs.filter(job_type=VideoJob.RENDER).exists())

    def test_unchanged_nonvision_applies_once_without_transaction_over_provider(self):
        self.execute()
        self.assertEqual(self.job.status, VideoJob.COMPLETED)
        self.assertEqual(self.project.clips.count(), 2)
        self.assertEqual(self.project.jobs.filter(job_type=VideoJob.RENDER).count(), 1)
        with patch.object(drafting, 'OllamaService', side_effect=AssertionError('replayed provider')):
            drafting.draft_job(self.job.pk)
        self.assertEqual(self.project.clips.count(), 2)
        self.assertEqual(self.project.jobs.filter(job_type=VideoJob.RENDER).count(), 1)

    def test_pairing_change_during_provider_fails(self):
        self.assert_stale(lambda: VideoPairing.objects.create(
            gameplay_asset=self.asset, sync_offset_ms=100, confirmed=True,
        ))

    def test_clip_change_during_provider_retains_user_edit(self):
        self.assert_stale(lambda: VideoClip.objects.filter(pk=self.clip.pk).update(title='Changed by user'))
        self.clip.refresh_from_db()
        self.assertEqual(self.clip.title, 'Changed by user')

    def test_transcript_change_during_provider_fails(self):
        self.assert_stale(lambda: TranscriptSegment.objects.filter(pk=self.segment.pk).update(text='Changed'))

    def test_transcript_replacement_during_provider_fails(self):
        def replace():
            self.segment.delete()
            TranscriptSegment.objects.create(transcript=self.transcript, start_seconds=1, end_seconds=2,
                                             text='Synthetic evidence')
        self.assert_stale(replace)

    def test_audio_change_during_provider_fails(self):
        self.assert_stale(lambda: AudioCue.objects.filter(pk=self.cue.pk).update(kind='quiet'))

    def test_analysis_metadata_change_during_provider_fails(self):
        self.assert_stale(lambda: AudioAnalysis.objects.filter(pk=self.analysis.pk).update(loud_threshold_db=-10))

    def test_existing_render_proposal_change_during_provider_fails(self):
        old_job = VideoJob.objects.create(project=self.project, asset=self.asset,
                                          job_type=VideoJob.DRAFT, status=VideoJob.COMPLETED)
        old_draft = VideoDraft.objects.create(job=old_job, model_name='fake',
                                             target_duration_seconds=60, facecam_sync_offset_ms=0)
        self.assert_stale(lambda: VideoDraft.objects.filter(pk=old_draft.pk).update(
            render_proposal_approved=True,
        ))

    def test_paired_camera_evidence_change_during_provider_fails(self):
        camera = MediaAsset.objects.create(
            project=self.project, role='facecam', original_filename='camera.mp4',
            relative_path='camera.mp4', sha256='b' * 64,
            duration_seconds=60, video_codec='h264',
        )
        VideoPairing.objects.create(gameplay_asset=self.asset, facecam_asset=camera,
                                    confirmed=True, sync_offset_ms=100)
        transcript = Transcript.objects.create(asset=camera, model_name='fake')
        segment = TranscriptSegment.objects.create(transcript=transcript, start_seconds=1,
                                                    end_seconds=2, text='Camera evidence')
        self.assert_stale(lambda: TranscriptSegment.objects.filter(pk=segment.pk).update(text='Changed camera'))

    def test_prior_targeted_suggestion_change_during_provider_fails(self):
        old_job = VideoJob.objects.create(project=self.project, asset=self.asset,
                                          job_type=VideoJob.DRAFT, status=VideoJob.COMPLETED)
        draft = VideoDraft.objects.create(job=old_job, model_name='fake', target_duration_seconds=60,
                                          facecam_sync_offset_ms=0)
        suggestion = DraftSuggestion.objects.create(draft=draft, position=0, title='Old', rationale='Evidence',
                                                     start_seconds=10, end_seconds=11, applied_clip=self.clip)
        self.assert_stale(lambda: DraftSuggestion.objects.filter(pk=suggestion.pk).update(position=1))

    def test_asset_change_during_provider_fails(self):
        self.assert_stale(lambda: MediaAsset.objects.filter(pk=self.asset.pk).update(sha256='b' * 64))

    def test_frame_publication_during_provider_fails_without_file_reads(self):
        self.assert_stale(lambda: VideoFrame.objects.create(
            asset=self.asset, job=self.job, timestamp_seconds=1, relative_path='synthetic-frame.jpg',
        ))

    def test_cancel_during_provider_is_acknowledged_without_applying(self):
        self.execute(lambda: jobs.request_job_cancellation(self.project.pk, self.job.pk))
        self.assertEqual(self.job.status, VideoJob.CANCELLED)
        self.assertEqual(self.project.clips.count(), 1)
        self.assertFalse(VideoDraft.objects.filter(job=self.job).exists())
        self.assertFalse(self.project.jobs.filter(job_type=VideoJob.RENDER).exists())

    def test_provider_exception_after_cancel_terminalizes_same_owner(self):
        def fail():
            jobs.request_job_cancellation(self.project.pk, self.job.pk)
            raise RuntimeError('private synthetic provider failure')
        with patch.object(jobs, 'diagnostic_event') as diagnostic:
            self.execute(fail)
        self.assertEqual(self.job.status, VideoJob.CANCELLED)
        self.assertIsNotNone(self.job.completed_at)
        self.assertNotIn('private synthetic', self.job.error_message)
        self.assertTrue(any(call.args[0] == 'job.handler_failed' and
                            isinstance(call.kwargs.get('exception'), RuntimeError)
                            for call in diagnostic.call_args_list))
        self.assertEqual(self.project.clips.count(), 1)
        self.assertFalse(self.project.jobs.filter(job_type=VideoJob.RENDER).exists())

    def test_normal_provider_exception_records_failure(self):
        def fail():
            raise RuntimeError('private synthetic provider failure')
        self.execute(fail)
        self.assertEqual(self.job.status, VideoJob.FAILED)
        self.assertIsNotNone(self.job.completed_at)
        self.assertNotIn('private synthetic', self.job.error_message)
        self.assertEqual(self.project.clips.count(), 1)

    @staticmethod
    def synthetic_busy():
        native = sqlite3.OperationalError('synthetic locked')
        native.sqlite_errorcode = sqlite3.SQLITE_BUSY
        error = OperationalError('synthetic contention')
        error.__cause__ = native
        return error

    def test_transient_terminalization_contention_retries_without_transaction_during_backoff(self):
        once = jobs._finish_failed_standalone_once
        attempts = 0
        def finish(*args):
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise self.synthetic_busy()
            return once(*args)
        def fail():
            jobs.request_job_cancellation(self.project.pk, self.job.pk)
            raise RuntimeError('synthetic provider failure')
        def pause(_):
            self.assertFalse(connection.in_atomic_block)
        with patch.object(jobs, '_finish_failed_standalone_once', side_effect=finish):
            with patch.object(jobs.time, 'sleep', side_effect=pause) as sleep:
                self.execute(fail)
        self.assertEqual(attempts, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(self.job.status, VideoJob.CANCELLED)
        self.assertIsNotNone(self.job.completed_at)

    def test_persistent_terminalization_contention_propagates_unresolved_state(self):
        def fail():
            jobs.request_job_cancellation(self.project.pk, self.job.pk)
            raise RuntimeError('synthetic provider failure')
        with patch.object(jobs, '_finish_failed_standalone_once', side_effect=self.synthetic_busy()) as finish:
            with patch.object(jobs.time, 'sleep') as sleep:
                with patch.object(jobs, 'diagnostic_event') as diagnostic:
                    with self.assertRaises(OperationalError):
                        self.execute(fail)
        self.assertEqual(finish.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, VideoJob.RUNNING)
        self.assertIsNone(self.job.completed_at)
        self.assertIsNotNone(self.job.cancel_requested_at)
        events = [call.args[0] for call in diagnostic.call_args_list]
        self.assertIn('job.handler_failed', events)
        self.assertIn('job.terminalization_failed', events)
        self.assertEqual(events.count('job.terminalization_retry'), 2)
        self.assertNotIn('job.cancelled', events)
        self.assertNotIn('job.failed', events)

    def test_noncontention_database_failure_is_not_retried_or_suppressed(self):
        def fail():
            raise RuntimeError('synthetic provider failure')
        with patch.object(jobs, '_finish_failed_standalone_once',
                          side_effect=OperationalError('synthetic unavailable')) as finish:
            with patch.object(jobs.time, 'sleep') as sleep:
                with self.assertRaises(OperationalError):
                    self.execute(fail)
        self.assertEqual(finish.call_count, 1)
        sleep.assert_not_called()
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, VideoJob.RUNNING)

    def test_terminalization_retry_cannot_take_over_changed_owner_or_terminal_state(self):
        for outcome in ('owner', 'terminal'):
            with self.subTest(outcome=outcome):
                VideoJob.objects.filter(pk=self.job.pk).update(
                    status=VideoJob.RUNNING, worker_token='a' * 32, completed_at=None,
                )
                self.job.refresh_from_db()
                once = jobs._finish_failed_standalone_once
                attempts = 0
                def finish(*args):
                    nonlocal attempts
                    attempts += 1
                    if attempts == 1:
                        raise self.synthetic_busy()
                    return once(*args)
                def pause(_):
                    self.assertFalse(connection.in_atomic_block)
                    if outcome == 'owner':
                        VideoJob.objects.filter(pk=self.job.pk).update(worker_token='b' * 32)
                    else:
                        VideoJob.objects.filter(pk=self.job.pk).update(
                            status=VideoJob.COMPLETED, completed_at=timezone.now(),
                        )
                def fail():
                    raise RuntimeError('synthetic provider failure')
                with patch.object(jobs, '_finish_failed_standalone_once', side_effect=finish):
                    with patch.object(jobs.time, 'sleep', side_effect=pause):
                        self.execute(fail)
                self.assertEqual(attempts, 2)
                self.assertEqual(self.job.status, VideoJob.RUNNING if outcome == 'owner' else VideoJob.COMPLETED)
                if outcome == 'owner':
                    self.assertEqual(self.job.worker_token, 'b' * 32)
                    self.assertIsNone(self.job.completed_at)

    def test_provider_exception_after_owner_loss_does_not_terminalize_other_worker(self):
        def fail():
            jobs.request_job_cancellation(self.project.pk, self.job.pk)
            VideoJob.objects.filter(pk=self.job.pk).update(worker_token='b' * 32)
            raise RuntimeError('private synthetic provider failure')
        self.execute(fail)
        self.assertEqual(self.job.status, VideoJob.RUNNING)
        self.assertEqual(self.job.worker_token, 'b' * 32)
        self.assertIsNone(self.job.completed_at)
        self.assertEqual(self.project.clips.count(), 1)

    def test_provider_exception_cannot_overwrite_any_terminal_status(self):
        for status in (VideoJob.COMPLETED, VideoJob.FAILED, VideoJob.CANCELLED):
            with self.subTest(status=status):
                VideoJob.objects.filter(pk=self.job.pk).update(
                    status=VideoJob.RUNNING, completed_at=None, error_message='Original outcome',
                )
                def fail():
                    VideoJob.objects.filter(pk=self.job.pk).update(
                        status=status, completed_at=timezone.now(),
                    )
                    raise RuntimeError('private synthetic provider failure')
                self.execute(fail)
                self.assertEqual(self.job.status, status)
                self.assertEqual(self.job.error_message, 'Original outcome')
                self.assertIsNotNone(self.job.completed_at)

    def test_revoked_consent_during_provider_fails(self):
        self.assert_stale(lambda: VideoJob.objects.filter(pk=self.job.pk).update(auto_approve=False))

    def test_changed_owner_during_provider_cannot_publish(self):
        self.execute(lambda: VideoJob.objects.filter(pk=self.job.pk).update(worker_token='b' * 32))
        self.assertEqual(self.job.status, VideoJob.RUNNING)
        self.assertFalse(VideoDraft.objects.filter(job=self.job).exists())
        self.assertEqual(self.project.clips.count(), 1)

    def test_owner_changed_before_handler_entry_cannot_use_new_lease(self):
        VideoJob.objects.filter(pk=self.job.pk).update(worker_token='b' * 32)
        service = self.execute()
        service.assert_not_called()
        self.assertEqual(self.job.status, VideoJob.RUNNING)
        self.assertFalse(VideoDraft.objects.filter(job=self.job).exists())
        self.assertEqual(self.project.clips.count(), 1)

    def test_expired_lease_during_provider_fails(self):
        self.assert_stale(lambda: VideoJob.objects.filter(pk=self.job.pk).update(
            lease_expires_at=timezone.now() - timedelta(seconds=1),
        ))

    def test_render_enqueue_failure_rolls_back_all_generated_data(self):
        with patch.object(jobs, 'enqueue_render', side_effect=jobs.QueueConflict('synthetic failure')):
            self.execute()
        self.assertEqual(self.job.status, VideoJob.FAILED)
        self.assertEqual(self.project.clips.count(), 1)
        self.assertFalse(VideoDraft.objects.filter(job=self.job).exists())
        self.assertFalse(self.project.jobs.filter(job_type=VideoJob.RENDER).exists())
        self.project.refresh_from_db()
        self.assertEqual(self.project.workflow_revision, 0)

    def test_snapshot_bound_fails_before_provider(self):
        with patch.object(drafting, 'MAX_AUTO_SNAPSHOT_BYTES', 1):
            service = self.execute()
        self.assertEqual(self.job.status, VideoJob.FAILED)
        service.assert_not_called()
        self.assertEqual(self.project.clips.count(), 1)

    def test_snapshot_row_bound_fails_before_provider(self):
        with patch.object(drafting, 'MAX_EVIDENCE_ITEMS', 1):
            service = self.execute()
        self.assertEqual(self.job.status, VideoJob.FAILED)
        service.assert_not_called()

    def test_final_sqlite_fence_serializes_concurrent_evidence_publication(self):
        snapshot = drafting._auto_snapshot
        calls = 0
        def compare(project_id):
            nonlocal calls
            calls += 1
            result = snapshot(project_id)
            if calls == 2:
                def publish():
                    close_old_connections()
                    try:
                        TranscriptSegment.objects.filter(pk=self.segment.pk).update(text='Concurrent evidence')
                        return True
                    except OperationalError:
                        return False
                    finally:
                        close_old_connections()
                with ThreadPoolExecutor(max_workers=1) as pool:
                    self.assertFalse(pool.submit(publish).result(timeout=10))
            return result
        with patch.object(drafting, '_auto_snapshot', side_effect=compare):
            self.execute()
        self.assertEqual(self.job.status, VideoJob.COMPLETED)
        self.segment.refresh_from_db()
        self.assertEqual(self.segment.text, 'Synthetic evidence')

    def test_provider_allows_concurrent_database_writer_before_final_fence(self):
        def publish():
            def write():
                close_old_connections()
                try:
                    TranscriptSegment.objects.filter(pk=self.segment.pk).update(text='Concurrent evidence')
                finally:
                    close_old_connections()
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(write).result(timeout=10)
        self.assert_stale(publish)

    def test_manual_review_does_not_apply_stale_suggestions(self):
        VideoJob.objects.filter(pk=self.job.pk).update(auto_approve=False)
        self.execute(lambda: TranscriptSegment.objects.filter(pk=self.segment.pk).update(text='Changed'))
        self.assertEqual(self.job.status, VideoJob.COMPLETED)
        self.assertTrue(VideoDraft.objects.filter(job=self.job).exists())
        self.assertEqual(self.project.clips.count(), 1)
        self.assertFalse(self.project.jobs.filter(job_type=VideoJob.RENDER).exists())

    def test_vision_autoapproval_fails_explicitly_before_files_or_provider(self):
        VideoJob.objects.filter(pk=self.job.pk).update(include_vision=True)
        with patch.object(drafting, 'build_draft_chunks', side_effect=AssertionError('file preparation')):
            service = self.execute()
        self.assertEqual(self.job.status, VideoJob.FAILED)
        self.assertIn('Vision auto-approval is unavailable', self.job.error_message)
        service.assert_not_called()
        self.assertEqual(self.project.clips.count(), 1)
        self.assertFalse(self.project.jobs.filter(job_type=VideoJob.RENDER).exists())

@override_settings(ROOT_URLCONF=__name__, HOMELAB_OWNER_USERNAME='video-owner')
class VideoDomainConcurrencyTests(TransactionTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='video-domain-fixture-')
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        inbox = root / 'inbox'
        inbox.mkdir()
        (inbox / 'synthetic.mp4').write_bytes(b'synthetic concurrency fixture')
        local = override_settings(VIDEO_EDITOR_STORAGE_ROOT=root, VIDEO_EDITOR_INBOX=inbox)
        local.enable()
        self.addCleanup(local.disable)

    def test_guided_recovery_hook_does_not_reclaim_standalone_jobs(self):
        project = VideoProject.objects.create(name='Synthetic unrecovered standalone')
        now = timezone.now()
        job = VideoJob.objects.create(
            project=project, job_type=VideoJob.DRAFT, status=VideoJob.RUNNING,
            worker_token='a' * 32, heartbeat_at=now - timedelta(minutes=10),
            lease_expires_at=now - timedelta(minutes=5),
        )
        with patch.object(automated_run, 'recover_interrupted_job') as recover:
            with patch.object(jobs, 'job_execution_guard', side_effect=AssertionError('unsafe recovery')):
                self.assertEqual(jobs.recover_interrupted_runs(project.pk, now=now), [])
        recover.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.RUNNING)
        self.assertEqual(job.worker_token, 'a' * 32)
        self.assertIsNone(job.completed_at)

    def test_failure_publication_races_cancellation_without_leaving_running_job(self):
        project = VideoProject.objects.create(name='Synthetic failure cancellation race')
        job = VideoJob.objects.create(
            project=project, job_type=VideoJob.DRAFT, status=VideoJob.RUNNING,
            worker_token='a' * 32,
        )
        barrier = Barrier(2)
        def act(cancel):
            close_old_connections()
            barrier.wait(timeout=10)
            try:
                if cancel:
                    return jobs.request_job_cancellation(project.pk, job.pk)
                return jobs._finish_failed_standalone(job.pk, 'a' * 32, 'Draft failed.', 'Safe failure.')
            except OperationalError:
                return None
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(act, (False, True)))
        # Production owns its bounded retry; the test does not manually recover.
        job.refresh_from_db()
        self.assertIn(job.status, (VideoJob.FAILED, VideoJob.CANCELLED))
        self.assertIsNotNone(job.completed_at)
        if job.status == VideoJob.CANCELLED:
            self.assertIsNotNone(job.cancel_requested_at)

    def test_concurrent_track_replays_increment_project_revision_once(self):
        self.project = VideoProject.objects.create(name='Synthetic track race')
        self.asset = MediaAsset.objects.create(
            project=self.project, role='gameplay', original_filename='synthetic.mp4',
            relative_path='projects/synthetic/source/synthetic.mp4', sha256='a' * 64,
            duration_seconds=Decimal('60.000'), video_codec='h264', audio_codec='aac',
        )
        source = VideoAPITests.completed_synthetic_run(self)
        self.project.refresh_from_db()
        initial = self.project.workflow_revision
        key = str(uuid4())
        changes = [{'clip_index': 0, 'included': True, 'start_seconds': '2', 'end_seconds': '9'}]
        barrier = Barrier(2)

        def create():
            close_old_connections()
            barrier.wait(timeout=10)
            try:
                run = automated_run.create_track_revision(
                    self.project.pk, source.pk, 0, idempotency_key=key,
                    adjustments=changes, audio_levels={'gameplay': '1', 'camera': '0.5'},
                    render_authorized=True,
                )
                return str(run.pk)
            except OperationalError:
                return None
            finally:
                close_old_connections()

        with patch.object(automated_run, '_content_sha256', side_effect=AssertionError('media read')):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: create(), range(2)))
            self.assertTrue(any(results))
            for _ in range(2):
                recovered = automated_run.create_track_revision(
                    self.project.pk, source.pk, 0, idempotency_key=key,
                    adjustments=changes, audio_levels={'gameplay': '1', 'camera': '0.5'},
                    render_authorized=True,
                )
                self.assertTrue(all(result in (None, str(recovered.pk)) for result in results))
        self.assertEqual(VideoRun.objects.count(), 2)
        self.assertEqual(VideoJob.objects.filter(phase__run=recovered).count(), 1)
        self.project.refresh_from_db()
        self.assertEqual(self.project.workflow_revision, initial + 1)

    def test_concurrent_reorders_with_same_revision_cannot_both_apply(self):
        owner = get_user_model().objects.create_user(username='video-owner', password='synthetic')
        project = VideoProject.objects.create(name='Synthetic reorder race')
        asset = MediaAsset.objects.create(project=project, role='gameplay', original_filename='synthetic.mp4',
                                          relative_path='synthetic.mp4', sha256='a' * 64)
        first = VideoClip.objects.create(project=project, gameplay_asset=asset,
                                         start_seconds=1, end_seconds=2, position=0)
        second = VideoClip.objects.create(project=project, gameplay_asset=asset,
                                          start_seconds=3, end_seconds=4, position=1)
        third = VideoClip.objects.create(project=project, gameplay_asset=asset,
                                         start_seconds=5, end_seconds=6, position=2)
        clients = [Client(), Client()]
        for client in clients:
            client.force_login(owner)
        barrier = Barrier(2)
        url = f'/api/v1/video/projects/{project.pk}/clips/order/'

        def reorder(index):
            close_old_connections()
            barrier.wait(timeout=10)
            try:
                ids = ([second.pk, third.pk, first.pk] if index == 0
                       else [third.pk, first.pk, second.pk])
                return clients[index].put(url, {'revision': 0, 'clip_ids': ids},
                                          content_type='application/json',
                                          HTTP_IDEMPOTENCY_KEY=str(uuid4())).status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reorder, range(2)))
        self.assertEqual(sorted(results), [200, 409])
        project.refresh_from_db()
        self.assertEqual(project.workflow_revision, 1)

    def test_queued_cancel_races_atomic_claim_without_flagging_running_job(self):
        project = VideoProject.objects.create(name='Synthetic cancellation race')
        job = VideoJob.objects.create(project=project, job_type=VideoJob.RENDER)
        barrier = Barrier(2)

        def claim():
            close_old_connections()
            barrier.wait(timeout=10)
            try:
                return VideoJob.objects.filter(pk=job.pk, status=VideoJob.QUEUED).update(status=VideoJob.RUNNING)
            except OperationalError:
                return None
            finally:
                close_old_connections()

        def cancel():
            close_old_connections()
            barrier.wait(timeout=10)
            try:
                return jobs.cancel_queued_standalone_job(project.pk, job.pk)
            except OperationalError:
                return None
            finally:
                close_old_connections()

        with patch.object(jobs, '_job_event'):
            with ThreadPoolExecutor(max_workers=2) as pool:
                claim_future = pool.submit(claim)
                cancel_future = pool.submit(cancel)
                claimed, cancelled = claim_future.result(), cancel_future.result()
        job.refresh_from_db()
        if job.status == VideoJob.RUNNING:
            self.assertEqual(claimed, 1)
            self.assertIn(cancelled, (None, VideoJob.RUNNING))
            self.assertIsNone(job.cancel_requested_at)
        else:
            self.assertEqual(job.status, VideoJob.CANCELLED)
            self.assertEqual(cancelled, VideoJob.CANCELLED)
            self.assertIn(claimed, (None, 0))
            self.assertIsNotNone(job.cancel_requested_at)

    def test_concurrent_same_key_creates_at_most_one_run_and_retry_reuses_it(self):
        project = VideoProject.objects.create(name='Synthetic concurrent run')
        key = str(uuid4())
        barrier = Barrier(2)

        def create():
            close_old_connections()
            barrier.wait(timeout=10)
            try:
                return str(automated_run.create_automated_run(
                    project.pk, ['synthetic.mp4'], idempotency_key=key,
                    target_duration_seconds=60, create_authorized=True,
                ).pk)
            except (OperationalError, jobs.QueueConflict):
                return None  # SQLite may reject one concurrent writer as busy.
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: create(), range(2)))
        self.assertTrue(any(results))
        recovered = automated_run.create_automated_run(
            project.pk, ['synthetic.mp4'], idempotency_key=key,
            target_duration_seconds=60, create_authorized=True,
        )
        self.assertEqual(VideoRun.objects.count(), 1)
        self.assertEqual(VideoJob.objects.count(), 1)
        self.assertTrue(all(result in (None, str(recovered.pk)) for result in results))
        project.refresh_from_db()
        self.assertEqual(project.workflow_revision, 1)

    def test_concurrent_retry_creates_only_one_new_attempt(self):
        project = VideoProject.objects.create(name='Synthetic retry')
        run = automated_run.create_automated_run(
            project.pk, ['synthetic.mp4'], idempotency_key=str(uuid4()),
            target_duration_seconds=60, create_authorized=True,
        )
        phase = run.phases.get(name='import')
        VideoJob.objects.filter(phase=phase).update(status=VideoJob.FAILED)
        type(phase).objects.filter(pk=phase.pk).update(status='failed')
        VideoRun.objects.filter(pk=run.pk).update(
            status=VideoRun.AWAITING_DECISION,
            decision={'kind': 'retry', 'phase_id': phase.pk, 'retryable': True},
        )
        barrier = Barrier(2)

        def retry():
            close_old_connections()
            barrier.wait(timeout=10)
            try:
                return automated_run.retry_automated_run(project.pk, run.pk, 0)
            except OperationalError:
                return False
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: retry(), range(2)))
        self.assertEqual(results.count(True), 1)
        self.assertEqual(VideoJob.objects.filter(phase=phase, status=VideoJob.QUEUED).count(), 1)
        self.assertEqual(VideoJob.objects.filter(phase=phase).count(), 2)
