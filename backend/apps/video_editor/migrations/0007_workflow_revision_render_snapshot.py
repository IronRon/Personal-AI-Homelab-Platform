from django.db import migrations, models
from django.db.models import Case, Count, IntegerField, Q, Value, When
from django.utils import timezone


def fail_duplicate_active_jobs(apps, schema_editor):
    Job = apps.get_model('video_editor', 'VideoJob')
    jobs = Job.objects.using(schema_editor.connection.alias)
    active = jobs.filter(job_type__in=('render', 'draft'), status__in=('queued', 'running'))
    groups = list(
        active.values('project_id', 'job_type')
        .annotate(total=Count('pk')).filter(total__gt=1)
        .order_by('project_id', 'job_type')
    )
    completed_at = timezone.now()
    for group in groups:
        # Prefer an already-running job, then the oldest job, then the lowest ID.
        candidates = list(
            active.filter(project_id=group['project_id'], job_type=group['job_type'])
            .order_by(
                Case(When(status='running', then=Value(0)), default=Value(1),
                     output_field=IntegerField()),
                'created_at', 'pk',
            )
        )
        kept = candidates[0]
        for job in candidates[1:]:
            reason = (
                f'Migration 0007 marked this duplicate active {job.job_type} job as failed; '
                f'job #{kept.pk} was kept active. Inspect both jobs and ensure no old worker '
                'is still processing this job before requeuing it.'
                f'\nPrevious status: {job.status}.'
            )
            if job.message:
                reason += f'\nPrevious message: {job.message}'
            if job.error_message:
                reason += f'\nPrevious error: {job.error_message}'
            if job.completed_at:
                reason += f'\nPrevious completion time: {job.completed_at.isoformat()}'
            jobs.filter(pk=job.pk).update(
                status='failed',
                message='Duplicate active job marked failed during migration; inspect and requeue if needed.',
                error_message=reason,
                completed_at=completed_at,
            )


def keep_failed_jobs_on_reverse(apps, schema_editor):
    # The original active state cannot safely be restored after the migration:
    # jobs may have been inspected or requeued. Keep rows and failure reasons intact.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('video_editor', '0006_video_pairing_and_draft_options'),
    ]

    operations = [
        migrations.AddField(
            model_name='videojob',
            name='render_snapshot',
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='videojob',
            name='render_snapshot_hash',
            field=models.CharField(blank=True, max_length=64),
        ),
        migrations.AddField(
            model_name='videojob',
            name='render_snapshot_legacy',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='videoproject',
            name='workflow_revision',
            field=models.PositiveBigIntegerField(default=0),
        ),
        migrations.RunPython(fail_duplicate_active_jobs, keep_failed_jobs_on_reverse),
        migrations.AddConstraint(
            model_name='videojob',
            constraint=models.UniqueConstraint(
                condition=Q(job_type='render', status__in=('queued', 'running')),
                fields=('project',),
                name='video_one_active_render_per_project',
            ),
        ),
        migrations.AddConstraint(
            model_name='videojob',
            constraint=models.UniqueConstraint(
                condition=Q(job_type='draft', status__in=('queued', 'running')),
                fields=('project',),
                name='video_one_active_draft_per_project',
            ),
        ),
    ]
