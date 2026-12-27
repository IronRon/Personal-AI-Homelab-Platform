import math
import re

from django import forms

from .models import AssistantProfile

MODEL_NAME = re.compile(r"(?!.*://)(?!.*//)[A-Za-z0-9][A-Za-z0-9._:/-]{0,254}\Z")


class AssistantProfileForm(forms.ModelForm):
    """Validated Ollama profile: temperature 0..2, top-p 0..1, output 1..8192."""

    class Meta:
        model = AssistantProfile
        fields = (
            "name", "description", "prompt", "preferred_model", "temperature",
            "top_p", "num_predict", "default_thinking",
        )

    def clean_preferred_model(self):
        value = self.cleaned_data["preferred_model"].strip()
        if not MODEL_NAME.fullmatch(value):
            raise forms.ValidationError("Enter a valid Ollama model name.")
        return value

    def clean(self):
        data = super().clean()
        for field in ("temperature", "top_p"):
            if field in data and not math.isfinite(data[field]):
                self.add_error(field, "Enter a finite number.")
        return data
