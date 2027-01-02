from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models.query import QuerySet
from django.test import TestCase, override_settings

from .models import (
    JobTerminalStateConflict, MediaAsset, VideoJob, VideoProject, VideoRun,
    VideoRunPhase, WorkflowStateConflict,
)
from .services import render
from .services.jobs import (
    JobCancellationAcknowledged, cancellation_requested, complete_phase,
    request_job_cancellation, retry_phase, reusable_checkpoint, run_next_job,
    transition_phase, transition_run,
)
from .services.process_runner import ProcessCancelled


class RunFoundationTests(TestCase):
    def setUp(self):
        self.project = VideoProject.objects.create(name='Synthetic')
        self.other = VideoProject.objects.create(name='Other')

    def test_run_keys_are_unique_per_project_without_backfill(self):
        run = VideoRun.objects.create(project=self.project, idempotency_key='same')
        self.assertIsNone(run.progress)
        with self.assertRaises(IntegrityError), transaction.atomic():
            VideoRun.objects.create(project=self.project, idempotency_key='same')
        VideoRun.objects.create(project=self.other, idempotency_key='same')
        self.assertFalse(VideoJob.objects.exists())

    def test_phase_uniqueness_and_validated_checkpoint_boundary(self):
        run = VideoRun.objects.create(project=self.project, idempotency_key='one')
        phase = VideoRunPhase.objects.create(run=run, name='analysis', position=1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            VideoRunPhase.objects.create(run=run, name='analysis', position=2)
        with self.assertRaises(IntegrityError), transaction.atomic():
            VideoRunPhase.objects.create(run=run, name='other', position=1)
        check = lambda value: value == {'asset': 12}
        self.assertIsNone(reusable_checkpoint(self.project.pk, phase.pk, check))
        self.assertFalse(complete_phase(self.project.pk, phase.pk, 0, {'asset': 12}, check))
        self.assertTrue(transition_phase(self.project.pk, phase.pk, 0, VideoRunPhase.RUNNING))
        with self.assertRaises(ValueError):
            complete_phase(self.project.pk, phase.pk, 1, {'asset': 13}, check)
        with self.assertRaises(ValueError):
            complete_phase(self.project.pk, phase.pk, 1, {'payload': 'x' * 65537}, lambda _: True)
        self.assertTrue(complete_phase(self.project.pk, phase.pk, 1, {'asset': 12}, check))
        self.assertEqual(reusable_checkpoint(self.project.pk, phase.pk, check), {'asset': 12})
        with self.assertRaises(ValueError):
            reusable_checkpoint(self.project.pk, phase.pk, lambda _: False)
        self.assertFalse(complete_phase(self.project.pk, phase.pk, 2, {'asset': 12}, check))
        VideoRunPhase.objects.filter(pk=phase.pk).update(checkpoint_validated_at=None)
        self.assertIsNone(reusable_checkpoint(self.project.pk, phase.pk, check))

    def test_run_and_phase_terminal_states_resist_stale_saves(self):
        run = VideoRun.objects.create(project=self.project, idempotency_key='stale')
        phase = VideoRunPhase.objects.create(run=run, name='test', position=1)
        stale_run = VideoRun.objects.get(pk=run.pk)
        stale_phase = VideoRunPhase.objects.get(pk=phase.pk)
        self.assertTrue(transition_run(self.project.pk, run.pk, 0, VideoRun.RUNNING))
        self.assertTrue(transition_run(self.project.pk, run.pk, 1, VideoRun.FAILED))
        self.assertTrue(transition_phase(self.project.pk, phase.pk, 0, VideoRunPhase.RUNNING))
        self.assertTrue(transition_phase(self.project.pk, phase.pk, 1, VideoRunPhase.CANCELLED))
        for stale in (stale_run, stale_phase):
            stale.progress = 50
            with self.assertRaises(WorkflowStateConflict):
                stale.save()
            stale.status = 'running'
            with self.assertRaises(WorkflowStateConflict):
                stale.save(update_fields=['status'])
        self.assertFalse(transition_run(self.project.pk, run.pk, 2, VideoRun.RUNNING))
        self.assertFalse(transition_phase(self.project.pk, phase.pk, 2, VideoRunPhase.RUNNING))
        run.refresh_from_db()
        phase.refresh_from_db()
        self.assertEqual(run.status, VideoRun.FAILED)
        self.assertEqual(phase.status, VideoRunPhase.CANCELLED)
        with self.assertRaises(IntegrityError), transaction.atomic():
            VideoRun(id=run.pk, project=self.project, idempotency_key='forged').save()
        with self.assertRaises(IntegrityError), transaction.atomic():
            VideoRunPhase(id=phase.pk, run=run, name='forged', position=2).save()
        run.refresh_from_db()
        phase.refresh_from_db()
        self.assertEqual(run.status, VideoRun.FAILED)
        self.assertEqual(phase.status, VideoRunPhase.CANCELLED)

    def test_metadata_saves_are_versioned_and_lifecycle_fields_are_guarded(self):
        run = VideoRun.objects.create(project=self.project, idempotency_key='metadata')
        stale = VideoRun.objects.get(pk=run.pk)
        run.progress = 10
        run.save(update_fields=['progress'])
        self.assertEqual(run.revision, 1)
        stale.progress = 20
        with self.assertRaises(WorkflowStateConflict):
            stale.save(update_fields=['progress'])
        run.status = VideoRun.RUNNING
        with self.assertRaises(WorkflowStateConflict):
            run.save(update_fields=['status'])
        run.status = VideoRun.QUEUED
        run.completed_at = run.created_at
        with self.assertRaises(WorkflowStateConflict):
            run.save()

    def test_identity_and_checkpoint_writes_are_guarded(self):
        run = VideoRun.objects.create(project=self.project, idempotency_key='identity')
        phase = VideoRunPhase.objects.create(run=run, name='test', position=1)
        run.project_id = self.other.pk
        with self.assertRaises(WorkflowStateConflict):
            run.save(update_fields=['project_id'])
        run.refresh_from_db()
        phase.position = 2
        with self.assertRaises(WorkflowStateConflict):
            phase.save(update_fields=['position'])
        phase.refresh_from_db()
        phase.checkpoint = {'unvalidated': True}
        with self.assertRaises(WorkflowStateConflict):
            phase.save(update_fields=['checkpoint'])
        with self.assertRaises(WorkflowStateConflict):
            VideoRun.objects.create(
                project=self.project, idempotency_key='bad-initial', status=VideoRun.RUNNING,
            )

    def test_metadata_cas_loses_if_terminal_transition_occurs_during_save(self):
        run = VideoRun.objects.create(project=self.project, idempotency_key='race')
        original_update = QuerySet.update

        def interleaved(queryset, **values):
            if values.get('progress') == 50:
                self.assertTrue(transition_run(self.project.pk, run.pk, 0, VideoRun.CANCELLED))
            return original_update(queryset, **values)

        run.progress = 50
        with patch.object(QuerySet, 'update', interleaved):
            with self.assertRaises(WorkflowStateConflict):
                run.save(update_fields=['progress'])
        run.refresh_from_db()
        self.assertEqual(run.status, VideoRun.CANCELLED)
        self.assertIsNone(run.progress)

    def test_retry_revalidates_inputs_and_completed_selected_checkpoints(self):
        run = VideoRun.objects.create(project=self.project, idempotency_key='retry')
        prior = VideoRunPhase.objects.create(run=run, name='prior', position=0)
        phase = VideoRunPhase.objects.create(run=run, name='later', position=1)
        self.assertTrue(transition_phase(self.project.pk, prior.pk, 0, VideoRunPhase.RUNNING))
        self.assertTrue(complete_phase(self.project.pk, prior.pk, 1, {'asset': 12}, lambda _: True))
        self.assertTrue(transition_phase(self.project.pk, phase.pk, 0, VideoRunPhase.RUNNING))
        self.assertTrue(transition_phase(self.project.pk, phase.pk, 1, VideoRunPhase.FAILED, safe_error='failed'))
        with self.assertRaises(ValueError):
            retry_phase(self.project.pk, phase.pk, 2, validate_retry=lambda _: False)
        with self.assertRaises(ValueError):
            retry_phase(
                self.project.pk, phase.pk, 2, validate_retry=lambda _: True,
                checkpoints=[(prior.pk, lambda _: False)],
            )
        self.assertFalse(retry_phase(self.other.pk, phase.pk, 2, validate_retry=lambda _: True))
        self.assertTrue(retry_phase(
            self.project.pk, phase.pk, 2, validate_retry=lambda _: True,
            checkpoints=[(prior.pk, lambda item: item == {'asset': 12})],
            to_status=VideoRunPhase.RUNNING,
        ))
        phase.refresh_from_db()
        self.assertEqual(phase.status, VideoRunPhase.RUNNING)
        self.assertEqual(phase.revision, 3)
        self.assertIsNone(phase.completed_at)
        self.assertEqual(phase.safe_error, '')
        # A completion from the previous running attempt cannot win an ABA race.
        self.assertFalse(complete_phase(self.project.pk, phase.pk, 1, {'asset': 12}, lambda _: True))
        self.assertTrue(complete_phase(self.project.pk, phase.pk, 3, {'asset': 12}, lambda _: True))
        self.assertFalse(retry_phase(self.project.pk, phase.pk, 4, validate_retry=lambda _: True))

    def test_retry_rejects_unvalidated_other_run_and_active_job(self):
        run = VideoRun.objects.create(project=self.project, idempotency_key='blocked')
        phase = VideoRunPhase.objects.create(run=run, name='failed', position=2)
        pending = VideoRunPhase.objects.create(run=run, name='pending', position=0)
        other_run = VideoRun.objects.create(project=self.project, idempotency_key='other-run')
        other = VideoRunPhase.objects.create(run=other_run, name='other', position=0)
        self.assertTrue(transition_phase(self.project.pk, phase.pk, 0, VideoRunPhase.CANCELLED))
        for bad in (pending, other, phase):
            with self.assertRaises(ValueError):
                retry_phase(
                    self.project.pk, phase.pk, 1, validate_retry=lambda _: True,
                    checkpoints=[(bad.pk, lambda _: True)],
                )
        job = VideoJob.objects.create(project=self.project, phase=phase, job_type=VideoJob.TRANSCRIBE)
        self.assertFalse(retry_phase(self.project.pk, phase.pk, 1, validate_retry=lambda _: True))
        self.assertEqual(request_job_cancellation(self.project.pk, job.pk), VideoJob.CANCELLED)
        self.assertTrue(retry_phase(self.project.pk, phase.pk, 1, validate_retry=lambda _: True))

    def test_job_asset_must_be_in_same_project_on_create_and_update(self):
        asset = MediaAsset.objects.create(
            project=self.other, role=MediaAsset.GAMEPLAY, original_filename='synthetic.mp4',
            relative_path='synthetic-asset.mp4', sha256='a' * 64,
        )
        with self.assertRaises(ValidationError):
            VideoJob.objects.create(project=self.project, asset=asset, job_type=VideoJob.TRANSCRIBE)
        job = VideoJob.objects.create(project=self.other, asset=asset, job_type=VideoJob.TRANSCRIBE)
        job.project = self.project
        with self.assertRaises(ValidationError):
            job.save(update_fields=['project'])
        job.refresh_from_db()
        self.assertEqual(job.project_id, self.other.pk)

    def test_job_phase_must_be_in_same_project(self):
        run = VideoRun.objects.create(project=self.other, idempotency_key='other')
        phase = VideoRunPhase.objects.create(run=run, name='analysis', position=1)
        with self.assertRaises(ValidationError):
            VideoJob.objects.create(project=self.project, phase=phase, job_type=VideoJob.TRANSCRIBE)
        job = VideoJob.objects.create(project=self.other, phase=phase, job_type=VideoJob.TRANSCRIBE)
        phase.delete()
        job.refresh_from_db()
        self.assertIsNone(job.phase_id)

    def test_queued_cancel_is_project_scoped_and_prevents_claim(self):
        job = VideoJob.objects.create(project=self.project, job_type=VideoJob.TRANSCRIBE)
        self.assertIsNone(request_job_cancellation(self.other.pk, job.pk))
        self.assertEqual(request_job_cancellation(self.project.pk, job.pk), VideoJob.CANCELLED)
        self.assertEqual(request_job_cancellation(self.project.pk, job.pk), VideoJob.CANCELLED)
        with patch('apps.video_editor.services.jobs.transcribe_job') as handler:
            self.assertFalse(run_next_job())
            handler.assert_not_called()
        job.refresh_from_db()
        self.assertIsNotNone(job.completed_at)
        self.assertIsNone(job.started_at)

    def test_cancel_between_selection_and_claim_wins(self):
        job = VideoJob.objects.create(project=self.project, job_type=VideoJob.TRANSCRIBE)
        original_update = QuerySet.update

        def interleaved(queryset, **values):
            if values.get('status') == VideoJob.RUNNING:
                self.assertEqual(request_job_cancellation(self.project.pk, job.pk), VideoJob.CANCELLED)
            return original_update(queryset, **values)

        with patch.object(QuerySet, 'update', interleaved), \
             patch('apps.video_editor.services.jobs.transcribe_job') as handler:
            self.assertFalse(run_next_job())
            handler.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.CANCELLED)

    def test_cancel_between_terminal_read_and_write_wins(self):
        job = VideoJob.objects.create(
            project=self.project, job_type=VideoJob.TRANSCRIBE, status=VideoJob.RUNNING,
        )
        stale = VideoJob.objects.get(pk=job.pk)
        stale.status = VideoJob.COMPLETED
        original_update = QuerySet.update

        def interleaved(queryset, **values):
            if values.get('status') == VideoJob.COMPLETED:
                self.assertEqual(request_job_cancellation(self.project.pk, job.pk), VideoJob.RUNNING)
            return original_update(queryset, **values)

        with patch.object(QuerySet, 'update', interleaved):
            with self.assertRaises(JobTerminalStateConflict):
                stale.save(update_fields=['status'])
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.RUNNING)
        self.assertIsNotNone(job.cancel_requested_at)

    def test_running_cancel_retains_active_slot_until_acknowledged(self):
        job = VideoJob.objects.create(project=self.project, job_type=VideoJob.RENDER)

        def handler(job_id):
            self.assertEqual(request_job_cancellation(self.project.pk, job_id), VideoJob.RUNNING)
            self.assertTrue(cancellation_requested(job_id))
            with self.assertRaises(IntegrityError), transaction.atomic():
                VideoJob.objects.create(project=self.project, job_type=VideoJob.RENDER)
            raise JobCancellationAcknowledged()

        with patch('apps.video_editor.services.jobs.render_job', side_effect=handler):
            self.assertTrue(run_next_job())
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.CANCELLED)
        self.assertIsNotNone(job.completed_at)
        VideoJob.objects.create(project=self.project, job_type=VideoJob.RENDER)

    @override_settings(VIDEO_EDITOR_EXTERNAL_GRAPHICS_ENABLED=True)
    def test_unconfirmed_graphics_child_shutdown_keeps_cancellation_pending(self):
        job = VideoJob.objects.create(project=self.project, job_type=VideoJob.RENDER)

        def uncertain_handler(job_id):
            render._unsupervised_graphics.get()[0] = True
            self.assertEqual(request_job_cancellation(self.project.pk, job_id), VideoJob.RUNNING)
            raise ProcessCancelled()

        with patch.object(render, '_render_job', side_effect=uncertain_handler):
            self.assertTrue(run_next_job())
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.RUNNING)
        self.assertIsNotNone(job.cancel_requested_at)
        self.assertIsNone(job.completed_at)
        with self.assertRaises(IntegrityError), transaction.atomic():
            VideoJob.objects.create(project=self.project, job_type=VideoJob.RENDER)

    def test_running_draft_cancellation_retains_draft_slot(self):
        job = VideoJob.objects.create(
            project=self.project, job_type=VideoJob.DRAFT, status=VideoJob.RUNNING,
        )
        request_job_cancellation(self.project.pk, job.pk)
        with self.assertRaises(IntegrityError), transaction.atomic():
            VideoJob.objects.create(project=self.project, job_type=VideoJob.DRAFT)

    def test_noncooperative_completion_does_not_overwrite_request(self):
        job = VideoJob.objects.create(project=self.project, job_type=VideoJob.TRANSCRIBE)

        def handler(job_id):
            stale = VideoJob.objects.get(pk=job_id)
            self.assertEqual(request_job_cancellation(self.project.pk, job_id), VideoJob.RUNNING)
            stale.status = VideoJob.COMPLETED
            with self.assertRaises(JobTerminalStateConflict) as conflict:
                stale.save(update_fields=['status'])
            # Propagate the rejected completion: the worker acknowledges only
            # after this handler has fully unwound, not at cancellation request.
            raise conflict.exception

        with patch('apps.video_editor.services.jobs.transcribe_job', side_effect=handler):
            run_next_job()
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.CANCELLED)
        self.assertIsNotNone(job.cancel_requested_at)
        self.assertIsNotNone(job.completed_at)
        self.assertEqual(job.error_message, (
            'The handler failed while cancellation was requested. Inspect private diagnostics.'
        ))

    def test_cancel_before_failure_remains_pending_and_completion_before_cancel_wins(self):
        job = VideoJob.objects.create(project=self.project, job_type=VideoJob.TRANSCRIBE)

        def fails(job_id):
            self.assertEqual(request_job_cancellation(self.project.pk, job_id), VideoJob.RUNNING)
            pending = VideoJob.objects.get(pk=job_id)
            self.assertEqual(pending.status, VideoJob.RUNNING)
            self.assertIsNone(pending.completed_at)
            raise RuntimeError('synthetic failure')

        with patch('apps.video_editor.services.jobs.transcribe_job', side_effect=fails):
            run_next_job()
        job.refresh_from_db()
        # Unlike the historical pending expectation, no handler work remains:
        # cancellation wins the worker's ownership-fenced failure publication.
        self.assertEqual(job.status, VideoJob.CANCELLED)
        self.assertIsNotNone(job.cancel_requested_at)
        self.assertIsNotNone(job.completed_at)
        self.assertNotIn('synthetic failure', job.error_message)
        done = VideoJob.objects.create(project=self.other, job_type=VideoJob.TRANSCRIBE)

        def completes(job_id):
            row = VideoJob.objects.get(pk=job_id)
            row.status = VideoJob.COMPLETED
            row.save(update_fields=['status'])
            self.assertEqual(request_job_cancellation(self.other.pk, job_id), VideoJob.COMPLETED)

        with patch('apps.video_editor.services.jobs.transcribe_job', side_effect=completes):
            run_next_job()
        done.refresh_from_db()
        self.assertEqual(done.status, VideoJob.COMPLETED)
        self.assertIsNone(done.cancel_requested_at)
        self.assertFalse(done.error_message)

    def test_failure_first_wins_and_unrequested_ack_is_failure(self):
        job = VideoJob.objects.create(project=self.project, job_type=VideoJob.TRANSCRIBE)
        with patch('apps.video_editor.services.jobs.transcribe_job', side_effect=RuntimeError('synthetic')):
            run_next_job()
        self.assertEqual(request_job_cancellation(self.project.pk, job.pk), VideoJob.FAILED)
        job.refresh_from_db()
        self.assertEqual(job.error_message, (
            'This video job failed. Check local tools, model setup, source availability and storage, '
            'then queue it again. An administrator can inspect private diagnostics.'
        ))
        self.assertNotIn('synthetic', job.error_message)
        ack = VideoJob.objects.create(project=self.project, job_type=VideoJob.TRANSCRIBE)
        with patch('apps.video_editor.services.jobs.transcribe_job', side_effect=JobCancellationAcknowledged):
            run_next_job()
        ack.refresh_from_db()
        self.assertEqual(ack.status, VideoJob.FAILED)

    def test_stale_terminal_save_cannot_revive_cancelled_job(self):
        job = VideoJob.objects.create(project=self.project, job_type=VideoJob.DRAFT)
        stale = VideoJob.objects.get(pk=job.pk)
        request_job_cancellation(self.project.pk, job.pk)
        stale.status = VideoJob.COMPLETED
        with self.assertRaises(JobTerminalStateConflict):
            stale.save()
        job.refresh_from_db()
        self.assertEqual(job.status, VideoJob.CANCELLED)

    def test_stale_full_save_cannot_erase_running_request(self):
        job = VideoJob.objects.create(
            project=self.project, job_type=VideoJob.TRANSCRIBE, status=VideoJob.RUNNING,
        )
        stale = VideoJob.objects.get(pk=job.pk)
        request_job_cancellation(self.project.pk, job.pk)
        stale.message = 'stale'
        with self.assertRaises(JobTerminalStateConflict):
            stale.save()
        job.refresh_from_db()
        self.assertIsNotNone(job.cancel_requested_at)

    def test_handler_cannot_mark_running_job_cancelled_itself(self):
        job = VideoJob.objects.create(
            project=self.project, job_type=VideoJob.TRANSCRIBE, status=VideoJob.RUNNING,
        )
        request_job_cancellation(self.project.pk, job.pk)
        job.status = VideoJob.CANCELLED
        with self.assertRaises(JobTerminalStateConflict):
            job.save(update_fields=['status'])
