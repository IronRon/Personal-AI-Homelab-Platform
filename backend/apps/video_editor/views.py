from pathlib import Path
from contextlib import ExitStack
from functools import wraps
from uuid import UUID
import hashlib
import hmac
import os
import re
import stat

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.db.models import Sum, F, ExpressionWrapper, DecimalField
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from .forms import (
    AudioAnalysisForm, BatchImportAssetForm, DraftRequestForm, FrameExtractionForm,
    GuidedCreateForm, GuidedDecisionForm, GuidedTrackForm, ImportAssetForm, RenderOptionsForm,
    SyncOffsetForm, VideoClipForm, VideoPairingForm, VideoProjectForm,
)
from .models import (
    DraftSuggestion, MediaAsset, VideoDraft, VideoFrame, VideoJob, VideoPairing, VideoProject, VideoRun,
    VideoRunPhase, WorkflowStateConflict,
)
from .services import automated_run
from .services.drafting import build_draft_chunks
from .services.edit_plans import EditPlanValidationError, build_stub_edit_plan
from .services.frames import _asset_frames_dir, frame_timestamps
from .services.jobs import LEGACY_JOB_FAILURE_MESSAGE, QueueConflict, enqueue_audio_analysis, enqueue_draft, enqueue_frame_extraction, enqueue_render, enqueue_transcription
from .services.media import import_from_inbox, list_inbox_files, storage_root
from .services.pairing import assess_pair_confidence, suggest_facecam_pair
from .services.run_render import run_output_path
from .services.render_options import (
    ExternalGraphicsDisabled, GRAPHICS_DISABLED_MESSAGE, require_graphics_options_enabled,
)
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


def how_it_works(request):
    """Render the static workflow guide without loading project or job data."""
    return render(request, 'video_editor/how_it_works.html', {
        'video_editor_ui': True,
    })


@require_http_methods(['GET', 'POST'])
def guided_runs(request, project_id):
    project = get_object_or_404(VideoProject, pk=project_id)
    previous_names = None
    blocked_message = None
    submitted_names = request.POST.getlist('recordings') if request.method == 'POST' else []
    unknown_message = (
        'The outcome is unknown: the run may already be queued. Do not refresh or start a new Create. '
        'Retry this unchanged form with the same key; if the outcome remains unknown, contact an operator.'
    )
    if request.method == 'POST':
        try:
            key = str(UUID(request.POST.get('idempotency_key', '')))
        except (ValueError, AttributeError):
            key = None
        if key:
            try:
                existing = project.runs.filter(idempotency_key=key).first()
                preparation = project.create_preparations.filter(idempotency_key=key).first() if not existing else None
                inputs = existing.request.get('caller_inputs') if existing else (
                    preparation.caller_inputs if preparation else None
                )
                if isinstance(inputs, dict) and isinstance(inputs.get('filenames'), list):
                    previous_names = inputs['filenames']
            except OperationalError:
                # Render the submitted choices only for retry; never execute
                # a Create using these unverified choices on this request.
                blocked_message = unknown_message
                previous_names = submitted_names
    if previous_names is not None:
        # A committed or in-progress replay must not depend on the inbox still
        # being available; the service verifies the complete original payload.
        if blocked_message is None and submitted_names != previous_names:
            blocked_message = (
                'This Create key was already used with different recordings. '
                'No new Create was started; use the original selection to retry this key.'
            )
        names = submitted_names + [name for name in previous_names if name not in submitted_names]
        files = [{'name': name, 'size_label': 'submitted or previously selected'} for name in names
                 if isinstance(name, str)]
    else:
        try:
            files = list_inbox_files()
        except OSError:
            if request.method != 'POST':
                return HttpResponse('The video inbox is unavailable. Check local storage and try again.', status=503)
            files = [{'name': name, 'size_label': 'submitted; availability not verified'}
                     for name in submitted_names]
            blocked_message = 'The video inbox is unavailable. ' + unknown_message
        else:
            available_by_name = {item['name']: item for item in files}
            available_names = set(available_by_name)
            missing = [name for name in submitted_names if name not in available_names]
            if request.method == 'POST':
                # Checkbox order is submission order, including on an error page.
                files = [
                    available_by_name.get(name, {'name': name, 'size_label': 'submitted; availability not verified'})
                    for name in submitted_names
                ] + [item for name, item in available_by_name.items() if name not in submitted_names]
            if missing:
                # Preserve unverified submitted values, but do not execute them.
                blocked_message = 'Some submitted recordings are unavailable. ' + unknown_message
    form = GuidedCreateForm(
        request.POST if request.method == 'POST' else None, available_files=files,
        initial={'target_seconds': project.target_duration_seconds},
    )
    if blocked_message:
        form.add_error(None, blocked_message)
    if request.method == 'POST' and not blocked_message and form.is_valid():
        try:
            run = automated_run.create_automated_run(
                project.pk, form.cleaned_data['recordings'],
                idempotency_key=str(form.cleaned_data['idempotency_key']), create_authorized=True,
                target_duration_seconds=form.cleaned_data['target_seconds'],
            )
        except (automated_run.AutoRunError, QueueConflict) as exc:
            form.add_error(None, str(exc))
        except (IntegrityError, OperationalError, WorkflowStateConflict):
            form.add_error(None, unknown_message)
        else:
            return redirect('video_guided_run', project_id=project.pk, run_id=run.pk)
    try:
        runs = list(project.runs.order_by('-created_at')[:50])
    except OperationalError:
        runs = []
        if request.method == 'POST' and not blocked_message:
            form.add_error(None, unknown_message)
    _prepare_form(form)
    return render(request, 'video_editor/guided_create.html', {
        'project': project, 'form': form, 'files': files,
        'runs': runs,
        'form_error_summary': _form_error_summary(form, 'Create video', 'guided-create'),
        'video_editor_ui': True,
    })


