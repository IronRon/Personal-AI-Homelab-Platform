import uuid

from django.conf import settings
from django.db import models


class APIIdempotencyRecord(models.Model):
    """Durable successful DB-only API operations; deliberately no expiry."""

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    key_digest = models.CharField(max_length=64)
    fingerprint = models.CharField(max_length=64)
    status_code = models.PositiveSmallIntegerField(null=True)
    response_body = models.TextField(null=True)
    response_headers = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("owner", "key_digest"), name="core_api_idempotency_owner_key"),
        ]


class SystemShutdownRequest(models.Model):
    """Never expire reservations: even an unresolved request must not relaunch."""

    class State(models.TextChoices):
        PENDING = "pending"
        ACCEPTED = "accepted"
        FAILED = "failed"
        UNKNOWN = "unknown"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    key_digest = models.CharField(max_length=64)
    fingerprint = models.CharField(max_length=64)
    state = models.CharField(max_length=8, choices=State.choices, default=State.PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("owner", "key_digest"), name="core_shutdown_owner_key",
            ),
            models.CheckConstraint(
                condition=models.Q(state__in=("pending", "accepted", "failed", "unknown")),
                name="core_shutdown_valid_state",
            ),
        ]
