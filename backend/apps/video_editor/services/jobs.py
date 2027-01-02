import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import timedelta
from functools import wraps

from django.db import DatabaseError, IntegrityError, OperationalError, close_old_connections, connection, transaction
from django.db.models import Exists, F, OuterRef
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.core.diagnostics import diagnostic_correlation, log_event
from apps.video_editor.models import VideoJob, VideoRun, VideoRunPhase
from .audio_analysis import analyze_audio_job
from .drafting import DraftAutoApprovalError, draft_job
from .frames import extract_frames_job
from .render import render_job
from .render_snapshot import capture_render_snapshot, snapshot_hash
from .render_options import (
    ExternalGraphicsDisabled, GRAPHICS_DISABLED_MESSAGE, require_graphics_options_enabled,
    validate_graphics_options, validate_render_options,
)
from .transcription import transcribe_job
from .workflow import lock_project
from .process_runner import ProcessShutdownUnconfirmed, process_diagnostic_context, process_shutdown_guard

LEASE_SECONDS = 120
HEARTBEAT_SECONDS = 15
LEGACY_JOB_FAILURE_MESSAGE = (
    'This video job failed. Check local tools, model setup, source availability and storage, '
    'then queue it again. An administrator can inspect private diagnostics.'
)
SHUTDOWN_UNCONFIRMED_MESSAGE = 'Process shutdown is unconfirmed; operator verification is required.'


def diagnostic_event(event_type, *, project_id=None, run_id=None, phase_id=None,
                     job_id=None, fields=None, exception=None, severity='INFO'):
    """Emit only after commit; a diagnostic failure must never affect a job."""
    def emit():
        try:
            log_event(event_type, 'video_editor', project_id=project_id, run_id=run_id,
                      phase_id=phase_id, job_id=job_id, fields=fields,
                      exception=exception, severity=severity)
        except Exception:
            pass

    try:
        transaction.on_commit(emit, robust=True)
    except Exception:
        pass


def _job_ids(job):
    ids = {'project_id': job.project_id, 'job_id': job.pk}
    try:
        if job.phase_id and job.phase.run.project_id == job.project_id:
            ids.update(phase_id=job.phase_id, run_id=job.phase.run_id)
    except Exception:
        pass
    return ids


@contextmanager
def _safe_correlation(ids):
    """Diagnostics must not prevent execution or mask its exception."""
    scope = None
    try:
        # None inherits an outer scope; invalid sentinels instead mask missing
        # run/phase IDs for standalone jobs.
        scope = diagnostic_correlation(**{'run_id': 0, 'phase_id': 0, **ids})
        scope.__enter__()
    except Exception:
        scope = None
    try:
        yield
    finally:
        if scope is not None:
            try:
                scope.__exit__(None, None, None)
            except Exception:
                pass


def _phase_event(event_type, project_id, phase_id, *, exception=None):
    def emit():
        try:
            phase = VideoRunPhase.objects.filter(pk=phase_id, run__project_id=project_id).values(
                'run_id', 'name',
            ).first()
            if phase:
                diagnostic_event(event_type, project_id=project_id, run_id=phase['run_id'],
                                 phase_id=phase_id, fields={'phase': phase['name']}, exception=exception)
        except Exception:
            pass
    try:
        transaction.on_commit(emit, robust=True)
    except Exception:
        pass


def _job_event(event_type, project_id, job_id):
    def emit():
        try:
            job = VideoJob.objects.select_related('phase__run').filter(
                project_id=project_id, pk=job_id,
            ).first()
            if job:
                diagnostic_event(event_type, **_job_ids(job))
        except Exception:
            pass
    try:
        transaction.on_commit(emit, robust=True)
    except Exception:
        pass


def _queued(job):
    diagnostic_event('job.queued', **_job_ids(job))
    return job


