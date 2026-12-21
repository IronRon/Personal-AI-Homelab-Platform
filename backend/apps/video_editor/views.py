from pathlib import Path
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import OperationalError, transaction
from django.http import FileResponse, Http404, HttpResponse
from django.db.models import Sum, F, ExpressionWrapper, DecimalField
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from .forms import (
    AudioAnalysisForm, BatchImportAssetForm, DraftRequestForm, FrameExtractionForm,
    ImportAssetForm, RenderOptionsForm, SyncOffsetForm, VideoClipForm, VideoPairingForm, VideoProjectForm,
)
from .models import DraftSuggestion, MediaAsset, VideoDraft, VideoFrame, VideoJob, VideoPairing, VideoProject
from .services.drafting import build_draft_chunks
from .services.edit_plans import EditPlanValidationError, build_stub_edit_plan
from .services.frames import _asset_frames_dir, frame_timestamps
from .services.jobs import QueueConflict, enqueue_audio_analysis, enqueue_draft, enqueue_frame_extraction, enqueue_render, enqueue_transcription
from .services.media import import_from_inbox, list_inbox_files, storage_root
from .services.pairing import assess_pair_confidence, suggest_facecam_pair
from .services.transcription import transcript_to_srt
from .services.workflow import lock_project, next_clip_position


def project_write(view):
    @wraps(view)
    def wrapped(request, project_id, *args, **kwargs):
        try:
            with transaction.atomic():
                lock_project(project_id)
                return view(request, project_id, *args, **kwargs)
        except VideoProject.DoesNotExist:
            raise Http404
        except OperationalError as exc:
            if not any(word in str(exc).lower() for word in ('locked', 'busy')):
                raise
            messages.error(request, 'The video project is busy; please retry.')
            return redirect('video_project_detail', project_id=project_id)
    return wrapped


def _stub_mode_enabled():
    return settings.DEBUG and getattr(settings, 'VIDEO_EDITOR_STUB_MODE', False)


def _prepare_form(form):
    """Associate rendered controls with help and validation text."""
    for bound_field in form:
        described_by = []
        if bound_field.help_text:
            described_by.append(f'{bound_field.auto_id}_help')
        if bound_field.errors:
            described_by.append(f'{bound_field.auto_id}_errors')
            bound_field.field.widget.attrs['aria-invalid'] = 'true'
        if described_by:
            bound_field.field.widget.attrs['aria-describedby'] = ' '.join(described_by)
    return form


def _form_error_summary(form, label, form_id):
    if not form.errors:
        return None
    entries = []
    for field_name, errors in form.errors.items():
        if field_name == '__all__':
            field_label = label
            target = form_id
        else:
            bound_field = form[field_name]
            field_label = bound_field.label
            target = bound_field.id_for_label or bound_field.auto_id
            if bound_field.field.widget.is_hidden:
                target = form_id
        entries.extend({
            'label': field_label,
            'message': error,
            'target': target,
        } for error in errors)
    return {'label': label, 'entries': entries}


def _invalid_form_response(request, project, **render_options):
    """Render validation feedback and roll back the write-lock revision increment."""
    response = project_detail(request, project.pk, **render_options)
    transaction.set_rollback(True)
    return response


def project_list(request):
    projects = VideoProject.objects.prefetch_related('assets', 'clips', 'jobs')
    return render(request, 'video_editor/project_list.html', {
        'projects': projects,
        'video_editor_ui': True,
    })


def project_create(request):
    if request.method == 'POST':
        form = VideoProjectForm(request.POST, auto_id='id_project_%s')
        if form.is_valid():
            project = form.save()
            messages.success(request, 'Video project created. Copy your recordings into the video inbox to import them.')
            return redirect('video_project_detail', project_id=project.pk)
    else:
        form = VideoProjectForm(auto_id='id_project_%s')
    _prepare_form(form)
    return render(request, 'video_editor/project_form.html', {
        'form': form,
        'form_error_summary': _form_error_summary(form, 'Create video project', 'project-form'),
        'video_editor_ui': True,
    })


