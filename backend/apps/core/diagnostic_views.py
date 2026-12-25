"""Restricted, bounded presentation of the diagnostic service's validated DTOs."""
from functools import wraps
from io import BytesIO
import json
from urllib.parse import urlencode
from zipfile import ZIP_DEFLATED, ZipFile

from django.core.serializers.json import DjangoJSONEncoder
from django.http import Http404, HttpResponse, HttpResponseForbidden, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils.cache import patch_cache_control
from django.views.decorators.csrf import csrf_exempt, csrf_protect

from apps.video_editor.models import VideoRun, VideoRunPhase

from .diagnostic_forms import DiagnosticFilterForm, OffsetForm
from .diagnostics import read_events

PAGE_SIZE = 50
EXPORT_LIMIT = 100
PHASE_LIMIT = 100
EXPORT_MAX_BYTES = 1024 * 1024
PHASE_NAMES = frozenset({'import', 'sources', 'preflight', 'analysis', 'draft', 'render', 'track_revision'})


def protected(view):
    # Exempt the outer callback from the global CSRF middleware, then run the
    # normal CSRF check inside our response-header/authentication wrapper.
    @csrf_exempt
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        user = request.user
        if not user.is_authenticated:
            response = HttpResponseRedirect(reverse('admin:login'))
        elif not user.is_active or not user.is_superuser:
            response = HttpResponseForbidden('Access denied.')
        else:
            try:
                response = csrf_protect(view)(request, *args, **kwargs)
            except Http404:
                response = HttpResponse('Not found.', status=404)
            except Exception:
                # Do not let an error page expose diagnostic data or miss
                # the response protections applied below.
                response = HttpResponse('Diagnostics unavailable.', status=500)
        patch_cache_control(response, no_store=True, no_cache=True, must_revalidate=True, private=True)
        response['X-Content-Type-Options'] = 'nosniff'
        return response
    return wrapper


def _read(**kwargs):
    try:
        result = read_events(**kwargs)
    except ValueError:
        return {'events': [], 'next_offset': None, 'truncated': False, 'unavailable': True}
    if result['unavailable']:
        return {'events': [], 'next_offset': None,
                'truncated': result['truncated'], 'unavailable': True}
    return result


def _paging(result, offset, filters=None):
    def url(value):
        return '?' + urlencode({**(filters or {}), 'offset': value})
    return {
        'previous': url(max(0, offset - PAGE_SIZE)) if offset else None,
        'next': url(result['next_offset']) if result['next_offset'] is not None else None,
    }


def _run_metadata(run_id):
    record = VideoRun.objects.filter(pk=run_id).values(
        'id', 'project_id', 'status', 'revision', 'created_at', 'started_at', 'completed_at',
    ).first()
    if record is None:
        raise Http404
    record['id'] = str(record['id'])
    record['project_id'] = str(record['project_id'])
    if record['status'] not in dict(VideoRun.STATUS_CHOICES):
        record['status'] = 'unknown'
    phases = list(VideoRunPhase.objects.filter(run_id=run_id).order_by('position', 'id').values(
        'id', 'name', 'status', 'revision', 'started_at', 'completed_at',
    )[:PHASE_LIMIT + 1])
    truncated = len(phases) > PHASE_LIMIT
    phases = phases[:PHASE_LIMIT]
    for phase in phases:
        if phase['name'] not in PHASE_NAMES:
            phase['name'] = 'unknown'
        if phase['status'] not in dict(VideoRunPhase.STATUS_CHOICES):
            phase['status'] = 'unknown'
    return record, phases, truncated


def _run_events(record, *, limit, offset=0):
    result = _read(limit=limit, offset=offset, run_id=record['id'])
    # A conflicting project ID must never be shown in a run's timeline.
    result['events'] = [
        event for event in result['events']
        if event.get('run_id') == record['id']
        and (event.get('project_id') is None or event['project_id'] == record['project_id'])
    ]
    return result


@protected
def system(request):
    if request.method != 'GET':
        return HttpResponse(status=405, headers={'Allow': 'GET'})
    form = DiagnosticFilterForm(request.GET)
    result = None
    paging = {}
    if form.is_valid():
        data = form.cleaned_data
        offset = data.pop('offset') or 0
        filters = {key: value for key, value in data.items() if value is not None and value != ''}
        result = _read(limit=PAGE_SIZE, offset=offset, **filters)
        query = {key: value.isoformat() if hasattr(value, 'isoformat') else value
                 for key, value in filters.items()}
        paging = _paging(result, offset, query)
    return render(request, 'core/diagnostics_system.html', {
        'form': form, 'result': result, 'paging': paging,
    }, status=200 if form.is_valid() else 400)


@protected
def run(request, run_id):
    if request.method != 'GET':
        return HttpResponse(status=405, headers={'Allow': 'GET'})
    record, phases, phases_truncated = _run_metadata(run_id)
    form = OffsetForm(request.GET)
    result = None
    paging = {}
    if form.is_valid():
        offset = form.cleaned_data['offset'] or 0
        result = _run_events(record, limit=PAGE_SIZE, offset=offset)
        paging = _paging(result, offset)
    return render(request, 'core/diagnostics_run.html', {
        'run': record, 'phases': phases, 'phases_truncated': phases_truncated,
        'result': result, 'paging': paging, 'form': form,
    }, status=200 if form.is_valid() else 400)


@protected
def export(request, run_id):
    if request.method != 'POST':
        return HttpResponse(status=405, headers={'Allow': 'POST'})
    record, phases, phases_truncated = _run_metadata(run_id)
    result = _run_events(record, limit=EXPORT_LIMIT)
    # Frames are safe for presentation but contain source paths, excluded from ZIP.
    events = []
    for event in result['events']:
        event = dict(event)
        if 'exception' in event:
            event['exception'] = {'class': event['exception']['class']}
        events.append(event)
    payload = {
        'run': record, 'phases': phases, 'phases_truncated': phases_truncated,
        'events': events, 'events_unavailable': result['unavailable'],
        'events_truncated': result['truncated'] or result['next_offset'] is not None,
        'note': 'Retained bounded snapshot; older events may have expired or rotated.',
    }
    data = json.dumps(payload, cls=DjangoJSONEncoder, ensure_ascii=True, indent=2).encode('ascii')
    if len(data) > EXPORT_MAX_BYTES:
        return HttpResponse('Export exceeds the safe size limit.', status=503)
    buffer = BytesIO()
    with ZipFile(buffer, 'w', compression=ZIP_DEFLATED) as archive:
        archive.writestr('diagnostics.json', data)
    if buffer.tell() > EXPORT_MAX_BYTES:
        return HttpResponse('Export exceeds the safe size limit.', status=503)
    response = HttpResponse(buffer.getvalue(), content_type='application/zip')
    response['Content-Disposition'] = 'attachment; filename="diagnostics.zip"'
    return response