@contextmanager
def job_execution_guard(project_id, job_id):
    """Exclusive local/shared-managed-storage ownership, released on process death.

    Workers using a database MUST share its managed storage and reliable OS file
    locks. Never unlink these tiny lock files: replacing an inode defeats locks.
    Lease age alone is not evidence that a worker is dead or safe to reclaim.
    """
    from .media import storage_root
    from uuid import UUID
    root = storage_root()
    directory = root / '.worker-leases' / str(UUID(str(project_id)))
    if directory.resolve() != directory:
        raise RuntimeError('Worker lease storage must not contain symbolic links.')
    directory.mkdir(parents=True, exist_ok=True)
    if type(job_id) is not int or job_id < 1:
        raise ValueError('Invalid worker job identifier.')
    path = directory / f'{job_id}.lock'
    if path.is_symlink():
        raise RuntimeError('Worker lease must not be a symbolic link.')
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    acquired = False
    try:
        if os.name == 'nt':
            import msvcrt
            if os.fstat(fd).st_size == 0:
                os.write(fd, b'0')
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                acquired = True
            except OSError as exc:
                if exc.errno not in (11, 13, 36):
                    raise
        elif os.name == 'posix':
            import fcntl
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError:
                pass
        else:
            raise RuntimeError('This platform has no supported worker ownership lock.')
        yield acquired
    finally:
        if acquired:
            if os.name == 'nt':
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def heartbeat_job(job_id, worker_token, *, now=None):
    """Renew only this attempt's running lease; a stale token cannot revive it."""
    now = timezone.now() if now is None else now
    return bool(VideoJob.objects.filter(
        pk=job_id, status=VideoJob.RUNNING, worker_token=worker_token,
    ).exclude(worker_token='').update(
        heartbeat_at=now, lease_expires_at=now + timedelta(seconds=LEASE_SECONDS),
    ))


@contextmanager
def _heartbeating(job_id, worker_token):
    stopped = threading.Event()

    def renew():
        close_old_connections()
        try:
            while not stopped.wait(HEARTBEAT_SECONDS):
                try:
                    if not heartbeat_job(job_id, worker_token):
                        break
                except DatabaseError:
                    # Busy database is not proof of death. The execution lock
                    # still prevents recovery, including during native inference.
                    close_old_connections()
        finally:
            close_old_connections()

    thread = threading.Thread(target=renew, name=f'video-heartbeat-{job_id}', daemon=True)
    thread.start()
    try:
        yield
    finally:
        stopped.set()
        thread.join()


def recover_interrupted_runs(project_id=None, *, now=None, limit=20):
    """Bounded worker polling hook; pause interrupted runs, never auto-retry."""
    from .automated_run import recover_interrupted_job
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('Recovery batch must contain between one and 100 jobs.')
    now = timezone.now() if now is None else now
    candidates = VideoJob.objects.filter(
        phase__run__auto_authorized=True,
        phase__run__status__in=(VideoRun.QUEUED, VideoRun.RUNNING),
        phase__status__in=(VideoRunPhase.PENDING, VideoRunPhase.RUNNING),
        status__in=(VideoJob.RUNNING, VideoJob.COMPLETED, VideoJob.FAILED),
        lease_expires_at__lte=now,
    ).exclude(worker_token='').exclude(
        error_message=SHUTDOWN_UNCONFIRMED_MESSAGE,
    ).order_by('lease_expires_at', 'pk')
    if project_id is not None:
        candidates = candidates.filter(project_id=project_id)
    recovered = []
    for pk, owner_project in list(candidates.values_list('pk', 'project_id')[:limit]):
        if recover_interrupted_job(owner_project, pk, now=now):
            recovered.append(pk)
    return recovered


class QueueConflict(Exception):
    pass


class JobCancellationAcknowledged(Exception):
    """Handler has stopped all owned work and cleaned up before raising this."""


class JobCancellationUnconfirmed(RuntimeError):
    """Handler unwound, but external child shutdown still needs verification."""


