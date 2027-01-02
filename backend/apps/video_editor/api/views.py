"""Owner-only API over the existing Video workflow; no workers run in requests."""
from functools import wraps
import logging
from pathlib import PureWindowsPath
import sqlite3

from django.core import signing
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import F, Q
from django.http import Http404
from django.http.request import MediaType
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.views.decorators.cache import never_cache
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, permission_classes, renderer_classes
from rest_framework.exceptions import APIException, NotAcceptable, ValidationError
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.settings import api_settings

from apps.core.api.idempotency import idempotent_db_write
from apps.core.api.permissions import IsOwner
from apps.video_editor.forms import (
    AudioAnalysisForm, DraftRequestForm, FrameExtractionForm, RenderOptionsForm, SyncOffsetForm,
    VideoClipForm, VideoPairingForm, VideoProjectForm,
)
from apps.video_editor.models import AudioAnalysis, DraftSuggestion, MediaAsset, Transcript, VideoClip, VideoDraft, VideoFrame, VideoJob, VideoPairing, VideoProject, VideoRun, VideoRunPhase, WorkflowStateConflict
from apps.video_editor.services import automated_run, jobs
from apps.video_editor.services.render_options import ExternalGraphicsDisabled, GRAPHICS_DISABLED_MESSAGE
from apps.video_editor.services.audio_analysis import MAX_ANALYSIS_DURATION_SECONDS
from apps.video_editor.services.frames import frame_timestamps
from apps.video_editor.services.pairing import assess_pair_confidence
from apps.video_editor.services.transcription import MAX_TRANSCRIPTION_DURATION_SECONDS
from apps.video_editor.services.workflow import lock_project, next_clip_position
from apps.video_editor.views import _standalone_render_download, guided_download

logger = logging.getLogger(__name__)


def database_error(exc):
    cause = exc.__cause__
    code = getattr(cause, 'sqlite_errorcode', None)
    if isinstance(cause, sqlite3.Error) and type(code) is int and (code & 255) in (
        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
    ):
        return error('state_conflict', 'The project is busy or its state changed.', 409)
    logger.warning('Video API database operation failed.')
    return error('database_unavailable', 'The operation is temporarily unavailable.', 503)


def endpoint(methods, *, renderers=None):
    def decorate(fn):
        @wraps(fn)
        def guarded(request, *args, **kwargs):
            try:
                return fn(request, *args, **kwargs)
            except OperationalError as exc:
                return database_error(exc)
            except automated_run.CreatePreparationInProgress:
                result = error('preparation_in_progress', 'Preparation is in progress; retry the same request.',
                               409)
                result['Retry-After'] = '3'
                return result
            except automated_run.CreateOutcomeUnknown:
                return error('preparation_outcome_unknown',
                             'The outcome is unknown. Do not start a new request; contact an operator.', 409)
            except automated_run.CreateRecoveryRequired:
                return error('recovery_required',
                             'Preparation cannot be retried automatically; operator inspection is required.', 409)
            except automated_run.IdempotencyConflict:
                return error('idempotency_conflict',
                             'This key was already used for a different request.', 409)
            except jobs.QueueConflict as exc:
                # The legacy queue helper may wrap operational failures as conflicts.
                if isinstance(exc.__cause__, OperationalError):
                    return database_error(exc.__cause__)
                return error('state_conflict', 'The project is busy or its state changed.', 409)
            except (IntegrityError, WorkflowStateConflict):
                return error('state_conflict', 'The project is busy or its state changed.', 409)
        if renderers is not None:
            guarded = renderer_classes(renderers)(guarded)
        return never_cache(api_view(methods)(
            authentication_classes([SessionAuthentication])(permission_classes([IsOwner])(guarded))
        ))
    return decorate


def error(code, message, status):
    return Response({'error': {'code': code, 'message': message, 'fields': {}}}, status=status)


class ResultTooLarge(APIException):
    status_code = 409
    default_detail = 'A stored result exceeds the API response limit.'


def data(request, allowed, required=()):
    value = request.data
    if not isinstance(value, dict) or set(value) - set(allowed) or not set(required) <= set(value):
        raise ValidationError({'non_field_errors': ['Invalid or missing fields.']})
    return value


def valid(form):
    if not form.is_valid():
        raise ValidationError({key: list(values) for key, values in form.errors.items()})


def revision_data(request, allowed, required=()):
    payload = data(request, ('revision', *allowed), ('revision', *required)).copy()
    revision = payload.pop('revision')
    if type(revision) is not int or not 0 <= revision <= 9223372036854775807:
        raise ValidationError({'revision': ['Invalid revision.']})
    return revision, payload


def fenced_project(project_id, revision):
    """Take a SQLite-compatible write fence without advancing a no-op."""
    updated = VideoProject.objects.filter(pk=project_id, workflow_revision=revision).update(
        workflow_revision=F('workflow_revision'),
    )
    if not updated:
        if not VideoProject.objects.filter(pk=project_id).exists():
            raise Http404
        return None
    return get_object_or_404(VideoProject, pk=project_id)


def advance_project(project, revision):
    if revision == 9223372036854775807:
        return False
    updated = VideoProject.objects.filter(pk=project.pk, workflow_revision=revision).update(
        workflow_revision=F('workflow_revision') + 1,
    )
    if updated:
        project.workflow_revision = revision + 1
    return bool(updated)


def revision_conflict():
    return error('state_conflict', 'The edit changed; reload the project.', 409)


