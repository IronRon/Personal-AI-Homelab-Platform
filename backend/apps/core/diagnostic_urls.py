from django.urls import path

from . import diagnostic_views as views

urlpatterns = [
    path('', views.system, name='diagnostics_system'),
    path('runs/<uuid:run_id>/', views.run, name='diagnostics_run'),
    path('runs/<uuid:run_id>/export/', views.export, name='diagnostics_export'),
]
