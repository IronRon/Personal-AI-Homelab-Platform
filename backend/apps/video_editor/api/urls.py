from django.urls import path

from . import views

app_name = 'video_api'

urlpatterns = [
    path('projects/', views.projects, name='projects'),
    path('projects/<uuid:project_id>/', views.project, name='project'),
    path('projects/<uuid:project_id>/settings/', views.settings, name='settings'),
    path('projects/<uuid:project_id>/assets/', views.assets, name='assets'),
    path('projects/<uuid:project_id>/assets/<int:asset_id>/pairing/', views.pairing, name='pairing'),
    path('projects/<uuid:project_id>/assets/<int:asset_id>/transcript/', views.transcript, name='transcript'),
    path('projects/<uuid:project_id>/assets/<int:asset_id>/audio/results/', views.audio, name='audio'),
    path('projects/<uuid:project_id>/assets/<int:asset_id>/frames/results/', views.frames, name='frames'),
    path('projects/<uuid:project_id>/clips/', views.clips, name='clips'),
    path('projects/<uuid:project_id>/clips/order/', views.clip_order, name='clip-order'),
    path('projects/<uuid:project_id>/clips/<int:clip_id>/', views.clip, name='clip'),
    path('projects/<uuid:project_id>/jobs/', views.job_list, name='jobs'),
    path('projects/<uuid:project_id>/jobs/<int:job_id>/', views.job_detail, name='job'),
    path('projects/<uuid:project_id>/jobs/<int:job_id>/download/', views.job_download, name='job-download'),
    path('projects/<uuid:project_id>/jobs/<int:job_id>/cancel/', views.cancel_job, name='cancel-job'),
    path('projects/<uuid:project_id>/assets/<int:asset_id>/<str:operation>/', views.analysis_job, name='analysis'),
    path('projects/<uuid:project_id>/render/', views.render, name='render'),
    path('projects/<uuid:project_id>/drafts/', views.drafts, name='drafts'),
    path('projects/<uuid:project_id>/drafts/<int:draft_id>/suggestions/', views.suggestions, name='suggestions'),
    path('projects/<uuid:project_id>/drafts/<int:draft_id>/suggestions/<int:suggestion_id>/apply/',
         views.apply_suggestion, name='apply-suggestion'),
    path('projects/<uuid:project_id>/runs/', views.runs, name='runs'),
    path('projects/<uuid:project_id>/runs/<uuid:run_id>/', views.run_detail, name='run'),
    path('projects/<uuid:project_id>/runs/<uuid:run_id>/download/', views.run_download, name='run-download'),
    path('projects/<uuid:project_id>/runs/<uuid:run_id>/tracks/', views.run_tracks, name='run-tracks'),
    path('projects/<uuid:project_id>/runs/<uuid:run_id>/decision/', views.run_decision, name='decision'),
    path('projects/<uuid:project_id>/runs/<uuid:run_id>/<str:action>/', views.run_action, name='run-action'),
]
