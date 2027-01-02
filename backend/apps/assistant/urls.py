from django.urls import include, path

from . import views

urlpatterns = [
    path("api/persistent/", include("apps.assistant.api.urls", namespace="assistant_persistent")),
    path("", views.chat_page, name="assistant_chat"),
    path("api/chat/", views.chat_api, name="assistant_chat_api"),
    path("api/models/", views.models_api, name="assistant_models_api"),
    path("api/thinking/", views.thinking_api, name="assistant_thinking_api"),
    path("api/profiles/", views.profiles_api, name="assistant_profiles_api"),
    path("api/configuration/apply/", views.apply_configuration, name="assistant_apply_configuration"),
    path("new/", views.new_conversation, name="assistant_new_conversation"),
    path("api/settings/", views.assistant_settings_api, name="assistant_settings_api"),
    path("api/food-action/confirm/", views.confirm_food_action, name="assistant_confirm_food_action"),
    path("api/food-action/cancel/", views.cancel_food_action, name="assistant_cancel_food_action"),
]
