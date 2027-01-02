from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class ConsentMigrationUpgradeTests(TransactionTestCase):
    def test_upgrade_preserves_legacy_job_and_completed_run(self):
        old_target = [('video_editor', '0016_retry_validation')]
        new_target = [('video_editor', '0017_job_consent_manifest')]
        executor = MigrationExecutor(connection)
        executor.migrate(old_target)
        try:
            old = executor.loader.project_state(old_target).apps
            project = old.get_model('video_editor', 'VideoProject').objects.create(name='Synthetic upgrade')
            job = old.get_model('video_editor', 'VideoJob').objects.create(
                project=project, job_type='draft', status='completed', auto_approve=True,
            )
            run = old.get_model('video_editor', 'VideoRun').objects.create(
                project=project, idempotency_key='legacy', status='completed', auto_authorized=True,
            )
            executor = MigrationExecutor(connection)
            executor.migrate(new_target)
            current = executor.loader.project_state(new_target).apps
            migrated = current.get_model('video_editor', 'VideoJob').objects.get(pk=job.pk)
            self.assertIsNone(migrated.consent_manifest)
            self.assertEqual(migrated.status, 'completed')
            self.assertEqual(current.get_model('video_editor', 'VideoRun').objects.get(pk=run.pk).status, 'completed')
            self.assertFalse(current.get_model('video_editor', 'VideoCreatePreparation').objects.exists())
        finally:
            MigrationExecutor(connection).migrate(new_target)