def project_detail(request, project_id, *, bound_forms=None, error_form=None, error_label='', error_form_id=''):
    project = get_object_or_404(VideoProject, pk=project_id)
    bound_forms = bound_forms or {}
    latest_draft = (
        VideoDraft.objects.filter(job__project=project)
        .select_related('job__asset', 'facecam_asset')
        .prefetch_related('suggestions__applied_clip')
        .order_by('-created_at', '-pk')
        .first()
    )
    targeted_effect_rows = []
    targeted_transition_rows = []
    latest_draft_applied_count = 0
    if latest_draft:
        draft_suggestions = list(latest_draft.suggestions.all())
        latest_draft_applied_count = sum(
            suggestion.applied_clip_id is not None for suggestion in draft_suggestions
        )
        by_position = {suggestion.position: suggestion for suggestion in draft_suggestions}
        proposal = latest_draft.render_proposal or {}
        for item in proposal.get('targeted_effects', []):
            suggestion = by_position.get(item.get('suggestion_position'))
            if suggestion:
                targeted_effect_rows.append({'suggestion': suggestion, 'effect': item.get('effect')})
        for item in proposal.get('targeted_transitions', []):
            left = by_position.get(item.get('after_position'))
            right = by_position.get(item.get('before_position'))
            if left and right:
                targeted_transition_rows.append({
                    'left': left, 'right': right, 'transition': item.get('transition'),
                })
    approved_render_proposals = VideoDraft.objects.filter(
        job__project=project, job__status=VideoJob.COMPLETED,
        render_proposal_approved=True,
    ).select_related('job__asset').order_by('-created_at', '-pk')
    if latest_draft:
        approved_render_proposals = approved_render_proposals.exclude(pk=latest_draft.pk)
    inbox_files = list_inbox_files()
    gameplay_assets = project.assets.filter(role=MediaAsset.GAMEPLAY)
    import_form = BatchImportAssetForm(available_files=inbox_files)
    pairing_forms = []
    for asset in gameplay_assets.select_related('facecam_pairing__facecam_asset'):
        saved_pair = VideoPairing.objects.filter(gameplay_asset=asset).first()
        suggestion = suggest_facecam_pair(asset)
        initial = {
            'facecam_asset': (
                saved_pair.facecam_asset_id if saved_pair
                else suggestion['facecam_asset'].pk if suggestion['facecam_asset'] else ''
            ),
            'sync_offset_ms': saved_pair.sync_offset_ms if saved_pair else suggestion['sync_offset_ms'],
        }
        pairing_instance = saved_pair or VideoPairing(gameplay_asset=asset)
        pairing_form = bound_forms.get('pairings', {}).get(asset.pk)
        if pairing_form is None:
            pairing_form = VideoPairingForm(
                instance=pairing_instance, initial=initial, gameplay_asset=asset,
                auto_id=f'id_pairing_{asset.pk}_%s',
            )
        _prepare_form(pairing_form)
        pairing_forms.append({
            'asset': asset,
            'form': pairing_form,
            'suggestion': suggestion,
            'saved_pair': saved_pair,
            'form_id': f'pairing-form-{asset.pk}',
        })
    sync_form = bound_forms.get('sync') or SyncOffsetForm(
        initial={'facecam_sync_offset_ms': project.facecam_sync_offset_ms},
        auto_id='id_sync_%s',
    )
    _prepare_form(sync_form)
    clip_form = bound_forms.get('clip_add') or VideoClipForm(
        project=project, auto_id='id_clip_add_%s',
    )
    _prepare_form(clip_form)
    clip_rows = []
    for clip in project.clips.select_related('gameplay_asset'):
        edit_form = bound_forms.get('clip_edits', {}).get(clip.pk)
        if edit_form is None:
            edit_form = VideoClipForm(
                project=project, instance=clip, auto_id=f'id_clip_{clip.pk}_%s',
                hide_gameplay_asset=True,
            )
        _prepare_form(edit_form)
        clip_rows.append({
            'clip': clip,
            'form': edit_form,
            'form_id': f'clip-edit-form-{clip.pk}',
            'has_errors': bool(edit_form.errors),
        })
    audio_form_rows = []
    audio_assets = (
        project.assets.exclude(audio_codec='')
        .select_related('audio_analysis')
        .prefetch_related('audio_analysis__cues')
    )
    for asset in audio_assets:
        audio_form = bound_forms.get('audio_analysis', {}).get(asset.pk)
        if audio_form is None:
            initial = {
                'loud_threshold_db': asset.audio_analysis.loud_threshold_db if hasattr(asset, 'audio_analysis') else -12,
                'quiet_threshold_db': asset.audio_analysis.quiet_threshold_db if hasattr(asset, 'audio_analysis') else -40,
            }
            audio_form = AudioAnalysisForm(
                initial=initial, auto_id=f'id_audio_{asset.pk}_%s',
            )
        _prepare_form(audio_form)
        audio_form_rows.append({'asset': asset, 'form': audio_form, 'form_id': f'audio-form-{asset.pk}'})
    frame_form_rows = []
    for asset in project.assets.exclude(video_codec='').prefetch_related('frames'):
        frame_form = bound_forms.get('frames', {}).get(asset.pk)
        if frame_form is None:
            frame_form = FrameExtractionForm(auto_id=f'id_frame_{asset.pk}_%s')
        _prepare_form(frame_form)
        frame_form_rows.append({
            'asset': asset,
            'form': frame_form,
            'form_id': f'frame-form-{asset.pk}',
        })
    draft_form = bound_forms.get('draft') or DraftRequestForm(
        project=project, auto_id='id_draft_%s',
    )
    render_initial = {}
    if latest_draft and latest_draft.render_proposal_approved and latest_draft.render_proposal:
        render_initial = {
            'effect': latest_draft.render_proposal['effect'],
            'transition': latest_draft.render_proposal['transition'],
        }
        for slot in ('intro', 'outro'):
            graphic = latest_draft.render_proposal['graphics'][slot]
            render_initial[f'{slot}_graphic'] = graphic['preset_id'] if graphic else 'none'
            render_initial[f'{slot}_graphic_seconds'] = (
                graphic['duration_seconds'] if graphic else 2
            )
    render_form = bound_forms.get('render') or RenderOptionsForm(
        initial=render_initial, auto_id='id_render_%s',
    )
    _prepare_form(draft_form)
    _prepare_form(render_form)
    stub_mode = _stub_mode_enabled()
    stub_draft = None
    stub_draft_error = ''
    if stub_mode and request.GET.get('show_stub_draft') == '1':
        source_asset = gameplay_assets.first()
        if source_asset is None:
            stub_draft_error = 'Import a gameplay recording before generating the demo draft.'
        else:
            try:
                stub_draft = build_stub_edit_plan(
                    source_asset,
                    project.target_duration_seconds,
                )
            except EditPlanValidationError as exc:
                stub_draft_error = str(exc)
    if error_form is not None:
        _prepare_form(error_form)
    return render(request, 'video_editor/project_detail.html', {
        'project': project,
        'video_editor_ui': True,
        'form_error_summary': (
            _form_error_summary(error_form, error_label, error_form_id)
            if error_form is not None else None
        ),
        'inbox_files': inbox_files,
        'import_form': import_form,
        'pairing_forms': pairing_forms,
        'sync_form': sync_form,
        'clip_form': clip_form,
        'clip_rows': clip_rows,
        'draft_form': draft_form,
        'render_form': render_form,
        'latest_draft': latest_draft,
        'targeted_effect_rows': targeted_effect_rows,
        'targeted_transition_rows': targeted_transition_rows,
        'latest_draft_applied_count': latest_draft_applied_count,
        'approved_render_proposals': approved_render_proposals,
        'jobs': project.jobs.select_related('asset')[:10],
        'gameplay_assets': gameplay_assets,
        'facecam_assets': project.assets.filter(role=MediaAsset.FACECAM),
        'other_assets': project.assets.exclude(role__in=(MediaAsset.GAMEPLAY, MediaAsset.FACECAM)),
        'transcription_assets': (
            project.assets.exclude(audio_codec='')
            .select_related('transcript')
            .prefetch_related('transcript__segments')
        ),
        'frame_form_rows': frame_form_rows,
        'audio_form_rows': audio_form_rows,
        'stub_mode': stub_mode,
        'stub_draft': stub_draft,
        'stub_draft_error': stub_draft_error,
        'included_duration': project.clips.filter(included=True).aggregate(
            total=Sum(ExpressionWrapper(F('end_seconds') - F('start_seconds'), output_field=DecimalField(max_digits=12, decimal_places=3)))
        )['total'] or 0,
    })


