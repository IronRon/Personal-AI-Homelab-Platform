from django.contrib import admin
from django.urls import include, path
from apps.core.owner_auth import OwnerLoginView, OwnerLogoutView

urlpatterns = [
    path('auth/login/', OwnerLoginView.as_view(), name='owner_login'),
    path('auth/logout/', OwnerLogoutView.as_view(), name='owner_logout'),
    # Reuse admin styling without admin's staff-only login form. Admin itself
    # still requires Django staff permissions in addition to the owner gate.
    path('admin/login/', OwnerLoginView.as_view(), name='owner_admin_login'),
    path('diagnostics/', include('apps.core.diagnostic_urls')),
    path('api/v1/', include('apps.core.api.urls')),
    path('', include('apps.core.urls')),
    path('food/', include('apps.food.urls')),
    path('assistant/', include('apps.assistant.urls')),
    path('video/', include('apps.video_editor.urls')),
    path('admin/', admin.site.urls),
]
