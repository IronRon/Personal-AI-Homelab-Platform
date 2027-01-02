"""Explicit-Create-only workflow, isolated from the detailed editor.

Each phase has a separate job. Decisions release the worker. Source seconds
never become edited-output timestamps. Prepared evidence is run-owned; no
project transcript, draft, clip, pairing or previous export is replaced.
"""
import base64
import hashlib
import json
import math
import os
import re
import shutil
from contextlib import ExitStack, contextmanager
from decimal import Decimal
from pathlib import Path, PureWindowsPath

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection, transaction
from django.db.models import F
from django.utils import timezone

from apps.assistant.services.ollama import OllamaService
from apps.video_editor.models import (
    MediaAsset, VideoCreatePreparation, VideoJob, VideoProject, VideoRun, VideoRunPhase,
)
from . import create_preparation, jobs
from .audio_analysis import analyze_recording
from .drafting import (
    CHUNK_SECONDS, MAX_CONTEXT_BYTES, MAX_DRAFT_CHUNKS, MAX_EVIDENCE_ITEMS,
    MAX_RESPONSE_BYTES, MAX_SOURCE_DURATION_SECONDS, MAX_SUGGESTIONS,
    MAX_VISION_FRAME_BYTES, SYSTEM_PROMPT, DraftAutoApprovalError, _auto_fence, _auto_snapshot,
    validate_model_capabilities,
)
from .frames import extract_source_frame
from .media import SUPPORTED_VIDEO_EXTENSIONS, inbox_path, probe_media, resolve_asset_path, storage_root
from .pairing import decide_facecam_pair, decide_gameplay_chronology, suggest_filename_role
from .process_runner import ProcessCancelled, ProcessShutdownUnconfirmed, check_cancelled
from .run_render import (
    RunClip, RunRenderSnapshot, RunSource, render_video_run, run_output_path,
)
from .transcription import transcribe_recording
from .workflow import lock_project

PHASES = ('import', 'sources', 'preflight', 'analysis', 'draft', 'render')
MAX_SOURCES = 48
MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
MAX_PLAN_BYTES = 48 * 1024
MAX_TOTAL_IMAGE_BYTES = 96 * 1024 * 1024
MAX_DECISION_ITEMS = 50
MAX_DECISION_BYTES = 64 * 1024
MILLISECOND = Decimal('.001')


class AutoRunError(ValueError):
    """Only application-authored, safe messages may use this exception."""


class CreateRecoveryRequired(AutoRunError, jobs.QueueConflict):
    """This key must not be retried automatically or reassigned."""


class CreateOutcomeUnknown(jobs.QueueConflict):
    """No conclusion about the original request's outcome is justified."""


class CreatePreparationInProgress(jobs.QueueConflict):
    """The owning preparation request is still active in this process."""


class IdempotencyConflict(AutoRunError, jobs.QueueConflict):
    """The project/key identifies a different operation or payload."""


class ModelValidationError(AutoRunError):
    """Application-authored error with a proven, allowlisted classification."""

    def __init__(self, message, category):
        super().__init__(message)
        self.category = category


@contextmanager
def _model_plan_validation():
    try:
        yield
    except AutoRunError as exc:
        raise ModelValidationError(str(exc), 'plan_validation') from exc


def _require(value, message):
    if not value:
        raise AutoRunError(message)


def _json(value, limit=MAX_ARTIFACT_BYTES):
    data = json.dumps(value, allow_nan=False, ensure_ascii=False, separators=(',', ':')).encode()
    _require(len(data) <= limit, 'Prepared evidence or plan exceeds its payload limit; nothing was truncated.')
    return data


def _content_sha256(path, cancel_check=None):
    _outside_transaction()
    digest = hashlib.sha256()
    with path.open('rb') as source:
        for data in iter(lambda: source.read(1024 * 1024), b''):
            check_cancelled(cancel_check)
            digest.update(data)
    return digest.hexdigest()


def _outside_transaction():
    # Django TestCase wraps fixtures; production request/project transactions
    # must never encompass recording or artifact validation.
    _require(not any(not getattr(block, '_from_testcase', False) for block in connection.atomic_blocks),
             'Media preparation and validation must execute outside a database transaction.')


def _number(value, lower, upper):
    _require(type(value) in (int, float, str, Decimal), 'Invalid numeric source time.')
    try:
        result = Decimal(str(value))
        valid = result.is_finite() and lower <= result <= upper and result == result.quantize(MILLISECOND)
    except ArithmeticError:
        valid = False
    _require(valid, 'Source time exceeds its range or millisecond precision.')
    return result


def validate_audio_levels(levels=None):
    """Canonical linear amplitude gains, not dB; renderer range is 0..4."""
    levels = {'gameplay': '1', 'camera': '0.501187'} if levels is None else levels
    _require(isinstance(levels, dict) and set(levels) == {'gameplay', 'camera'},
             'Supply gameplay and camera linear audio gains.')
    result = {}
    for key in ('gameplay', 'camera'):
        _require(type(levels[key]) in (str, int, float, Decimal), 'Invalid audio gain.')
        try:
            gain = Decimal(str(levels[key]))
            valid = gain.is_finite() and 0 <= gain <= 4 and gain == gain.quantize(Decimal('.000001'))
        except (ArithmeticError, ValueError):
            valid = False
        _require(valid, 'Audio gains must be finite linear amplitudes from zero to four, with at most six decimal places.')
        result[key] = format(gain.normalize(), 'f')
    return result


def create_automated_run(project_id, filenames, *, idempotency_key, create_authorized=False,
                         roles=None, target_duration_seconds=None, audio_levels=None):
    """Create authorizes this run's approval+FFmpeg export, never future runs.

    filenames are inbox basenames; ambiguous roles pause before copying. The
    idempotency key is project-scoped and must identify the exact same request.
    """
    _require(create_authorized is True, 'Create must explicitly authorize automatic approval and rendering for this run.')
    _require(isinstance(idempotency_key, str) and 1 <= len(idempotency_key) <= 128,
             'A bounded Create idempotency key is required.')
    _require(isinstance(filenames, (list, tuple)) and 1 <= len(filenames) <= MAX_SOURCES,
             'Select between one and 48 recordings.')
    _require(all(isinstance(name, str) and 1 <= len(name) <= 255 and name not in ('.', '..')
                 and not PureWindowsPath(name).drive
                 and not any(c in name for c in ('/', '\\', '\0')) for name in filenames),
             'Select inbox filenames, not paths.')
    _require(len(set(filenames)) == len(filenames), 'A recording was selected more than once.')
    _require(target_duration_seconds is None or (
        type(target_duration_seconds) is int and 1 <= target_duration_seconds <= MAX_SOURCE_DURATION_SECONDS
    ), 'Target duration must be between one second and four hours.')
    roles = {} if roles is None else roles
    _require(isinstance(roles, dict) and set(roles) <= set(filenames) and all(
        role in (MediaAsset.GAMEPLAY, MediaAsset.FACECAM, MediaAsset.OTHER) for role in roles.values()
    ), 'Invalid recording roles.')
    levels = validate_audio_levels(audio_levels)
    caller_inputs = {'filenames': list(filenames), 'roles': roles,
                     'target_seconds': target_duration_seconds, 'audio_levels': levels}
    _outside_transaction()
    existing = _existing_create(project_id, idempotency_key, caller_inputs)
    if existing is not None:
        return existing
    if not VideoProject.objects.filter(pk=project_id).exists():
        raise VideoProject.DoesNotExist
    if connection.vendor != 'sqlite':
        raise AutoRunError('Guided Create preparation requires the supported SQLite write fence.')
    claimed = False
    try:
        fallbacks = {}
        for name in filenames:
            candidates = list(MediaAsset.objects.filter(
                project_id=project_id, original_filename=name,
            )[:2])
            if len(candidates) == 1:
                asset = candidates[0]
                try:
                    fallbacks[name] = (resolve_asset_path(asset), asset.sha256)
                except RuntimeError:
                    # The inbox may still provide an independently selected source.
                    pass
        observations = create_preparation.capture_sources(filenames, fallbacks)
        with create_preparation.claim_lock(project_id, idempotency_key) as (lock_path, descriptor, identity), \
             ExitStack() as active:
            with transaction.atomic():
                _auto_fence(project_id)
                existing = _existing_create(project_id, idempotency_key, caller_inputs)
                if existing is not None:
                    return existing
                project = VideoProject.objects.get(pk=project_id)
                target = project.target_duration_seconds if target_duration_seconds is None else target_duration_seconds
                _require(type(target) is int and 1 <= target <= MAX_SOURCE_DURATION_SECONDS,
                         'Target duration must be between one second and four hours.')
                request = {'filenames': list(filenames), 'roles': roles, 'target_seconds': target,
                           'model': settings.OLLAMA_MODEL, 'audio_levels': levels,
                           'caller_inputs': caller_inputs}
                _require(isinstance(request['model'], str) and 1 <= len(request['model']) <= 255,
                         'Configure a valid local Ollama model.')
                preparation = VideoCreatePreparation.objects.create(
                    project=project, idempotency_key=idempotency_key, caller_inputs=caller_inputs,
                    request=request, lock_device=str(identity.st_dev), lock_inode=str(identity.st_ino),
                    baseline_sha256=_guided_snapshot(project_id),
                )
            claimed = True
            active.enter_context(create_preparation.track_active(preparation.pk, identity))
            may_have_enqueued = False
            try:
                sources = create_preparation.prepare_sources(project_id, preparation.pk, filenames, observations)
                create_preparation.verify_prepared(project_id, preparation.pk, filenames, observations, sources)
                create_preparation.verify_lock(lock_path, descriptor, identity)
                with transaction.atomic():
                    _auto_fence(project_id)
                    current = VideoCreatePreparation.objects.select_for_update().get(pk=preparation.pk)
                    _require(current.status == VideoCreatePreparation.PREPARING and
                             current.lock_device == str(identity.st_dev) and
                             current.lock_inode == str(identity.st_ino) and
                             current.run_id is None and current.request == request and
                             current.caller_inputs == caller_inputs,
                             'Preparation ownership changed; operator inspection is required.')
                    _require(_guided_snapshot(project_id) == current.baseline_sha256,
                             'The project changed during preparation; no run was queued. '
                             'This key requires operator inspection.')
                    _require(settings.OLLAMA_MODEL == request['model'],
                             'The model configuration changed during preparation; no run was queued.')
                    _require(not VideoRun.objects.filter(
                        project_id=project_id, idempotency_key=idempotency_key,
                    ).exists(), 'This Create key was used while preparation was running.')
                    request = {**request, 'preparation_id': str(preparation.pk), 'prepared_sources': sources}
                    lock_project(project_id)
                    may_have_enqueued = True
                    run = VideoRun.objects.create(
                        project_id=project_id, idempotency_key=idempotency_key, request=request,
                        auto_authorized=True, audio_levels=levels,
                    )
                    for position, name in enumerate(PHASES):
                        VideoRunPhase.objects.create(run=run, name=name, position=position)
                    current.manifest = {'version': 1, 'request': request}
                    current.run = run
                    current.status = VideoCreatePreparation.COMMITTED
                    current.save(update_fields=['manifest', 'run', 'status'])
                    jobs.diagnostic_event('run.queued', project_id=project_id, run_id=run.pk)
                    _queue(run, run.phases.get(name='import'))
                    return run
            except BaseException as exc:
                # Never remove attempt-owned files or automatically retry an uncertain claim.
                with transaction.atomic():
                    _auto_fence(project_id)
                    key_in_use = VideoRun.objects.filter(
                        project_id=project_id, idempotency_key=idempotency_key,
                    ).exists()
                    updated = VideoCreatePreparation.objects.filter(
                        pk=preparation.pk, status=VideoCreatePreparation.PREPARING, run__isnull=True,
                        lock_device=str(identity.st_dev), lock_inode=str(identity.st_ino),
                    ).update(status=(VideoCreatePreparation.NEEDS_ATTENTION
                                     if may_have_enqueued or key_in_use else VideoCreatePreparation.FAILED))
                if (updated and not may_have_enqueued and not key_in_use
                        and isinstance(exc, (AutoRunError, DraftAutoApprovalError,
                                             create_preparation.PreparationError, OSError))):
                    raise CreateRecoveryRequired(
                        'recovery_required: preparation failed before enqueue; operator inspection is required.'
                    ) from exc
                if (updated and (may_have_enqueued or key_in_use)
                        and isinstance(exc, (AutoRunError, DraftAutoApprovalError,
                                             create_preparation.PreparationError, OSError))):
                    raise CreateOutcomeUnknown(
                        'This Create outcome is unknown. Operator inspection is required; do not start a new key.'
                    ) from exc
                raise
    except create_preparation.PreparationBusy as exc:
        existing = _existing_create(project_id, idempotency_key, caller_inputs)
        if existing is not None:
            return existing
        raise CreateOutcomeUnknown('The Create outcome is unknown; operator inspection may be required.') from exc
    except (create_preparation.PreparationError, OSError) as exc:
        if not claimed:
            existing = _existing_create(project_id, idempotency_key, caller_inputs)
            if existing is not None:
                return existing
        raise AutoRunError(
            'Source preparation failed; this key may require operator inspection. No files were overwritten.'
        ) from exc
    except DraftAutoApprovalError as exc:
        raise AutoRunError('Project evidence exceeds the safe Create snapshot limit.') from exc


