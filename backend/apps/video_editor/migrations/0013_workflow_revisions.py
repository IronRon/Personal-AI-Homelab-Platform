from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('video_editor', '0012_run_lifecycle')]

    operations = [
        migrations.AddField(
            model_name='videorun', name='revision',
            field=models.PositiveBigIntegerField(default=0),
        ),
        migrations.AddField(
            model_name='videorunphase', name='revision',
            field=models.PositiveBigIntegerField(default=0),
        ),
    ]
