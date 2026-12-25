from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('video_editor', '0014_automated_run')]

    operations = [
        migrations.AddField('videojob', 'worker_token', models.CharField(max_length=32, blank=True)),
        migrations.AddField('videojob', 'heartbeat_at', models.DateTimeField(null=True, blank=True)),
        migrations.AddField(
            'videojob', 'lease_expires_at',
            models.DateTimeField(null=True, blank=True, db_index=True),
        ),
    ]
