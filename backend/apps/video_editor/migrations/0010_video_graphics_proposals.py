from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('video_editor', '0009_videojob_draft_render_options'),
    ]

    operations = [
        migrations.AddField(
            model_name='videojob',
            name='include_graphics',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='videojob',
            name='draft_graphics_options',
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name='videodraft',
            name='render_proposal',
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='videodraft',
            name='render_proposal_approved',
            field=models.BooleanField(default=False),
        ),
    ]