def _existing_create(project_id, key, caller_inputs):
    def matched(existing):
        if isinstance(existing.request, dict) and existing.request.get('kind') == 'track_revision':
            raise IdempotencyConflict('This key is already reserved for a track revision.')
        previous = existing.request.get('caller_inputs') if isinstance(existing.request, dict) else None
        _require(isinstance(previous, dict),
                 'This legacy Create key has ambiguous input origins; inspect its existing run.')
        if (json.dumps(previous, sort_keys=True) != json.dumps(caller_inputs, sort_keys=True)
                or not existing.auto_authorized):
            raise IdempotencyConflict('This Create key was already used with different inputs.')
        return existing

    existing = VideoRun.objects.filter(project_id=project_id, idempotency_key=key).first()
    if existing:
        return matched(existing)
    preparation = VideoCreatePreparation.objects.filter(project_id=project_id, idempotency_key=key).first()
    if preparation:
        if json.dumps(preparation.caller_inputs, sort_keys=True) != json.dumps(caller_inputs, sort_keys=True):
            raise IdempotencyConflict('This Create key was already used with different inputs.')
        if preparation.status == VideoCreatePreparation.PREPARING:
            if create_preparation.is_locally_active(preparation):
                raise CreatePreparationInProgress('This Create is in progress; retry the same key shortly.')
            raise CreateOutcomeUnknown(
                'This Create outcome is unknown. Operator inspection may be required; do not start a new key.'
            )
        if preparation.status == VideoCreatePreparation.FAILED:
            raise CreateRecoveryRequired(
                'recovery_required: this Create cannot be retried automatically. '
                'An operator must inspect its reservation and retained files.'
            )
        if preparation.status == VideoCreatePreparation.COMMITTED:
            # A commit may have landed between the first run lookup and the
            # reservation lookup. Never misclassify that successful replay.
            existing = VideoRun.objects.filter(project_id=project_id, idempotency_key=key).first()
            if existing is not None and preparation.run_id == existing.pk:
                return matched(existing)
        raise CreateOutcomeUnknown(
            'This Create outcome is unknown. Operator inspection is required; do not start a new key.'
        )
    return None


def _guided_snapshot(project_id, exclude_asset_ids=()):
    return _auto_snapshot(project_id, exclude_asset_ids=exclude_asset_ids,
                          ignore_project_revision=True).hex()


def _imported_asset_hash(asset):
    row = MediaAsset.objects.filter(pk=asset.pk, project_id=asset.project_id).values().get()
    encoded = json.dumps(row, cls=DjangoJSONEncoder, sort_keys=True,
                         separators=(',', ':'), allow_nan=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _guided_preparation(run):
    if run.request.get('kind') == 'track_revision':
        source = VideoRun.objects.get(pk=run.request['source_run_id'], project_id=run.project_id)
        return _guided_preparation(source)
    preparation = VideoCreatePreparation.objects.filter(
        project_id=run.project_id, run_id=run.pk, status=VideoCreatePreparation.COMMITTED,
    ).first()
    _require(preparation is not None and isinstance(preparation.manifest, dict)
             and set(preparation.manifest) == {'version', 'request'}
             and type(preparation.manifest['version']) is int and preparation.manifest['version'] == 1
             and preparation.manifest['request'] == run.request
             and run.auto_authorized and str(preparation.pk) == run.request.get('preparation_id')
             and run.audio_levels == run.request.get('audio_levels'),
             'This run has no valid enqueue-time consent manifest; create a new run.')
    sources = run.request.get('prepared_sources')
    names = run.request.get('filenames')
    _require(isinstance(names, list) and isinstance(sources, list) and
             1 <= len(sources) == len(names) <= MAX_SOURCES
             and all(isinstance(name, str) and 1 <= len(name) <= 255 and name not in ('.', '..')
                     and not PureWindowsPath(name).drive
                     and not any(char in name for char in ('/', '\\', '\0')) for name in names)
             and len(set(names)) == len(names),
             'The prepared source manifest is invalid.')
    for index, (name, entry) in enumerate(zip(names, sources)):
        _require(isinstance(entry, dict) and set(entry) == {'filename', 'stage', 'size', 'sha256'}
                 and entry['filename'] == name and isinstance(name, str)
                 and entry['stage'] == f'{index:02d}{Path(name).suffix.lower()}'
                 and Path(name).suffix.lower() in SUPPORTED_VIDEO_EXTENSIONS
                 and type(entry['size']) is int and entry['size'] > 0
                 and isinstance(entry['sha256'], str) and
                 re.fullmatch('[0-9a-f]{64}', entry['sha256']),
                 'The prepared source manifest is invalid.')
    ids = preparation.imported_asset_ids
    hashes = preparation.imported_asset_hashes
    _require(isinstance(ids, list) and len(ids) <= len(sources)
             and all(type(value) is int and value > 0 for value in ids)
             and len(ids) == len(set(ids)), 'The imported source ownership record is invalid.')
    _require(isinstance(hashes, dict) and set(hashes) == {str(value) for value in ids}
             and all(isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value)
                     for value in hashes.values()), 'The imported source metadata record is invalid.')
    owned = list(MediaAsset.objects.filter(project_id=run.project_id, pk__in=ids))
    _require(len(owned) == len(ids) and all(any(
        asset.original_filename == item['filename'] and asset.sha256 == item['sha256']
        for item in sources
    ) and _imported_asset_hash(asset) == hashes[str(asset.pk)] for asset in owned),
             'An imported source no longer matches this preparation.')
    _require(_guided_snapshot(run.project_id, ids) == preparation.baseline_sha256,
             'Project evidence or edits changed after Create; no result was applied.')
    return preparation


def _validate_prepared_sources(run, cancel_check=None):
    _outside_transaction()
    with transaction.atomic():
        _auto_fence(run.project_id)
        preparation = _guided_preparation(run)
    for entry in preparation.manifest['request']['prepared_sources']:
        check_cancelled(cancel_check)
        try:
            path = create_preparation.prepared_path(preparation.project_id, preparation.pk, entry)
            _require(path.stat().st_size == entry['size'] and _content_sha256(path, cancel_check) == entry['sha256'],
                     'A prepared source changed or is unavailable; create a new run.')
        except (create_preparation.PreparationError, OSError) as exc:
            raise AutoRunError('A prepared source changed or is unavailable; create a new run.') from exc
    return preparation


def _queue(run, phase, *, retry_validation=False):
    _require(run.auto_authorized, 'This run has no explicit Create authorization.')
    job = VideoJob.objects.create(
        project_id=run.project_id, phase=phase,
        job_type=VideoJob.RENDER if phase.name == 'render' and not retry_validation else VideoJob.AUTO_RUN,
        auto_approve=True, include_vision=True, progress=None,
        requires_retry_validation=retry_validation,
    )
    jobs.diagnostic_event('phase.queued', project_id=run.project_id, run_id=run.pk,
                          phase_id=phase.pk, fields={'phase': phase.name})
    jobs.diagnostic_event('job.queued', project_id=run.project_id, run_id=run.pk,
                          phase_id=phase.pk, job_id=job.pk)
    return job


def _text(value, limit=500):
    return value.encode('utf-8', errors='replace')[:limit].decode('utf-8', errors='ignore') if isinstance(value, str) else ''


def _texts(value):
    return [_text(item) for item in value[:32] if isinstance(item, str)] if isinstance(value, list) else []


def _timestamp(value):
    return value.isoformat() if value is not None else None


def _progress(value):
    return value if type(value) is int and 0 <= value <= 100 else None


def _decision_summary(decision):
    decision = decision if isinstance(decision, dict) else {}
    kind = decision.get('kind')
    messages = {
        'roles': 'Confirm the recording roles.',
        'sources': 'Confirm source chronology and pairing.',
        'retry': 'Retry queues background validation before any results are reused.',
        'recovery_blocked': 'Recovery is blocked; correct the source or storage problem and create a new run.',
    }
    if not isinstance(kind, str) or kind not in messages or 'answer' in decision:
        return None
    phase_id = decision.get('phase_id')
    dto = {
        'kind': kind, 'message': messages[kind],
        'phase_id': phase_id if type(phase_id) is int and phase_id > 0 else None,
        'retryable': kind == 'retry', 'interrupted': decision.get('interrupted') is True,
        'cancel_was_requested': decision.get('cancel_was_requested') is True,
    }
    return dto


def _decision_roles(run, dto):
    names = run.request.get('filenames')
    _require(isinstance(names, list) and 1 <= len(names) <= MAX_SOURCES and all(
        isinstance(name, str) and 1 <= len(name) <= 255 and name not in ('.', '..')
        and not any(char in name for char in ('/', '\\', '\0')) for name in names
    ) and len(set(names)) == len(names), 'The saved recording selections are invalid.')
    selected = run.request.get('roles', {})
    _require(isinstance(selected, dict) and set(selected) <= set(names) and all(
        role in (MediaAsset.GAMEPLAY, MediaAsset.FACECAM, MediaAsset.OTHER) for role in selected.values()
    ), 'The saved recording roles are invalid.')
    dto['filenames'] = list(names)  # Exact basenames: role answers use these as keys.
    reasons = {
        'both': 'Filename contains both gameplay and camera markers; choose its role.',
        'neither': 'Filename does not establish a recording role; choose its role.',
        'gameplay': 'Filename suggests gameplay, not verified recording content.',
        'camera': 'Filename suggests a camera, not verified recording content.',
    }
    for index, name in enumerate(names):
        hint = suggest_filename_role(name)
        role = selected.get(name) or hint.role
        dto['roles'].append({
            'selection_index': index, 'proposed_role': role,
            'requires_confirmation': role is None,
            'confidence': 'user_selected' if name in selected else 'filename_hint' if role else 'uncertain',
            'reason': 'Role was explicitly selected for Create.' if name in selected else reasons[hint.reason],
        })


def _decision_source_metadata(asset):
    timestamp = asset.recording_created_at
    valid_time = timestamp is not None and 1970 <= timestamp.year <= 2100 and timezone.is_aware(timestamp)
    duration = asset.duration_seconds
    valid_duration = isinstance(duration, (Decimal, int)) and not isinstance(duration, bool)
    if valid_duration:
        duration = Decimal(duration)
        valid_duration = duration.is_finite() and 0 < duration <= Decimal('999999999.999') and duration.as_tuple().exponent >= -3
    name = asset.original_filename.replace('\\', '/').rsplit('/', 1)[-1]
    display = _text(name, 255)
    return {
        'asset_id': asset.pk, 'filename': display, 'filename_truncated': display != name,
        'role': asset.role, 'embedded_timestamp': timestamp.isoformat() if valid_time else None,
        'duration_seconds': str(duration) if valid_duration else None,
    }