def render_payload(payload):
    value = payload.copy()
    for slot in ('intro', 'outro'):
        if value.get(slot) is None or value.get(slot) == '':
            value[slot] = 'none'
    return value


def page(request, queryset, serialize):
    cursor = request.query_params.get('after')
    if cursor:
        if not cursor.isascii() or not cursor.isdigit() or len(cursor) > 18:
            raise ValidationError({'after': ['Invalid cursor.']})
        queryset = queryset.filter(pk__gt=int(cursor))
    rows = list(queryset.order_by('pk')[:51])
    return Response({'data': [serialize(row) for row in rows[:50]],
                     'next': str(rows[49].pk) if len(rows) > 50 else None})


def timed_page(request, queryset, time_field, serialize):
    cursor = request.query_params.get('after')
    if cursor:
        if not cursor.isascii() or not cursor.isdigit() or len(cursor) > 18:
            raise ValidationError({'after': ['Invalid cursor.']})
        previous = queryset.filter(pk=int(cursor)).first()
        if previous is None:
            raise ValidationError({'after': ['Invalid cursor.']})
        timestamp = getattr(previous, time_field)
        queryset = queryset.filter(Q(**{time_field + '__gt': timestamp}) |
                                   Q(**{time_field: timestamp, 'pk__gt': previous.pk}))
    rows = list(queryset.order_by(time_field, 'pk')[:51])
    return Response({'data': [serialize(row) for row in rows[:50]],
                     'next': str(rows[49].pk) if len(rows) > 50 else None})


def project_data(project):
    return {'id': str(project.pk), 'name': project.name, 'description': project.description,
            'target_duration_seconds': project.target_duration_seconds, 'review_mode': project.review_mode,
            'facecam_sync_offset_ms': project.facecam_sync_offset_ms,
            'workflow_revision': project.workflow_revision,
            'created_at': project.created_at, 'updated_at': project.updated_at}


def asset_data(asset):
    return {'id': asset.pk, 'role': asset.role, 'filename': PureWindowsPath(asset.filename).name,
            'duration_seconds': asset.duration_seconds, 'size_bytes': asset.file_size_bytes,
            'width': asset.width, 'height': asset.height, 'video_codec': asset.video_codec,
            'audio_codec': asset.audio_codec, 'imported_at': asset.imported_at}


def clip_data(clip):
    return {'id': clip.pk, 'gameplay_asset': clip.gameplay_asset_id, 'title': clip.title,
            'start_seconds': clip.start_seconds, 'end_seconds': clip.end_seconds,
            'position': clip.position, 'included': clip.included}


def job_output_data(job):
    """Advertise only output accepted by the existing scoped download verifier."""
    if job.phase_id or job.job_type != VideoJob.RENDER or job.status != VideoJob.COMPLETED:
        return None
    try:
        response = _standalone_render_download(job.project_id, job.pk)
    except Http404:
        return None
    try:
        return {
            'filename': f'highlights-{job.pk}.mp4',
            'content_type': 'video/mp4',
            'size_bytes': int(response['Content-Length']),
            'download_url': reverse('video_api:job-download', kwargs={
                'project_id': job.project_id, 'job_id': job.pk,
            }),
        }
    finally:
        response.close()


def job_data(job, *, include_output=False):
    # Historical messages/errors may contain private paths or provider output.
    known_errors = {
        GRAPHICS_DISABLED_MESSAGE: 'external_graphics_disabled',
        jobs.LEGACY_JOB_FAILURE_MESSAGE: 'job_failed',
    }
    result = {'id': job.pk, 'type': job.job_type, 'status': job.status, 'progress': job.progress,
            'asset_id': job.asset_id, 'run_id': (
                str(job.phase.run_id) if job.phase_id and job.phase.run.project_id == job.project_id else None
            ),
            'cancellation_available': (
                job.status == VideoJob.QUEUED and job.phase_id is None and job.job_type != VideoJob.AUTO_RUN
            ),
            'cancel_requested': job.cancel_requested_at is not None, 'created_at': job.created_at,
            'started_at': job.started_at, 'completed_at': job.completed_at,
            'error_code': (
                known_errors.get(job.error_message) if job.status == VideoJob.FAILED else None
            )}
    # Verification hashes the file; keep it out of the paginated job list.
    if include_output:
        result['output'] = job_output_data(job)
        result['output_available'] = result['output'] is not None
    return result


PROJECT_FIELDS = ('name', 'description', 'target_duration_seconds', 'review_mode')
CLIP_FIELDS = ('gameplay_asset', 'title', 'start_seconds', 'end_seconds')


@endpoint(['GET', 'POST'])
def projects(request):
    if request.method == 'GET':
        # UUIDs support stable ordering; reject unknown cursor rather than accepting a path.
        import uuid
        queryset = VideoProject.objects.order_by('pk')
        cursor = request.query_params.get('after')
        if cursor:
            try:
                queryset = queryset.filter(pk__gt=uuid.UUID(cursor))
            except ValueError:
                raise ValidationError({'after': ['Invalid cursor.']})
        rows = list(queryset[:51])
        return Response({'data': [project_data(row) for row in rows[:50]],
                         'next': str(rows[49].pk) if len(rows) > 50 else None})
    def create():
        payload = data(request, PROJECT_FIELDS, ('name', 'target_duration_seconds', 'review_mode'))
        form = VideoProjectForm(payload)
        valid(form)
        obj = form.save()
        return Response({'data': {'id': str(obj.pk), 'revision': obj.workflow_revision}}, status=201)
    return idempotent_db_write(request, create)