def request_job_cancellation(project_id, job_id):
    """Request cancellation in project scope; return the current status or None.

    Queued jobs are terminal immediately. Running jobs keep their active slot;
    only a cooperative handler can acknowledge cancellation.
    """
    jobs = VideoJob.objects.filter(project_id=project_id, pk=job_id)
    now = timezone.now()
    if jobs.filter(status=VideoJob.QUEUED).update(
        status=VideoJob.CANCELLED, cancel_requested_at=now, completed_at=now,
        message='Cancelled before starting.',
    ):
        queued = jobs.select_related('phase__run').first()
        if queued:
            diagnostic_event('job.cancellation_requested', **_job_ids(queued))
            diagnostic_event('job.cancelled', **_job_ids(queued))
        if queued and queued.phase_id and queued.phase.run.auto_authorized:
            from .automated_run import acknowledge_queued_cancellation
            acknowledge_queued_cancellation(queued)
        return VideoJob.CANCELLED
    requested = jobs.filter(status=VideoJob.RUNNING, cancel_requested_at__isnull=True).update(
        cancel_requested_at=now,
    )
    if requested:
        _job_event('job.cancellation_requested', project_id, job_id)
    return jobs.values_list('status', flat=True).first()


def cancel_queued_standalone_job(project_id, job_id):
    """Cancel only an unclaimed standalone job; never request running cancellation."""
    candidates = VideoJob.objects.filter(
        project_id=project_id, pk=job_id, phase__isnull=True,
    ).exclude(job_type=VideoJob.AUTO_RUN)
    now = timezone.now()
    if candidates.filter(status=VideoJob.QUEUED).update(
        status=VideoJob.CANCELLED, cancel_requested_at=now, completed_at=now,
        message='Cancelled before starting.',
    ):
        _job_event('job.cancellation_requested', project_id, job_id)
        _job_event('job.cancelled', project_id, job_id)
        return VideoJob.CANCELLED
    return candidates.values_list('status', flat=True).first()


def cancellation_requested(job_id):
    """Cooperative handler polling point; does not stop any child process."""
    return VideoJob.objects.filter(
        pk=job_id, status=VideoJob.RUNNING, cancel_requested_at__isnull=False,
    ).exists()


def _validated_checkpoint(checkpoint, validator):
    # Checkpoints are structured metadata, never unbounded media or model output.
    try:
        encoded = json.dumps(checkpoint, allow_nan=False, ensure_ascii=False)
        if len(encoded.encode('utf-8')) > 65536:
            raise ValueError('Checkpoint is too large.')
        value = json.loads(encoded)
        if validator(value) is not True:
            raise ValueError('Checkpoint validation failed.')
        if value != json.loads(encoded):
            raise ValueError('Checkpoint validator mutated its input.')
        return json.loads(encoded)
    except (TypeError, OverflowError, RecursionError) as exc:
        raise ValueError('Invalid checkpoint.') from exc


def _safe_error(value):
    if not isinstance(value, str) or len(value) > 500:
        raise ValueError('Safe error must be a string of at most 500 characters.')
    return value


def transition_run(project_id, run_id, expected_revision, to_status, *, safe_error=''):
    """Compare-and-set a nonterminal run; terminal runs cannot be reopened."""
    sources = {
        VideoRun.RUNNING: (VideoRun.QUEUED, VideoRun.AWAITING_DECISION),
        VideoRun.AWAITING_DECISION: (VideoRun.QUEUED, VideoRun.RUNNING),
        VideoRun.COMPLETED: (VideoRun.RUNNING,),
        VideoRun.FAILED: (VideoRun.QUEUED, VideoRun.RUNNING, VideoRun.AWAITING_DECISION),
        VideoRun.CANCELLED: (VideoRun.QUEUED, VideoRun.RUNNING, VideoRun.AWAITING_DECISION),
    }
    if to_status not in sources:
        raise ValueError('Unsupported run transition.')
    values = {'status': to_status, 'revision': F('revision') + 1}
    if to_status == VideoRun.RUNNING:
        values['started_at'] = Coalesce('started_at', timezone.now())
    elif to_status != VideoRun.AWAITING_DECISION:
        values.update(completed_at=timezone.now(), safe_error=_safe_error(safe_error))
        if to_status == VideoRun.COMPLETED:
            values['progress'] = 100
    updated = bool(VideoRun.objects.filter(
        pk=run_id, project_id=project_id, revision=expected_revision,
        status__in=sources[to_status],
    ).update(**values))
    event = {
        VideoRun.RUNNING: 'run.started', VideoRun.COMPLETED: 'run.completed',
        VideoRun.FAILED: 'run.failed', VideoRun.CANCELLED: 'run.cancelled',
        VideoRun.AWAITING_DECISION: 'run.decision_required',
    }.get(to_status)
    if updated and event:
        diagnostic_event(event, project_id=project_id, run_id=run_id)
    return updated


