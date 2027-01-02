import uuid

import django.db.models.deletion
from django.db import migrations, models
from django.utils import timezone


class Migration(migrations.Migration):
    dependencies = [('video_editor', '0016_retry_validation')]
    operations = [
        migrations.AddField(
            'videojob', 'consent_manifest', models.JSONField(null=True, blank=True),
        ),
        migrations.CreateModel(
            name='VideoCreatePreparation',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('idempotency_key', models.CharField(max_length=128)),
                ('caller_inputs', models.JSONField()),
                ('request', models.JSONField()),
                ('status', models.CharField(choices=[('preparing', 'Preparing'), ('committed', 'Committed'),
                                                     ('failed', 'Failed before enqueue'),
                                                     ('needs_attention', 'Needs operator attention')],
                                            default='preparing', max_length=24)),
                ('lock_device', models.CharField(max_length=32)),
                ('lock_inode', models.CharField(max_length=32)),
                ('baseline_sha256', models.CharField(max_length=64)),
                ('manifest', models.JSONField(blank=True, null=True)),
                ('imported_asset_ids', models.JSONField(default=list)),
                ('imported_asset_hashes', models.JSONField(default=dict)),
                ('created_at', models.DateTimeField(default=timezone.now)),
                ('project', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                              related_name='create_preparations', to='video_editor.videoproject')),
                ('run', models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                             related_name='create_preparation', to='video_editor.videorun')),
            ],
            options={
                'constraints': [
                    models.UniqueConstraint(fields=('project', 'idempotency_key'),
                                            name='video_create_preparation_key'),
                ],
            },
        ),
    ]