def _decision_sources(run, dto):
    # Compare cached DB metadata only. Never copy raw proposal/evidence dictionaries
    # into the DTO: cached free text can contain paths, provider text or secrets.
    _validate_inputs_metadata(run)
    assets = _assets(run)
    _require(all(asset.role in (MediaAsset.GAMEPLAY, MediaAsset.FACECAM, MediaAsset.OTHER)
                 for asset in assets), 'The saved recording roles are invalid.')
    proposal = run.decision.get('proposal')
    _validate_source_answer(run, proposal)
    games = [asset for asset in assets if asset.role == MediaAsset.GAMEPLAY]
    cameras = [asset for asset in assets if asset.role == MediaAsset.FACECAM]
    dto['sources'] = [_decision_source_metadata(asset) for asset in assets]
    metadata = {item['asset_id']: item for item in dto['sources']}
    chronology = decide_gameplay_chronology(games)
    dto['chronology'] = {
        'proposed_order': list(proposal['order']),
        'candidate_order': [asset.pk for asset in chronology.assets],
        'requires_confirmation': chronology.requires_confirmation,
        'confidence': 'uncertain' if chronology.requires_confirmation else 'metadata_hint',
        'reason': _text(chronology.reason),
        'candidates': [
            {'asset_id': asset.pk, 'reason': (
                'Missing or invalid embedded timestamp.' if metadata[asset.pk]['embedded_timestamp'] is None else
                'Missing or invalid duration.' if metadata[asset.pk]['duration_seconds'] is None else
                'Embedded timestamp and duration are available; metadata is not proof.'
            )} for asset in games
        ],
    }
    proposed = {pair['gameplay_asset_id']: pair for pair in proposal['pairs']}
    selected_ids = [pair['facecam_asset_id'] for pair in proposal['pairs'] if pair['facecam_asset_id'] is not None]
    candidate_rows = []
    for game in games:
        pair = proposed[game.pk]
        decision = decide_facecam_pair(game, cameras)
        shared = pair['facecam_asset_id'] is not None and selected_ids.count(pair['facecam_asset_id']) > 1
        changed = pair['facecam_asset_id'] != (decision.camera.pk if decision.camera else None)
        reasons = [decision.reason] if cameras else ['No camera recording was captured by this run; gameplay is unpaired.']
        if shared:
            reasons.append('The same camera is proposed for multiple gameplay sources; explicitly confirm or change each pairing.')
        if changed:
            reasons.append('The saved proposal differs from the current metadata hint; explicitly confirm or change it.')
        dto['pairs'].append({
            'gameplay_asset_id': game.pk, 'facecam_asset_id': pair['facecam_asset_id'],
            'offset_ms': pair['offset_ms'], 'confidence': 'low' if shared or changed else decision.confidence,
            'requires_confirmation': (bool(cameras) and decision.requires_confirmation) or shared or changed,
            'reasons': [_text(reason) for reason in reasons],
        })
        # Round-robin limits evidence globally, not separately per gameplay source.
        # Prefer the saved proposal, but show at least one candidate for every game
        # before filling the remaining budget. All alternatives stay selectable.
        ordered = sorted(decision.evidence, key=lambda evidence: evidence.camera.pk != pair['facecam_asset_id'])
        candidate_rows.append([
            {'gameplay_asset_id': game.pk, 'facecam_asset_id': evidence.camera.pk,
             'overlap_seconds': str(evidence.overlap_seconds) if evidence.overlap_seconds is not None else None,
             'offset_ms': evidence.sync_offset_ms, 'reason': _text(evidence.reason)}
            for evidence in ordered
        ])
    for index in range(len(cameras)):
        for rows in candidate_rows:
            if len(dto['pairing_evidence']) < MAX_DECISION_ITEMS:
                dto['pairing_evidence'].append(rows[index])
    dto['pairing_evidence_omitted'] = sum(map(len, candidate_rows)) - len(dto['pairing_evidence'])
    dto['answer_options'].update(
        gameplay_asset_ids=[asset.pk for asset in games],
        facecam_asset_ids=[asset.pk for asset in cameras],
        allow_unpaired=True, allow_reorder=True, require_all_gameplay_once=True,
        shared_camera_requires_explicit_confirmation=True,
        offset_ms_min=-43_200_000, offset_ms_max=43_200_000, unpaired_offset_ms=0,
    )


def get_run_decision_details(project_id, run_id):
    """DB-only, <=64 KiB decision form DTO, or None unless awaiting a decision.

    Every collection is <=50 items; candidate evidence is globally capped at 50
    with an explicit omission count. Metadata/timing for evidence IDs is in
    sources. No snapshot, media path, hash or persisted free text is returned.

    Resolve roles with {filenames[selection_index]: role}; resolve sources with
    {'order': chronology_order, 'pairs': [{'gameplay_asset_id': ...,
      'facecam_asset_id': ... or None, 'offset_ms': ...}, ...]}.
    Pass revision to resolve_run_decision (or retry/cancel APIs); never submit
    the entire display DTO. Foreign/missing runs raise VideoRun.DoesNotExist.
    """
    run = VideoRun.objects.get(pk=run_id, project_id=project_id)
    if run.status != VideoRun.AWAITING_DECISION or not run.auto_authorized:
        return None
    summary = _decision_summary(run.decision)
    if summary is None:
        return None
    kind = summary['kind']
    dto = {
        'run_id': str(run.pk), 'revision': run.revision, 'kind': kind, 'prompt': summary['message'],
        'filenames': [], 'roles': [], 'sources': [], 'pairs': [], 'pairing_evidence': [],
        'pairing_evidence_omitted': 0, 'chronology': None,
        'warnings': [
            'Filename and embedded metadata hints never prove recording role, chronology, pairing or synchronization.',
            'Offsets use source time in milliseconds: positive means the camera starts later; an unpaired camera requires zero.',
        ],
        'answer_options': {
            'actions': ['resolve', 'cancel'] if kind in ('roles', 'sources') else
                       ['retry', 'cancel'] if kind == 'retry' else ['cancel', 'create_new'],
            'role_values': [MediaAsset.GAMEPLAY, MediaAsset.FACECAM, MediaAsset.OTHER] if kind == 'roles' else [],
            'gameplay_asset_ids': [], 'facecam_asset_ids': [], 'allow_unpaired': False,
            'allow_reorder': False, 'require_all_gameplay_once': False,
            'shared_camera_requires_explicit_confirmation': False,
            'offset_ms_min': None, 'offset_ms_max': None, 'unpaired_offset_ms': None,
        },
    }
    if kind == 'roles':
        _decision_roles(run, dto)
    elif kind == 'sources':
        _decision_sources(run, dto)
    _json(dto, MAX_DECISION_BYTES)
    # A concurrent answer/cancel must not publish stale details as current.
    if not VideoRun.objects.filter(
        pk=run.pk, project_id=project_id, revision=run.revision, status=VideoRun.AWAITING_DECISION,
    ).exists():
        return None
    return dto


def get_automated_run_status(project_id, run_id):
    """DB-only allowlist. Eligibility uses saved metadata, NOT current file integrity."""
    run = VideoRun.objects.only(
        'id', 'project', 'status', 'revision', 'progress', 'warnings', 'safe_error',
        'decision', 'auto_authorized', 'created_at', 'started_at', 'completed_at',
    ).get(pk=run_id, project_id=project_id)
    phases = list(run.phases.only(
        'id', 'run', 'name', 'position', 'status', 'revision', 'progress',
        'warnings', 'safe_error', 'started_at', 'completed_at',
    ).order_by('position')[:8])
    active_jobs = list(_active(run).values(
        'phase_id', 'message', 'requires_retry_validation',
    )[:8])
    active = {job['phase_id']: job for job in active_jobs}
    decision = _decision_summary(run.decision)
    validation_pending = any(job['requires_retry_validation'] for job in active_jobs)
    has_output = VideoJob.objects.filter(
        phase__run=run, status=VideoJob.COMPLETED, job_type=VideoJob.RENDER,
    ).exists()
    can_edit_tracks = False
    if run.status == VideoRun.COMPLETED and run.auto_authorized and has_output:
        try:
            _validate_completed_source_metadata(run)
        except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError, VideoRunPhase.DoesNotExist):
            pass  # Legacy/malformed/checksum-missing records are not editable.
        else:
            can_edit_tracks = True
    message = (
        'Background retry validation is queued or running.' if validation_pending else
        decision['message'] if decision else
        'Video run completed.' if run.status == VideoRun.COMPLETED else
        'Video run is processing.' if active_jobs else 'Video run is idle.'
    )
    dto = {
        'id': str(run.pk), 'status': run.status, 'revision': run.revision,
        'message': message, 'progress': _progress(run.progress),
        'warnings': _texts(run.warnings), 'error': _text(run.safe_error),
        'created_at': _timestamp(run.created_at), 'started_at': _timestamp(run.started_at),
        'completed_at': _timestamp(run.completed_at), 'decision': decision,
        'flags': {
            'can_cancel': run.status not in run.TERMINAL_STATUSES,
            'can_retry': run.status == VideoRun.AWAITING_DECISION and
                         decision is not None and decision['retryable'] and not active_jobs,
            'can_edit_tracks': can_edit_tracks,
            'has_recorded_output': has_output, 'validation_pending': validation_pending,
            'media_validation_deferred': True,
        },
        'phases': [
            {'id': phase.pk, 'name': phase.name if phase.name in (*PHASES, 'track_revision') else 'unknown',
             'status': phase.status, 'revision': phase.revision, 'progress': _progress(phase.progress),
             'message': _text(active.get(phase.pk, {}).get('message', '')),
             'warnings': _texts(phase.warnings), 'error': _text(phase.safe_error),
             'started_at': _timestamp(phase.started_at), 'completed_at': _timestamp(phase.completed_at)}
            for phase in phases
        ],
    }
    _json(dto, 192 * 1024)
    return dto


def _plan_phase(run):
    return 'track_revision' if run.request.get('kind') == 'track_revision' else 'draft'


def _track_pool(run):
    pool = run.request['track_pool'] if run.request.get('kind') == 'track_revision' else run.clip_snapshot
    validate_run_plan(run, pool)
    return pool


def _validate_completed_source(run, cancel_check=None):
    _require(run.status == VideoRun.COMPLETED and run.auto_authorized,
             'Track edits require a completed, explicitly authorized source run.')
    _validate_inputs(run, cancel_check)
    _checkpoint(run, _plan_phase(run), cancel_check)
    _checkpoint(run, 'render', cancel_check)


def _validate_completed_source_metadata(run):
    """Cheap DB/schema check only; a worker must still revalidate actual content."""
    _require(run.status == VideoRun.COMPLETED and run.auto_authorized,
             'Track edits require a completed, explicitly authorized source run.')
    _validate_inputs_metadata(run)
    _checkpoint_metadata(run, _plan_phase(run))
    _checkpoint_metadata(run, 'render')


def _track_adjustments(run, adjustments):
    pool = _track_pool(run)
    _require(isinstance(adjustments, list) and len(adjustments) == len(pool),
             'Supply include and trim settings for every generated track.')
    canonical, plan = [], []
    for index, (clip, change) in enumerate(zip(pool, adjustments)):
        _require(isinstance(change, dict) and set(change) == {
            'clip_index', 'included', 'start_seconds', 'end_seconds',
        } and type(change['clip_index']) is int and change['clip_index'] == index and
                 type(change['included']) is bool,
                 'Track settings must use each original clip index once, in order, without unknown fields.')
        start = _number(change['start_seconds'], Decimal(str(clip['start_seconds'])), Decimal(str(clip['end_seconds'])))
        end = _number(change['end_seconds'], start, Decimal(str(clip['end_seconds'])))
        _require(end > start, 'Every track trim must have positive duration within its generated source range.')
        canonical.append({'clip_index': index, 'included': change['included'],
                          'start_seconds': str(start), 'end_seconds': str(end)})
        if change['included']:
            plan.append({**clip, 'start_seconds': str(start), 'end_seconds': str(end)})
    validate_run_plan(run, plan)
    return canonical, plan


def get_run_tracks(project_id, run_id):
    """DB-only bounded controls; file integrity is deliberately deferred to worker."""
    run = VideoRun.objects.get(pk=run_id, project_id=project_id)
    _validate_completed_source_metadata(run)
    assets = {asset.pk: asset for asset in _assets(run)}
    pool = _track_pool(run)
    adjustments = run.request.get('adjustments') if _plan_phase(run) == 'track_revision' else None
    if adjustments is None:
        adjustments = [
            {'clip_index': index, 'included': True,
             'start_seconds': str(clip['start_seconds']), 'end_seconds': str(clip['end_seconds'])}
            for index, clip in enumerate(pool)
        ]
    else:
        adjustments, selected = _track_adjustments(run, adjustments)
        _require(selected == run.clip_snapshot, 'Stored track adjustments are invalid.')
    pairs = {pair['gameplay_asset_id']: pair for pair in run.pairing_snapshot['pairs']}
    dto = {
        'run_id': str(run.pk), 'revision': run.revision,
        'audio_levels': validate_audio_levels(run.audio_levels),
        'tracks': [
            {**change, 'source_asset_id': clip['source_asset_id'], 'title': _text(clip['title'], 640),
             'filename': _text(assets[clip['source_asset_id']].original_filename.replace('\\', '/').rsplit('/', 1)[-1], 255),
             'source_duration_seconds': str(assets[clip['source_asset_id']].duration_seconds),
             'trim_min_seconds': str(clip['start_seconds']), 'trim_max_seconds': str(clip['end_seconds']),
             'facecam_asset_id': pairs[clip['source_asset_id']]['facecam_asset_id'],
             'facecam_offset_ms': pairs[clip['source_asset_id']]['offset_ms']}
            for clip, change in zip(pool, adjustments)
        ],
        'output_job_ids': list(run.phases.get(name='render').jobs.filter(
            status=VideoJob.COMPLETED, job_type=VideoJob.RENDER,
        ).order_by('-pk').values_list('pk', flat=True)[:1]),
        'flags': {'media_validation_deferred': True},
    }
    _json(dto, 64 * 1024)
    return dto


