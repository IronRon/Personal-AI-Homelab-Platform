import uuid

from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


class Migration(migrations.Migration):
    dependencies = [('video_editor', '0011_video_render_proposal_blocked_reason')]

    operations = [
        migrations.CreateModel(
            name='VideoRun',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('idempotency_key', models.CharField(max_length=128)),
                ('status', models.CharField(choices=[('queued', 'Queued'), ('running', 'Running'), ('completed', 'Completed'), ('failed', 'Failed'), ('cancelled', 'Cancelled')], default='queued', max_length=20)),
                ('progress', models.PositiveSmallIntegerField(blank=True, null=True)),
                ('input_snapshot', models.JSONField(default=list)),
                ('pairing_snapshot', models.JSONField(default=list)),
                ('clip_snapshot', models.JSONField(default=list)),
                ('audio_levels', models.JSONField(default=dict)),
                ('warnings', models.JSONField(default=list)),
                ('safe_error', models.CharField(blank=True, max_length=500)),
                ('created_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('started_at', models.DateTimeField(blank=True, null=True)),
                ('completed_at', models.DateTimeField(blank=True, null=True)),
                ('project', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='runs', to='video_editor.videoproject')),
            ],
            options={'constraints': [models.UniqueConstraint(fields=('project', 'idempotency_key'), name='video_run_project_idempotency')]},
        ),
        migrations.CreateModel(
            name='VideoRunPhase',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=80)),
                ('position', models.PositiveIntegerField()),
                ('status', models.CharField(choices=[('pending', 'Pending'), ('running', 'Running'), ('completed', 'Completed'), ('failed', 'Failed'), ('cancelled', 'Cancelled')], default='pending', max_length=20)),
                ('progress', models.PositiveSmallIntegerField(blank=True, null=True)),
                ('checkpoint', models.JSONField(blank=True, null=True)),
                ('checkpoint_validated_at', models.DateTimeField(blank=True, null=True)),
                ('warnings', models.JSONField(default=list)),
                ('safe_error', models.CharField(blank=True, max_length=500)),
                ('started_at', models.DateTimeField(blank=True, null=True)),
                ('completed_at', models.DateTimeField(blank=True, null=True)),
                ('run', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='phases', to='video_editor.videorun')),
            ],
            options={
                'ordering': ('position', 'id'),
                'constraints': [
                    models.UniqueConstraint(fields=('run', 'name'), name='video_phase_run_name'),
                    models.UniqueConstraint(fields=('run', 'position'), name='video_phase_run_position'),
                ],
            },
        ),
        migrations.AddField(
            model_name='videojob', name='phase',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='jobs', to='video_editor.videorunphase'),
        ),
        migrations.AddField(
            model_name='videojob', name='cancel_requested_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name='videojob', name='status',
            field=models.CharField(choices=[('queued', 'Queued'), ('running', 'Running'), ('completed', 'Completed'), ('failed', 'Failed'), ('cancelled', 'Cancelled')], default='queued', max_length=20),
        ),
    ]