@require_POST
@project_write
def generate_ollama_draft(request, project_id):
    project = get_object_or_404(VideoProject, pk=project_id)
    form = DraftRequestForm(request.POST, project=project, auto_id='id_draft_%s')
    if not form.is_valid():
        return _invalid_form_response(
            request, project, bound_forms={'draft': form},
            error_form=form, error_label='Ollama draft request',
            error_form_id='draft-form',
        )
    elif project.jobs.filter(
        job_type=VideoJob.DRAFT, status__in=(VideoJob.QUEUED, VideoJob.RUNNING),
    ).exists():
        messages.warning(request, 'This project already has an Ollama draft queued or running.')
    else:
        asset = form.cleaned_data['gameplay_asset']
        try:
            _, _, warnings, _ = build_draft_chunks(
                project, asset, include_vision=form.cleaned_data['include_vision'],
            )
        except EditPlanValidationError as exc:
            form.add_error(None, str(exc))
            return _invalid_form_response(
                request, project, bound_forms={'draft': form},
                error_form=form, error_label='Ollama draft request',
                error_form_id='draft-form',
            )
        else:
            try:
                job = enqueue_draft(
                    asset,
                    include_vision=form.cleaned_data['include_vision'],
                    include_graphics=form.cleaned_data['include_graphics'],
                    auto_approve=form.cleaned_data['auto_approve'],
                    render_options=form.render_options(),
                    graphics_options=form.graphics_options(),
                )
            except QueueConflict as exc:
                messages.warning(request, str(exc))
            else:
                for warning in warnings:
                    messages.warning(request, warning)
                messages.success(request, f'Ollama draft job #{job.pk} queued. Start the video worker.')
    return redirect('video_project_detail', project_id=project.pk)