@endpoint(['GET', 'PATCH'])
def project(request, project_id):
    if request.method == 'GET':
        obj = get_object_or_404(VideoProject, pk=project_id)
        return Response({'data': project_data(obj)})
    def update():
        revision, payload = revision_data(request, PROJECT_FIELDS)
        obj = fenced_project(project_id, revision)
        if obj is None:
            return revision_conflict()
        values = {key: getattr(obj, key) for key in PROJECT_FIELDS}
        before = values.copy()
        values.update(payload)
        form = VideoProjectForm(values, instance=obj)
        valid(form)
        obj = form.save(commit=False)
        if any(getattr(obj, key) != before[key] for key in PROJECT_FIELDS):
            if not advance_project(obj, revision):
                return revision_conflict()
            obj.save(update_fields=[*PROJECT_FIELDS, 'updated_at'])
        return Response({'data': {'id': str(obj.pk), 'revision': obj.workflow_revision}})
    return idempotent_db_write(request, update)


@endpoint(['GET', 'PATCH'])
def settings(request, project_id):
    if request.method == 'GET':
        obj = get_object_or_404(VideoProject, pk=project_id)
        return Response({'data': {'facecam_sync_offset_ms': obj.facecam_sync_offset_ms}})
    def update():
        revision, payload = revision_data(request, ('facecam_sync_offset_ms',), ('facecam_sync_offset_ms',))
        form = SyncOffsetForm(payload)
        valid(form)
        obj = fenced_project(project_id, revision)
        if obj is None:
            return revision_conflict()
        if obj.facecam_sync_offset_ms != form.cleaned_data['facecam_sync_offset_ms']:
            if not advance_project(obj, revision):
                return revision_conflict()
            obj.facecam_sync_offset_ms = form.cleaned_data['facecam_sync_offset_ms']
            obj.save(update_fields=['facecam_sync_offset_ms', 'updated_at'])
        return Response({'data': {'id': str(obj.pk), 'revision': obj.workflow_revision}})
    return idempotent_db_write(request, update)


@endpoint(['GET'])
def assets(request, project_id):
    obj = get_object_or_404(VideoProject, pk=project_id)
    return page(request, obj.assets.all(), asset_data)


@endpoint(['GET', 'PUT'])
def pairing(request, project_id, asset_id):
    if request.method == 'GET':
        gameplay = get_object_or_404(MediaAsset, pk=asset_id, project_id=project_id, role=MediaAsset.GAMEPLAY)
        saved = VideoPairing.objects.filter(gameplay_asset=gameplay).first()
        return Response({'data': ({'gameplay_asset': gameplay.pk, 'facecam_asset': saved.facecam_asset_id,
                                   'sync_offset_ms': saved.sync_offset_ms, 'confirmed': saved.confirmed}
                                  if saved else None)})
    def update():
        revision, payload = revision_data(request, ('facecam_asset', 'sync_offset_ms'),
                                          ('facecam_asset', 'sync_offset_ms'))
        project = fenced_project(project_id, revision)
        if project is None:
            return revision_conflict()
        gameplay = get_object_or_404(MediaAsset, pk=asset_id, project=project, role=MediaAsset.GAMEPLAY)
        saved = VideoPairing.objects.filter(gameplay_asset=gameplay).first()
        before = ((saved.facecam_asset_id, saved.sync_offset_ms, saved.confirmed) if saved else None)
        saved = saved or VideoPairing(gameplay_asset=gameplay)
        form = VideoPairingForm(payload, instance=saved, gameplay_asset=gameplay)
        valid(form)
        saved = form.save(commit=False)
        saved.gameplay_asset = gameplay
        if before != (saved.facecam_asset_id, saved.sync_offset_ms, True):
            if not advance_project(project, revision):
                return revision_conflict()
            saved.confirmed = True
            saved.confidence = assess_pair_confidence(gameplay, saved.facecam_asset)
            saved.rationale = 'User-confirmed pairing. Offset is user-supplied; verify synchronization visually.'
            try:
                saved.full_clean()
            except DjangoValidationError as exc:
                raise ValidationError({'non_field_errors': ['Invalid pairing.']}) from exc
            saved.save()
        return Response({'data': {'gameplay_asset': gameplay.pk, 'revision': project.workflow_revision}})
    return idempotent_db_write(request, update)


@endpoint(['GET'])
def transcript(request, project_id, asset_id):
    asset = get_object_or_404(MediaAsset, pk=asset_id, project_id=project_id)
    transcript = getattr(asset, 'transcript', None)
    if transcript is None:
        raise Http404
    def segment_data(segment):
        if len(segment.text.encode('utf-8')) > 8192:
            raise ResultTooLarge()
        return {'id': segment.pk, 'start_seconds': segment.start_seconds,
                'end_seconds': segment.end_seconds, 'text': segment.text}
    return timed_page(request, transcript.segments.all(), 'start_seconds', segment_data)


@endpoint(['GET'])
def audio(request, project_id, asset_id):
    asset = get_object_or_404(MediaAsset, pk=asset_id, project_id=project_id)
    analysis = getattr(asset, 'audio_analysis', None)
    if analysis is None:
        raise Http404
    return timed_page(request, analysis.cues.all(), 'start_seconds', lambda cue: {
        'id': cue.pk, 'kind': cue.kind, 'start_seconds': cue.start_seconds, 'end_seconds': cue.end_seconds,
    })


