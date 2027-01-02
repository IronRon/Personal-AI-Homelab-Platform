from django.urls import include, path, re_path

from . import session_views, system_control, views

app_name = 'api_v1'

urlpatterns = [
    path('health/', views.health, name='health'),
    path('auth/csrf/', session_views.csrf, name='auth-csrf'),
    path('auth/login/', session_views.login, name='auth-login'),
    path('auth/logout/', session_views.logout, name='auth-logout'),
    path('readiness/', views.readiness, name='readiness'),
    path('version/', views.version, name='version'),
    path('system/monitoring/', views.system_monitoring, name='system-monitoring'),
    path('system/ollama/', views.system_ollama, name='system-ollama'),
    path('system/shutdown/', system_control.shutdown, name='system-shutdown'),
    path('system/shutdown/<uuid:request_uuid>/', system_control.shutdown_status, name='system-shutdown-status'),
    path('food/', include('apps.food.api.urls', namespace='food_api')),
    path('video/', include('apps.video_editor.api.urls', namespace='video_api')),
    path('assistant/', include('apps.assistant.api.urls', namespace='assistant_api_v1')),
    re_path(r'^.*$', views.not_found),
]