def _guided_status(project_id, run_id):
    try:
        return automated_run.get_automated_run_status(project_id, run_id)
    except VideoRun.DoesNotExist as exc:
        raise Http404 from exc


def _guided_details(project_id, run_id):
    try:
        return automated_run.get_run_decision_details(project_id, run_id)
    except VideoRun.DoesNotExist as exc:
        raise Http404 from exc


def _guided_run_page(request, project, run_id, *, form=None):
    status = _guided_status(project.pk, run_id)
    try:
        details = _guided_details(project.pk, run_id)
    except (ValueError, VideoRunPhase.DoesNotExist):
        details = None
        messages.error(request, 'Decision details are unavailable. Refresh or create a new run.')
    if details and details['kind'] in ('roles', 'sources') and form is None:
        form = GuidedDecisionForm(details=details)
    if form:
        _prepare_form(form)
    return render(request, 'video_editor/guided_run.html', {
        'project': project, 'status': status, 'details': details, 'form': form,
        'rows': form.display_rows() if form else [],
        'form_error_summary': _form_error_summary(form, 'Confirm sources', 'guided-decision') if form else None,
        'video_editor_ui': True,
    })


@require_GET
def guided_run(request, project_id, run_id):
    project = get_object_or_404(VideoProject, pk=project_id)
    return _guided_run_page(request, project, run_id)


@require_GET
def guided_run_status(request, project_id, run_id):
    status = _guided_status(project_id, run_id)
    # Keep this delivery boundary independent of any future service DTO additions.
    keys = ('id', 'status', 'revision', 'message', 'progress', 'warnings', 'error',
            'created_at', 'started_at', 'completed_at')
    phase_keys = ('id', 'name', 'status', 'revision', 'progress', 'message',
                  'warnings', 'error', 'started_at', 'completed_at')
    decision_keys = ('kind', 'message', 'phase_id', 'retryable', 'interrupted', 'cancel_was_requested')
    flag_keys = ('can_cancel', 'can_retry', 'can_edit_tracks', 'has_recorded_output',
                 'validation_pending', 'media_validation_deferred')
    result = {key: status[key] for key in keys}
    result['phases'] = [{key: phase[key] for key in phase_keys} for phase in status['phases']]
    result['decision'] = (
        {key: status['decision'][key] for key in decision_keys} if status['decision'] else None
    )
    result['flags'] = {key: status['flags'][key] for key in flag_keys}
    response = JsonResponse(result)
    response['Cache-Control'] = 'no-store'
    return response


