from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('video_editor', '0015_worker_leases')]
    operations = [
        migrations.AddField(
            'videojob', 'output_sha256', models.CharField(max_length=64, null=True, blank=True),
        ),
        migrations.AddField(
            'videojob', 'requires_retry_validation', models.BooleanField(default=False),
        ),
    ]