def transition_phase(project_id, phase_id, expected_revision, to_status, *, safe_error=''):
    """Start or terminalize a phase; completion and retry use dedicated APIs."""
    sources = {
        VideoRunPhase.RUNNING: (VideoRunPhase.PENDING,),
        VideoRunPhase.AWAITING_DECISION: (VideoRunPhase.RUNNING,),
        VideoRunPhase.PENDING: (VideoRunPhase.AWAITING_DECISION,),
        VideoRunPhase.FAILED: (VideoRunPhase.PENDING, VideoRunPhase.RUNNING),
        VideoRunPhase.CANCELLED: (
            VideoRunPhase.PENDING, VideoRunPhase.RUNNING, VideoRunPhase.AWAITING_DECISION,
        ),
    }
    if to_status not in sources:
        raise ValueError('Unsupported phase transition.')
    values = {'status': to_status, 'revision': F('revision') + 1}
    if to_status == VideoRunPhase.RUNNING:
        values['started_at'] = timezone.now()
    elif to_status not in (VideoRunPhase.AWAITING_DECISION, VideoRunPhase.PENDING):
        values.update(completed_at=timezone.now(), safe_error=_safe_error(safe_error))
    updated = bool(VideoRunPhase.objects.filter(
        pk=phase_id, run__project_id=project_id, revision=expected_revision,
        status__in=sources[to_status],
    ).update(**values))
    event = {
        VideoRunPhase.RUNNING: 'phase.started', VideoRunPhase.FAILED: 'phase.failed',
        VideoRunPhase.CANCELLED: 'phase.cancelled',
    }.get(to_status)
    if updated and event:
        _phase_event(event, project_id, phase_id)
    return updated


def complete_phase(project_id, phase_id, expected_revision, checkpoint, validator):
    """Validate metadata before a running phase is atomically completed."""
    value = _validated_checkpoint(checkpoint, validator)
    now = timezone.now()
    updated = bool(VideoRunPhase.objects.filter(
        pk=phase_id, run__project_id=project_id, revision=expected_revision,
        status=VideoRunPhase.RUNNING,
    ).update(
        status=VideoRunPhase.COMPLETED, checkpoint=value, checkpoint_validated_at=now,
        completed_at=now, progress=100, revision=F('revision') + 1,
    ))
    if updated:
        _phase_event('phase.completed', project_id, phase_id)
    return updated


def reusable_checkpoint(project_id, phase_id, validator):
    """Revalidate a completed checkpoint against current inputs/artifacts on retry."""
    phase = VideoRunPhase.objects.filter(
        pk=phase_id, run__project_id=project_id,
        status=VideoRunPhase.COMPLETED, checkpoint_validated_at__isnull=False,
    ).first()
    if phase is None:
        return None
    checkpoint = _validated_checkpoint(phase.checkpoint, validator)
    if not VideoRunPhase.objects.filter(
        pk=phase.pk, status=VideoRunPhase.COMPLETED, revision=phase.revision,
        run__project_id=project_id, checkpoint_validated_at__isnull=False,
    ).exists():
        return None
    return checkpoint