@require_POST
def guided_decision(request, project_id, run_id):
    project = get_object_or_404(VideoProject, pk=project_id)
    try:
        details = _guided_details(project_id, run_id)
    except (ValueError, VideoRunPhase.DoesNotExist):
        messages.error(request, 'Decision details are unavailable. Refresh or create a new run.')
        return redirect('video_guided_run', project_id=project_id, run_id=run_id)
    if not details or details['kind'] not in ('roles', 'sources'):
        messages.error(request, 'This decision is no longer available. Refresh the run.')
        return redirect('video_guided_run', project_id=project_id, run_id=run_id)
    form = GuidedDecisionForm(request.POST, details=details)
    if form.is_valid():
        try:
            success = automated_run.resolve_run_decision(
                project_id, run_id, form.cleaned_data['revision'], form.answer(),
            )
        except automated_run.AutoRunError as exc:
            form.add_error(None, str(exc))
        except (ValueError, IntegrityError, OperationalError, WorkflowStateConflict, VideoRunPhase.DoesNotExist):
            form.add_error(None, 'The decision could not be saved. Refresh and try again.')
        else:
            if success:
                return redirect('video_guided_run', project_id=project_id, run_id=run_id)
            form.add_error(None, 'The run changed. Refresh before confirming your choices.')
    return _guided_run_page(request, project, run_id, form=form)


@require_POST
def guided_run_action(request, project_id, run_id, action):
    get_object_or_404(VideoRun, pk=run_id, project_id=project_id)
    if action not in ('retry', 'cancel'):
        raise Http404
    try:
        revision = int(request.POST.get('revision', ''))
        if not 0 <= revision <= 9223372036854775807:
            raise ValueError
    except ValueError:
        messages.error(request, 'Invalid revision. Refresh the run and try again.')
    else:
        try:
            service = automated_run.retry_automated_run if action == 'retry' else automated_run.cancel_automated_run
            success = service(project_id, run_id, revision)
        except automated_run.AutoRunError as exc:
            messages.error(request, str(exc))
        except (ValueError, IntegrityError, OperationalError, WorkflowStateConflict, VideoRunPhase.DoesNotExist):
            messages.error(request, 'The action could not be validated. Refresh and try again.')
        else:
            if success:
                messages.success(request, 'Retry validation queued.' if action == 'retry' else 'Cancellation requested.')
            else:
                messages.error(request, 'The run changed or this action is unavailable. Refresh and try again.')
    return redirect('video_guided_run', project_id=project_id, run_id=run_id)


@require_http_methods(['GET', 'POST'])
def guided_tracks(request, project_id, run_id):
    project = get_object_or_404(VideoProject, pk=project_id)
    try:
        controls = automated_run.get_run_tracks(project_id, run_id)
    except VideoRun.DoesNotExist as exc:
        raise Http404 from exc
    except (ValueError, VideoRunPhase.DoesNotExist):
        messages.error(request, 'Track controls are unavailable. Refresh the run or check its output.')
        return redirect('video_guided_run', project_id=project_id, run_id=run_id)
    form = GuidedTrackForm(request.POST if request.method == 'POST' else None, controls=controls)
    if request.method == 'POST' and form.is_valid():
        try:
            run = automated_run.create_track_revision(
                project_id, run_id, form.cleaned_data['revision'],
                idempotency_key=str(form.cleaned_data['idempotency_key']), adjustments=form.adjustments(),
                audio_levels={'gameplay': str(form.cleaned_data['gameplay_gain']),
                              'camera': str(form.cleaned_data['camera_gain'])},
                render_authorized=True,
            )
        except automated_run.AutoRunError as exc:
            form.add_error(None, str(exc))
        except (ValueError, IntegrityError, OperationalError, WorkflowStateConflict, VideoRunPhase.DoesNotExist):
            form.add_error(None, 'Track settings could not be validated. Refresh and try again.')
        else:
            return redirect('video_guided_run', project_id=project_id, run_id=run.pk)
    _prepare_form(form)
    return render(request, 'video_editor/guided_tracks.html', {
        'project': project, 'run_id': run_id, 'controls': controls, 'form': form,
        'rows': form.display_rows(), 'video_editor_ui': True,
        'form_error_summary': _form_error_summary(form, 'Render revised tracks', 'guided-tracks'),
    })


def _supports_secure_downloads():
    return (os.name == 'posix' and os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd
            and os.stat in os.supports_follow_symlinks
            and hasattr(os, 'O_NOFOLLOW') and hasattr(os, 'O_DIRECTORY'))


def _open_output_descriptor(path, *, strict_parents):
    """Open through non-symlink directories; never follow a replaced parent."""
    if not _supports_secure_downloads():
        if strict_parents:
            raise Http404
        # Preserve the pre-existing guided download behavior on unsupported OSes.
        return os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0)
    descriptor = None
    try:
        with ExitStack() as opened:
            directory = os.open(path.anchor, flags)
            opened.callback(os.close, directory)
            links = []
            for component in path.parts[1:-1]:
                next_directory = os.open(component, flags, dir_fd=directory)
                opened.callback(os.close, next_directory)
                links.append((directory, component, next_directory))
                directory = next_directory
            before = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(before.st_mode) or before.st_size <= 0:
                raise Http404
            descriptor = os.open(
                path.name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0)
                | getattr(os, 'O_CLOEXEC', 0), dir_fd=directory,
            )
            if not os.path.samestat(before, os.fstat(descriptor)):
                raise Http404
            for parent, component, child in links:
                current = os.stat(component, dir_fd=parent, follow_symlinks=False)
                if not stat.S_ISDIR(current.st_mode) or not os.path.samestat(current, os.fstat(child)):
                    raise Http404
        return descriptor
    except BaseException:
        if descriptor is not None:
            os.close(descriptor)
        raise


