from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.db import connection, transaction
from django.core.exceptions import ValidationError
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.video_editor.models import MediaAsset, VideoClip, VideoDraft, VideoJob, VideoProject
from apps.video_editor.services import drafting, jobs


@override_settings(OLLAMA_MODEL='synthetic-model')
class StandaloneConsentManifestTests(TransactionTestCase):
    def setUp(self):
        self.project = VideoProject.objects.create(name='Synthetic', target_duration_seconds=60)
        self.asset = MediaAsset.objects.create(
            project=self.project, role=MediaAsset.GAMEPLAY, original_filename='synthetic.mp4',
            relative_path='synthetic.mp4', sha256='a' * 64, duration_seconds=Decimal('60'),
            video_codec='h264',
        )

    def claim(self, job):
        VideoJob.objects.filter(pk=job.pk).update(
            status=VideoJob.RUNNING, worker_token='a' * 32, started_at=timezone.now(),
            lease_expires_at=timezone.now() + timedelta(minutes=5),
        )
        job.refresh_from_db()

    def assert_rejected_before_provider(self, job):
        self.claim(job)
        with patch.object(drafting, 'OllamaService') as provider:
            jobs._execute_claimed_job(job, job.worker_token)
        provider.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.FAILED)
        self.assertFalse(VideoDraft.objects.filter(job=job).exists())
        self.assertFalse(VideoJob.objects.filter(project=self.project, job_type=VideoJob.RENDER).exists())

    def test_queued_edit_drift_rejected_before_provider(self):
        job = jobs.enqueue_draft(self.asset, auto_approve=True)
        VideoClip.objects.create(project=self.project, gameplay_asset=self.asset,
                                 start_seconds=1, end_seconds=2, title='New edit')
        self.assert_rejected_before_provider(job)

    def test_legacy_auto_job_rejected_but_manual_job_has_no_manifest(self):
        manual = jobs.enqueue_draft(self.asset)
        self.assertIsNone(manual.consent_manifest)
        manual.delete()
        legacy = VideoJob.objects.create(
            project=self.project, asset=self.asset, job_type=VideoJob.DRAFT, auto_approve=True,
        )
        self.assert_rejected_before_provider(legacy)

    def test_model_drift_rejected_before_provider(self):
        job = jobs.enqueue_draft(self.asset, auto_approve=True)
        with override_settings(OLLAMA_MODEL='different-synthetic-model'):
            self.assert_rejected_before_provider(job)

    def test_completed_legacy_job_remains_readable(self):
        job = VideoJob.objects.create(
            project=self.project, asset=self.asset, job_type=VideoJob.DRAFT,
            auto_approve=True, status=VideoJob.COMPLETED,
        )
        with patch.object(drafting, 'OllamaService') as provider:
            drafting.draft_job(job.pk)
        provider.assert_not_called()
        self.assertIsNone(VideoJob.objects.get(pk=job.pk).consent_manifest)

    def test_manifest_cannot_be_changed_by_model_save(self):
        job = jobs.enqueue_draft(self.asset, auto_approve=True)
        job.consent_manifest = {'version': 2}
        with self.assertRaises(ValidationError):
            job.save(update_fields=['consent_manifest'])

    def test_boolean_manifest_version_does_not_equal_integer_version(self):
        job = jobs.enqueue_draft(self.asset, auto_approve=True)
        manifest = {**job.consent_manifest, 'version': True}
        VideoJob.objects.filter(pk=job.pk).update(consent_manifest=manifest)
        job.refresh_from_db()
        self.assert_rejected_before_provider(job)

    def test_manifest_and_job_roll_back_together(self):
        with self.assertRaisesRegex(RuntimeError, 'abort'):
            with transaction.atomic():
                jobs.enqueue_draft(self.asset, auto_approve=True)
                raise RuntimeError('abort')
        self.assertFalse(VideoJob.objects.exists())

    def test_enqueue_fence_does_not_read_media_or_call_provider(self):
        with patch.object(drafting, 'storage_root', side_effect=AssertionError('media read')):
            with patch.object(drafting, 'OllamaService', side_effect=AssertionError('provider called')):
                job = jobs.enqueue_draft(self.asset, auto_approve=True)
        self.assertEqual(job.consent_manifest['version'], 1)
        self.assertFalse(connection.in_atomic_block)