def retry_phase(
    project_id, phase_id, expected_revision, *, validate_retry, checkpoints=(),
    to_status=VideoRunPhase.PENDING,
):
    """Retry failed/cancelled phase after input and selected checkpoint revalidation.

    checkpoints is an iterable of (earlier_phase_id, validator) pairs. An empty
    iterable means restart from scratch; callers must not reuse unlisted results.
    """
    if to_status not in (VideoRunPhase.PENDING, VideoRunPhase.RUNNING):
        raise ValueError('Retry must enter pending or running.')
    with transaction.atomic():
        phase = VideoRunPhase.objects.select_for_update().filter(
            pk=phase_id, run__project_id=project_id, revision=expected_revision,
            status__in=(VideoRunPhase.FAILED, VideoRunPhase.CANCELLED),
        ).first()
        if phase is None:
            return False
        run_id, position, previous_status = phase.run_id, phase.position, phase.status
        if phase.jobs.filter(status__in=(VideoJob.QUEUED, VideoJob.RUNNING)).exists():
            return False
        if validate_retry(phase) is not True:
            raise ValueError('Retry input validation failed.')
        seen = set()
        for checkpoint_id, validator in checkpoints:
            if checkpoint_id in seen:
                raise ValueError('Duplicate retry checkpoint.')
            seen.add(checkpoint_id)
            prior = VideoRunPhase.objects.select_for_update().filter(
                pk=checkpoint_id, run_id=run_id, position__lt=position,
                status=VideoRunPhase.COMPLETED, checkpoint_validated_at__isnull=False,
            ).first()
            if prior is None:
                raise ValueError('Retry checkpoint is not a validated earlier completed phase.')
            _validated_checkpoint(prior.checkpoint, validator)
        active_jobs = VideoJob.objects.filter(
            phase_id=OuterRef('pk'), status__in=(VideoJob.QUEUED, VideoJob.RUNNING),
        )
        updated = bool(VideoRunPhase.objects.filter(
            pk=phase_id, run__project_id=project_id, run_id=run_id,
            position=position, revision=expected_revision, status=previous_status,
        ).filter(~Exists(active_jobs)).update(
            status=to_status, revision=F('revision') + 1, checkpoint=None,
            checkpoint_validated_at=None, started_at=timezone.now() if to_status == VideoRunPhase.RUNNING else None,
            completed_at=None, progress=None, safe_error='',
        ))
        if updated:
            diagnostic_event('phase.retry_requested', project_id=project_id, run_id=run_id,
                             phase_id=phase_id, fields={'phase': phase.name})
        return updated


def _queue_error(exc):
    if isinstance(exc, IntegrityError):
        return QueueConflict('A job of this type is already queued or running for this project.')
    if isinstance(exc, OperationalError) and any(word in str(exc).lower() for word in ('locked', 'busy')):
        return QueueConflict('The video project is busy; please retry.')
    return exc


def enqueue_render(project, options=None, graphics=None):
    require_graphics_options_enabled(graphics)
    try:
        with transaction.atomic():
            lock_project(project.pk)
            project.refresh_from_db()
            snapshot = capture_render_snapshot(project, options, graphics=graphics)
            return _queued(VideoJob.objects.create(
                project=project, job_type=VideoJob.RENDER,
                render_snapshot=snapshot, render_snapshot_hash=snapshot_hash(snapshot),
            ))
    except (IntegrityError, OperationalError) as exc:
        raise _queue_error(exc) from exc


def enqueue_transcription(asset):
    return _queued(VideoJob.objects.create(
        project=asset.project, asset=asset, job_type=VideoJob.TRANSCRIBE,
    ))


def enqueue_frame_extraction(asset, interval_seconds):
    return _queued(VideoJob.objects.create(
        project=asset.project, asset=asset, job_type=VideoJob.EXTRACT_FRAMES,
        frame_interval_seconds=interval_seconds,
    ))