def create_track_revision(project_id, source_run_id, expected_revision, *, idempotency_key,
                          adjustments, audio_levels=None, render_authorized=False):
    """Explicit re-render as a new run; never mutate the source or call AI.

    adjustments contains every stable clip_index, included bool and source-time
    start/end. Trims may restore the original generated bounds on later revisions,
    but cannot extend them. Excluded tracks remain available in the new controls.
    """
    _require(render_authorized is True, 'Explicitly authorize rendering this track revision.')
    _require(isinstance(idempotency_key, str) and 1 <= len(idempotency_key) <= 128,
             'A bounded revision idempotency key is required.')
    with transaction.atomic():
        # Acquire the same write fence as other project mutations without
        # changing the visible workflow revision for an idempotent replay.
        if not VideoProject.objects.filter(pk=project_id).update(workflow_revision=F('workflow_revision')):
            raise VideoProject.DoesNotExist
        if VideoCreatePreparation.objects.filter(project_id=project_id, idempotency_key=idempotency_key).exists():
            raise IdempotencyConflict('This key is already reserved for Guided Create.')
        source = VideoRun.objects.select_for_update().get(pk=source_run_id, project_id=project_id)
        _require(source.revision == expected_revision, 'The source run changed; refresh its track controls.')
        _validate_completed_source_metadata(source)
        canonical, plan = _track_adjustments(source, adjustments)
        levels = validate_audio_levels(source.audio_levels if audio_levels is None else audio_levels)
        pool = _track_pool(source)
        request = {
            'kind': 'track_revision', 'source_run_id': str(source.pk), 'source_revision': expected_revision,
            'track_pool': pool, 'adjustments': canonical, 'audio_levels': levels,
            'target_seconds': source.request['target_seconds'],
        }
        _json(request, 65536)
        existing = VideoRun.objects.filter(project_id=project_id, idempotency_key=idempotency_key).first()
        if existing:
            if not existing.auto_authorized or existing.request != request:
                raise IdempotencyConflict('This revision key was already used with different settings.')
            return existing
        # Source completion is immutable; still perform an explicit revision CAS
        # check immediately before creating a descendant, without stale-saving it.
        _require(VideoRun.objects.filter(
            pk=source.pk, project_id=project_id, status=VideoRun.COMPLETED, revision=expected_revision,
        ).exists(), 'The source run changed during track validation.')
        lock_project(project_id)
        run = VideoRun.objects.create(
            project_id=project_id, idempotency_key=idempotency_key, request=request,
            auto_authorized=True, input_snapshot=source.input_snapshot,
            pairing_snapshot=source.pairing_snapshot, clip_snapshot=plan, audio_levels=levels,
            warnings=['Explicit track revision: source run/export preserved; no AI re-draft.'],
        )
        prepare = VideoRunPhase.objects.create(run=run, name='track_revision', position=0)
        VideoRunPhase.objects.create(run=run, name='render', position=1)
        jobs.diagnostic_event('run.queued', project_id=project_id, run_id=run.pk)
        _queue(run, prepare)
        return run


def _validate_revision_source(run, cancel_check=None):
    request = run.request
    source = VideoRun.objects.get(pk=request['source_run_id'], project_id=run.project_id)
    _require(source.status == VideoRun.COMPLETED and source.revision == request['source_revision'],
             'The completed source run changed; this revision cannot render.')
    _validate_completed_source(source, cancel_check)
    _require(source.input_snapshot == run.input_snapshot and source.pairing_snapshot == run.pairing_snapshot
             and _track_pool(source) == request['track_pool'], 'The revision source snapshots changed.')
    canonical, plan = _track_adjustments(source, request['adjustments'])
    _require(canonical == request['adjustments'] and plan == run.clip_snapshot and
             validate_audio_levels(run.audio_levels) == request['audio_levels'],
             'Track revision settings no longer match their validated request.')
    return True


def _active(run):
    return VideoJob.objects.filter(phase__run=run, status__in=(VideoJob.QUEUED, VideoJob.RUNNING))


def resolve_run_decision(project_id, run_id, expected_revision, answer):
    """Answer roles, or confirm exact gameplay order and per-source pairs.

    roles answer: {filename: gameplay|facecam|other} (every selected filename).
    sources answer: {'order': [asset_id,...], 'pairs': [
      {'gameplay_asset_id': id, 'facecam_asset_id': id|None, 'offset_ms': int}, ...]}.
    Choosing a camera for multiple gameplay sources is never implicit: this
    complete explicit answer confirms that assignment.
    """
    with transaction.atomic():
        lock_project(project_id)
        run = VideoRun.objects.select_for_update().get(pk=run_id, project_id=project_id)
        if run.revision != expected_revision or run.status != VideoRun.AWAITING_DECISION or _active(run).exists():
            return False
        kind = run.decision.get('kind')
        _require(kind in ('roles', 'sources'), 'This pause requires Retry, not a source decision.')
        if kind == 'roles':
            _require(isinstance(answer, dict) and set(answer) == set(run.request['filenames']) and
                     all(role in (MediaAsset.GAMEPLAY, MediaAsset.FACECAM, MediaAsset.OTHER)
                         for role in answer.values()), 'Confirm one role for every selected recording.')
        else:
            _validate_source_answer(run, answer)
        phase = run.phases.get(status=VideoRunPhase.AWAITING_DECISION)
        decision = {'kind': kind, 'answer': answer}
        if not VideoRun.objects.filter(pk=run.pk, revision=expected_revision, status=run.status).update(
            decision=decision, revision=F('revision') + 1,
        ):
            return False
        _require(jobs.transition_phase(project_id, phase.pk, phase.revision, VideoRunPhase.PENDING),
                 'The phase changed; refresh its status.')
        _require(jobs.transition_run(project_id, run.pk, expected_revision + 1, VideoRun.RUNNING),
                 'The run changed; refresh its status.')
        run.refresh_from_db()
        _queue(run, phase)
        return True


def cancel_automated_run(project_id, run_id, expected_revision):
    """Request running-child cancellation, or terminalize an idle/queued run."""
    with transaction.atomic():
        lock_project(project_id)
        run = VideoRun.objects.select_for_update().get(pk=run_id, project_id=project_id)
        if run.revision != expected_revision or run.status in run.TERMINAL_STATUSES:
            return False
        running = False
        for job in _active(run):
            running |= jobs.request_job_cancellation(project_id, job.pk) == VideoJob.RUNNING
        if running:
            return True  # handler acknowledges only after reap and cleanup
        _cancel_idle(run)
        return True


def _cancel_idle(run):
    for phase in run.phases.filter(status__in=(
        VideoRunPhase.PENDING, VideoRunPhase.RUNNING, VideoRunPhase.AWAITING_DECISION,
    )):
        jobs.transition_phase(run.project_id, phase.pk, phase.revision, VideoRunPhase.CANCELLED)
    jobs.transition_run(run.project_id, run.pk, run.revision, VideoRun.CANCELLED)


def acknowledge_queued_cancellation(job):
    """Keep run state consistent when the existing job cancellation API is used."""
    with transaction.atomic():
        lock_project(job.project_id)
        run = VideoRun.objects.select_for_update().get(pk=job.phase.run_id, project_id=job.project_id)
        if run.status not in run.TERMINAL_STATUSES and not _active(run).exists():
            _cancel_idle(run)


def recover_interrupted_job(project_id, job_id, *, now=None):
    """Reconcile only an expired lease whose execution lock is unowned.

    Previous checkpoints are revalidated before offering Retry. Unreferenced
    crash staging is deliberately not deleted: a decoder orphan cannot publish
    a result without its dead Python owner, and new attempts use new paths.
    Legacy jobs without lease ownership are never guessed dead.
    """
    now = timezone.now() if now is None else now
    try:
        observed = VideoJob.objects.select_related('phase__run').filter(
            pk=job_id, project_id=project_id, lease_expires_at__lte=now,
            status__in=(VideoJob.RUNNING, VideoJob.COMPLETED, VideoJob.FAILED),
            phase__run__auto_authorized=True,
            phase__run__status__in=(VideoRun.QUEUED, VideoRun.RUNNING),
            phase__status__in=(VideoRunPhase.PENDING, VideoRunPhase.RUNNING),
        ).exclude(worker_token='').first()
    except Exception:
        observed = None
    if observed:
        jobs.diagnostic_event('run.recovery_started', **jobs._job_ids(observed),
                              fields={'status': 'pending'})
    with jobs.job_execution_guard(project_id, job_id) as acquired:
        if not acquired:
            if observed:
                jobs.diagnostic_event('run.recovery_blocked', **jobs._job_ids(observed),
                                      fields={'outcome': 'blocked'})
            return False
        job = VideoJob.objects.select_related('phase__run').filter(
            pk=job_id, project_id=project_id, lease_expires_at__lte=now,
            status__in=(VideoJob.RUNNING, VideoJob.COMPLETED, VideoJob.FAILED),
        ).exclude(worker_token='').first()
        if job is None or not job.phase_id:
            return False
        if job.error_message == jobs.SHUTDOWN_UNCONFIRMED_MESSAGE:
            jobs.diagnostic_event('run.recovery_blocked', **jobs._job_ids(job), fields={'outcome': 'blocked'})
            return False  # Execution-lock release does not prove child shutdown.
        phase = VideoRunPhase.objects.get(pk=job.phase_id)
        run = VideoRun.objects.get(pk=phase.run_id, project_id=project_id)
        if (not run.auto_authorized or run.status not in (VideoRun.QUEUED, VideoRun.RUNNING)
                or phase.status not in (VideoRunPhase.PENDING, VideoRunPhase.RUNNING)):
            return False
        jobs.diagnostic_event('run.recovery_started', **jobs._job_ids(job),
                              fields={'status': 'started'})
        prior_versions = list(run.phases.filter(position__lt=phase.position).values_list('pk', 'revision', 'status'))
        valid = True
        try:
            if phase.name != 'import':
                _validate_inputs(run)
            for prior in run.phases.filter(position__lt=phase.position):
                _checkpoint(run, prior.name)
        except Exception:
            valid = False
        with transaction.atomic():
            lock_project(project_id)
            current_job = VideoJob.objects.select_for_update().filter(
                pk=job_id, project_id=project_id, lease_expires_at__lte=now,
                status=job.status, worker_token=job.worker_token, phase_id=phase.pk,
            ).first()
            if current_job is None:
                return False
            if current_job.error_message == jobs.SHUTDOWN_UNCONFIRMED_MESSAGE:
                jobs.diagnostic_event('run.recovery_blocked', **jobs._job_ids(current_job), fields={'outcome': 'blocked'})
                return False
            if not VideoRun.objects.filter(
                pk=run.pk, revision=run.revision, status=run.status,
            ).exists() or not VideoRunPhase.objects.filter(
                pk=phase.pk, revision=phase.revision, status=phase.status,
            ).exists() or list(run.phases.filter(position__lt=phase.position).values_list(
                'pk', 'revision', 'status',
            )) != prior_versions:
                return False
            # A different active attempt is never reconciled through this job.
            if _active(run).exclude(pk=job.pk).exists():
                return False
            try:
                if phase.name != 'import':
                    _validate_inputs_metadata(run)
            except Exception:
                valid = False
            safe = (
                'The worker was interrupted. Earlier checkpoints were revalidated; Retry restarts this phase as a new attempt.'
                if valid else
                'The worker was interrupted and an earlier checkpoint or source is invalid. Create a new run after correcting the source or storage problem.'
            )
            token = job.worker_token
            if not VideoJob.objects.filter(
                pk=job.pk, worker_token=token, status=job.status, lease_expires_at__lte=now,
            ).update(
                **({'status': VideoJob.FAILED, 'completed_at': now} if job.status == VideoJob.RUNNING else {}),
                error_message=safe, message='Interrupted worker recovered.', worker_token='',
                heartbeat_at=None, lease_expires_at=None,
            ):
                return False
            _require(jobs.transition_phase(project_id, phase.pk, phase.revision, VideoRunPhase.FAILED, safe_error=safe),
                     'The interrupted phase changed during recovery.')
            run.safe_error = safe
            run.warnings = list(dict.fromkeys([*run.warnings,
                'Unverified crash staging is not reused. Verified import receipts may reconcile owned copies. A forcible OS kill may require operator cleanup of orphaned media processes or temporary files.',
            ]))
            run.decision = {'kind': 'retry' if valid else 'recovery_blocked', 'phase_id': phase.pk,
                            'retryable': valid, 'interrupted': True,
                            'cancel_was_requested': current_job.cancel_requested_at is not None}
            run.save(update_fields=['safe_error', 'decision', 'warnings'])
            _require(jobs.transition_run(project_id, run.pk, run.revision, VideoRun.AWAITING_DECISION),
                     'The interrupted run changed during recovery.')
            jobs.diagnostic_event('run.recovery_completed' if valid else 'run.recovery_blocked',
                                  **jobs._job_ids(job),
                                  fields={'outcome': 'success' if valid else 'blocked'})
            return True


