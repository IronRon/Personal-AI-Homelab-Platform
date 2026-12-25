from datetime import timedelta
import unittest
from unittest.mock import patch

from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone


class ActiveJobMigrationTests(TransactionTestCase):
    migrate_from = ('video_editor', '0006_video_pairing_and_draft_options')
    migrate_to = ('video_editor', '0011_video_render_proposal_blocked_reason')

    def setUp(self):
        super().setUp()
        self.addCleanup(self.restore_current_migrations)
        MigrationExecutor(connection).migrate([self.migrate_from])
        old_apps = MigrationExecutor(connection).loader.project_state([self.migrate_from]).apps
        self.Project = old_apps.get_model('video_editor', 'VideoProject')
        self.Asset = old_apps.get_model('video_editor', 'MediaAsset')
        self.Job = old_apps.get_model('video_editor', 'VideoJob')

    def restore_current_migrations(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes('video_editor'))

    def upgrade(self):
        MigrationExecutor(connection).migrate([self.migrate_to])
        apps = MigrationExecutor(connection).loader.project_state([self.migrate_to]).apps
        return apps.get_model('video_editor', 'VideoJob'), apps.get_model('video_editor', 'MediaAsset')

    def test_duplicates_are_failed_with_prior_details_and_all_rows_preserved(self):
        project = self.Project.objects.create(name='Synthetic project')
        other = self.Project.objects.create(name='Second project')
        asset = self.Asset.objects.create(
            project=project, role='gameplay', original_filename='synthetic.mp4',
            relative_path='synthetic.mp4', sha256='a' * 64,
        )
        now = timezone.now()
        queued_older = self.Job.objects.create(
            project=project, asset=asset, job_type='render', status='queued',
            created_at=now - timedelta(hours=5), message='queued before migration',
            error_message='earlier diagnostic', progress=12,
        )
        running_first = self.Job.objects.create(
            project=project, job_type='render', status='running',
            created_at=now - timedelta(hours=3), started_at=now - timedelta(hours=2),
        )
        running_second = self.Job.objects.create(
            project=project, job_type='render', status='running',
            created_at=running_first.created_at, message='second running job',
            output_relative_path='old-output.mp4', started_at=now - timedelta(hours=1),
            completed_at=now - timedelta(minutes=30),
        )
        draft_first = self.Job.objects.create(
            project=project, job_type='draft', status='queued', created_at=now,
        )
        draft_second = self.Job.objects.create(
            project=project, job_type='draft', status='queued', created_at=now,
        )
        independent = self.Job.objects.create(
            project=other, job_type='render', status='queued', message='independent',
        )
        non_target = self.Job.objects.create(
            project=project, job_type='transcribe', status='queued', message='unrelated',
        )
        completed = self.Job.objects.create(
            project=project, job_type='render', status='completed',
            message='previously completed', error_message='previous note',
        )

        Job, Asset = self.upgrade()
        self.assertEqual(Job.objects.count(), 8)
        self.assertTrue(Asset.objects.filter(pk=asset.pk, relative_path='synthetic.mp4').exists())
        self.assertEqual(Job.objects.get(pk=running_first.pk).status, 'running')
        self.assertEqual(Job.objects.get(pk=draft_first.pk).status, 'queued')
        for original, kept in ((queued_older, running_first), (running_second, running_first),
                               (draft_second, draft_first)):
            job = Job.objects.get(pk=original.pk)
            self.assertEqual(job.status, 'failed')
            self.assertIsNotNone(job.completed_at)
            self.assertIn(f'job #{kept.pk} was kept active', job.error_message)
            self.assertIn('before requeuing', job.error_message)
            self.assertIn(f'Previous status: {original.status}', job.error_message)
            self.assertEqual(job.started_at, original.started_at)
            self.assertEqual(job.created_at, original.created_at)
            self.assertEqual(job.progress, original.progress)
            self.assertEqual(job.output_relative_path, original.output_relative_path)
            self.assertEqual(job.asset_id, original.asset_id)
        failed_queued = Job.objects.get(pk=queued_older.pk)
        self.assertIn('queued before migration', failed_queued.error_message)
        self.assertIn('earlier diagnostic', failed_queued.error_message)
        self.assertIn(
            running_second.completed_at.isoformat(),
            Job.objects.get(pk=running_second.pk).error_message,
        )
        self.assertEqual(Job.objects.get(pk=independent.pk).message, 'independent')
        self.assertEqual(Job.objects.get(pk=non_target.pk).status, 'queued')
        self.assertEqual(Job.objects.get(pk=completed.pk).error_message, 'previous note')
        for job_type in ('render', 'draft'):
            with self.assertRaises(IntegrityError), transaction.atomic():
                Job.objects.create(project_id=project.pk, job_type=job_type, status='queued')

        # Reversing the schema must not silently reactivate the failed duplicates.
        MigrationExecutor(connection).migrate([self.migrate_from])
        old_apps = MigrationExecutor(connection).loader.project_state([self.migrate_from]).apps
        reversed_job = old_apps.get_model('video_editor', 'VideoJob').objects.get(pk=queued_older.pk)
        self.assertEqual(reversed_job.status, 'failed')
        self.assertIn('earlier diagnostic', reversed_job.error_message)

    def test_existing_distinct_jobs_are_unchanged(self):
        project = self.Project.objects.create(name='No duplicates')
        first = self.Job.objects.create(
            project=project, job_type='render', status='running',
            message='keep progress', error_message='keep reason', progress=40,
        )
        second = self.Job.objects.create(
            project=project, job_type='draft', status='queued', message='keep queue',
        )
        third = self.Job.objects.create(
            project=project, job_type='render', status='completed', message='keep result',
        )
        Job, _ = self.upgrade()
        for old in (first, second, third):
            job = Job.objects.get(pk=old.pk)
            for field in ('status', 'message', 'error_message', 'progress', 'completed_at'):
                self.assertEqual(getattr(job, field), getattr(old, field))
            self.assertFalse(job.include_graphics)
            self.assertEqual(job.draft_graphics_options, {})

    def test_empty_database_upgrades(self):
        Job, _ = self.upgrade()
        self.assertFalse(Job.objects.exists())


