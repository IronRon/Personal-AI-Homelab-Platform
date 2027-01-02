"""Synthetic, project-scoped render downloads; no real media or worker."""
import hashlib
import os
import tempfile
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings

from . import views as video_views
from .api import views as api_views
from .models import VideoJob, VideoProject, VideoRun, VideoRunPhase
from .services.run_render import run_output_path


@skipUnless(video_views._supports_secure_downloads(), 'Requires secure POSIX directory-relative opens')
@override_settings(ROOT_URLCONF='apps.video_editor.test_api', HOMELAB_OWNER_USERNAME='video-owner')
class VerifiedRenderDownloadTests(TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='verified-video-download-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        local = override_settings(VIDEO_EDITOR_STORAGE_ROOT=self.root)
        local.enable()
        self.addCleanup(local.disable)
        users = get_user_model()
        self.owner = users.objects.create_user(username='video-owner', password='synthetic')
        self.other = users.objects.create_user(username='other', password='synthetic')
        self.client.force_login(self.owner)
        self.project = VideoProject.objects.create(name='Synthetic')
        self.foreign = VideoProject.objects.create(name='Other')
        self.data = b'synthetic verified output'
        self.job = VideoJob.objects.create(
            project=self.project, job_type=VideoJob.RENDER, status=VideoJob.COMPLETED,
            output_sha256=hashlib.sha256(self.data).hexdigest(),
        )
        self.output = self.root / 'projects' / str(self.project.pk) / 'renders' / f'highlights-{self.job.pk}.mp4'
        self.output.parent.mkdir(parents=True)
        self.output.write_bytes(self.data)
        VideoJob.objects.filter(pk=self.job.pk).update(output_relative_path=self.output.relative_to(self.root).as_posix())
        self.job.refresh_from_db()
        self.url = f'/api/v1/video/projects/{self.project.pk}/jobs/{self.job.pk}/download/'

    def assert_missing(self, response):
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()['error']['code'], 'not_found')
        text = response.content.decode()
        self.assertNotIn(str(self.root), text)
        self.assertNotIn(self.job.output_sha256, text)

    def read(self, response):
        self.assertEqual(response.status_code, 200)
        content = b''.join(response.streaming_content)
        response.close()
        return content

    def guided_job(self):
        run = VideoRun.objects.create(project=self.project, idempotency_key=str(uuid4()), auto_authorized=True)
        VideoRun.objects.filter(pk=run.pk).update(status=VideoRun.COMPLETED)
        phase = VideoRunPhase.objects.create(run=run, name='render', position=0)
        VideoRunPhase.objects.filter(pk=phase.pk).update(status=VideoRunPhase.COMPLETED)
        job = VideoJob.objects.create(
            project=self.project, phase=phase, job_type=VideoJob.RENDER, status=VideoJob.COMPLETED,
            output_sha256=hashlib.sha256(self.data).hexdigest(),
        )
        path = run_output_path(self.project.pk, run.pk, job.pk)
        path.parent.mkdir(parents=True)
        path.write_bytes(self.data)
        VideoJob.objects.filter(pk=job.pk).update(output_relative_path=path.relative_to(self.root).as_posix())
        return run, phase, job, path

    def test_owner_get_headers_scope_and_methods(self):
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.owner)
        response = browser.get(self.url)
        self.assertEqual(response['Content-Type'], 'video/mp4')
        self.assertEqual(response['Content-Disposition'], f'attachment; filename="highlights-{self.job.pk}.mp4"')
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(self.read(response), self.data)
        anonymous = Client().get(self.url)
        self.assertIn(anonymous.status_code, (401, 403))
        denied = Client()
        denied.force_login(self.other)
        self.assertEqual(denied.get(self.url).status_code, 403)
        self.assert_missing(self.client.get(
            f'/api/v1/video/projects/{self.foreign.pk}/jobs/{self.job.pk}/download/'
        ))
        self.assert_missing(self.client.get(
            f'/api/v1/video/projects/{self.project.pk}/jobs/999999999999999999999999999999/download/'
        ))
        self.assertEqual(self.client.post(self.url, {}).status_code, 405)

    def test_download_accept_negotiation_for_standalone_and_guided(self):
        run, _, _, _ = self.guided_job()
        urls = (self.url, f'/api/v1/video/projects/{self.project.pk}/runs/{run.pk}/download/')
        for url in urls:
            for accept in ('video/mp4', 'video/*', '*/*', 'application/json, video/mp4'):
                with self.subTest(url=url, accept=accept):
                    response = self.client.get(url, HTTP_ACCEPT=accept)
                    self.assertEqual(response['Content-Type'], 'video/mp4')
                    self.assertEqual(self.read(response), self.data)
            for accept in ('application/json', 'image/png', 'application/json, video/mp4;q=0',
                           'video/mp4;q=0, */*;q=1'):
                with self.subTest(url=url, accept=accept):
                    response = self.client.get(url, HTTP_ACCEPT=accept)
                    self.assertEqual(response.status_code, 406)
                    self.assertTrue(response['Content-Type'].startswith('application/json'))
                    self.assertEqual(response.json()['error']['code'], 'not_acceptable')
            formatted = self.client.get(url + '?format=json', HTTP_ACCEPT='*/*')
            self.assertEqual(formatted.status_code, 406)
            self.assertEqual(formatted.json()['error']['code'], 'not_acceptable')

    def test_download_errors_remain_json_with_video_or_json_accept(self):
        run, _, _, _ = self.guided_job()
        urls = (self.url, f'/api/v1/video/projects/{self.project.pk}/runs/{run.pk}/download/')
        denied = Client()
        denied.force_login(self.other)
        for url in urls:
            for accept in ('video/mp4', 'application/json', '*/*'):
                with self.subTest(url=url, accept=accept):
                    for response, expected in (
                        (Client().get(url, HTTP_ACCEPT=accept), 401),
                        (denied.get(url, HTTP_ACCEPT=accept), 403),
                        (self.client.post(url, HTTP_ACCEPT=accept), 405),
                    ):
                        self.assertEqual(response.status_code, expected)
                        self.assertTrue(response['Content-Type'].startswith('application/json'))
                        self.assertIn('error', response.json())
            wrong_url = url.replace(str(self.project.pk), str(self.foreign.pk))
            for accept in ('video/mp4', 'application/json', '*/*'):
                with self.subTest(url=wrong_url, accept=accept):
                    self.assert_missing(self.client.get(wrong_url, HTTP_ACCEPT=accept))

    def test_unacceptable_accept_never_opens_or_hashes_output(self):
        run, phase, _, guided_path = self.guided_job()
        guided_url = f'/api/v1/video/projects/{self.project.pk}/runs/{run.pk}/download/'
        with patch.object(api_views, '_standalone_render_download', side_effect=AssertionError('opened')), \
             patch.object(api_views, 'guided_download', side_effect=AssertionError('opened')), \
             patch.object(video_views, '_verified_render_response', side_effect=AssertionError('hashed')):
            for url in (self.url, guided_url):
                with self.subTest(url=url):
                    response = self.client.get(url, HTTP_ACCEPT='application/json')
                    self.assertEqual(response.status_code, 406)
                    self.assertEqual(response.json()['error']['code'], 'not_acceptable')
                    wrong_url = url.replace(str(self.project.pk), str(self.foreign.pk))
                    self.assert_missing(self.client.get(wrong_url, HTTP_ACCEPT='application/json'))
                    self.assertEqual(Client().get(url, HTTP_ACCEPT='application/json').status_code, 401)
                    denied = Client()
                    denied.force_login(self.other)
                    self.assertEqual(denied.get(url, HTTP_ACCEPT='application/json').status_code, 403)
            VideoJob.objects.filter(pk=self.job.pk).update(status=VideoJob.FAILED)
            self.assert_missing(self.client.get(self.url, HTTP_ACCEPT='application/json'))
            VideoRunPhase.objects.filter(pk=phase.pk).update(status=VideoRunPhase.FAILED)
            self.assert_missing(self.client.get(guided_url, HTTP_ACCEPT='application/json'))
        VideoJob.objects.filter(pk=self.job.pk).update(status=VideoJob.COMPLETED)
        VideoRunPhase.objects.filter(pk=phase.pk).update(status=VideoRunPhase.COMPLETED)
        for url, path in ((self.url, self.output), (guided_url, guided_path)):
            path.unlink()
            self.assertEqual(self.client.get(url, HTTP_ACCEPT='application/json').status_code, 406)
            self.assert_missing(self.client.get(url, HTTP_ACCEPT='video/mp4'))

    def test_other_video_api_endpoints_remain_json_only(self):
        project_url = f'/api/v1/video/projects/{self.project.pk}/'
        self.assertEqual(self.client.get(project_url, HTTP_ACCEPT='application/json').status_code, 200)
        response = self.client.get(project_url, HTTP_ACCEPT='video/mp4')
        self.assertEqual(response.status_code, 406)
        self.assertEqual(response.json()['error']['code'], 'not_acceptable')

    def test_wrong_job_type_state_phase_and_output_path_are_rejected(self):
        for field, value in (
            ('job_type', VideoJob.TRANSCRIBE), ('status', VideoJob.QUEUED),
            ('status', VideoJob.RUNNING), ('status', VideoJob.FAILED),
            ('output_relative_path', '../outside.mp4'),
            ('output_relative_path', f'projects/{self.project.pk}/renders/highlights-999.mp4'),
        ):
            with self.subTest(field=field, value=value):
                original = getattr(self.job, field)
                VideoJob.objects.filter(pk=self.job.pk).update(**{field: value})
                self.assert_missing(self.client.get(self.url))
                VideoJob.objects.filter(pk=self.job.pk).update(**{field: original})
        run, phase, guided, _ = self.guided_job()
        self.assert_missing(self.client.get(
            f'/api/v1/video/projects/{self.project.pk}/jobs/{guided.pk}/download/'
        ))
        self.assertTrue(run.pk and phase.pk)

    def test_missing_empty_hashless_malformed_and_changed_output(self):
        for digest in (None, '', 'not-a-hash', 'A' * 64, '0' * 64):
            with self.subTest(digest=digest):
                VideoJob.objects.filter(pk=self.job.pk).update(output_sha256=digest)
                self.assert_missing(self.client.get(self.url))
        VideoJob.objects.filter(pk=self.job.pk).update(output_sha256=hashlib.sha256(self.data).hexdigest())
        self.output.write_bytes(b'')
        self.assert_missing(self.client.get(self.url))
        self.output.write_bytes(b'changed synthetic output')
        self.assert_missing(self.client.get(self.url))
        self.output.unlink()
        self.assert_missing(self.client.get(self.url))
        self.output.mkdir()
        self.assert_missing(self.client.get(self.url))
        self.output.rmdir()
        os.mkfifo(self.output)
        self.assert_missing(self.client.get(self.url))

    def test_file_and_parent_symlinks_are_rejected(self):
        outside = self.root / 'elsewhere'
        outside.mkdir()
        target = outside / self.output.name
        target.write_bytes(self.data)
        self.output.unlink()
        self.output.symlink_to(target)
        self.assert_missing(self.client.get(self.url))
        self.output.unlink()
        parent = self.output.parent
        parent.rmdir()
        parent.symlink_to(outside, target_is_directory=True)
        self.assert_missing(self.client.get(self.url))

    def test_parent_swapped_to_symlink_before_directory_open_is_rejected(self):
        parent = self.output.parent
        outside = self.root / 'outside'
        outside.mkdir()
        (outside / self.output.name).write_bytes(self.data)
        real_open = os.open
        swapped = False

        def swap(name, flags, mode=0o777, *, dir_fd=None):
            nonlocal swapped
            if name == 'renders' and dir_fd is not None and not swapped:
                swapped = True
                parent.rename(parent.with_name('retained'))
                parent.symlink_to(outside, target_is_directory=True)
            return real_open(name, flags, mode, dir_fd=dir_fd)

        with patch.object(video_views, '_supports_secure_downloads', return_value=True), \
             patch.object(video_views.os, 'open', side_effect=swap):
            self.assert_missing(self.client.get(self.url))
        self.assertTrue(swapped)

    def test_parent_swapped_after_open_is_rejected(self):
        parent = self.output.parent
        outside = self.root / 'outside'
        outside.mkdir()
        (outside / self.output.name).write_bytes(self.data)
        real_stat = os.stat
        swapped = False

        def swap(name, *args, **kwargs):
            nonlocal swapped
            result = real_stat(name, *args, **kwargs)
            if name == self.output.name and kwargs.get('dir_fd') is not None and not swapped:
                swapped = True
                parent.rename(parent.with_name('retained'))
                parent.symlink_to(outside, target_is_directory=True)
            return result

        with patch.object(video_views, '_supports_secure_downloads', return_value=True), \
             patch.object(video_views.os, 'stat', side_effect=swap):
            self.assert_missing(self.client.get(self.url))
        self.assertTrue(swapped)

    def test_file_swapped_to_symlink_after_stat_is_rejected(self):
        target = self.root / 'outside.mp4'
        target.write_bytes(self.data)
        real_stat = os.stat
        swapped = False

        def swap(name, *args, **kwargs):
            nonlocal swapped
            result = real_stat(name, *args, **kwargs)
            if name == self.output.name and kwargs.get('dir_fd') is not None and not swapped:
                swapped = True
                self.output.rename(self.output.with_suffix('.retained'))
                self.output.symlink_to(target)
            return result

        with patch.object(video_views, '_supports_secure_downloads', return_value=True), \
             patch.object(video_views.os, 'stat', side_effect=swap):
            self.assert_missing(self.client.get(self.url))
        self.assertTrue(swapped)

    def test_file_replaced_after_open_streams_verified_original_descriptor(self):
        real_open = video_views._open_output_descriptor

        def replace(path, *, strict_parents):
            descriptor = real_open(path, strict_parents=strict_parents)
            self.output.rename(self.output.with_suffix('.retained'))
            self.output.write_bytes(b'different replacement')
            return descriptor

        with patch.object(video_views, '_open_output_descriptor', side_effect=replace):
            response = self.client.get(self.url)
        self.assertEqual(self.read(response), self.data)
        self.assert_missing(self.client.get(self.url))

    def test_failed_validation_and_response_construction_close_descriptors(self):
        opened = []
        real_fdopen = os.fdopen

        def record(*args, **kwargs):
            result = real_fdopen(*args, **kwargs)
            opened.append(result)
            return result

        self.output.write_bytes(b'changed')
        with patch.object(video_views.os, 'fdopen', side_effect=record):
            self.assert_missing(self.client.get(self.url))
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0].closed)
        self.output.write_bytes(self.data)
        with patch.object(video_views.os, 'fdopen', side_effect=record), \
             patch.object(video_views, 'FileResponse', side_effect=RuntimeError('synthetic')):
            self.assert_missing(self.client.get(self.url))
        self.assertEqual(len(opened), 2)
        self.assertTrue(opened[1].closed)
        with patch.object(video_views.os, 'fdopen', side_effect=record):
            response = self.client.get(self.url)
        self.assertFalse(opened[2].closed)
        self.assertEqual(self.read(response), self.data)
        self.assertTrue(opened[2].closed)

    def test_fdopen_and_read_failures_close_descriptors(self):
        descriptors = []
        real_open = video_views._open_output_descriptor
        real_fdopen = os.fdopen

        def capture(path, *, strict_parents):
            descriptor = real_open(path, strict_parents=strict_parents)
            descriptors.append(descriptor)
            return descriptor

        with patch.object(video_views, '_open_output_descriptor', side_effect=capture), \
             patch.object(video_views.os, 'fdopen', side_effect=OSError('synthetic')):
            self.assert_missing(self.client.get(self.url))
        with self.assertRaises(OSError):
            os.fstat(descriptors[-1])

        sources = []

        class BrokenReader:
            def __init__(self, descriptor, mode):
                self.file = real_fdopen(descriptor, mode)
                sources.append(self.file)

            def fileno(self):
                return self.file.fileno()

            def read(self, size):
                raise OSError('synthetic')

            def close(self):
                self.file.close()

        with patch.object(video_views.os, 'fdopen', side_effect=BrokenReader):
            self.assert_missing(self.client.get(self.url))
        self.assertTrue(sources[0].closed)

    def test_unsupported_platform_fails_closed_for_new_api_only(self):
        run, _, _, _ = self.guided_job()
        guided_url = f'/api/v1/video/projects/{self.project.pk}/runs/{run.pk}/download/'
        with patch.object(video_views, '_supports_secure_downloads', return_value=False):
            self.assert_missing(self.client.get(self.url))
            self.assertEqual(self.read(self.client.get(guided_url)), self.data)

    def test_guided_integrity_scope_and_same_descriptor_regression(self):
        run, phase, job, path = self.guided_job()
        url = f'/api/v1/video/projects/{self.project.pk}/runs/{run.pk}/download/'
        real_open = video_views._open_output_descriptor

        def replace(file_path, *, strict_parents):
            descriptor = real_open(file_path, strict_parents=strict_parents)
            path.rename(path.with_suffix('.retained'))
            path.write_bytes(b'different replacement')
            return descriptor

        with patch.object(video_views, '_open_output_descriptor', side_effect=replace):
            response = self.client.get(url)
        self.assertEqual(response['Content-Disposition'], 'attachment; filename="video-run.mp4"')
        self.assertEqual(self.read(response), self.data)
        self.assert_missing(self.client.get(url))
        path.write_bytes(self.data)
        self.assert_missing(self.client.get(
            f'/api/v1/video/projects/{self.foreign.pk}/runs/{run.pk}/download/'
        ))
        VideoRunPhase.objects.filter(pk=phase.pk).update(status=VideoRunPhase.FAILED)
        self.assert_missing(self.client.get(url))
        VideoRunPhase.objects.filter(pk=phase.pk).update(status=VideoRunPhase.COMPLETED)
        VideoJob.objects.filter(pk=job.pk).update(output_sha256=None)
        self.assert_missing(self.client.get(url))
