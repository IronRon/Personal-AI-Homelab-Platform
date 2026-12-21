from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('video_editor', '0010_video_graphics_proposals'),
    ]

    operations = [
        migrations.AddField(
            model_name='videodraft',
            name='render_proposal_blocked_reason',
            field=models.CharField(blank=True, max_length=500),
        ),
    ]
