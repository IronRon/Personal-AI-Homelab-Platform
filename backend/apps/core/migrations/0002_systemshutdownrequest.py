import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0001_api_idempotency_record"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="SystemShutdownRequest",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("key_digest", models.CharField(max_length=64)),
                ("fingerprint", models.CharField(max_length=64)),
                ("state", models.CharField(
                    choices=[("pending", "Pending"), ("accepted", "Accepted"),
                             ("failed", "Failed"), ("unknown", "Unknown")],
                    default="pending", max_length=8,
                )),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("owner", models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL,
                )),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("owner", "key_digest"), name="core_shutdown_owner_key"),
                    models.CheckConstraint(
                        condition=models.Q(state__in=("pending", "accepted", "failed", "unknown")),
                        name="core_shutdown_valid_state",
                    ),
                ],
            },
        ),
    ]