def retry_automated_run(project_id, run_id, expected_revision):
    """DB-only submit: queue validation, never reuse files in the request.

    A cancelled run is terminal: a new explicit Create/key is required.
    """
    with transaction.atomic():
        lock_project(project_id)
        run = VideoRun.objects.select_for_update().get(pk=run_id, project_id=project_id)
        if (run.revision != expected_revision or run.status != VideoRun.AWAITING_DECISION
                or run.decision.get('kind') != 'retry' or _active(run).exists()):
            return False
        phase = run.phases.get(pk=run.decision['phase_id'], status=VideoRunPhase.FAILED)
        prior = list(run.phases.filter(position__lt=phase.position))
        for item in prior:
            _checkpoint_metadata(run, item.name)
        _require(jobs.retry_phase(
            project_id, phase.pk, phase.revision,
            validate_retry=lambda _: _validate_inputs_metadata(run) if run.input_snapshot else True,
            checkpoints=[(item.pk, lambda value, name=item.name: _checkpoint_schema(run, name, value))
                         for item in prior],
        ), 'The phase cannot be retried while it is active.')
        run.decision, run.safe_error = {}, ''
        run.save(update_fields=['decision', 'safe_error'])
        _require(jobs.transition_run(project_id, run.pk, run.revision, VideoRun.RUNNING),
                 'The run changed; refresh its status.')
        run.refresh_from_db()
        _queue(run, phase, retry_validation=True)
        jobs.diagnostic_event('run.retry_requested', project_id=project_id, run_id=run.pk,
                              phase_id=phase.pk, fields={'phase': phase.name})
        return True


def _captured(asset):
    return {'asset_id': asset.pk, 'sha256': asset.sha256, 'role': asset.role,
            'duration': str(asset.duration_seconds),
            'created': asset.recording_created_at.isoformat() if asset.recording_created_at else None,
            'video_codec': asset.video_codec, 'audio_codec': asset.audio_codec,
            'width': asset.width, 'height': asset.height, 'frame_rate': asset.frame_rate}


def _import_or_reuse(run, filename, role, check, job):
    """Reuse only unambiguous, content-verified project media, without mutation."""
    preparation = VideoCreatePreparation.objects.get(run=run, status=VideoCreatePreparation.COMMITTED)
    entry = next(item for item in run.request['prepared_sources'] if item['filename'] == filename)
    selected = create_preparation.prepared_path(run.project_id, preparation.pk, entry)
    existing = list(MediaAsset.objects.filter(
        project_id=run.project_id, original_filename=filename,
    )[:2])
    _require(len(existing) < 2, 'Multiple managed recordings have this filename; resolve the ambiguity before Create.')
    if not existing:
        return _import_claimed(run, job, filename, role, check, selected, entry), True
    asset = existing[0]
    _require(asset.role == role, 'An already-imported recording has a different role. Confirm its existing role; this run will not modify it.')
    try:
        managed_path = resolve_asset_path(asset)
    except RuntimeError as exc:
        raise AutoRunError('The existing managed recording is missing or outside managed storage. It was not replaced or recopied.') from exc
    _require(re.fullmatch('[0-9a-f]{64}', asset.sha256) is not None and
             _content_sha256(managed_path, check) == asset.sha256,
             'The managed recording differs from its recorded hash. No source was overwritten or recopied.')
    _require(asset.sha256 == entry['sha256'] and selected.stat().st_size == entry['size']
             and _content_sha256(selected, check) == asset.sha256,
             'The prepared recording differs from the managed source; neither was overwritten.')
    return asset, False


def _import_claimed(run, job, filename, role, check, selected, entry):
    """Crash-safe copy/link receipt; unknown files are never adopted or removed.

    The exclusive staged inode remains linked in import-claims. If publication
    succeeded but the DB insert did not, its identity proves attempt ownership.
    A matching filename or content hash alone is insufficient ownership proof.
    """
    _outside_transaction()
    root = storage_root()
    _require(selected.is_file() and not selected.is_symlink() and
             selected.stat().st_size == entry['size'] and
             _content_sha256(selected, check) == entry['sha256'], 'The prepared recording changed.')
    project_dir = root / 'projects' / str(run.project_id)
    claims, source_dir = project_dir / 'import-claims', project_dir / 'source'
    _require(claims.resolve() == claims and source_dir.resolve() == source_dir,
             'Import storage must not contain symbolic links.')
    claims.mkdir(parents=True, exist_ok=True)
    source_dir.mkdir(parents=True, exist_ok=True)
    destination = source_dir / filename
    key = hashlib.sha256(filename.encode('utf-8')).hexdigest()
    receipt = claims / f'{key}.json'
    if not receipt.exists():
        _require(not destination.exists() and not destination.is_symlink(),
                 'An unowned managed file already uses this filename; it was not adopted or overwritten.')
        size = selected.stat().st_size
        _require(size > 0 and shutil.disk_usage(project_dir).free >= size * 1.05,
                 'There is not enough space to copy the selected recording.')
        staged = claims / f'{key}-{job.pk}.source'
        created = False
        try:
            with staged.open('xb') as output, selected.open('rb') as original:
                created = True
                total = 0
                while data := original.read(1024 * 1024):
                    check_cancelled(check)
                    total += len(data)
                    _require(total <= size, 'The inbox recording changed while being copied.')
                    output.write(data)
                _require(total == size, 'The inbox recording changed while being copied.')
                output.flush()
                os.fsync(output.fileno())
            digest = _content_sha256(staged, check)
            _require(_content_sha256(selected, check) == digest, 'The copied recording failed source hash verification.')
            value = {'version': 1, 'job_id': job.pk, 'run_id': str(run.pk), 'filename': filename,
                     'sha256': digest, 'size': size, 'staging': staged.name}
            temporary = claims / f'{key}-{job.pk}.receipt'
            with temporary.open('xb') as output:
                output.write(_json(value, 4096))
                output.flush()
                os.fsync(output.fileno())
            try:
                os.link(temporary, receipt)  # never replace another attempt's receipt
                _sync_directory(claims)
            finally:
                temporary.unlink(missing_ok=True)
        except BaseException:
            if created and not receipt.exists():
                staged.unlink(missing_ok=True)
            raise
    _require(not receipt.is_symlink() and receipt.stat().st_size <= 4096, 'Invalid import ownership receipt.')
    with receipt.open('rb') as stream:
        encoded = stream.read(4097)
    _require(len(encoded) <= 4096, 'Invalid import ownership receipt.')
    value = json.loads(encoded)
    _require(isinstance(value, dict) and set(value) == {
        'version', 'job_id', 'run_id', 'filename', 'sha256', 'size', 'staging',
    } and type(value['version']) is int and value['version'] == 1 and value['filename'] == filename and
             type(value['job_id']) is int and 0 < value['job_id'] <= 2**63 - 1
             and isinstance(value['run_id'], str) and re.fullmatch('[a-f0-9-]{36}', value['run_id'])
             and value['run_id'] == str(run.pk)
             and type(value['size']) is int and value['size'] > 0
             and isinstance(value['sha256'], str) and re.fullmatch('[0-9a-f]{64}', value['sha256']) and
             value['staging'] == f'{key}-{value["job_id"]}.source',
             'Invalid import ownership receipt.')
    _require(VideoJob.objects.filter(
        pk=value['job_id'], project_id=run.project_id, phase__run_id=value['run_id'],
        phase__name='import', phase__run__auto_authorized=True,
    ).exists(), 'The import receipt has no project-owned attempt.')
    staged = claims / value['staging']
    _require(staged.is_file() and not staged.is_symlink() and staged.stat().st_size == value['size'],
             'The owned import staging file is missing or changed.')
    _require(_content_sha256(staged, check) == _content_sha256(selected, check) == value['sha256'],
             'The selected source or owned import copy changed; neither was overwritten.')
    check_cancelled(check)
    if not destination.exists() and not destination.is_symlink():
        os.link(staged, destination)  # exclusive publication; receipt already durable
        _sync_directory(source_dir)
    _require(not destination.is_symlink() and os.path.samestat(staged.stat(), destination.stat()),
             'The managed destination is not the attempt-owned inode; it was not adopted or overwritten.')
    metadata = probe_media(destination)
    check_cancelled(check)
    relative_path = destination.relative_to(root).as_posix()
    with transaction.atomic():
        _auto_fence(run.project_id)
        preparation = _guided_preparation(run)
        _require(value['sha256'] == entry['sha256'] and value['size'] == entry['size'],
                 'The import does not match the authorized source.')
        asset = MediaAsset.objects.create(
            project_id=run.project_id, role=role, original_filename=filename,
            relative_path=relative_path, sha256=value['sha256'],
            file_size_bytes=value['size'], **metadata,
        )
        preparation.imported_asset_ids = [*preparation.imported_asset_ids, asset.pk]
        preparation.imported_asset_hashes = {
            **preparation.imported_asset_hashes, str(asset.pk): _imported_asset_hash(asset),
        }
        preparation.save(update_fields=['imported_asset_ids', 'imported_asset_hashes'])
        return asset


def _sync_directory(path):
    """Make the ownership receipt durable before publishing its managed link."""
    if os.name != 'posix':
        return  # Windows has no portable directory fsync; file receipts are fsynced.
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _assets(run):
    _require(isinstance(run.input_snapshot, list) and 1 <= len(run.input_snapshot) <= MAX_SOURCES
             and all(isinstance(item, dict) and type(item.get('asset_id')) is int
                     and item['asset_id'] > 0 for item in run.input_snapshot), 'Invalid captured source metadata.')
    ids = [item['asset_id'] for item in run.input_snapshot]
    assets = MediaAsset.objects.filter(project_id=run.project_id, pk__in=ids).in_bulk()
    _require(len(ids) == len(set(ids)) == len(assets), 'A captured source is missing or outside this project.')
    return [assets[pk] for pk in ids]


def _validate_inputs_metadata(run):
    for asset, captured in zip(_assets(run), run.input_snapshot):
        _require(_captured(asset) == captured and
                 re.fullmatch('[0-9a-f]{64}', captured.get('sha256', '')) is not None,
                 'Captured source metadata changed or is outside this project.')
    return True


def _validate_inputs(run, cancel_check=None):
    _outside_transaction()
    assets = _assets(run)
    _require(bool(assets), 'The run has no captured sources.')
    for asset, captured in zip(assets, run.input_snapshot):
        check_cancelled(cancel_check)
        _require(_captured(asset) == captured and _content_sha256(resolve_asset_path(asset), cancel_check) == captured['sha256'],
                 'A captured recording changed or is unavailable; create a new run.')
    return True


def _validate_guided_inputs(run, cancel_check=None):
    preparation = _validate_prepared_sources(run, cancel_check)
    _validate_inputs(run, cancel_check)
    for asset, captured in zip(_assets(run), run.input_snapshot):
        _require(any(asset.original_filename == item['filename'] and captured['sha256'] == item['sha256']
                     for item in preparation.manifest['request']['prepared_sources']),
                 'A captured recording does not match the authorized source.')