class MigrationCleanupTests(TransactionTestCase):
    def assert_current_schema(self):
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes('video_editor')
        self.assertTrue(leaves)
        self.assertEqual(executor.migration_plan(leaves), [])
        with connection.cursor() as cursor:
            tables = connection.introspection.table_names(cursor)
            self.assertIn('video_editor_videorun', tables)
            columns = connection.introspection.get_table_description(
                cursor, 'video_editor_videojob',
            )
        self.assertIn('phase_id', {column.name for column in columns})

    def test_cleanup_restores_leaves_after_test_failure(self):
        probe = ActiveJobMigrationTests('test_empty_database_upgrades')
        result = unittest.TestResult()
        with patch.object(
            ActiveJobMigrationTests, 'test_empty_database_upgrades',
            side_effect=AssertionError('synthetic test failure'),
        ):
            probe(result)
        self.assertEqual(len(result.failures), 1)
        self.assertEqual(result.errors, [])
        self.assert_current_schema()

    def test_cleanup_restores_leaves_after_setup_failure(self):
        probe = ActiveJobMigrationTests('test_empty_database_upgrades')
        result = unittest.TestResult()
        real_executor = MigrationExecutor
        calls = 0

        def fail_after_downgrade(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError('synthetic setup failure')
            return real_executor(*args, **kwargs)

        with patch(__name__ + '.MigrationExecutor', side_effect=fail_after_downgrade):
            probe(result)
        self.assertEqual(len(result.errors), 1)
        self.assertIn('synthetic setup failure', result.errors[0][1])
        self.assertEqual(result.failures, [])
        self.assert_current_schema()
