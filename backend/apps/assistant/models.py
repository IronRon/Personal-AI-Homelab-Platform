import uuid

from django.core.validators import MaxValueValidator, MinValueValidator
from django.conf import settings
from django.db import models


class AssistantProfile(models.Model):
    """Shared local customization; applying a profile copies it into a session."""

    THINKING_CHOICES = (
        ("default", "Model/provider default"),
        ("on", "On"),
        ("off", "Off"),
    )
    name = models.CharField(max_length=100)
    description = models.CharField(max_length=500, blank=True)
    prompt = models.TextField(max_length=8000, blank=True)
    preferred_model = models.CharField(max_length=255)
    temperature = models.FloatField(
        default=0.8, validators=[MinValueValidator(0), MaxValueValidator(2)]
    )
    top_p = models.FloatField(
        default=0.9, validators=[MinValueValidator(0), MaxValueValidator(1)]
    )
    num_predict = models.PositiveIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(8192)]
    )
    default_thinking = models.CharField(
        max_length=7, choices=THINKING_CHOICES, default="default"
    )

    class Meta:
        ordering = ["name", "pk"]

    def snapshot(self):
        return {
            "profile_id": self.pk,
            "profile_name": self.name,
            "model": self.preferred_model,
            "prompt": self.prompt,
            "temperature": self.temperature,
            "top_p": self.top_p,
            "num_predict": self.num_predict,
            "num_ctx": settings.OLLAMA_NUM_CTX,
            "thinking": self.default_thinking,
        }


class Conversation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    title = models.CharField(max_length=100, default="Saved conversation")
    version = models.PositiveIntegerField(default=0)
    archived_at = models.DateTimeField(null=True, blank=True)
    archive_state_version = models.PositiveIntegerField(null=True, editable=False)
    lease = models.UUIDField(null=True, editable=False)
    lease_expires_at = models.DateTimeField(null=True, editable=False)
    # One explicit adoption per authenticated browser session, never exposed.
    adoption_key = models.CharField(max_length=64, unique=True, null=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "id"]


class ConversationMessage(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="messages")
    sequence = models.PositiveIntegerField()
    role = models.CharField(max_length=10, choices=[(r, r) for r in ("user", "assistant", "boundary")])
    content = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["sequence", "id"]
        constraints = [models.UniqueConstraint(fields=["conversation", "sequence"], name="assistant_message_sequence")]


class ConversationTurn(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="turns")
    request_id = models.UUIDField()
    request_fingerprint = models.CharField(max_length=64)
    version = models.PositiveIntegerField()
    status = models.CharField(max_length=12, default="running",
                              choices=[(s, s) for s in ("running", "succeeded", "failed", "interrupted")])
    outcome = models.CharField(max_length=32, blank=True)
    reply = models.ForeignKey(ConversationMessage, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["conversation", "request_id"], name="assistant_turn_request")]


class FoodProposal(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="proposals")
    version = models.PositiveIntegerField()
    name = models.CharField(max_length=80)
    arguments = models.JSONField()
    preview = models.JSONField()
    domain_fingerprint = models.CharField(max_length=64)
    configuration_fingerprint = models.CharField(max_length=64)
    status = models.CharField(max_length=12, default="pending", choices=[
        (s, s) for s in ("pending", "executed", "rejected", "expired", "failed")
    ])
    outcome = models.CharField(max_length=32, blank=True)
    result = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [models.UniqueConstraint(
            fields=["conversation"], condition=models.Q(status="pending"),
            name="assistant_one_pending_proposal",
        )]


class ProposalEvent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    proposal = models.ForeignKey(FoodProposal, on_delete=models.CASCADE, related_name="events")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT)
    kind = models.CharField(max_length=12, choices=[
        (s, s) for s in ("created", "approved", "rejected", "expired", "succeeded", "failed")
    ])
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]


class ToolExecution(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="tool_executions")
    turn = models.ForeignKey(ConversationTurn, null=True, on_delete=models.CASCADE)
    proposal = models.ForeignKey(FoodProposal, null=True, on_delete=models.CASCADE)
    name = models.CharField(max_length=80)
    status = models.CharField(max_length=12)
    outcome = models.CharField(max_length=32, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
