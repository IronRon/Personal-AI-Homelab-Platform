"""Test-only versioned mount; production Core/config are not modified."""
from django.urls import include, path

urlpatterns = [
    path("api/v1/assistant/", include("apps.assistant.api.urls", namespace="assistant_api_test")),
    path("", include("config.urls")),
]