def coverage_plan(assets):
    """Whole-source bounded sampling cells, not a claim of exhaustive vision.

    Two representative images per five-minute chunk, including the beginning
    and final decodable region. Every source second belongs to a disclosed cell.
    All applicable sources (including camera) count against aggregate limits.
    """
    _require(1 <= len(assets) <= MAX_SOURCES, 'Analysis needs between one and 48 applicable sources.')
    total, chunks, result = Decimal(0), 0, []
    for asset in assets:
        duration = asset.duration_seconds
        _require(duration is not None and duration.is_finite() and
                 0 < duration <= MAX_SOURCE_DURATION_SECONDS and asset.video_codec,
                 'Every applicable source needs video and a duration of at most four hours.')
        total += duration
        count = math.ceil(duration / CHUNK_SECONDS)
        chunks += count
        _require(count * 2 <= 200, 'Full-source sampling exceeds 200 frames per asset.')
        cells = []
        for index in range(count):
            start = Decimal(index * CHUNK_SECONDS)
            end = min(start + CHUNK_SECONDS, duration)
            if end - start <= Decimal('.200'):
                cells.append({'start': str(start), 'end': str(end), 'sample': str(start)})
                continue
            middle = ((start + end) / 2).quantize(MILLISECOND)
            last = max(middle, end - min(Decimal('.100'), (end - start) / 4))
            cells.extend([
                {'start': str(start), 'end': str(middle), 'sample': str(start)},
                {'start': str(middle), 'end': str(end), 'sample': str(last.quantize(MILLISECOND))},
            ])
        result.append({'asset_id': asset.pk, 'duration': str(duration), 'cells': cells})
    _require(total <= MAX_SOURCE_DURATION_SECONDS and chunks <= MAX_DRAFT_CHUNKS,
             'Full-footage analysis exceeds the aggregate four-hour / 48 five-minute-chunk limit; split the run.')
    return result


def _validate_source_answer(run, answer):
    _require(isinstance(answer, dict) and set(answer) == {'order', 'pairs'},
             'Confirm chronology and all gameplay pairings.')
    assets = {asset.pk: asset for asset in _assets(run)}
    game_ids = {pk for pk, a in assets.items() if a.role == MediaAsset.GAMEPLAY}
    order, pairs = answer['order'], answer['pairs']
    _require(isinstance(order, list) and all(type(pk) is int for pk in order) and
             len(order) == len(game_ids) and set(order) == game_ids and game_ids,
             'Confirm each gameplay source exactly once in chronological order.')
    _require(isinstance(pairs, list) and len(pairs) == len(game_ids), 'Confirm every gameplay pairing.')
    seen = set()
    for pair in pairs:
        _require(isinstance(pair, dict) and set(pair) == {
            'gameplay_asset_id', 'facecam_asset_id', 'offset_ms',
        }, 'Invalid pairing decision.')
        game, camera, offset = pair['gameplay_asset_id'], pair['facecam_asset_id'], pair['offset_ms']
        _require(type(game) is int and game in game_ids and game not in seen, 'Invalid gameplay pairing source.')
        _require(camera is None or (type(camera) is int and camera in assets and
                                    assets[camera].role == MediaAsset.FACECAM),
                 'Select a camera captured by this run in this project.')
        _require(type(offset) is int and -43_200_000 <= offset <= 43_200_000 and
                 (camera is not None or offset == 0), 'Invalid camera offset; positive means camera starts later.')
        seen.add(game)
    return True


def _source_proposal(run):
    assets = _assets(run)
    games = [a for a in assets if a.role == MediaAsset.GAMEPLAY]
    cameras = [a for a in assets if a.role == MediaAsset.FACECAM]
    _require(games, 'Select at least one gameplay recording.')
    chronology = decide_gameplay_chronology(games)
    uncertain = chronology.requires_confirmation
    pairs, evidence, used = [], [], set()
    for game in chronology.assets:
        if not cameras:
            pairs.append({'gameplay_asset_id': game.pk, 'facecam_asset_id': None, 'offset_ms': 0})
            continue
        decision = decide_facecam_pair(game, cameras)
        camera = decision.camera
        item = next((e for e in decision.evidence if camera and e.camera.pk == camera.pk), None)
        uncertain |= decision.requires_confirmation or (camera is not None and camera.pk in used)
        if camera:
            used.add(camera.pk)
        pairs.append({'gameplay_asset_id': game.pk, 'facecam_asset_id': camera.pk if camera else None,
                      'offset_ms': item.sync_offset_ms if item and item.sync_offset_ms is not None else 0})
        evidence.append({
            'gameplay_asset_id': game.pk, 'reason': decision.reason,
            'candidates': [
                {'asset_id': e.camera.pk, 'gameplay_timestamp': str(e.gameplay_timestamp),
                 'camera_timestamp': str(e.camera_timestamp),
                 'gameplay_duration': str(e.gameplay_duration_seconds),
                 'camera_duration': str(e.camera_duration_seconds),
                 'overlap_seconds': str(e.overlap_seconds), 'offset_ms': e.sync_offset_ms,
                 'reason': e.reason} for e in decision.evidence
            ],
        })
    return uncertain, {'order': [a.pk for a in chronology.assets], 'pairs': pairs}, {
        'chronology': chronology.reason, 'pairing': evidence,
        'warning': 'Embedded metadata never proves pairing or synchronization.',
    }


def _attempt_dir(run, job_id):
    root = storage_root()
    expected = root / 'projects' / str(run.project_id) / 'runs' / str(run.pk) / f'evidence-{job_id}'
    _require(expected.resolve() == expected and root in expected.parents,
             'Run evidence storage must remain inside managed storage without symbolic links.')
    return expected


def _write_artifact(run, job, value):
    directory = _attempt_dir(run, job.pk)
    directory.mkdir(parents=True, exist_ok=True)
    data = _json(value)
    path = directory / 'evidence.json'
    with path.open('xb') as output:
        output.write(data)
    return {'job_id': job.pk, 'sha256': hashlib.sha256(data).hexdigest(), 'size': len(data)}


def _read_artifact(run, checkpoint, cancel_check=None):
    _outside_transaction()
    check_cancelled(cancel_check)
    _require(isinstance(checkpoint, dict) and set(checkpoint) in (
        {'job_id', 'sha256', 'size'}, {'job_id', 'sha256', 'size', 'coverage'},
    ) and
             type(checkpoint['job_id']) is int and type(checkpoint['size']) is int and
             0 < checkpoint['size'] <= MAX_ARTIFACT_BYTES, 'Invalid evidence checkpoint.')
    path = _attempt_dir(run, checkpoint['job_id']) / 'evidence.json'
    _require(path.is_file() and not path.is_symlink() and path.stat().st_size == checkpoint['size'],
             'Run evidence is missing or changed.')
    with path.open('rb') as stream:
        data = stream.read(checkpoint['size'] + 1)
    check_cancelled(cancel_check)
    _require(len(data) == checkpoint['size'] and hashlib.sha256(data).hexdigest() == checkpoint['sha256'],
             'Run evidence checksum changed.')
    value = json.loads(data)
    # Validate all referenced frames on every checkpoint reuse.
    if isinstance(value, dict) and 'tracks' in value:
        for track in value['tracks']:
            for frame in track['frames']:
                check_cancelled(cancel_check)
                _frame_image(run, checkpoint['job_id'], frame)
    return value


def _checkpoint_schema(run, name, value):
    """Pure/DB-only provenance and bounds. Never asserts current file integrity."""
    if name == 'import':
        return value == {'sources': run.input_snapshot}
    if name == 'sources':
        return value == run.pairing_snapshot and _validate_source_answer(run, value)
    if name == 'preflight':
        return value == {'model': run.request['model'], 'capabilities': ['completion', 'vision']}
    if name in ('analysis', 'draft', 'track_revision'):
        keys = {'job_id', 'sha256', 'size'} | ({'coverage'} if name == 'analysis' else set())
        _require(isinstance(value, dict) and set(value) == keys
                 and type(value['job_id']) is int and value['job_id'] > 0
                 and isinstance(value['sha256'], str) and re.fullmatch('[0-9a-f]{64}', value['sha256'])
                 and type(value['size']) is int and 0 < value['size'] <= MAX_ARTIFACT_BYTES,
                 'Invalid artifact checkpoint schema.')
        _require(VideoJob.objects.filter(
            pk=value['job_id'], project_id=run.project_id, phase__run=run,
            phase__name=name, status=VideoJob.COMPLETED,
        ).exists(), 'The artifact checkpoint does not belong to this completed phase.')
        if name == 'analysis':
            return value['coverage'] == coverage_plan([asset for asset in _assets(run) if asset.role != MediaAsset.OTHER])
        validate_run_plan(run, run.clip_snapshot)
        return True
    if name == 'render':
        _require(isinstance(value, dict) and set(value) in (
            {'job_id', 'output'}, {'job_id', 'output', 'sha256'},
        ) and type(value.get('job_id')) is int, 'Invalid output checkpoint schema.')
        job = VideoJob.objects.filter(
            pk=value['job_id'], project_id=run.project_id, phase__run=run,
            phase__name='render', job_type=VideoJob.RENDER, status=VideoJob.COMPLETED,
        ).first()
        expected = f'projects/{run.project_id}/runs/{run.pk}/attempt-{value["job_id"]}.mp4'
        return bool(job and value['output'] == job.output_relative_path == expected
                    and isinstance(job.output_sha256, str) and re.fullmatch('[0-9a-f]{64}', job.output_sha256)
                    and ('sha256' not in value or value['sha256'] == job.output_sha256))
    return False


def _checkpoint_metadata(run, name):
    phase = run.phases.get(name=name)
    value = jobs.reusable_checkpoint(
        run.project_id, phase.pk, lambda checkpoint: _checkpoint_schema(run, name, checkpoint),
    )
    _require(value is not None, 'A validated checkpoint record is unavailable.')
    return value


def _frame_image(run, job_id, frame):
    _require(re.fullmatch(r'[0-9]+-[0-9]+\.jpg', frame['file']) is not None, 'Invalid sampled image reference.')
    path = _attempt_dir(run, job_id) / frame['file']
    _require(path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= MAX_VISION_FRAME_BYTES,
             'A sampled image is missing or exceeds its image-size limit.')
    with path.open('rb') as stream:
        data = stream.read(MAX_VISION_FRAME_BYTES + 1)
    _require(len(data) <= MAX_VISION_FRAME_BYTES and data.startswith(b'\xff\xd8')
             and hashlib.sha256(data).hexdigest() == frame['sha256'],
             'A sampled image changed or is not JPEG.')
    return base64.b64encode(data).decode('ascii')


def _validator(run, name, cancel_check=None):
    def validate(value):
        _validate_inputs(run, cancel_check)
        if name == 'import':
            return value == {'sources': run.input_snapshot}
        if name == 'sources':
            return _validate_source_answer(run, value) and value == run.pairing_snapshot
        if name == 'preflight':
            return value == {'model': run.request['model'], 'capabilities': ['completion', 'vision']}
        if name == 'analysis':
            artifact = _read_artifact(run, value, cancel_check)
            expected = coverage_plan([a for a in _assets(run) if a.role != MediaAsset.OTHER])
            return artifact['coverage'] == value.get('coverage') == expected
        if name in ('draft', 'track_revision'):
            plan = _read_artifact(run, value, cancel_check)
            if name == 'track_revision':
                canonical, selected = _track_adjustments(run, run.request['adjustments'])
                _require(canonical == run.request['adjustments'] and selected == run.clip_snapshot
                         and validate_audio_levels(run.audio_levels) == run.request['audio_levels'],
                         'The validated track revision settings changed.')
            return validate_run_plan(run, plan) == plan == run.clip_snapshot
        if name == 'render':
            job = VideoJob.objects.filter(
                pk=value.get('job_id'), phase__run=run, status=VideoJob.COMPLETED,
                job_type=VideoJob.RENDER,
            ).first()
            path = run_output_path(run.project_id, run.pk, job.pk) if job else None
            return bool(_checkpoint_schema(run, name, value) and job and job.output_relative_path == value.get('output') ==
                        path.relative_to(storage_root()).as_posix() and path.is_file() and
                        not path.is_symlink() and path.stat().st_size > 0 and
                        _content_sha256(path, cancel_check) == job.output_sha256)
        return False
    return validate


