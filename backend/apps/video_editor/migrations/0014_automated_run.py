from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('video_editor', '0013_workflow_revisions')]

    operations = [
        migrations.AddField('videorun', 'request', models.JSONField(default=dict)),
        migrations.AddField('videorun', 'decision', models.JSONField(default=dict)),
        migrations.AddField('videorun', 'auto_authorized', models.BooleanField(default=False)),
        migrations.AlterField(
            'videojob', 'progress', models.PositiveSmallIntegerField(default=0, null=True, blank=True),
        ),
        migrations.AlterField(
            'videorun', 'status',
            models.CharField(max_length=20, default='queued', choices=[
                ('queued', 'Queued'), ('running', 'Running'), ('completed', 'Completed'),
                ('failed', 'Failed'), ('cancelled', 'Cancelled'),
                ('awaiting_decision', 'Awaiting your decision'),
            ]),
        ),
        migrations.AlterField(
            'videorunphase', 'status',
            models.CharField(max_length=20, default='pending', choices=[
                ('pending', 'Pending'), ('running', 'Running'), ('completed', 'Completed'),
                ('failed', 'Failed'), ('cancelled', 'Cancelled'),
                ('awaiting_decision', 'Awaiting your decision'),
            ]),
        ),
        migrations.AlterField(
            'videojob', 'job_type',
            models.CharField(max_length=30, default='render', choices=[
                ('auto_run', 'Automated video run phase'), ('render', 'Render highlight video'),
                ('transcribe', 'Transcribe recording'), ('extract_frames', 'Extract frames'),
                ('analyze_audio', 'Analyze audio'), ('draft', 'Draft with Ollama'),
            ]),
        ),
        migrations.AddConstraint(
            'videojob',
            models.UniqueConstraint(
                fields=('phase',),
                condition=models.Q(phase__isnull=False, status__in=('queued', 'running')),
                name='video_one_active_job_per_phase',
            ),
        ),
    ]