@require_POST
@project_write
def update_gameplay_pairing(request, project_id, asset_id):
    project = get_object_or_404(VideoProject, pk=project_id)
    gameplay = get_object_or_404(project.assets, pk=asset_id, role=MediaAsset.GAMEPLAY)
    instance = VideoPairing.objects.filter(gameplay_asset=gameplay).first()
    if instance is None:
        instance = VideoPairing(gameplay_asset=gameplay)
    form = VideoPairingForm(
        request.POST, instance=instance, gameplay_asset=gameplay,
        auto_id=f'id_pairing_{gameplay.pk}_%s',
    )
    if not form.is_valid():
        return _invalid_form_response(
            request, project,
            bound_forms={'pairings': {gameplay.pk: form}},
            error_form=form, error_label=f'Pairing for {gameplay.original_filename}',
            error_form_id=f'pairing-form-{gameplay.pk}',
        )
    else:
        pairing = form.save(commit=False)
        pairing.gameplay_asset = gameplay
        pairing.confirmed = True
        pairing.confidence = assess_pair_confidence(gameplay, pairing.facecam_asset)
        pairing.rationale = (
            'User-confirmed pairing. Offset is user-supplied; verify synchronization visually.'
        )
        pairing.full_clean()
        pairing.save()
        messages.success(
            request,
            f'Pairing saved for {gameplay.original_filename}; offset {pairing.sync_offset_ms} ms.',
        )
    return redirect('video_project_detail', project_id=project.pk)