def _checkpoint(run, name, cancel_check=None):
    phase = run.phases.get(name=name)
    value = jobs.reusable_checkpoint(run.project_id, phase.pk, _validator(run, name, cancel_check))
    _require(value is not None, 'An earlier phase checkpoint is unavailable.')
    return value


def _analyze(run, job, check):
    assets = [a for a in _assets(run) if a.role != MediaAsset.OTHER]
    coverage = coverage_plan(assets)  # fail before expensive work, never truncate
    directory = _attempt_dir(run, job.pk)
    directory.mkdir(parents=True, exist_ok=False)
    tracks, warnings, items, image_bytes = [], [], 0, 0
    for asset, plan in zip(assets, coverage):
        check_cancelled(check)
        path = resolve_asset_path(asset)
        track = {'asset_id': asset.pk, 'transcript': [], 'cues': [], 'frames': []}
        if asset.audio_codec:
            cues, duration = analyze_recording(
                path, asset.duration_seconds, Decimal('-12'), Decimal('-40'), cancel_check=check,
                quiet_min_seconds=0,
            )
            _require(abs(duration - asset.duration_seconds) <= Decimal('.100'),
                     'Audio analysis did not cover the full source duration.')
            silent = any(kind == 'quiet' and start == 0 and
                         end >= asset.duration_seconds - Decimal('.100') for kind, start, end in cues)
            # RMS/peak thresholds are audio cues, never a speech detector.
            # Quiet but intelligible speech must not be discarded.
            _, segments = transcribe_recording(
                path, settings.VIDEO_EDITOR_WHISPER_MODEL, cancel_check=check,
                max_segments=MAX_EVIDENCE_ITEMS - items,
            )
            for segment in segments:
                start = _number(segment.start_seconds, 0, asset.duration_seconds)
                end = _number(segment.end_seconds, start, asset.duration_seconds)
                _require(end > start and isinstance(segment.text, str) and
                         len(segment.text.encode()) <= 4096, 'Invalid transcript evidence.')
                track['transcript'].append({'start': str(start), 'end': str(end), 'text': segment.text})
            track['cues'] = [{'kind': kind, 'start': str(start), 'end': str(end)}
                             for kind, start, end in cues]
            if silent:
                warnings.append(
                    f'Source {asset.pk} is quiet throughout; quiet cues were retained and transcription was still attempted.'
                )
            if not segments:
                warnings.append(f'Source {asset.pk}: transcription detected no speech; audio cues and sampled frames remain available.')
        else:
            warnings.append(f'Source {asset.pk} has no audio; speech/audio analysis skipped; visual evidence only.')
        for index, cell in enumerate(plan['cells']):
            check_cancelled(check)
            filename = f'{asset.pk}-{index}.jpg'
            output = directory / filename
            extract_source_frame(asset, Decimal(cell['sample']), output, cancel_check=check)
            _require(0 < output.stat().st_size <= MAX_VISION_FRAME_BYTES, 'A sampled frame exceeds its image-size limit.')
            image_bytes += output.stat().st_size
            _require(image_bytes <= MAX_TOTAL_IMAGE_BYTES, 'Aggregate sampled images exceed the run payload limit.')
            track['frames'].append({
                'file': filename, 'sha256': _content_sha256(output), 'time': cell['sample'],
                'cell_start': cell['start'], 'cell_end': cell['end'],
            })
        items += len(track['frames']) + len(track['cues']) + len(track['transcript'])
        _require(items <= MAX_EVIDENCE_ITEMS, 'Full-footage analysis exceeds 50,000 evidence items; nothing was truncated.')
        tracks.append(track)
        _json({'tracks': tracks})  # enforce actual text payload as we build it
    warnings.append('Vision uses bounded representative samples covering disclosed source-time cells, not every video frame.')
    checkpoint = _write_artifact(run, job, {'coverage': coverage, 'tracks': tracks})
    checkpoint['coverage'] = coverage
    return checkpoint, warnings


def validate_run_plan(run, plan):
    """Strict source-specific chronological schema, independent of model/provider."""
    _require(isinstance(plan, list) and 1 <= len(plan) <= MAX_SUGGESTIONS,
             'The model must supply between one and 30 evidenced suggestions; empty plans cannot render.')
    _json(plan, MAX_PLAN_BYTES)
    _validate_source_answer(run, run.pairing_snapshot)
    assets = {a.pk: a for a in _assets(run)}
    order = run.pairing_snapshot['order']
    previous, previous_end, total = -1, Decimal(0), Decimal(0)
    for clip in plan:
        _require(isinstance(clip, dict) and set(clip) == {
            'source_asset_id', 'start_seconds', 'end_seconds', 'title', 'rationale',
        }, 'The model returned unknown fields, code, commands or malformed suggestions.')
        pk = clip['source_asset_id']
        _require(type(pk) is int and pk in order and pk in assets and
                 assets[pk].project_id == run.project_id, 'A suggestion references an unknown gameplay source.')
        start = _number(clip['start_seconds'], 0, assets[pk].duration_seconds)
        end = _number(clip['end_seconds'], start, assets[pk].duration_seconds)
        index = order.index(pk)
        _require(end > start and index >= previous and (index != previous or start >= previous_end),
                 'Suggestions must be non-overlapping and chronological in source time.')
        for field, limit in (('title', 160), ('rationale', 500)):
            _require(isinstance(clip[field], str) and 1 <= len(clip[field].strip()) <= limit,
                     'Invalid suggestion title or rationale.')
        previous, previous_end = index, end
        total += end - start
    _require(total <= MAX_SOURCE_DURATION_SECONDS, 'Suggested edit exceeds four hours.')
    # Target is a soft aim: disclose deviation instead of cutting/reordering or
    # inventing footage to force an exact length.
    return plan


def _draft(run, job, service, check):
    checkpoint = _checkpoint(run, 'analysis', check)
    evidence = _read_artifact(run, checkpoint)
    tracks = {track['asset_id']: track for track in evidence['tracks']}
    assets = {a.pk: a for a in _assets(run)}
    plan = []
    for game_id in run.pairing_snapshot['order']:
        game = assets[game_id]
        pair = next(p for p in run.pairing_snapshot['pairs'] if p['gameplay_asset_id'] == game_id)
        source_tracks = [(tracks[game_id], Decimal(0))]
        if pair['facecam_asset_id'] is not None:
            source_tracks.append((tracks[pair['facecam_asset_id']], Decimal(pair['offset_ms']) / 1000))
        for index in range(math.ceil(game.duration_seconds / CHUNK_SECONDS)):
            check_cancelled(check)
            start, end = Decimal(index * CHUNK_SECONDS), min(Decimal((index + 1) * CHUNK_SECONDS), game.duration_seconds)
            context = {'source_asset_id': game_id, 'chunk_start': str(start), 'chunk_end': str(end),
                       'target_aim_seconds': run.request['target_seconds'], 'tracks': []}
            images = []
            for track, offset in source_tracks:
                prepared = {'asset_id': track['asset_id'], 'transcript': [], 'cues': [], 'frames': []}
                for field in ('transcript', 'cues'):
                    for item in track[field]:
                        left, right = Decimal(item['start']) + offset, Decimal(item['end']) + offset
                        if left < end and right > start:
                            prepared[field].append({**item, 'start': str(max(start, left)), 'end': str(min(end, right))})
                for frame in track['frames']:
                    timestamp = Decimal(frame['time']) + offset
                    if start <= timestamp < end:
                        prepared['frames'].append({'source_time': str(timestamp)})
                        images.append(_frame_image(run, checkpoint['job_id'], frame))
                context['tracks'].append(prepared)
            _require(len(images) <= 4, 'Aligned camera/gameplay samples exceed the per-chunk image limit.')
            _require(images or any(t['transcript'] or t['cues'] for t in context['tracks']),
                     'A gameplay chunk has no evidence; the model cannot invent suggestions.')
            content = _json(context, MAX_CONTEXT_BYTES).decode()
            response = service.chat_messages(
                [{'role': 'system', 'content': SYSTEM_PROMPT},
                 {'role': 'user', 'content': content, **({'images': images} if images else {})}],
                response_format=_schema(),
            )
            check_cancelled(check)
            _require(not response.tool_calls and isinstance(response.content, str) and
                     len(response.content.encode()) <= MAX_RESPONSE_BYTES,
                     'The model returned tool calls or exceeded its response-size limit.')
            try:
                value = json.loads(response.content)
            except (ValueError, RecursionError) as exc:
                raise ModelValidationError(
                    'The model did not return valid structured suggestions.', 'invalid_model_json',
                ) from exc
            with _model_plan_validation():
                _require(isinstance(value, dict) and set(value) == {'suggestions'} and
                         isinstance(value['suggestions'], list), 'The model returned an invalid suggestion envelope.')
                for clip in value['suggestions']:
                    _require(isinstance(clip, dict),
                             'The model returned an invalid clip suggestion.')
                    # Reject an explicitly conflicting source ID, but don't require
                    # the model to reproduce an internal database ID.
                    _require('source_asset_id' not in clip or clip['source_asset_id'] == game_id,
                             'The model used a source other than the requested gameplay source.')
                    clip['source_asset_id'] = game_id
                    _require(type(clip.get('start_seconds')) in (int, float) and
                             type(clip.get('end_seconds')) in (int, float),
                             'Model timestamps must be JSON numbers.')
                    left = _number(clip.get('start_seconds'), start, end)
                    _number(clip.get('end_seconds'), left, end)
            plan.extend(value['suggestions'])
            if plan:
                validate_run_plan(run, plan)
    validate_run_plan(run, plan)
    duration = sum(Decimal(str(c['end_seconds'])) - Decimal(str(c['start_seconds'])) for c in plan)
    warnings = [f'Target is a flexible aim ({run.request["target_seconds"]}s); evidenced selection is {duration}s.']
    return plan, _write_artifact(run, job, plan), warnings


def _schema():
    from .drafting import DRAFT_SCHEMA
    return json.loads(json.dumps(DRAFT_SCHEMA))


def run_snapshot_adapter(run, *, cancel_check=None):
    """Public renderer adapter; rejects unvalidated, cross-project or stale plans."""
    _require(run.auto_authorized, 'This run has no explicit automatic-render authorization.')
    _validate_guided_inputs(run, cancel_check)
    _checkpoint(run, _plan_phase(run), cancel_check)
    validate_run_plan(run, run.clip_snapshot)
    pairs = {p['gameplay_asset_id']: p for p in run.pairing_snapshot['pairs']}
    clips, used = [], set()
    for item in run.clip_snapshot:
        pk = item['source_asset_id']
        pair = pairs[pk]
        camera = pair['facecam_asset_id']
        clips.append(RunClip(pk, Decimal(str(item['start_seconds'])), Decimal(str(item['end_seconds'])),
                             camera, pair['offset_ms']))
        used.add(pk)
        if camera is not None:
            used.add(camera)
    sources = tuple(RunSource(s['asset_id'], s['sha256']) for s in run.input_snapshot if s['asset_id'] in used)
    gains = [Decimal(value) for value in validate_audio_levels(run.audio_levels).values()]
    return RunRenderSnapshot(
        run.project_id, sources, tuple(clips),
        *gains,
    )


def _pause(run, phase, job, kind, prompt):
    with transaction.atomic():
        _finish_job(job, 'Waiting for your decision.')
        _require(jobs.transition_phase(run.project_id, phase.pk, phase.revision, VideoRunPhase.AWAITING_DECISION),
                 'The phase changed while pausing.')
        run.decision = {'kind': kind, **prompt}
        run.save(update_fields=['decision'])
        _require(jobs.transition_run(run.project_id, run.pk, run.revision, VideoRun.AWAITING_DECISION),
                 'The run changed while pausing.')


def _finish_job(job, message):
    if not VideoJob.objects.filter(
        pk=job.pk, status=VideoJob.RUNNING, cancel_requested_at__isnull=True,
    ).update(status=VideoJob.COMPLETED, progress=100, message=message, completed_at=timezone.now()):
        raise ProcessCancelled()


def _provider(run):
    capabilities = None
    try:
        service = OllamaService(local_only=True, model=run.request['model'])
        # Capture the one existing capability result without another provider call.
        class CapabilityResult:
            def get_model_capabilities(self):
                nonlocal capabilities
                capabilities = service.get_model_capabilities()
                return capabilities
        validate_model_capabilities(CapabilityResult(), True)
        return service
    except Exception as exc:
        if isinstance(capabilities, (set, frozenset)) and (
            'completion' not in capabilities or 'vision' not in capabilities
        ):
            raise ModelValidationError(
                'This automatic flow requires reachable local Ollama with completion and vision capabilities. Check the configured model and retry.',
                'unsupported_capability',
            ) from exc
        raise AutoRunError('This automatic flow requires reachable local Ollama with completion and vision capabilities. Check the configured model and retry.') from exc