@endpoint(['GET'])
def frames(request, project_id, asset_id):
    asset = get_object_or_404(MediaAsset, pk=asset_id, project_id=project_id)
    return timed_page(request, asset.frames.all(), 'timestamp_seconds', lambda frame: {
        'id': frame.pk, 'timestamp_seconds': frame.timestamp_seconds,
    })


@endpoint(['GET', 'POST'])
def clips(request, project_id):
    if request.method == 'GET':
        obj = get_object_or_404(VideoProject, pk=project_id)
        cursor = request.query_params.get('after')
        supplied_revision = request.query_params.get('revision')
        if cursor is not None and supplied_revision is None:
            raise ValidationError({'revision': ['The initial page revision is required.']})
        if supplied_revision is not None:
            if (not supplied_revision.isascii() or not supplied_revision.isdigit()
                    or len(supplied_revision) > 19 or int(supplied_revision) > 9223372036854775807):
                raise ValidationError({'revision': ['Invalid revision.']})
            supplied_revision = int(supplied_revision)
            if supplied_revision != obj.workflow_revision:
                return error('state_conflict', 'The edit changed; reload its clips.', 409)
        cursor_id = None
        if cursor is not None:
            if len(cursor) > 512:
                raise ValidationError({'after': ['Invalid cursor.']})
            try:
                token = signing.loads(cursor, salt='video-api-clip-page-v1')
            except signing.BadSignature:
                raise ValidationError({'after': ['Invalid cursor.']})
            if (not isinstance(token, dict) or set(token) != {'project', 'revision', 'clip'}
                    or token['project'] != str(project_id) or type(token['revision']) is not int
                    or type(token['clip']) is not int or not 1 <= token['clip'] <= 9223372036854775807):
                raise ValidationError({'after': ['Invalid cursor.']})
            if token['revision'] != supplied_revision:
                return error('state_conflict', 'The edit changed; reload its clips.', 409)
            cursor_id = token['clip']
        queryset = obj.clips.order_by('position', 'pk')
        previous = None
        if cursor_id is not None:
            previous = obj.clips.filter(pk=cursor_id).values('position', 'pk').first()
            if previous is not None:
                queryset = queryset.filter(
                    Q(position__gt=previous['position']) |
                    Q(position=previous['position'], pk__gt=previous['pk'])
                )
        rows = list(queryset[:51]) if cursor_id is None or previous is not None else []
        current = VideoProject.objects.filter(pk=project_id).values_list('workflow_revision', flat=True).first()
        if current is None:
            raise Http404
        if current != obj.workflow_revision:
            return error('state_conflict', 'The edit changed; reload its clips.', 409)
        if cursor_id is not None and previous is None:
            raise ValidationError({'after': ['Invalid cursor.']})
        next_cursor = signing.dumps({
            'project': str(project_id), 'revision': current, 'clip': rows[49].pk,
        }, salt='video-api-clip-page-v1') if len(rows) > 50 else None
        return Response({'data': [clip_data(item) for item in rows[:50]],
                         'next': next_cursor,
                         'revision': current})
    def create():
        revision, payload = revision_data(request, CLIP_FIELDS,
                                          ('gameplay_asset', 'start_seconds', 'end_seconds'))
        obj = fenced_project(project_id, revision)
        if obj is None:
            return revision_conflict()
        form = VideoClipForm(payload, project=obj)
        valid(form)
        item = form.save(commit=False)
        item.project = obj
        item.position = next_clip_position(obj)
        if not advance_project(obj, revision):
            return revision_conflict()
        item.save()
        return Response({'data': {'id': item.pk, 'revision': obj.workflow_revision}}, status=201)
    return idempotent_db_write(request, create)


@endpoint(['PUT'])
def clip_order(request, project_id):
    def reorder():
        revision, payload = revision_data(request, ('clip_ids',), ('clip_ids',))
        ids = payload['clip_ids']
        if (not isinstance(ids, list) or len(ids) > 500 or
                any(type(pk) is not int or pk < 1 for pk in ids) or len(set(ids)) != len(ids)):
            raise ValidationError({'clip_ids': ['Provide at most 500 distinct clip IDs.']})
        project = fenced_project(project_id, revision)
        if project is None:
            return revision_conflict()
        rows = list(VideoClip.objects.filter(project_id=project_id).order_by('position', 'pk')[:501])
        if len(rows) > 500:
            return error('result_too_large', 'Atomic reordering is limited to 500 clips.', 409)
        if set(ids) != {item.pk for item in rows}:
            raise ValidationError({'clip_ids': ['Supply every clip from this project exactly once.']})
        if ids != [item.pk for item in rows]:
            by_id = {item.pk: item for item in rows}
            changed = []
            for position, pk in enumerate(ids):
                item = by_id[pk]
                if item.position != position:
                    item.position = position
                    changed.append(item)
            if not advance_project(project, revision):
                return revision_conflict()
            VideoClip.objects.bulk_update(changed, ['position'])
        return Response({'data': {'clip_ids': ids, 'revision': project.workflow_revision}})
    return idempotent_db_write(request, reorder)


