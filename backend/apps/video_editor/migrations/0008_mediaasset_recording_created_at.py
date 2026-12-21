from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('video_editor', '0007_workflow_revision_render_snapshot'),
    ]

    operations = [
        migrations.AddField(
            model_name='mediaasset',
            name='recording_created_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