def automated_run_job(job_id):
    """Worker dispatch; renderer is deliberately outside an enclosing transaction."""
    job = VideoJob.objects.select_related('phase__run').get(pk=job_id)
    _require(job.phase_id is not None, 'Automated job has no run phase.')
    phase, run = job.phase, job.phase.run
    _require(job.status == VideoJob.RUNNING and job.project_id == run.project_id,
             'Automated phases require a running job in the run project.')
    check = lambda: jobs.cancellation_requested(job.pk)
    committed = False
    shutdown_unconfirmed = False
    copied = []
    try:
        check_cancelled(check)
        with transaction.atomic():
            lock_project(run.project_id)
            run.refresh_from_db()
            _require(run.auto_authorized, 'Automatic approval was not authorized by Create.')
            if run.status == VideoRun.QUEUED:
                _require(jobs.transition_run(run.project_id, run.pk, run.revision, VideoRun.RUNNING),
                         'The run was already claimed.')
                run.refresh_from_db()
            _require(run.status == VideoRun.RUNNING, 'The run is not runnable.')
            _require(jobs.transition_phase(run.project_id, phase.pk, phase.revision, VideoRunPhase.RUNNING),
                     'The phase was already claimed.')
            phase.refresh_from_db()
        _validate_prepared_sources(run, check)
        checkpoint, warnings, updates = None, [], {}
        if job.requires_retry_validation and phase.name == 'import':
            _requeue_validated_retry(run, phase, job)
            committed = True
            return
        if phase.name == 'import':
            roles = run.request['roles']
            if run.decision.get('kind') == 'roles' and 'answer' in run.decision:
                roles = run.decision['answer']
            resolved = {name: roles.get(name) or suggest_filename_role(name).role for name in run.request['filenames']}
            if not all(resolved.values()):
                _pause(run, phase, job, 'roles', {'filenames': run.request['filenames'],
                       'reasons': {name: suggest_filename_role(name).reason for name in resolved if not resolved[name]}})
                committed = True
                return
            selected = []
            for name, role in resolved.items():
                check_cancelled(check)
                asset, created = _import_or_reuse(run, name, role, check, job)
                selected.append(asset)
                if created:
                    copied.append(asset)
                else:
                    warnings.append(
                        f'Source {asset.pk}: reused its verified managed copy; inbox originals and earlier exports are unchanged.'
                    )
            check_cancelled(check)
            updates['input_snapshot'] = [_captured(a) for a in selected]
            warnings.extend(
                f'Source {asset.pk} was explicitly designated Other and is excluded from automatic analysis and rendering.'
                for asset in selected if asset.role == MediaAsset.OTHER
            )
            _require(any(a.role == MediaAsset.GAMEPLAY for a in selected), 'At least one gameplay recording is required.')
            run.input_snapshot = updates['input_snapshot']
            checkpoint = {'sources': run.input_snapshot}
            _complete(run, phase, job, checkpoint, updates, warnings)
            committed = True
            return
        _validate_guided_inputs(run, check)
        for prior in run.phases.filter(position__lt=phase.position):
            _checkpoint(run, prior.name, check)
        if job.requires_retry_validation:
            if phase.name == 'render':
                published = phase.jobs.filter(
                    job_type=VideoJob.RENDER, status=VideoJob.COMPLETED,
                ).order_by('-pk').first()
                if published:
                    checkpoint = {'job_id': published.pk, 'output': published.output_relative_path,
                                  'sha256': published.output_sha256}
                    _complete(
                        run, phase, published, checkpoint, {},
                        ['Recovered a checksum-verified published MP4 without rendering again.'],
                        owner_job=job,
                    )
                    committed = True
                    return
            _requeue_validated_retry(run, phase, job)
            committed = True
            return
        if phase.name == 'sources':
            uncertain, proposal, evidence = _source_proposal(run)
            if run.decision.get('kind') == 'sources' and 'answer' in run.decision:
                proposal, uncertain = run.decision['answer'], False
            if uncertain:
                _pause(run, phase, job, 'sources', {'proposal': proposal, 'evidence': evidence})
                committed = True
                return
            _validate_source_answer(run, proposal)
            updates['pairing_snapshot'] = proposal
            checkpoint = proposal
            warnings.append('Pairing/order use embedded metadata hints, never verified synchronization.')
        elif phase.name == 'preflight':
            _provider(run)
            coverage_plan([a for a in _assets(run) if a.role != MediaAsset.OTHER])
            checkpoint = {'model': run.request['model'], 'capabilities': ['completion', 'vision']}
        elif phase.name == 'analysis':
            _provider(run)  # recheck before expensive work, including retries
            checkpoint, warnings = _analyze(run, job, check)
        elif phase.name == 'draft':
            plan, checkpoint, warnings = _draft(run, job, _provider(run), check)
            updates['clip_snapshot'] = plan
        elif phase.name == 'track_revision':
            _validate_revision_source(run, check)
            checkpoint = _write_artifact(run, job, run.clip_snapshot)
            warnings.append('Validated include/trim/gain changes; no model or source analysis was called.')
        elif phase.name == 'render':
            result = render_video_run(
                run, job, snapshot_adapter=lambda value: run_snapshot_adapter(value, cancel_check=check),
                attempt=job.pk, validate_consent_locked=_guided_preparation,
                validate_consent_unlocked=lambda: _validate_guided_inputs(run, check),
            )
            checkpoint = {
                'job_id': job.pk, 'output': result.output_relative_path,
                'sha256': VideoJob.objects.get(pk=job.pk).output_sha256,
            }
            warnings = list(result.warnings)
        else:
            raise AutoRunError('Unsupported automated workflow phase.')
        check_cancelled(check)
        _complete(run, phase, job, checkpoint, updates, warnings)
        committed = True
    except (ProcessShutdownUnconfirmed, jobs.JobCancellationUnconfirmed):
        shutdown_unconfirmed = True
        raise  # Never turn uncertainty into cancellation or a retryable failure.
    except (ProcessCancelled, jobs.JobCancellationAcknowledged):
        _cleanup_attempt(run, job, copied)
        with transaction.atomic():
            lock_project(run.project_id)
            run.refresh_from_db()
            _cancel_idle(run)
        raise jobs.JobCancellationAcknowledged()
    except Exception as exc:
        # Never persist raw exceptions, filenames/paths, transcripts or provider text.
        safe = str(exc) if isinstance(exc, AutoRunError) else (
            'This phase failed safely. Check local model/transcription setup, source availability, storage and limits, then retry.'
        )
        with transaction.atomic():
            lock_project(run.project_id)
            # Lock the job before deciding between failure and cancellation.
            # A request accepted first must not leave a failed phase with an
            # unacknowledged running job.
            current_job = VideoJob.objects.select_for_update().get(pk=job.pk)
            if current_job.worker_token != job.worker_token:
                shutdown_unconfirmed = True  # No cleanup belonging to a different lease.
                return
            if current_job.error_message == jobs.SHUTDOWN_UNCONFIRMED_MESSAGE:
                shutdown_unconfirmed = True
                raise jobs.JobCancellationUnconfirmed(jobs.SHUTDOWN_UNCONFIRMED_MESSAGE) from exc
            # Cancellation wins over errors; acknowledgement follows cleanup below.
            if current_job.status == VideoJob.RUNNING and current_job.cancel_requested_at is not None:
                _cleanup_attempt(run, job, copied)
                run.refresh_from_db()
                _cancel_idle(run)
            else:
                phase.refresh_from_db()
                jobs.transition_phase(run.project_id, phase.pk, phase.revision, VideoRunPhase.FAILED, safe_error=safe)
                run.refresh_from_db()
                if run.status == VideoRun.RUNNING:
                    run.safe_error = safe
                    run.decision = {'kind': 'retry', 'phase_id': phase.pk}
                    if copied:
                        run.warnings = list(dict.fromkeys([*run.warnings,
                            'Verified imported copies are retained for safe reuse; no partial source snapshot was applied.',
                        ]))
                    run.save(update_fields=['safe_error', 'decision', 'warnings'])
                    jobs.transition_run(run.project_id, run.pk, run.revision, VideoRun.AWAITING_DECISION)
                job_failed = VideoJob.objects.filter(pk=job.pk, status=VideoJob.RUNNING, cancel_requested_at__isnull=True).update(
                    status=VideoJob.FAILED, message='Automated phase failed.', error_message=safe, completed_at=timezone.now(),
                )
                if job_failed:
                    fields = None
                    if isinstance(exc, ModelValidationError) and exc.category in {
                        'invalid_model_json', 'plan_validation', 'unsupported_capability',
                    }:
                        fields = {'error_category': exc.category}
                    jobs.diagnostic_event('job.failed', **jobs._job_ids(job), fields=fields,
                                          exception=exc, severity='ERROR')
        if check():
            raise jobs.JobCancellationAcknowledged()
    finally:
        if not committed and not shutdown_unconfirmed:
            _cleanup_attempt(run, job, copied)


def _cleanup_attempt(run, job, copied):
    directory = _attempt_dir(run, job.pk)
    if directory.exists():
        shutil.rmtree(directory)
    # Imports/ownership receipts are individually durable, not temporary phase
    # artifacts. Never delete a managed path merely because a DB row is absent.


def _requeue_validated_retry(run, phase, job):
    """Content validation ran before this short, cancellation-aware hand-off."""
    with transaction.atomic():
        lock_project(run.project_id)
        _require(VideoRun.objects.filter(
            pk=run.pk, revision=run.revision, status=VideoRun.RUNNING,
        ).exists(), 'The run changed during retry validation.')
        _guided_preparation(run)
        if run.input_snapshot:
            _validate_inputs_metadata(run)
        _finish_job(job, 'Retry validation completed; phase queued.')
        _require(VideoRunPhase.objects.filter(
            pk=phase.pk, run=run, status=VideoRunPhase.RUNNING, revision=phase.revision,
        ).update(status=VideoRunPhase.PENDING, started_at=None, revision=F('revision') + 1),
                 'The phase changed during retry validation.')
        _queue(run, phase)


def _complete(run, phase, job, checkpoint, updates, warnings, *, owner_job=None):
    """Hash/read outside locks, then short metadata/revision/CAS publication."""
    _outside_transaction()
    for field, value in updates.items():
        setattr(run, field, value)
    owner = owner_job or job
    _validate_guided_inputs(run, lambda: jobs.cancellation_requested(owner.pk))
    validated = jobs._validated_checkpoint(
        checkpoint, _validator(run, phase.name, lambda: jobs.cancellation_requested(owner.pk)),
    )
    prior_versions = list(run.phases.filter(position__lt=phase.position).values_list('pk', 'revision', 'status'))
    with transaction.atomic():
        lock_project(run.project_id)
        current = VideoRun.objects.select_for_update().get(pk=run.pk)
        _require(current.status == VideoRun.RUNNING and current.revision == run.revision,
                 'The run changed while this phase was executing.')
        _guided_preparation(current)
        _require(list(run.phases.filter(position__lt=phase.position).values_list('pk', 'revision', 'status')) == prior_versions,
                 'An earlier phase changed during validation.')
        _validate_inputs_metadata(run)
        if owner_job is not None:
            _finish_job(owner_job, 'Retry validation recovered the verified MP4.')
        if phase.name != 'render':
            _finish_job(job, 'Automated phase completed.')
        else:
            _require(_checkpoint_schema(run, 'render', validated), 'The MP4 publication record changed.')
        run.warnings = list(dict.fromkeys([*run.warnings, *warnings]))
        run.decision, run.safe_error = {}, ''
        run.save(update_fields=[*updates, 'warnings', 'decision', 'safe_error'])
        phase.warnings = warnings
        phase.save(update_fields=['warnings'])
        _require(jobs.complete_phase(
            run.project_id, phase.pk, phase.revision, validated, lambda value: value == validated,
        ), 'The phase changed before checkpoint completion.')
        if phase.name == 'render':
            _require(jobs.transition_run(run.project_id, run.pk, run.revision, VideoRun.COMPLETED),
                     'The run changed before export completion.')
        else:
            _queue(run, run.phases.get(position=phase.position + 1))
