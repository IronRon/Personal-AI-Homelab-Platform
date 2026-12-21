from django.urls import path

from . import views

urlpatterns = [
    path('', views.project_list, name='video_project_list'),
    path('new/', views.project_create, name='video_project_create'),
    path('<uuid:project_id>/', views.project_detail, name='video_project_detail'),
    path('<uuid:project_id>/draft/ollama/', views.generate_ollama_draft, name='video_generate_ollama_draft'),
    path('<uuid:project_id>/draft/suggestions/<int:suggestion_id>/add/', views.add_draft_suggestion, name='video_add_draft_suggestion'),
    path(
        '<uuid:project_id>/draft/<int:draft_id>/approve-render-proposal/',
        views.approve_draft_render_proposal,
        name='video_approve_draft_render_proposal',
    ),
    path(
        '<uuid:project_id>/draft/<int:draft_id>/revoke-render-proposal/',
        views.revoke_draft_render_proposal,
        name='video_revoke_draft_render_proposal',
    ),
    path('<uuid:project_id>/pairings/<int:asset_id>/', views.update_gameplay_pairing, name='video_update_gameplay_pairing'),
    path('<uuid:project_id>/draft/stub/', views.generate_stub_draft, name='video_generate_stub_draft'),
    path(
        '<uuid:project_id>/draft/stub/<int:suggestion_index>/add/',
        views.add_stub_suggestion,
        name='video_add_stub_suggestion',
    ),
    path('<uuid:project_id>/import/', views.import_asset, name='video_import_asset'),
    path('<uuid:project_id>/assets/<int:asset_id>/transcribe/', views.transcribe_asset, name='video_transcribe_asset'),
    path('<uuid:project_id>/assets/<int:asset_id>/transcript.srt', views.download_transcript_srt, name='video_download_transcript_srt'),
    path('<uuid:project_id>/assets/<int:asset_id>/audio/analyze/', views.analyze_asset_audio, name='video_analyze_audio'),
    path('<uuid:project_id>/assets/<int:asset_id>/frames/extract/', views.extract_asset_frames, name='video_extract_frames'),
    path('<uuid:project_id>/assets/<int:asset_id>/frames/<int:frame_id>/', views.view_frame, name='video_view_frame'),
    path('<uuid:project_id>/sync/', views.update_sync, name='video_update_sync'),
    path('<uuid:project_id>/clips/add/', views.add_clip, name='video_add_clip'),
    path('<uuid:project_id>/clips/<int:clip_id>/edit/', views.edit_clip, name='video_edit_clip'),
    path('<uuid:project_id>/clips/<int:clip_id>/move/<str:direction>/', views.move_clip, name='video_move_clip'),
    path('<uuid:project_id>/clips/<int:clip_id>/toggle/', views.toggle_clip, name='video_toggle_clip'),
    path('<uuid:project_id>/clips/<int:clip_id>/delete/', views.delete_clip, name='video_delete_clip'),
    path('<uuid:project_id>/render/', views.render_project, name='video_render_project'),
    path('<uuid:project_id>/jobs/<int:job_id>/download/', views.download_render, name='video_download_render'),
]
