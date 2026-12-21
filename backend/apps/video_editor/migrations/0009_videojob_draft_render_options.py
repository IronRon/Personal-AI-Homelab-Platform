from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('video_editor', '0008_mediaasset_recording_created_at'),
    ]

    operations = [
        migrations.AddField(
            model_name='videojob',
            name='draft_render_options',
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