@endpoint(['GET', 'PATCH', 'DELETE'])
def clip(request, project_id, clip_id):
    if request.method == 'GET':
        obj = get_object_or_404(VideoProject, pk=project_id)
        item = get_object_or_404(obj.clips, pk=clip_id)
        return Response({'data': clip_data(item)})
    def update():
        revision, payload = revision_data(request, (*CLIP_FIELDS, 'included') if request.method == 'PATCH' else ())
        obj = fenced_project(project_id, revision)
        if obj is None:
            return revision_conflict()
        item = get_object_or_404(obj.clips, pk=clip_id)
        if request.method == 'DELETE':
            if not advance_project(obj, revision):
                return revision_conflict()
            # Gaps preserve relative order and avoid renumbering an unbounded edit.
            item.delete()
            return Response({'data': {'deleted': True, 'revision': obj.workflow_revision}})
        if 'included' in payload and type(payload['included']) is not bool:
            raise ValidationError({'included': ['Must be a boolean.']})
        values = {key: getattr(item, key + '_id' if key == 'gameplay_asset' else key) for key in CLIP_FIELDS}
        before = {**values, 'included': item.included}
        values.update({key: value for key, value in payload.items() if key in CLIP_FIELDS})
        form = VideoClipForm(values, project=obj, instance=item)
        valid(form)
        item = form.save(commit=False)
        item.included = payload.get('included', item.included)
        after = {key: getattr(item, key + '_id' if key == 'gameplay_asset' else key) for key in CLIP_FIELDS}
        after['included'] = item.included
        if after != before:
            if not advance_project(obj, revision):
                return revision_conflict()
            item.save()
        return Response({'data': {'id': item.pk, 'revision': obj.workflow_revision}})
    return idempotent_db_write(request, update)


@endpoint(['GET'])
def job_list(request, project_id):
    obj = get_object_or_404(VideoProject, pk=project_id)
    return page(request, obj.jobs.select_related('phase__run').all(), job_data)


@endpoint(['GET'])
def job_detail(request, project_id, job_id):
    job = get_object_or_404(VideoJob.objects.select_related('phase__run'), pk=job_id, project_id=project_id)
    return Response({'data': job_data(job, include_output=True)})


@endpoint(['POST'])
def cancel_job(request, project_id, job_id):
    job = get_object_or_404(VideoJob, pk=job_id, project_id=project_id)
    data(request, ())
    if job.phase_id or job.job_type == VideoJob.AUTO_RUN:
        return error('action_unavailable', 'Use the guided run cancellation action.', 409)
    state = jobs.cancel_queued_standalone_job(project_id, job_id)
    if state != VideoJob.CANCELLED:
        return error('action_unavailable', 'Only queued standalone jobs can be cancelled here.', 409)
    return Response({'data': {'id': job_id, 'status': VideoJob.CANCELLED}})


@endpoint(['POST'])
def analysis_job(request, project_id, asset_id, operation):
    return enqueue_request(request, lambda: enqueue_analysis(request, project_id, asset_id, operation))


def enqueue_request(request, operation):
    """Only audited DB job-row creation; diagnostics are best-effort after commit."""
    if 'Idempotency-Key' not in request.headers:
        return operation()

    def guarded():
        try:
            return operation()
        except jobs.QueueConflict as exc:
            # The shared helper otherwise catches this domain exception as 500.
            if isinstance(exc.__cause__, OperationalError):
                return database_error(exc.__cause__)
            return error('state_conflict', 'The project is busy or its state changed.', 409)
    return idempotent_db_write(request, guarded)


def enqueue_analysis(request, project_id, asset_id, operation):
    obj = get_object_or_404(VideoProject, pk=project_id)
    asset = get_object_or_404(MediaAsset, pk=asset_id, project=obj)
    operations = {'transcribe': VideoJob.TRANSCRIBE, 'frames': VideoJob.EXTRACT_FRAMES,
                  'audio': VideoJob.ANALYZE_AUDIO}
    if operation not in operations:
        raise Http404
    fields = {'transcribe': (), 'frames': ('interval_seconds',),
              'audio': ('loud_threshold_db', 'quiet_threshold_db')}[operation]
    payload = data(request, fields, fields)
    if operation == 'frames':
        form = FrameExtractionForm(payload)
        valid(form)
    elif operation == 'audio':
        form = AudioAnalysisForm(payload)
        valid(form)
    with transaction.atomic():
        lock_project(project_id)
        asset = get_object_or_404(MediaAsset, pk=asset_id, project=obj)
        if operation == 'frames':
            try:
                frame_timestamps(asset, form.cleaned_data['interval_seconds'])
            except ValueError:
                return enqueue_rejection('invalid_media', 'Frame extraction is unavailable for this source or interval.', 400)
        else:
            limit = (MAX_TRANSCRIPTION_DURATION_SECONDS if operation == 'transcribe'
                     else MAX_ANALYSIS_DURATION_SECONDS)
            if (not asset.audio_codec or asset.duration_seconds is None or not asset.duration_seconds.is_finite()
                    or not 0 < asset.duration_seconds <= limit):
                return enqueue_rejection('invalid_media', 'This source has no usable audio duration.', 400)
        if obj.jobs.filter(asset=asset, job_type=operations[operation],
                           status__in=(VideoJob.QUEUED, VideoJob.RUNNING)).exists():
            return enqueue_rejection('job_active', 'A job of this type is already active for this source.', 409)
        # A new key is not consent to replace evidence. Original-key replay is
        # resolved before this callback; all new replacement requests fail closed.
        has_result = {
            'transcribe': lambda: Transcript.objects.filter(asset=asset).exists(),
            'audio': lambda: AudioAnalysis.objects.filter(asset=asset).exists(),
            'frames': lambda: VideoFrame.objects.filter(asset=asset).exists(),
        }[operation]()
        if has_result or obj.jobs.filter(asset=asset, job_type=operations[operation]).exists():
            return enqueue_rejection('replacement_unavailable',
                         'Analysis replacement and retry require durable idempotency and explicit confirmation.', 409)
        if operation == 'transcribe':
            job = jobs.enqueue_transcription(asset)
        elif operation == 'frames':
            job = jobs.enqueue_frame_extraction(asset, form.cleaned_data['interval_seconds'])
        else:
            job = jobs.enqueue_audio_analysis(asset, form.cleaned_data['loud_threshold_db'],
                                              form.cleaned_data['quiet_threshold_db'])
    return Response({'data': job_data(job)}, status=202)


