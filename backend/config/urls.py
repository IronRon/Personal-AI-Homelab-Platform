from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path('diagnostics/', include('apps.core.diagnostic_urls')),
    path('', include('apps.core.urls')),
    path('food/', include('apps.food.urls')),
    path('assistant/', include('apps.assistant.urls')),
    path('video/', include('apps.video_editor.urls')),
    path('admin/', admin.site.urls),
]