def enqueue_audio_analysis(asset, loud_threshold_db, quiet_threshold_db):
    return _queued(VideoJob.objects.create(
        project=asset.project, asset=asset, job_type=VideoJob.ANALYZE_AUDIO,
        audio_loud_threshold_db=loud_threshold_db, audio_quiet_threshold_db=quiet_threshold_db,
    ))


def enqueue_draft(
    asset, include_vision=False, include_graphics=False, auto_approve=False,
    render_options=None, graphics_options=None,
):
    render_options = validate_render_options(render_options)
    graphics_options = validate_graphics_options(graphics_options)
    require_graphics_options_enabled(graphics_options)
    if any(
        graphics_options[slot] is not None and render_options[slot] != 'none'
        for slot in ('intro', 'outro')
    ):
        raise ValueError('Choose one graphics source per intro/outro slot.')
    try:
        with transaction.atomic():
            job = VideoJob(
                project=asset.project, asset=asset, job_type=VideoJob.DRAFT,
                include_vision=include_vision, include_graphics=include_graphics,
                auto_approve=auto_approve,
                draft_render_options=render_options,
                draft_graphics_options={
                    slot: (
                        item if item is not None
                        else {'preset_id': 'none', 'duration_seconds': 2}
                    )
                    for slot, item in graphics_options.items()
                },
            )
            if auto_approve:
                from .drafting import _auto_fence, _auto_manifest
                if include_vision:
                    raise DraftAutoApprovalError('vision')
                if connection.vendor != 'sqlite':
                    raise DraftAutoApprovalError('backend')
                _auto_fence(asset.project_id)
                job.consent_manifest = _auto_manifest(job)
            return _queued(VideoJob.objects.create(
                project=job.project, asset=job.asset, job_type=job.job_type,
                include_vision=job.include_vision, include_graphics=job.include_graphics,
                auto_approve=job.auto_approve, draft_render_options=job.draft_render_options,
                draft_graphics_options=job.draft_graphics_options,
                consent_manifest=job.consent_manifest,
            ))
    except (IntegrityError, OperationalError) as exc:
        raise _queue_error(exc) from exc


def run_next_job():
    job = VideoJob.objects.select_related('phase__run').filter(
        status=VideoJob.QUEUED,
    ).order_by('created_at', 'pk').first()
    if job is None:
        return False
    with job_execution_guard(job.project_id, job.pk) as acquired:
        if not acquired:
            diagnostic_event('worker.claim_rejected', **_job_ids(job), fields={'outcome': 'blocked'})
            return False
        token, now = uuid.uuid4().hex, timezone.now()
        try:
            claimed = VideoJob.objects.filter(pk=job.pk, status=VideoJob.QUEUED).update(
                status=VideoJob.RUNNING,
                progress=None if job.job_type == VideoJob.AUTO_RUN or job.phase_id else 1,
                message='Starting job', started_at=now, worker_token=token,
                heartbeat_at=now, lease_expires_at=now + timedelta(seconds=LEASE_SECONDS),
            )
        except OperationalError as exc:
            if any(word in str(exc).lower() for word in ('locked', 'busy')):
                diagnostic_event('worker.claim_rejected', **_job_ids(job), fields={'outcome': 'blocked'})
                return False
            raise
        if not claimed:
            diagnostic_event('worker.claim_rejected', **_job_ids(job), fields={'outcome': 'failure'})
            return False
        try:
            with _safe_correlation(_job_ids(job)):
                diagnostic_event('job.claimed', **_job_ids(job))
                diagnostic_event('job.started', **_job_ids(job))
                with _heartbeating(job.pk, token), process_diagnostic_context(**_job_ids(job)):
                    return _execute_claimed_job(job, token)
        finally:
            # Graceful interruption has already unwound/reaped owned work.
            # SIGKILL cannot run this; its last bounded lease must expire first.
            VideoJob.objects.filter(pk=job.pk, worker_token=token).update(lease_expires_at=timezone.now())