@require_POST
@project_write
def edit_clip(request, project_id, clip_id):
    project = get_object_or_404(VideoProject, pk=project_id)
    clip = get_object_or_404(project.clips.select_related('gameplay_asset'), pk=clip_id)
    form = VideoClipForm(
        request.POST, project=project, instance=clip, hide_gameplay_asset=True,
    )
    if form.is_valid():
        form.save()
        messages.success(request, 'Clip changes saved.')
    else:
        form.auto_id = f'id_clip_{clip.pk}_%s'
        return _invalid_form_response(
            request, project,
            bound_forms={'clip_edits': {clip.pk: form}},
            error_form=form, error_label=f'Edit clip {clip.title or clip.pk}',
            error_form_id=f'clip-edit-form-{clip.pk}',
        )
    return redirect('video_project_detail', project_id=project.pk)


@require_POST
@project_write
def move_clip(request, project_id, clip_id, direction):
    project = get_object_or_404(VideoProject, pk=project_id)
    if direction not in ('up', 'down'):
        raise Http404
    with transaction.atomic():
        clips = list(project.clips.select_for_update().order_by('position', 'pk'))
        for position, item in enumerate(clips):
            if item.position != position:
                item.position = position
                item.save(update_fields=['position'])
        index = next((i for i, item in enumerate(clips) if item.pk == clip_id), None)
        if index is None:
            raise Http404
        neighbor_index = index - 1 if direction == 'up' else index + 1
        if 0 <= neighbor_index < len(clips):
            clips[index].position, clips[neighbor_index].position = (
                clips[neighbor_index].position, clips[index].position,
            )
            clips[index].save(update_fields=['position'])
            clips[neighbor_index].save(update_fields=['position'])
    return redirect('video_project_detail', project_id=project.pk)


@require_POST
@project_write
def add_draft_suggestion(request, project_id, suggestion_id):
    project = get_object_or_404(VideoProject, pk=project_id)
    with transaction.atomic():
        suggestion = get_object_or_404(
            DraftSuggestion.objects.select_for_update().select_related('draft__job__asset'),
            pk=suggestion_id, draft__job__project=project, draft__job__status=VideoJob.COMPLETED,
        )
        if suggestion.applied_clip_id:
            messages.warning(request, 'This suggestion has already been added to the edit.')
        else:
            form = VideoClipForm({
                'gameplay_asset': suggestion.draft.job.asset_id,
                'title': suggestion.title,
                'start_seconds': suggestion.start_seconds,
                'end_seconds': suggestion.end_seconds,
            }, project=project)
            if not form.is_valid():
                messages.error(request, 'This suggestion is no longer valid for the gameplay recording.')
            else:
                clip = form.save(commit=False)
                clip.project = project
                clip.position = next_clip_position(project)
                clip.save()
                suggestion.applied_clip = clip
                suggestion.save(update_fields=['applied_clip'])
                messages.success(request, 'Suggestion added to the edit. Review it before rendering.')
    return redirect('video_project_detail', project_id=project.pk)


@require_POST
@project_write
def approve_draft_render_proposal(request, project_id, draft_id):
    project = get_object_or_404(VideoProject, pk=project_id)
    draft = get_object_or_404(
        VideoDraft.objects.select_for_update(),
        pk=draft_id, job__project=project, job__status=VideoJob.COMPLETED,
    )
    if not draft.render_proposal:
        messages.error(request, 'This draft has no render-style proposal to review.')
    elif draft.render_proposal_blocked_reason:
        messages.error(
            request,
            f'This render-style proposal cannot be approved: {draft.render_proposal_blocked_reason}',
        )
    else:
        draft.render_proposal_approved = True
        draft.save(update_fields=['render_proposal_approved'])
        messages.success(
            request,
            'Render-style proposal approved for review. It will not render until you queue an export.',
        )
    return redirect('video_project_detail', project_id=project.pk)


@require_POST
@project_write
def revoke_draft_render_proposal(request, project_id, draft_id):
    project = get_object_or_404(VideoProject, pk=project_id)
    draft = get_object_or_404(
        VideoDraft.objects.select_for_update(),
        pk=draft_id, job__project=project, job__status=VideoJob.COMPLETED,
    )
    if not draft.render_proposal:
        messages.error(request, 'This draft has no render-style proposal to revoke.')
    elif not draft.render_proposal_approved:
        messages.info(request, 'This render-style proposal is not currently approved.')
    else:
        draft.render_proposal_approved = False
        draft.save(update_fields=['render_proposal_approved'])
        messages.success(
            request,
            'Render-style approval revoked for future exports. The draft and clips remain; '
            'already queued render snapshots are unchanged.',
        )
    return redirect('video_project_detail', project_id=project.pk)


