import django.db.models.deletion
import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('video_editor', '0005_alter_videojob_job_type_videodraft_draftsuggestion'),
    ]

    operations = [
        migrations.AddField(
            model_name='videojob',
            name='include_vision',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='videojob',
            name='auto_approve',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='videodraft',
            name='facecam_asset',
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                related_name='video_drafts', to='video_editor.mediaasset',
            ),
        ),
        migrations.CreateModel(
            name='VideoPairing',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('sync_offset_ms', models.IntegerField(
                    default=0,
                    validators=[
                        django.core.validators.MinValueValidator(-43200000),
                        django.core.validators.MaxValueValidator(43200000),
                    ],
                )),
                ('confidence', models.CharField(
                    choices=[('low', 'Low'), ('medium', 'Medium'), ('high', 'High')],
                    default='low', max_length=10,
                )),
                ('rationale', models.CharField(blank=True, max_length=255)),
                ('confirmed', models.BooleanField(default=False)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('facecam_asset', models.ForeignKey(
                    blank=True, limit_choices_to={'role': 'facecam'}, null=True,
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='paired_gameplay_assets', to='video_editor.mediaasset',
                )),
                ('gameplay_asset', models.OneToOneField(
                    limit_choices_to={'role': 'gameplay'},
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='facecam_pairing', to='video_editor.mediaasset',
                )),
            ],
        ),
    ]