def _finish_failed_standalone(job_id, token, message, safe_error):
    """Retry only SQLite contention, always outside the failed transaction.

    Persistent failure propagates: no terminal outcome is claimed or lease taken.
    """
    for attempt in range(3):
        try:
            return _finish_failed_standalone_once(job_id, token, message, safe_error)
        except OperationalError as exc:
            cause = exc.__cause__
            code = getattr(cause, 'sqlite_errorcode', None)
            busy = isinstance(cause, sqlite3.Error) and type(code) is int and (code & 255) in (
                sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
            )
            if not busy or attempt == 2:
                raise
            diagnostic_event(
                'job.terminalization_retry', job_id=job_id, fields={'attempt': attempt + 1},
                exception=exc, severity='WARNING',
            )
            time.sleep(0.05 * (attempt + 1))


def _finish_failed_standalone_once(job_id, token, message, safe_error):
    """After handler cleanup, serialize cancellation against failure publication."""
    with transaction.atomic():
        owned = VideoJob.objects.filter(
            pk=job_id, phase__isnull=True, worker_token=token, status=VideoJob.RUNNING,
        )
        if not owned.update(status=F('status')):
            return None  # Never take over another worker or reopen a terminal job.
        if owned.filter(cancel_requested_at__isnull=False).update(
            status=VideoJob.CANCELLED, completed_at=timezone.now(), message='Cancelled.',
            error_message='The handler failed while cancellation was requested. Inspect private diagnostics.',
        ):
            return VideoJob.CANCELLED
        if owned.filter(cancel_requested_at__isnull=True).update(
            status=VideoJob.FAILED, completed_at=timezone.now(), message=message, error_message=safe_error,
        ):
            return VideoJob.FAILED
        return None


def _with_claimed_process_guard(handler):
    @wraps(handler)
    def guarded(job, token):
        def pending():
            with transaction.atomic(durable=True):
                if not VideoJob.objects.filter(pk=job.pk, worker_token=token, status=VideoJob.RUNNING).update(
                    error_message=SHUTDOWN_UNCONFIRMED_MESSAGE,
                ):
                    raise RuntimeError('Worker ownership changed before process launch.')

        def confirmed():
            VideoJob.objects.filter(
                pk=job.pk, worker_token=token, status=VideoJob.RUNNING,
                error_message=SHUTDOWN_UNCONFIRMED_MESSAGE,
            ).update(error_message='')

        with process_shutdown_guard(pending, confirmed):
            return handler(job, token)
    return guarded