@require_POST
@project_write
def analyze_asset_audio(request, project_id, asset_id):
    project = get_object_or_404(VideoProject, pk=project_id)
    asset = get_object_or_404(project.assets, pk=asset_id)
    form = AudioAnalysisForm(request.POST)
    if not form.is_valid():
        form.auto_id = f'id_audio_{asset.pk}_%s'
        return _invalid_form_response(
            request, project,
            bound_forms={'audio_analysis': {asset.pk: form}},
            error_form=form, error_label=f'Audio analysis for {asset.original_filename}',
            error_form_id=f'audio-form-{asset.pk}',
        )
    elif not asset.audio_codec:
        messages.error(request, 'This recording has no audio stream to analyze.')
    elif asset.duration_seconds is None or asset.duration_seconds <= 0:
        messages.error(request, 'This recording has no valid duration.')
    elif project.jobs.filter(
        asset=asset, job_type=VideoJob.ANALYZE_AUDIO,
        status__in=(VideoJob.QUEUED, VideoJob.RUNNING),
    ).exists():
        messages.warning(request, 'This recording already has audio analysis queued or running.')
    else:
        job = enqueue_audio_analysis(
            asset, form.cleaned_data['loud_threshold_db'], form.cleaned_data['quiet_threshold_db'],
        )
        messages.success(request, f'Audio analysis job #{job.pk} queued. Start the video worker.')
    return redirect('video_project_detail', project_id=project.pk)


@require_POST
@project_write
def extract_asset_frames(request, project_id, asset_id):
    project = get_object_or_404(VideoProject, pk=project_id)
    asset = get_object_or_404(project.assets, pk=asset_id)
    form = FrameExtractionForm(request.POST, auto_id=f'id_frame_{asset.pk}_%s')
    if not form.is_valid():
        return _invalid_form_response(
            request, project, bound_forms={'frames': {asset.pk: form}},
            error_form=form, error_label=f'Frame extraction for {asset.original_filename}',
            error_form_id=f'frame-form-{asset.pk}',
        )
    else:
        try:
            frame_timestamps(asset, form.cleaned_data['interval_seconds'])
        except ValueError as exc:
            form.add_error('interval_seconds', str(exc))
            return _invalid_form_response(
                request, project, bound_forms={'frames': {asset.pk: form}},
                error_form=form, error_label=f'Frame extraction for {asset.original_filename}',
                error_form_id=f'frame-form-{asset.pk}',
            )
        else:
            if project.jobs.filter(
                asset=asset, job_type=VideoJob.EXTRACT_FRAMES,
                status__in=(VideoJob.QUEUED, VideoJob.RUNNING),
            ).exists():
                messages.warning(request, 'This recording already has a frame extraction queued or running.')
            else:
                job = enqueue_frame_extraction(asset, form.cleaned_data['interval_seconds'])
                messages.success(request, f'Frame extraction job #{job.pk} queued. Start the video worker.')
    return redirect('video_project_detail', project_id=project.pk)


def view_frame(request, project_id, asset_id, frame_id):
    frame = get_object_or_404(
        VideoFrame.objects.select_related('asset'), pk=frame_id,
        asset_id=asset_id, asset__project_id=project_id,
    )
    directory = _asset_frames_dir(frame.asset)
    path = (storage_root() / frame.relative_path).resolve()
    if path.parent != directory / str(frame.job_id) or not path.is_file():
        raise Http404('The extracted frame could not be found.')
    return FileResponse(path.open('rb'), content_type='image/jpeg')


@require_POST
def generate_stub_draft(request, project_id):
    project = get_object_or_404(VideoProject, pk=project_id)
    if not _stub_mode_enabled():
        raise Http404
    detail_url = reverse('video_project_detail', args=[project.pk])
    return redirect(f'{detail_url}?show_stub_draft=1')


