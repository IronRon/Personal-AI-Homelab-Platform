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