def enqueue_rejection(code, message, status):
    """Reject inside the enqueue atomic without committing its revision fence."""
    transaction.set_rollback(True)
    return error(code, message, status)


@endpoint(['POST'])
def render(request, project_id):
    if 'Idempotency-Key' in request.headers:
        return error('idempotency_unavailable', 'Render enqueue does not support durable replay here.', 409)
    obj = get_object_or_404(VideoProject, pk=project_id)
    fields = tuple(RenderOptionsForm().fields)
    form = RenderOptionsForm(render_payload(data(request, fields)))
    valid(form)
    try:
        job = jobs.enqueue_render(obj, options=form.render_options(), graphics=form.graphics_options())
    except ExternalGraphicsDisabled:
        return error('external_graphics_disabled', GRAPHICS_DISABLED_MESSAGE, 400)
    except (ValueError, DjangoValidationError):
        return error('invalid_edit', 'The current edit cannot be rendered.', 400)
    return Response({'data': job_data(job)}, status=202)


@endpoint(['GET', 'POST'])
def drafts(request, project_id):
    if request.method == 'GET':
        obj = get_object_or_404(VideoProject, pk=project_id)
        return page(request, VideoDraft.objects.filter(job__project=obj, job__status=VideoJob.COMPLETED),
                    lambda draft: {'id': draft.pk, 'job_id': draft.job_id,
                                   'target_duration_seconds': draft.target_duration_seconds,
                                   'created_at': draft.created_at,
                                   'render_proposal_approved': draft.render_proposal_approved})
    return enqueue_request(request, lambda: enqueue_manual_draft(request, project_id))


def enqueue_manual_draft(request, project_id):
    obj = get_object_or_404(VideoProject, pk=project_id)
    fields = tuple(DraftRequestForm(project=obj).fields)
    payload = data(request, fields, ('gameplay_asset',))
    for key in ('auto_approve', 'include_vision', 'include_graphics'):
        if key in payload and type(payload[key]) is not bool:
            raise ValidationError({key: ['Must be a JSON boolean.']})
    if payload.get('auto_approve') is True:
        return error('auto_approval_unavailable',
                     'Standalone draft auto-approval is unavailable; generate a draft for manual review.', 409)
    form = DraftRequestForm(render_payload(payload), project=obj)
    valid(form)
    asset = form.cleaned_data['gameplay_asset']
    try:
        with transaction.atomic():
            lock_project(project_id)
            if obj.jobs.filter(job_type=VideoJob.DRAFT, status__in=(VideoJob.QUEUED, VideoJob.RUNNING)).exists():
                return enqueue_rejection('job_active', 'A draft job is already active for this project.', 409)
            asset = get_object_or_404(MediaAsset, pk=asset.pk, project=obj, role=MediaAsset.GAMEPLAY)
            # The worker performs the authoritative evidence preflight. Analysis
            # writers do not increment the project revision, so request-side
            # preflight cannot safely be compared after releasing the DB lock.
            job = jobs.enqueue_draft(
                asset, include_vision=form.cleaned_data['include_vision'],
                include_graphics=form.cleaned_data['include_graphics'], auto_approve=form.cleaned_data['auto_approve'],
                render_options=form.render_options(), graphics_options=form.graphics_options(),
            )
    except ExternalGraphicsDisabled:
        return error('external_graphics_disabled', GRAPHICS_DISABLED_MESSAGE, 400)
    except (ValueError, DjangoValidationError):
        return error('invalid_draft', 'The source or draft options cannot be used.', 400)
    return Response({'data': {**job_data(job), 'evidence_validation': 'deferred_to_worker'}}, status=202)


@endpoint(['GET'])
def suggestions(request, project_id, draft_id):
    draft = get_object_or_404(VideoDraft, pk=draft_id, job__project_id=project_id, job__status=VideoJob.COMPLETED)
    return page(request, draft.suggestions.all(), lambda suggestion: {
        'id': suggestion.pk, 'position': suggestion.position, 'title': suggestion.title,
        'rationale': suggestion.rationale, 'start_seconds': suggestion.start_seconds,
        'end_seconds': suggestion.end_seconds, 'applied_clip_id': suggestion.applied_clip_id,
    })