@require_POST
@project_write
def add_stub_suggestion(request, project_id, suggestion_index):
    project = get_object_or_404(VideoProject, pk=project_id)
    if not _stub_mode_enabled():
        raise Http404
    source_asset = project.assets.filter(role=MediaAsset.GAMEPLAY).first()
    if source_asset is None:
        raise Http404('No gameplay recording is available for the demo draft.')
    try:
        plan = build_stub_edit_plan(source_asset, project.target_duration_seconds)
    except EditPlanValidationError as exc:
        messages.error(request, str(exc))
        return redirect('video_project_detail', project_id=project.pk)
    if suggestion_index < 0 or suggestion_index >= len(plan.suggestions):
        raise Http404('The demo suggestion does not exist.')

    suggestion = plan.suggestions[suggestion_index]
    form = VideoClipForm({
        'gameplay_asset': source_asset.pk,
        'title': suggestion.title,
        'start_seconds': suggestion.start_seconds,
        'end_seconds': suggestion.end_seconds,
    }, project=project)
    if not form.is_valid():
        messages.error(request, 'The demo suggestion is invalid for this recording.')
        return redirect('video_project_detail', project_id=project.pk)

    clip = form.save(commit=False)
    clip.project = project
    clip.position = next_clip_position(project)
    clip.save()
    messages.success(
        request,
        'Added a synthetic demo suggestion. It was not generated from the recording.',
    )
    detail_url = reverse('video_project_detail', args=[project.pk])
    return redirect(f'{detail_url}?show_stub_draft=1')


@require_POST
@project_write
def transcribe_asset(request, project_id, asset_id):
    project = get_object_or_404(VideoProject, pk=project_id)
    asset = get_object_or_404(project.assets, pk=asset_id)
    if not asset.audio_codec:
        messages.error(request, 'This recording has no audio stream to transcribe.')
    elif project.jobs.filter(
        asset=asset, job_type=VideoJob.TRANSCRIBE,
        status__in=(VideoJob.QUEUED, VideoJob.RUNNING),
    ).exists():
        messages.warning(request, 'This recording already has a transcription queued or running.')
    else:
        job = enqueue_transcription(asset)
        messages.success(request, f'Transcription job #{job.pk} queued. Start the video worker.')
    return redirect('video_project_detail', project_id=project.pk)


def download_transcript_srt(request, project_id, asset_id):
    asset = get_object_or_404(MediaAsset, pk=asset_id, project_id=project_id)
    transcript = getattr(asset, 'transcript', None)
    if transcript is None:
        raise Http404('No transcript is available for this recording.')
    response = HttpResponse(
        transcript_to_srt(transcript.segments.all()), content_type='application/x-subrip; charset=utf-8',
    )
    response.headers['Content-Disposition'] = 'attachment; filename="transcript.srt"'
    return response


@require_POST
def import_asset(request, project_id):
    project = get_object_or_404(VideoProject, pk=project_id)
    files = list_inbox_files()
    if 'inbox_filenames' in request.POST:
        form = BatchImportAssetForm(request.POST, available_files=files)
        if not form.is_valid():
            messages.error(request, 'Choose one or more supported recordings and a role.')
            return redirect('video_project_detail', project_id=project.pk)
        imported = []
        failures = []
        for filename in form.cleaned_data['inbox_filenames']:
            try:
                asset = import_from_inbox(project, filename, form.cleaned_data['role'])
                imported.append(asset.original_filename)
            except Exception as exc:
                failures.append(f'{filename}: {exc}')
        if imported:
            messages.success(request, f'Imported {len(imported)} recording(s): {", ".join(imported)}.')
        for failure in failures:
            messages.error(request, failure)
        return redirect('video_project_detail', project_id=project.pk)

    form = ImportAssetForm(request.POST, available_files=files)
    if form.is_valid():
        try:
            asset = import_from_inbox(
                project,
                form.cleaned_data['inbox_filename'],
                form.cleaned_data['role'],
            )
            messages.success(request, f'Imported {asset.original_filename} ({asset.get_role_display()}).')
        except Exception as exc:
            messages.error(request, str(exc))
    else:
        messages.error(request, 'Choose a supported recording and its role.')
    return redirect('video_project_detail', project_id=project.pk)