def _verified_render_response(job, path, *, filename, strict_parents):
    """Hash and stream the same descriptor; in-place writes during streaming remain possible."""
    source = None
    try:
        root = storage_root()
        if (not isinstance(job.output_sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', job.output_sha256)
                or job.output_relative_path != path.relative_to(root).as_posix()
                or root not in path.parents or path.resolve() != path or path.is_symlink()):
            raise Http404
        descriptor = _open_output_descriptor(path, strict_parents=strict_parents)
        try:
            source = os.fdopen(descriptor, 'rb')
        except BaseException:
            os.close(descriptor)
            raise
        metadata = os.fstat(source.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size == 0:
            raise Http404
        digest = hashlib.sha256()
        for block in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(block)
        verified = os.fstat(source.fileno())
        if (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns) != (
            verified.st_dev, verified.st_ino, verified.st_size, verified.st_mtime_ns, verified.st_ctime_ns,
        ) or not hmac.compare_digest(digest.hexdigest(), job.output_sha256):
            raise Http404
        source.seek(0)
        response = FileResponse(source, as_attachment=True, filename=filename, content_type='video/mp4')
        source = None  # FileResponse owns and closes the verified descriptor.
        return response
    except (OSError, ValueError, RuntimeError) as exc:
        raise Http404 from exc
    finally:
        if source is not None:
            source.close()


@require_GET
def guided_download(request, project_id, run_id):
    job = VideoJob.objects.filter(
        project_id=project_id, phase__run_id=run_id, phase__run__project_id=project_id,
        phase__run__status=VideoRun.COMPLETED, phase__name='render', phase__status=VideoRunPhase.COMPLETED,
        job_type=VideoJob.RENDER, status=VideoJob.COMPLETED,
    ).order_by('-pk').first()
    if job is None:
        raise Http404
    try:
        path = run_output_path(project_id, run_id, job.pk)
    except (OSError, ValueError, RuntimeError) as exc:
        raise Http404 from exc
    return _verified_render_response(job, path, filename='video-run.mp4', strict_parents=False)


def _standalone_render_download(project_id, job_id):
    if not isinstance(job_id, int) or not 0 < job_id <= 9223372036854775807:
        raise Http404
    job = get_object_or_404(
        VideoJob, pk=job_id, project_id=project_id, phase__isnull=True,
        job_type=VideoJob.RENDER, status=VideoJob.COMPLETED,
    )
    try:
        path = storage_root() / 'projects' / str(project_id) / 'renders' / f'highlights-{job.pk}.mp4'
        return _verified_render_response(job, path, filename=f'highlights-{job.pk}.mp4', strict_parents=True)
    except (OSError, ValueError, RuntimeError) as exc:
        raise Http404 from exc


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
    recent_jobs = list(project.jobs.select_related('asset')[:10])
    for job in recent_jobs:
        # Older manual jobs may contain raw tool/provider exceptions. Preserve
        # their stored history, but never render it on this public page.
        job.display_error_message = (
            GRAPHICS_DISABLED_MESSAGE if job.error_message == GRAPHICS_DISABLED_MESSAGE
            else job.error_message if job.phase_id else LEGACY_JOB_FAILURE_MESSAGE
        )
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
        'jobs': recent_jobs,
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
            require_graphics_options_enabled(form.graphics_options())
            _, _, warnings, _ = build_draft_chunks(
                project, asset, include_vision=form.cleaned_data['include_vision'],
            )
        except (EditPlanValidationError, ExternalGraphicsDisabled) as exc:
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
            except ExternalGraphicsDisabled:
                messages.error(request, GRAPHICS_DISABLED_MESSAGE)
            except EditPlanValidationError as exc:
                form.add_error(None, str(exc))
                return _invalid_form_response(
                    request, project, bound_forms={'draft': form},
                    error_form=form, error_label='Ollama draft request',
                    error_form_id='draft-form',
                )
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