@endpoint(['POST'])
def apply_suggestion(request, project_id, draft_id, suggestion_id):
    def apply():
        revision, _ = revision_data(request, ())
        project = fenced_project(project_id, revision)
        if project is None:
            return revision_conflict()
        suggestion = get_object_or_404(
            DraftSuggestion.objects.select_for_update().select_related('draft__job__asset'),
            pk=suggestion_id, draft_id=draft_id, draft__job__project=project,
            draft__job__status=VideoJob.COMPLETED,
        )
        if suggestion.applied_clip_id:
            item = get_object_or_404(project.clips, pk=suggestion.applied_clip_id)
        else:
            form = VideoClipForm({
                'gameplay_asset': suggestion.draft.job.asset_id, 'title': suggestion.title,
                'start_seconds': suggestion.start_seconds, 'end_seconds': suggestion.end_seconds,
            }, project=project)
            valid(form)
            item = form.save(commit=False)
            item.project = project
            item.position = next_clip_position(project)
            if not advance_project(project, revision):
                return revision_conflict()
            item.save()
            suggestion.applied_clip = item
            suggestion.save(update_fields=['applied_clip'])
        return Response({'data': {'id': item.pk, 'revision': project.workflow_revision}})
    return idempotent_db_write(request, apply)


def run_status(project_id, run_id):
    try:
        status = automated_run.get_automated_run_status(project_id, run_id)
    except VideoRun.DoesNotExist as exc:
        raise Http404 from exc
    keys = ('id', 'status', 'revision', 'message', 'progress', 'warnings', 'error',
            'created_at', 'started_at', 'completed_at')
    phase_keys = ('id', 'name', 'status', 'revision', 'progress', 'message',
                  'warnings', 'error', 'started_at', 'completed_at')
    decision_keys = ('kind', 'message', 'phase_id', 'retryable', 'interrupted', 'cancel_was_requested')
    flag_keys = ('can_cancel', 'can_retry', 'can_edit_tracks', 'has_recorded_output',
                 'validation_pending', 'media_validation_deferred')
    result = {key: status[key] for key in keys}
    run_messages = {
        'queued': 'Video run queued.', 'running': 'Video run is processing.',
        'awaiting_decision': 'Video run is awaiting a decision.', 'completed': 'Video run completed.',
        'failed': 'Video run failed.', 'cancelled': 'Video run cancelled.',
    }
    phase_messages = {
        'pending': 'Waiting.', 'running': 'Processing.', 'awaiting_decision': 'Awaiting a decision.',
        'completed': 'Completed.', 'failed': 'Failed.', 'cancelled': 'Cancelled.',
    }
    result['status'] = status['status'] if status['status'] in run_messages else 'unknown'
    result['message'] = run_messages.get(status['status'], 'Video run status unavailable.')
    result['warnings'] = ['This run has warnings.'] if status['warnings'] else []
    result['error'] = 'This run reported an error.' if status['error'] else ''
    result['phases'] = []
    for phase in status['phases']:
        item = {key: phase[key] for key in phase_keys}
        item['status'] = phase['status'] if phase['status'] in phase_messages else 'unknown'
        item['message'] = phase_messages.get(phase['status'], 'Phase status unavailable.')
        item['warnings'] = ['This phase has warnings.'] if phase['warnings'] else []
        item['error'] = 'This phase reported an error.' if phase['error'] else ''
        result['phases'].append(item)
    result['decision'] = ({key: status['decision'][key] for key in decision_keys}
                          if status['decision'] else None)
    result['flags'] = {key: status['flags'][key] for key in flag_keys}
    return result


@endpoint(['POST'])
def runs(request, project_id):
    get_object_or_404(VideoProject, pk=project_id)
    payload = data(request, ('recordings', 'idempotency_key', 'target_seconds', 'confirm'),
                   ('recordings', 'idempotency_key', 'target_seconds', 'confirm'))
    if payload['confirm'] is not True:
        return error('explicit_confirmation_required', 'Confirm automatic approval and rendering for this run.', 400)
    try:
        run = automated_run.create_automated_run(
            project_id, payload['recordings'], idempotency_key=payload['idempotency_key'],
            target_duration_seconds=payload['target_seconds'], create_authorized=True,
        )
        return Response({'data': run_status(project_id, run.pk)}, status=202)
    except (automated_run.CreateRecoveryRequired, automated_run.IdempotencyConflict):
        raise
    except OperationalError as exc:
        failure = database_error(exc)
        code = 'database_busy' if failure.status_code == 409 else 'database_unavailable'
        return error(code, 'The database operation failed; the outcome may be unknown. '
                           'Do not start a new request.', failure.status_code)
    except (IntegrityError, WorkflowStateConflict):
        return error('preparation_outcome_unknown',
                     'The outcome is unknown. Do not start a new request; contact an operator.', 409)
    except automated_run.AutoRunError:
        return error('invalid_run', 'The run request is invalid or its key was used with different inputs.', 400)
    except jobs.QueueConflict:
        raise


@endpoint(['GET'])
def run_detail(request, project_id, run_id):
    return Response({'data': run_status(project_id, run_id)})


class VideoDownloadRenderer(JSONRenderer):
    """Negotiate MP4 streams while keeping DRF error responses JSON."""
    media_type = 'video/mp4'
    format = 'mp4'

    def render(self, data, accepted_media_type=None, renderer_context=None):
        if renderer_context and renderer_context.get('response') is not None:
            renderer_context['response']['Content-Type'] = 'application/json'
        return super().render(data, accepted_media_type, renderer_context)