@require_POST
@project_write
def update_sync(request, project_id):
    project = get_object_or_404(VideoProject, pk=project_id)
    form = SyncOffsetForm(request.POST, auto_id='id_sync_%s')
    if form.is_valid():
        project.facecam_sync_offset_ms = form.cleaned_data['facecam_sync_offset_ms']
        project.save(update_fields=['facecam_sync_offset_ms', 'updated_at'])
        messages.success(request, 'Facecam synchronisation offset saved.')
    else:
        return _invalid_form_response(
            request, project, bound_forms={'sync': form},
            error_form=form, error_label='Legacy project-wide facecam offset',
            error_form_id='sync-form',
        )
    return redirect('video_project_detail', project_id=project.pk)


@require_POST
@project_write
def add_clip(request, project_id):
    project = get_object_or_404(VideoProject, pk=project_id)
    form = VideoClipForm(request.POST, project=project)
    if form.is_valid():
        clip = form.save(commit=False)
        clip.project = project
        clip.position = next_clip_position(project)
        clip.save()
        messages.success(request, f'Added clip: {clip}.')
    else:
        form.auto_id = 'id_clip_add_%s'
        return _invalid_form_response(
            request, project, bound_forms={'clip_add': form},
            error_form=form, error_label='Add clip', error_form_id='clip-add-form',
        )
    return redirect('video_project_detail', project_id=project.pk)


@require_POST
@project_write
def toggle_clip(request, project_id, clip_id):
    project = get_object_or_404(VideoProject, pk=project_id)
    clip = get_object_or_404(project.clips, pk=clip_id)
    clip.included = not clip.included
    clip.save(update_fields=['included'])
    return redirect('video_project_detail', project_id=project.pk)


@require_POST
@project_write
def delete_clip(request, project_id, clip_id):
    project = get_object_or_404(VideoProject, pk=project_id)
    clip = get_object_or_404(project.clips, pk=clip_id)
    clip.delete()
    for index, remaining in enumerate(project.clips.order_by('position', 'id')):
        if remaining.position != index:
            remaining.position = index
            remaining.save(update_fields=['position'])
    messages.success(request, 'Clip removed from the edit. The source recording was not changed.')
    return redirect('video_project_detail', project_id=project.pk)


@require_POST
@project_write
def render_project(request, project_id):
    project = get_object_or_404(VideoProject, pk=project_id)
    form = RenderOptionsForm(request.POST, auto_id='id_render_%s')
    if not form.is_valid():
        form.add_error(None, 'Choose valid render options.')
        return _invalid_form_response(
            request, project, bound_forms={'render': form},
            error_form=form, error_label='Render options',
            error_form_id='render-form',
        )
    elif not project.clips.filter(included=True).exists():
        messages.error(request, 'Add at least one included clip before rendering.')
    elif project.jobs.filter(job_type=VideoJob.RENDER, status__in=(VideoJob.QUEUED, VideoJob.RUNNING)).exists():
        messages.warning(request, 'This project already has a render queued or running.')
    else:
        try:
            job = enqueue_render(
                project, options=form.render_options(), graphics=form.graphics_options(),
            )
        except QueueConflict as exc:
            messages.warning(request, str(exc))
        except (ValidationError, ValueError) as exc:
            messages.error(request, f'Cannot queue render: {exc}')
        else:
            messages.success(request, f'Render job #{job.pk} queued. Start the video worker in a second terminal.')
    return redirect('video_project_detail', project_id=project.pk)


def download_render(request, project_id, job_id):
    job = get_object_or_404(
        VideoJob, pk=job_id, project_id=project_id, job_type=VideoJob.RENDER,
        status=VideoJob.COMPLETED,
    )
    root = storage_root()
    path = (root / job.output_relative_path).resolve()
    if root not in path.parents or not path.is_file():
        raise Http404('The rendered video file could not be found.')
    return FileResponse(path.open('rb'), as_attachment=True, filename=Path(path).name)
