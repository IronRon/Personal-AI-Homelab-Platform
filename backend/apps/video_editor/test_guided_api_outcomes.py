"""HTTP-level Guided preparation outcomes, using isolated synthetic data."""
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import OperationalError, close_old_connections, connection
from django.db.models.query import QuerySet
from django.test import Client, TransactionTestCase, override_settings

from .models import VideoCreatePreparation, VideoJob, VideoProject, VideoRun
from .services import automated_run as auto, create_preparation


@override_settings(ROOT_URLCONF='apps.video_editor.test_api', HOMELAB_OWNER_USERNAME='video-owner',
                   OLLAMA_MODEL='synthetic-model')
class GuidedAPIOutcomeTests(TransactionTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='guided-http-outcomes-')
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        inbox = root / 'inbox'
        inbox.mkdir()
        (inbox / 'synthetic.mp4').write_bytes(b'synthetic media')
        local = override_settings(VIDEO_EDITOR_STORAGE_ROOT=root, VIDEO_EDITOR_INBOX=inbox)
        local.enable()
        self.addCleanup(local.disable)
        self.owner = get_user_model().objects.create_user(username='video-owner', password='synthetic')
        self.project = VideoProject.objects.create(name='Synthetic', target_duration_seconds=60)
        self.url = f'/api/v1/video/projects/{self.project.pk}/runs/'
        self.payload = {'recordings': ['synthetic.mp4'], 'idempotency_key': str(uuid4()),
                        'target_seconds': 60, 'confirm': True}
        self.browser, self.token = self.make_browser()
        self.assertIn('apps.core.api.middleware.APIErrorMiddleware', settings.MIDDLEWARE)

    def make_browser(self):
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.owner)
        return browser, browser.get('/token/').json()['token']

    def post(self, payload=None, *, browser=None, token=None):
        return (browser or self.browser).post(
            self.url, payload or self.payload, content_type='application/json',
            HTTP_X_CSRFTOKEN=token or self.token,
        )

    def assert_safe(self, response, code, status=409):
        self.assertEqual(response.status_code, status)
        self.assertEqual(response.json()['error']['code'], code)
        self.assertEqual(response.json()['error']['fields'], {})
        body = response.content.decode()
        for secret in (self.payload['idempotency_key'], 'synthetic.mp4', 'private-secret'):
            self.assertNotIn(secret, body)

    def test_active_request_conflict_and_replay_through_middleware(self):
        browser, token = self.make_browser()
        entered, release = Event(), Event()
        prepare = create_preparation.prepare_sources

        def slow(*args, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            entered.set()
            if not release.wait(10):
                raise AssertionError('test did not release preparation')
            return prepare(*args, **kwargs)

        def create():
            close_old_connections()
            try:
                return self.post(browser=browser, token=token)
            finally:
                close_old_connections()

        with patch.object(create_preparation, 'prepare_sources', side_effect=slow) as copying:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(create)
                try:
                    self.assertTrue(entered.wait(10))
                    active = self.post()
                    self.assert_safe(active, 'preparation_in_progress')
                    self.assertEqual(active['Retry-After'], '3')
                    conflict = self.post({**self.payload, 'target_seconds': 61})
                    self.assert_safe(conflict, 'idempotency_conflict')
                    anonymous = Client().post(self.url, self.payload, content_type='application/json')
                    self.assertIn(anonymous.status_code, (401, 403))
                    other = get_user_model().objects.create_user(username='other', password='synthetic')
                    denied = Client()
                    denied.force_login(other)
                    self.assertEqual(denied.post(self.url, self.payload, content_type='application/json').status_code,
                                     403)
                    csrf = Client(enforce_csrf_checks=True)
                    csrf.force_login(self.owner)
                    self.assertEqual(csrf.post(self.url, self.payload, content_type='application/json').status_code,
                                     403)
                finally:
                    release.set()
                first = future.result(timeout=10)
            self.assertEqual(copying.call_count, 1)
        self.assertEqual(first.status_code, 202)
        replay = self.post()
        self.assertEqual(replay.status_code, 202)
        self.assertEqual(replay.json()['data']['id'], first.json()['data']['id'])
        self.assertEqual(VideoRun.objects.count(), 1)
        self.assertEqual(VideoJob.objects.count(), 1)

    def test_commit_between_replay_queries_returns_same_http_run(self):
        first = QuerySet.first
        winner = []
        browser, token = self.make_browser()

        def finish_winner(queryset):
            result = first(queryset)
            if queryset.model is VideoRun and result is None and not winner:
                # Set a sentinel before the nested request to avoid recursion.
                winner.append(None)
                winner[0] = self.post(browser=browser, token=token)
            return result

        with patch.object(QuerySet, 'first', finish_winner), \
             patch.object(create_preparation, 'prepare_sources',
                          wraps=create_preparation.prepare_sources) as prepare:
            replay = self.post()
        self.assertEqual(winner[0].status_code, 202)
        self.assertEqual(replay.status_code, 202)
        self.assertEqual(replay.json()['data']['id'], winner[0].json()['data']['id'])
        self.assertEqual(prepare.call_count, 1)
        self.assertEqual(VideoRun.objects.count(), 1)
        self.assertEqual(VideoJob.objects.count(), 1)

    def test_confirmed_pre_enqueue_failure_is_recovery_required(self):
        with patch.object(create_preparation, 'prepare_sources',
                          side_effect=create_preparation.PreparationError('private-secret')):
            first = self.post()
        self.assert_safe(first, 'recovery_required')
        self.assertNotIn('Retry-After', first)
        self.assertEqual(VideoCreatePreparation.objects.get().status, VideoCreatePreparation.FAILED)
        with patch.object(create_preparation, 'prepare_sources', side_effect=AssertionError('reprepared')):
            self.assert_safe(self.post(), 'recovery_required')
        self.assert_safe(self.post({**self.payload, 'target_seconds': 61}), 'idempotency_conflict')
        self.assertFalse(VideoRun.objects.exists())

    def test_snapshot_bound_after_staging_is_recovery_required(self):
        snapshot = auto._guided_snapshot
        calls = 0

        def overflow_after_copy(project_id, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise auto.DraftAutoApprovalError('bounds')
            return snapshot(project_id, *args, **kwargs)

        with patch.object(auto, '_guided_snapshot', side_effect=overflow_after_copy):
            first = self.post()
        self.assertEqual(calls, 2)
        self.assert_safe(first, 'recovery_required')
        self.assertNotIn('Retry-After', first)
        preparation = VideoCreatePreparation.objects.get()
        self.assertEqual(preparation.status, VideoCreatePreparation.FAILED)
        self.assertTrue((create_preparation._directory(self.project.pk, preparation.pk) / '00.mp4').is_file())
        self.assert_safe(self.post(), 'recovery_required')
        self.assertFalse(VideoRun.objects.exists())
        self.assertFalse(VideoJob.objects.exists())

    def test_snapshot_bound_before_reservation_remains_invalid_run(self):
        with patch.object(auto, '_guided_snapshot', side_effect=auto.DraftAutoApprovalError('bounds')):
            result = self.post()
        self.assert_safe(result, 'invalid_run', 400)
        self.assertFalse(VideoCreatePreparation.objects.exists())
        self.assertFalse(VideoRun.objects.exists())

    def test_unowned_preparing_and_ambiguous_reservations_are_unknown(self):
        preparation = VideoCreatePreparation.objects.create(
            project=self.project, idempotency_key=self.payload['idempotency_key'],
            caller_inputs={'filenames': ['synthetic.mp4'], 'roles': {}, 'target_seconds': 60,
                           'audio_levels': {'gameplay': '1', 'camera': '0.501187'}},
            request={}, lock_device='1', lock_inode='1', baseline_sha256='0' * 64,
        )
        for status in (VideoCreatePreparation.PREPARING, VideoCreatePreparation.NEEDS_ATTENTION,
                       VideoCreatePreparation.COMMITTED):
            VideoCreatePreparation.objects.filter(pk=preparation.pk).update(status=status)
            with patch.object(create_preparation, 'prepare_sources', side_effect=AssertionError('reprepared')):
                response = self.post()
            self.assert_safe(response, 'preparation_outcome_unknown')
            self.assertNotIn('Retry-After', response)
        self.assertFalse(VideoRun.objects.exists())

    def test_commit_then_database_error_replays_original(self):
        prepare = create_preparation.prepare_sources
        commit = connection.commit
        failed = False

        def commit_then_failure():
            nonlocal failed
            commit()
            if not failed:
                failed = True
                raise OperationalError('private-secret')

        with ExitStack() as patches:
            def prepare_then_patch(*args, **kwargs):
                result = prepare(*args, **kwargs)
                patches.enter_context(patch.object(connection, 'commit', side_effect=commit_then_failure))
                return result

            patches.enter_context(patch.object(create_preparation, 'prepare_sources', side_effect=prepare_then_patch))
            response = self.post()
        self.assert_safe(response, 'database_unavailable', 503)
        self.assertIn('outcome may be unknown', response.json()['error']['message'])
        self.assertNotIn('Retry-After', response)
        with patch.object(create_preparation, 'prepare_sources', side_effect=AssertionError('reprepared')):
            replay = self.post()
        self.assertEqual(replay.status_code, 202)
        self.assertEqual(str(VideoRun.objects.get().pk), replay.json()['data']['id'])
        self.assertEqual(VideoJob.objects.count(), 1)

    def test_database_error_building_status_after_commit_is_ambiguous(self):
        with patch('apps.video_editor.api.views.run_status', side_effect=OperationalError('private-secret')):
            response = self.post()
        self.assert_safe(response, 'database_unavailable', 503)
        self.assertIn('outcome may be unknown', response.json()['error']['message'])
        replay = self.post()
        self.assertEqual(replay.status_code, 202)
        self.assertEqual(str(VideoRun.objects.get().pk), replay.json()['data']['id'])
        self.assertEqual(VideoJob.objects.count(), 1)

    def test_unexpected_error_is_generic(self):
        with patch.object(auto, 'create_automated_run', side_effect=RuntimeError('private-secret')):
            response = self.post()
        self.assert_safe(response, 'internal_error', 500)
        self.assertFalse(VideoRun.objects.exists())
