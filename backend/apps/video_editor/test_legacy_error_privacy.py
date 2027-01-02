"""Manual job failures keep diagnostics private, including historical records."""
import json
import tempfile
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from apps.core.owner_test_support import OwnerTestCase

from apps.core.diagnostics import read_events
from .models import VideoJob, VideoProject, VideoRun, VideoRunPhase
from .services import automated_run as auto, jobs


MANUAL_HANDLERS = (
    (VideoJob.RENDER, 'render_job', 'Render failed.'),
    (VideoJob.DRAFT, 'draft_job', 'Ollama draft failed.'),
    (VideoJob.TRANSCRIBE, 'transcribe_job', 'Transcription failed.'),
    (VideoJob.EXTRACT_FRAMES, 'extract_frames_job', 'Frame extraction failed.'),
    (VideoJob.ANALYZE_AUDIO, 'analyze_audio_job', 'Audio analysis failed.'),
)
SECRETS = ('SYNTHETIC-token-123', '/private/synthetic/input.mp4', 'provider-exception-payload')
RAW_ERROR = ' '.join(SECRETS)


class LegacyErrorPrivacyTests(OwnerTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='legacy-job-privacy-')
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        (root / 'inbox').mkdir()
        (root / 'inbox' / 'ambiguous.mp4').write_bytes(b'synthetic recording')
        settings = override_settings(
            VIDEO_EDITOR_STORAGE_ROOT=root / 'storage', VIDEO_EDITOR_INBOX=root / 'inbox',
            DIAGNOSTICS_DIR=root / 'diagnostics', OLLAMA_MODEL='fake-local',
        )
        settings.enable()
        self.addCleanup(settings.disable)
        self.project = VideoProject.objects.create(name='Synthetic privacy')
        self.run = VideoRun.objects.create(project=self.project, idempotency_key='safe-status')
        heartbeat = patch.object(jobs, '_heartbeating', return_value=nullcontext())
        heartbeat.start()
        self.addCleanup(heartbeat.stop)

    def assert_public_delivery_excludes_secrets(self, run=None):
        run = self.run if run is None else run
        self.assertIn('_auth_user_id', self.client.session)
        responses = {
            'project': self.client.get(reverse('video_project_detail', args=[self.project.pk])),
            'list': self.client.get(reverse('video_project_list')),
            'guided': self.client.get(reverse('video_guided_run', args=[self.project.pk, run.pk])),
            'status': self.client.get(reverse('video_guided_run_status', args=[self.project.pk, run.pk])),
        }
        for name, response in responses.items():
            with self.subTest(delivery=name):
                self.assertEqual(response.status_code, 200)
                for secret in SECRETS:
                    self.assertNotContains(response, secret)
        return responses

    def test_historical_manual_errors_are_not_rendered_or_rewritten(self):
        historical = []
        for kind, _, message in MANUAL_HANDLERS:
            historical.append(VideoJob.objects.create(
                project=self.project, job_type=kind, status=VideoJob.FAILED,
                message=message, error_message=RAW_ERROR,
            ))
        responses = self.assert_public_delivery_excludes_secrets()
        self.assertContains(responses['project'], jobs.LEGACY_JOB_FAILURE_MESSAGE, count=5)
        self.assertContains(responses['project'], 'Status: Failed.', count=5)
        for job in historical:
            job.refresh_from_db()
            self.assertEqual(job.status, VideoJob.FAILED)
            self.assertEqual(job.error_message, RAW_ERROR)

    def test_new_manual_failures_store_safe_text_and_emit_sanitized_exceptions(self):
        for kind, handler, message in MANUAL_HANDLERS:
            with self.subTest(kind=kind):
                job = VideoJob.objects.create(project=self.project, job_type=kind)
                exc = RuntimeError(RAW_ERROR)
                with patch.object(jobs, handler, side_effect=exc), \
                     patch.object(jobs, 'log_event', wraps=jobs.log_event) as private_log, \
                     self.captureOnCommitCallbacks(execute=True):
                    self.assertTrue(jobs.run_next_job())
                job.refresh_from_db()
                self.assertEqual(job.status, VideoJob.FAILED)
                self.assertEqual(job.message, message)
                self.assertEqual(job.error_message, jobs.LEGACY_JOB_FAILURE_MESSAGE)
                failed_calls = [call for call in private_log.call_args_list if call.args[0] == 'job.failed']
                self.assertEqual(len(failed_calls), 1)
                self.assertIs(failed_calls[0].kwargs['exception'], exc)
                self.assertNotIn('error_message', failed_calls[0].kwargs)
                events = read_events(event_type='job.failed', job_id=job.pk)['events']
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]['exception']['class'], 'RuntimeError')
                self.assertTrue(events[0]['exception']['frames'])
                for secret in SECRETS:
                    self.assertNotIn(secret, json.dumps(events))
        responses = self.assert_public_delivery_excludes_secrets()
        self.assertContains(responses['project'], jobs.LEGACY_JOB_FAILURE_MESSAGE, count=5)
        self.assertContains(responses['project'], 'Status: Failed.', count=5)

    def test_guided_safe_failure_messages_remain_unchanged_in_html_and_json(self):
        run = auto.create_automated_run(
            self.project.pk, ['ambiguous.mp4'], idempotency_key='guided-safe',
            create_authorized=True,
        )
        expected = (
            'This phase failed safely. Check local model/transcription setup, source availability, '
            'storage and limits, then retry.'
        )
        with patch.object(auto, 'suggest_filename_role', side_effect=RuntimeError(RAW_ERROR)), \
             self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(jobs.run_next_job())
        run.refresh_from_db()
        phase = run.phases.get(name='import')
        job = phase.jobs.get()
        self.assertEqual(run.status, VideoRun.AWAITING_DECISION)
        self.assertEqual(phase.status, VideoRunPhase.FAILED)
        self.assertEqual(job.status, VideoJob.FAILED)
        self.assertEqual(run.safe_error, expected)
        self.assertEqual(phase.safe_error, expected)
        self.assertEqual(job.error_message, expected)
        responses = self.assert_public_delivery_excludes_secrets(run)
        self.assertContains(responses['project'], expected)
        self.assertContains(responses['guided'], expected)
        dto = responses['status'].json()
        self.assertEqual(dto['error'], expected)
        self.assertEqual(dto['phases'][0]['error'], expected)

    def test_guided_outer_worker_fallback_safe_error_is_unchanged(self):
        phase = VideoRunPhase.objects.create(run=self.run, name='analysis', position=0)
        job = VideoJob.objects.create(project=self.project, phase=phase, job_type=VideoJob.AUTO_RUN)
        with patch.object(auto, 'automated_run_job', side_effect=RuntimeError(RAW_ERROR)), \
             self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(jobs.run_next_job())
        job.refresh_from_db()
        expected = 'Automated run failed. Inspect the run status and retry after correcting setup or inputs.'
        self.assertEqual(job.status, VideoJob.FAILED)
        self.assertEqual(job.error_message, expected)
        responses = self.assert_public_delivery_excludes_secrets()
        self.assertContains(responses['project'], expected)