def _require_video_acceptance(request, project_id, *, job_id=None, run_id=None):
    # FileResponse bypasses DRF rendering; reject before opening or hashing it.
    format_parameter = api_settings.URL_FORMAT_OVERRIDE
    requested_format = request.query_params.get(format_parameter) if format_parameter else None
    media_type = MediaType('video/mp4')
    matches = [
        accepted for token in request.headers.get('Accept', '*/*').split(',')
        if token.strip() and media_type.match(accepted := MediaType(token))
    ]
    preferred = max(matches, key=lambda item: (item.specificity, item.quality), default=None)
    if preferred is not None and preferred.quality > 0 and requested_format != 'json':
        return
    # Preserve 404 for nonexistent, cross-project, or ineligible DB resources
    # without touching the output file.
    if job_id is not None:
        if not 0 < job_id <= 9223372036854775807:
            raise Http404
        exists = VideoJob.objects.filter(
            pk=job_id, project_id=project_id, phase__isnull=True,
            job_type=VideoJob.RENDER, status=VideoJob.COMPLETED,
        ).exists()
    else:
        exists = VideoJob.objects.filter(
            project_id=project_id, phase__run_id=run_id, phase__run__project_id=project_id,
            phase__run__status=VideoRun.COMPLETED, phase__name='render',
            phase__status=VideoRunPhase.COMPLETED, job_type=VideoJob.RENDER,
            status=VideoJob.COMPLETED,
        ).exists()
    if not exists:
        raise Http404
    raise NotAcceptable()


@endpoint(['GET'], renderers=[JSONRenderer, VideoDownloadRenderer])
def run_download(request, project_id, run_id):
    # Reuse the desktop boundary: exact run-owned path and recorded checksum.
    _require_video_acceptance(request, project_id, run_id=run_id)
    return guided_download(request._request, project_id, run_id)


@endpoint(['GET'], renderers=[JSONRenderer, VideoDownloadRenderer])
def job_download(request, project_id, job_id):
    _require_video_acceptance(request, project_id, job_id=job_id)
    return _standalone_render_download(project_id, job_id)


@endpoint(['GET', 'POST'])
def run_tracks(request, project_id, run_id):
    get_object_or_404(VideoRun, pk=run_id, project_id=project_id)
    try:
        if request.method == 'GET':
            controls = automated_run.get_run_tracks(project_id, run_id)
            keys = ('run_id', 'revision', 'audio_levels', 'tracks', 'output_job_ids', 'flags')
            return Response({'data': {key: controls[key] for key in keys}})
        payload = data(request, ('revision', 'idempotency_key', 'adjustments', 'audio_levels', 'confirm'),
                       ('revision', 'idempotency_key', 'adjustments', 'audio_levels', 'confirm'))
        if payload['confirm'] is not True:
            return error('explicit_confirmation_required', 'Confirm rendering this track revision.', 400)
        if type(payload['revision']) is not int or not 0 <= payload['revision'] <= 9223372036854775807:
            raise ValidationError({'revision': ['Invalid revision.']})
        if not isinstance(payload['idempotency_key'], str) or not 1 <= len(payload['idempotency_key']) <= 128:
            raise ValidationError({'idempotency_key': ['A bounded idempotency key is required.']})
        if not isinstance(payload['adjustments'], list) or len(payload['adjustments']) > 30:
            raise ValidationError({'adjustments': ['Provide at most 30 track adjustments.']})
        run = automated_run.create_track_revision(
            project_id, run_id, payload['revision'], idempotency_key=payload['idempotency_key'],
            adjustments=payload['adjustments'], audio_levels=payload['audio_levels'], render_authorized=True,
        )
    except automated_run.IdempotencyConflict:
        raise
    except VideoRun.DoesNotExist as exc:
        raise Http404 from exc
    except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError, VideoRunPhase.DoesNotExist):
        return error('tracks_unavailable', 'Track controls or revision could not be validated.', 409)
    return Response({'data': run_status(project_id, run.pk)}, status=202)


@endpoint(['GET', 'POST'])
def run_decision(request, project_id, run_id):
    get_object_or_404(VideoRun, pk=run_id, project_id=project_id)
    if request.method == 'GET':
        try:
            details = automated_run.get_run_decision_details(project_id, run_id)
        except (ValueError, VideoRunPhase.DoesNotExist):
            return error('decision_unavailable', 'Decision details are unavailable.', 409)
        return Response({'data': details})
    payload = data(request, ('revision', 'answer'), ('revision', 'answer'))
    revision = payload['revision']
    if type(revision) is not int or not 0 <= revision <= 9223372036854775807:
        raise ValidationError({'revision': ['Invalid revision.']})
    try:
        success = automated_run.resolve_run_decision(project_id, run_id, revision, payload['answer'])
    except (automated_run.AutoRunError, ValueError, VideoRunPhase.DoesNotExist):
        return error('decision_unavailable', 'The decision could not be validated.', 409)
    if not success:
        return error('state_conflict', 'The run changed or this action is unavailable.', 409)
    return Response({'data': run_status(project_id, run_id)})


@endpoint(['POST'])
def run_action(request, project_id, run_id, action):
    get_object_or_404(VideoRun, pk=run_id, project_id=project_id)
    if action not in ('cancel', 'retry'):
        raise Http404
    payload = data(request, ('revision',), ('revision',))
    revision = payload['revision']
    if type(revision) is not int or not 0 <= revision <= 9223372036854775807:
        raise ValidationError({'revision': ['Invalid revision.']})
    try:
        service = automated_run.cancel_automated_run if action == 'cancel' else automated_run.retry_automated_run
        success = service(project_id, run_id, revision)
    except (automated_run.AutoRunError, ValueError, VideoRunPhase.DoesNotExist):
        return error('action_unavailable', 'The run action could not be validated.', 409)
    if not success:
        return error('state_conflict', 'The run changed or this action is unavailable.', 409)
    return Response({'data': run_status(project_id, run_id)})