@_with_claimed_process_guard
def _execute_claimed_job(job, token):
    job_id = job.pk

    def unconfirmed(exc):
        VideoJob.objects.filter(pk=job_id, worker_token=token, status=VideoJob.RUNNING).update(
            message=SHUTDOWN_UNCONFIRMED_MESSAGE, error_message=SHUTDOWN_UNCONFIRMED_MESSAGE,
        )
        diagnostic_event('process.failed', **_job_ids(job), fields={'outcome': 'blocked'},
                         exception=exc, severity='ERROR')

    try:
        if job.job_type == VideoJob.AUTO_RUN or (
            job.job_type == VideoJob.RENDER and job.phase_id
        ):
            from .automated_run import automated_run_job
            automated_run_job(job_id)
        elif job.job_type == VideoJob.RENDER:
            render_job(job_id)
        elif job.job_type == VideoJob.TRANSCRIBE:
            transcribe_job(job_id)
        elif job.job_type == VideoJob.EXTRACT_FRAMES:
            extract_frames_job(job_id)
        elif job.job_type == VideoJob.ANALYZE_AUDIO:
            analyze_audio_job(job_id)
        elif job.job_type == VideoJob.DRAFT:
            draft_job(job_id, worker_token=token)
        else:
            raise RuntimeError(f'Unsupported video job type: {job.job_type}')
    except (JobCancellationUnconfirmed, ProcessShutdownUnconfirmed) as exc:
        # Unwinding Python alone cannot acknowledge unsupervised child shutdown.
        # Keep cancellation pending; do not free its active slot or mark success.
        # Use an existing central event, with an explicitly nonterminal outcome;
        # the former unregistered event name was silently discarded by Core.
        unconfirmed(exc)
    except JobCancellationAcknowledged:
        # This is legal only after the handler has stopped its own work.
        updated = VideoJob.objects.filter(
            pk=job_id, worker_token=token, status=VideoJob.RUNNING, cancel_requested_at__isnull=False,
        ).update(status=VideoJob.CANCELLED, completed_at=timezone.now(), message='Cancelled.')
        if not updated:
            failed = VideoJob.objects.filter(
                pk=job_id, worker_token=token, status=VideoJob.RUNNING, cancel_requested_at__isnull=True,
            ).update(
                status=VideoJob.FAILED, completed_at=timezone.now(),
                message='Video job failed.', error_message='Unexpected cancellation acknowledgement.',
            )
            if failed:
                diagnostic_event('job.failed', **_job_ids(job))
        else:
            diagnostic_event('job.cancelled', **_job_ids(job))
    except Exception as exc:
        # A staging/cleanup exception can mask the original shutdown outcome.
        # The committed pre-launch marker is authoritative until supervision
        # proves shutdown, even when the Python exception has changed.
        if VideoJob.objects.filter(
            pk=job_id, worker_token=token, status=VideoJob.RUNNING,
            error_message=SHUTDOWN_UNCONFIRMED_MESSAGE,
        ).exists():
            unconfirmed(exc)
            return True
        message = {
            VideoJob.TRANSCRIBE: 'Transcription failed.',
            VideoJob.EXTRACT_FRAMES: 'Frame extraction failed.',
            VideoJob.ANALYZE_AUDIO: 'Audio analysis failed.',
            VideoJob.DRAFT: 'Ollama draft failed.',
            VideoJob.RENDER: 'Render failed.',
        }.get(job.job_type, 'Video job failed.')
        if job.phase_id is None:
            # The handler has unwound; retain its actual exception in diagnostics
            # even when cancellation, a terminal transition or ownership loss wins.
            diagnostic_event('job.handler_failed', **_job_ids(job), exception=exc, severity='ERROR')
            try:
                state = _finish_failed_standalone(
                    job_id, token, message,
                    (GRAPHICS_DISABLED_MESSAGE if isinstance(exc, ExternalGraphicsDisabled) else
                     exc.public_message if isinstance(exc, DraftAutoApprovalError) else LEGACY_JOB_FAILURE_MESSAGE),
                )
            except DatabaseError as database_failure:
                diagnostic_event(
                    'job.terminalization_failed', **_job_ids(job),
                    fields={'outcome': 'unresolved'}, exception=database_failure, severity='ERROR',
                )
                raise
            if state == VideoJob.CANCELLED:
                diagnostic_event('job.cancelled', **_job_ids(job))
            elif state == VideoJob.FAILED:
                diagnostic_event('job.failed', **_job_ids(job), exception=exc, severity='ERROR')
            return True
        updated = VideoJob.objects.filter(
            pk=job_id, worker_token=token, status=VideoJob.RUNNING, cancel_requested_at__isnull=True,
        ).update(
            status=VideoJob.FAILED, message=message,
            error_message=(
                'Automated run failed. Inspect the run status and retry after correcting setup or inputs.'
                if job.phase_id else (
                    exc.public_message if isinstance(exc, DraftAutoApprovalError)
                    else LEGACY_JOB_FAILURE_MESSAGE
                )
            ), completed_at=timezone.now(),
        )
        if updated:
            diagnostic_event('job.failed', **_job_ids(job), exception=exc, severity='ERROR')
    else:
        try:
            status = VideoJob.objects.filter(pk=job_id, worker_token=token).values_list('status', flat=True).first()
        except Exception:
            status = None
        if status == VideoJob.COMPLETED:
            diagnostic_event('job.completed', **_job_ids(job))
    return True
