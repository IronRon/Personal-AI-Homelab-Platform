"""Private, bounded, single-host diagnostic event stream.

API: log_event(...) returns True only when written, otherwise False. Invalid
event input is silently rejected; storage/configuration failures additionally
emit a constant, rate-limited stderr warning. No logging from other loggers is
forwarded. event_type, component, severity and categorical fields must match
the module's immutable EVENT_TYPES, COMPONENTS, SEVERITIES and _CATEGORIES.
Event types (prefix followed by each suffix):
  request: started, completed, exception
  worker: started, completed, failed, claim_rejected
  job: queued, claimed, started, completed, failed, cancellation_requested, cancelled
  run: queued, started, completed, failed, cancelled, retry_requested,
       recovery_started, recovery_completed, recovery_blocked, decision_required
  phase: queued, started, completed, failed, cancelled, retry_requested
  process: started, completed, failed, cancelled, timed_out
  frames: cleanup_failed
  ollama: completed, failed
Components: core, http, worker, video_editor, food, assistant.
Severities: DEBUG, INFO, WARNING, ERROR, CRITICAL.
Categorical fields:
  status: started, running, queued, completed, failed, cancelled, blocked,
          pending, skipped, awaiting_decision, unknown
  outcome: success, failure, cancelled, blocked, timeout, interrupted,
           recovered, unknown
  phase: import, sources, preflight, track_revision, pairing, analysis,
         transcription, frames, audio, draft, render, validation, unknown
  operation: chat, capabilities
  error_category: connection, timeout, model_missing, unsupported_capability,
                  context_exhausted, http, invalid_provider_json,
                  invalid_response_envelope, invalid_model_json, plan_validation,
                  resource_exhausted, request_too_large, response_too_large,
                  invalid_request, unknown
Unknown/invalid fields are omitted. attempt/revision (0..1000000), duration_ms
(0..86400000), http_status (100..599) must be exact integers (not bools).
AI owner handoff: emit one terminal ollama.completed or ollama.failed event per
operation via log_event, using component assistant or video_editor and trusted
application IDs where available. Failed emissions use WARNING/ERROR (other
valid severities are promoted to ERROR); outcome uses the existing closed enum.
Use error_category=unknown when the cause is unknown, never guess from raw text.
Optional request_bytes/response_bytes (0..52428800), context_size (0..1048576),
prompt_eval_count/eval_count (0..1000000000), and total_duration_ns,
load_duration_ns, prompt_eval_duration_ns, eval_duration_ns (0..86400000000000)
are exact integers. Caller must supply only trustworthy, validated measurements:
bytes are measured serialized payload sizes, context_size is configured context,
counts/timings are validated provider metadata, duration_ms is elapsed monotonic
time. Omit unavailable/untrustworthy values; never infer tokens from bytes.
No model name, text, URL/headers, provider bodies, prompts, transcripts, paths,
stderr, tokens, credentials or command arguments are accepted as metadata.
This is a schema extension only, not a provider hook, retention or aggregate API.
diagnostic_correlation(*, project_id=None, run_id=None, phase_id=None, job_id=None)
is a context manager for trusted application IDs, never worker tokens/payloads.
Omitted/None IDs inherit the outer scope; invalid IDs are omitted (and mask that
outer ID) without raising. Explicit non-None log_event IDs take precedence and
retain their existing rejection rules. Context resets in finally, including
nested/async use. It does not alter request_id_context or request_id semantics.
Threads have independent context; new async tasks inherit a context snapshot.

diagnostic_terminal(stream=None) installs a process-local observer for its with
scope (default sys.stderr). It renders only TERMINAL_EVENT_TYPES, validated IDs,
phase/status/outcome/duration_ms/error_category. No exception details or other
metadata are rendered. Requests, process chatter, queue/claim-rejection events
and unsupported heartbeat/idle events are not rendered. It observes validated
DTOs even if storage fails, never writes/retries a persistent event, and detaches
only its own handler in finally. It revalidates a bounded plain-JSON snapshot,
not Python objects' string/format methods. Formatted lines enter a 32-entry queue
nonblockingly; a daemon drains it. Full queues drop terminal-only output. Drops
and output failures schedule a constant warning on a separate daemon, at most
once per minute, never writing to a stream on the emitting thread. A blocked
warning stream cannot create more warning threads while its daemon is alive.
Install once per worker process; nested
installation on the same stream shares the observer without duplicate output.
Last detach allows at most 50 ms for draining/join, outside the installation
lock. A permanently blocked stream can leave a daemon alive; at most four
drainers per process are allowed, including detached ones. Further installations
fail open until a drainer exits. Output may arrive after detach or be lost on
exit. This is best effort, not a durable audit; no job/retention hooks are added.
Existing persistent-storage locking/warning behavior is unchanged by this hook.
Time retention uses diagnostic_retention.maintain_diagnostics_tick (dry-run by
default) and an explicit worker timer scheduling API; imports never apply it.
Existing records need no migration. Unknown records/tails are protected: size
eviction requires bounded validation or a matching sealed-file certificate.
Unprovable eviction, partial tails, unsupported names or nonempty backups above
the configured count stop emission rather than destroying data. Existing files
may consequently exceed newly reduced caps; no transition cleanup is performed.
Unresolved retention publication stages use the existing .rotation-* guard.
IDs are positive signed 64-bit integers or canonical lowercase UUID strings;
request_id is UUID only. Explicit IDs must come from trusted application state,
never request headers. If request_id is omitted, the request context is used.
The exception contains only an allowlisted class and up to 12 frames from an
explicit path/function allowlist; messages and arbitrary classes are discarded.
At most 100 traceback nodes are examined. Some legitimate frames are omitted.

read_events(*, limit=50, offset=0, event_type=None, component=None,
severity=None, request_id=None, project_id=None, run_id=None, phase_id=None,
job_id=None, since=None, until=None) returns a dict with events (newest first),
next_offset (integer or None), truncated (bool), unavailable (bool).
Dates are aware datetime objects, inclusive. Invalid arguments raise ValueError.
limit is 1..200, offset 0..1000 (integers or decimal strings). Filters use
the same vocabularies and ID rules as emission. A date may have any UTC offset.
Offsets count matching records in the bounded current snapshot, not stable
cursors: concurrent writes/rotation may shift pages. Reads examine at most
2 MiB and 2000 lines; truncated indicates that older data may be omitted.
Storage errors return unavailable=True with no events. No files are created
by reads. The DTO contains only validated schema fields.

Directory must resolve outside the repository. Settings: DIAGNOSTICS_DIR,
DIAGNOSTICS_MAX_BYTES (4096..52428800), DIAGNOSTICS_BACKUP_COUNT (0..20),
DIAGNOSTICS_LOCK_WAIT_MS (0..2000). Bad settings disable emission, not Django.
Files are opened per event under the same advisory OS lock as rotation/read.
All cooperating processes must use the same directory and settings. POSIX
permissions are 0700/0600; Windows chmod does not enforce private ACLs.
This is not a defense against a hostile local user racing filesystem changes.
Rotation stages the new event before moving retained files and attempts to
roll back rename failures under the lock. A second filesystem error during
rollback can leave retained files in a private .rotation-* directory; manual
recovery is required. Any .rotation-* entry (including a symlink or regular
file) makes reads unavailable and writes fail until resolved; no automatic
recovery or deletion is attempted. Stop all cooperating processes, make a
private backup of the entire diagnostic directory without following symlinks,
and manually inspect and reconcile live files and staging artifacts. After
verifying retained data, securely archive the staging entries outside the log
directory, then restart the processes. Existing artifacts can exceed the
configured retention bound; blocking access prevents this service from
creating additional ones but does not remove existing or external data.
Directory scans fail closed after 1024 entries. If no lock file exists, an
empty-stream read performs a name-only check without creating a lock, and
rechecks under the lock if one appears during that check.
Process/OS crashes during multi-file rotation can also leave an incomplete
layout. No fsync or crash atomicity is promised. A failure reported after
publication can still mean an event was written. Failed partial appends are
truncated where possible; a later writer repairs an incomplete tail.
"""
from contextlib import contextmanager
import contextvars
import datetime as dt
import json
import logging
import os
from pathlib import Path
import queue
import re
import stat
import sys
import tempfile
import threading
import time
import uuid

from django.conf import settings

_REPO = Path(__file__).resolve().parents[3]
_BACKEND = _REPO / 'backend'
_NAME = 'events.jsonl'
_MAX_EVENT = 4096
_READ_BYTES = 2 * 1024 * 1024
_READ_LINES = 2000
_SCAN_ENTRIES = 1024
_WARNING = 'Diagnostics unavailable; events may be lost.\n'
_warning_time = 0.0
_warning_lock = threading.Lock()
_warning_local = threading.local()
_thread_lock = threading.Lock()
request_id_context = contextvars.ContextVar('diagnostic_request_id', default=None)
_correlation_context = contextvars.ContextVar('diagnostic_correlation', default=None)
_terminal_local = threading.local()
_terminal_install_lock = threading.Lock()
_TERMINAL_QUEUE_SIZE = 32
_TERMINAL_JOIN_SECONDS = 0.05
_TERMINAL_MAX_DRAINERS = 4
_TERMINAL_WARNING = 'Terminal diagnostics unavailable; output may be lost.\n'
_terminal_drainers = []
_terminal_warning_lock = threading.Lock()
_terminal_warning_time = None
_terminal_warning_thread = None

# Explicit vocabularies prevent arbitrary user/model text entering the stream.
EVENT_TYPES = frozenset({
    'request.started', 'request.completed', 'request.exception',
    'worker.started', 'worker.completed', 'worker.failed', 'worker.claim_rejected',
    'job.queued', 'job.claimed', 'job.started', 'job.completed', 'job.failed',
    'job.cancellation_requested', 'job.cancelled',
    'run.queued', 'run.started', 'run.completed', 'run.failed', 'run.cancelled',
    'run.retry_requested', 'run.recovery_started', 'run.recovery_completed',
    'run.recovery_blocked', 'run.decision_required',
    'phase.queued', 'phase.started', 'phase.completed', 'phase.failed',
    'phase.cancelled', 'phase.retry_requested',
    'process.started', 'process.completed', 'process.failed',
    'process.cancelled', 'process.timed_out',
    'frames.cleanup_failed',
    'ollama.completed', 'ollama.failed',
})
COMPONENTS = frozenset({'core', 'http', 'worker', 'video_editor', 'food', 'assistant'})
SEVERITIES = frozenset({'DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'})
TERMINAL_EVENT_TYPES = frozenset({
    'worker.started', 'worker.completed', 'worker.failed',
    'job.claimed', 'job.started', 'job.completed', 'job.failed', 'job.cancelled',
    'job.cancellation_requested',
    'run.started', 'run.completed', 'run.failed', 'run.cancelled',
    'run.recovery_started', 'run.recovery_completed', 'run.recovery_blocked',
    'run.decision_required',
    'run.retry_requested',
    'phase.started', 'phase.completed', 'phase.failed', 'phase.cancelled',
    'phase.retry_requested',
    'ollama.completed', 'ollama.failed',
})
_ID_KEYS = ('request_id', 'project_id', 'run_id', 'phase_id', 'job_id')
_CATEGORIES = {
    'status': frozenset({'started', 'running', 'queued', 'completed', 'failed',
                         'cancelled', 'blocked', 'pending', 'skipped',
                         'awaiting_decision', 'unknown'}),
    'outcome': frozenset({'success', 'failure', 'cancelled', 'blocked',
                          'timeout', 'interrupted', 'recovered', 'unknown'}),
    'phase': frozenset({'import', 'sources', 'preflight', 'track_revision',
                        'pairing', 'analysis', 'transcription', 'frames',
                        'audio', 'draft', 'render', 'validation', 'unknown'}),
    'operation': frozenset({'chat', 'capabilities'}),
    'error_category': frozenset({
        'connection', 'timeout', 'model_missing', 'unsupported_capability',
        'context_exhausted', 'http', 'invalid_provider_json',
        'invalid_response_envelope', 'invalid_model_json', 'plan_validation',
        'resource_exhausted', 'request_too_large', 'response_too_large',
        'invalid_request', 'unknown',
    }),
}
_NUMBERS = {'attempt': (0, 1000000), 'revision': (0, 1000000),
            'duration_ms': (0, 86400000), 'http_status': (100, 599),
            'request_bytes': (0, 52428800), 'response_bytes': (0, 52428800),
            'context_size': (0, 1048576),
            'prompt_eval_count': (0, 1000000000), 'eval_count': (0, 1000000000),
            'total_duration_ns': (0, 86400000000000),
            'load_duration_ns': (0, 86400000000000),
            'prompt_eval_duration_ns': (0, 86400000000000),
            'eval_duration_ns': (0, 86400000000000)}
# Only these exact application files can appear in exception frames.
_FRAME_FILES = frozenset({
    'apps/core/diagnostics.py', 'apps/core/diagnostic_middleware.py',
    'apps/core/views.py', 'apps/video_editor/views.py',
    'apps/video_editor/services/automated_run.py',
    'apps/video_editor/services/jobs.py',
    'apps/video_editor/services/render.py',
    'apps/video_editor/services/run_render.py',
    'apps/video_editor/services/frames.py',
    'apps/video_editor/services/audio_analysis.py',
    'apps/video_editor/services/transcription.py',
    'apps/video_editor/services/drafting.py',
    'apps/video_editor/services/process_runner.py',
    'apps/video_editor/management/commands/run_video_worker.py',
    'apps/food/views.py', 'apps/assistant/views.py',
})
_EXCEPTION_CLASSES = frozenset({
    'Exception', 'RuntimeError', 'ValueError', 'TypeError', 'KeyError',
    'LookupError', 'IndexError', 'OSError', 'FileNotFoundError',
    'PermissionError', 'TimeoutError', 'ConnectionError', 'AssertionError',
    'NotImplementedError', 'ArithmeticError', 'ZeroDivisionError',
})
_FRAME_FUNCTIONS = frozenset({
    'home', 'handle', 'process_request', 'process_response', 'process_exception',
    'log_event', '_append', '_event', 'run_next_job', '_execute_claimed_job',
    'automated_run_job', 'create_automated_run', 'retry_automated_run',
    'transition_run', 'transition_phase', 'complete_phase', 'enqueue_render',
    'recover_interrupted_job', 'cancel_automated_run',
    'recover_interrupted_runs', 'request_job_cancellation', 'retry_phase',
    'acknowledge_queued_cancellation', 'resolve_run_decision',
    'render_job', '_render_job', '_render_one_clip', '_render_crossfade',
    '_finalize_job_output', 'render_run_snapshot', 'render_video_run',
    '_render_run', '_render_segment', 'extract_frames_job', '_extract_frame',
    'extract_source_frame', 'analyze_audio_job', 'analyze_recording',
    'analyze_pcm', 'transcribe_job', 'transcribe_recording', 'draft_job',
    'build_draft_chunks', 'parse_draft', 'run_process', 'check_cancelled',
})


def _warn():
    global _warning_time
    if getattr(_warning_local, 'active', False):
        return
    _warning_local.active = True
    try:
        with _warning_lock:
            now = time.monotonic()
            should_warn = not _warning_time or now - _warning_time >= 60
            if should_warn:
                _warning_time = now
        if should_warn:
            try:
                sys.stderr.write(_WARNING)
            except Exception:
                pass
    finally:
        _warning_local.active = False


def _integer(value, low, high):
    if isinstance(value, bool) or not re.fullmatch(r'[0-9]{1,10}', str(value)):
        raise ValueError('invalid integer')
    result = int(value)
    if not low <= result <= high:
        raise ValueError('integer out of bounds')
    return result


def _config():
    raw = settings.DIAGNOSTICS_DIR
    if not isinstance(raw, (str, Path)) or not str(raw).strip():
        raise ValueError('invalid directory')
    directory = Path(raw).expanduser().resolve()
    if directory == _REPO or _REPO in directory.parents:
        raise ValueError('directory inside repository')
    return (directory,
            _integer(settings.DIAGNOSTICS_MAX_BYTES, 4096, 50 * 1024 * 1024),
            _integer(settings.DIAGNOSTICS_BACKUP_COUNT, 0, 20),
            _integer(settings.DIAGNOSTICS_LOCK_WAIT_MS, 0, 2000))


def _id(value, request=False):
    if isinstance(value, int) and not isinstance(value, bool) and not request:
        if 0 < value <= 9223372036854775807:
            return value
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, str) and len(value) == 36:
        parsed = uuid.UUID(value)
        if str(parsed) == value:
            return value
    raise ValueError('invalid id')


@contextmanager
def diagnostic_correlation(*, project_id=None, run_id=None, phase_id=None, job_id=None):
    """Scope trusted IDs; invalid overrides mask outer IDs without raising."""
    ids = dict(_correlation_context.get() or {})
    for key, value in dict(project_id=project_id, run_id=run_id,
                           phase_id=phase_id, job_id=job_id).items():
        if value is not None:
            try:
                ids[key] = _id(value)
            except Exception:
                ids.pop(key, None)
    token = _correlation_context.set(ids)
    try:
        yield
    finally:
        _correlation_context.reset(token)


def _exception_data(exc):
    if not isinstance(exc, BaseException):
        raise ValueError('invalid exception')
    name = type(exc).__name__
    if name not in _EXCEPTION_CLASSES:
        name = 'Exception'
    frames = []
    tb = exc.__traceback__
    examined = 0
    while tb and len(frames) < 12 and examined < 100:
        examined += 1
        code = tb.tb_frame.f_code
        try:
            path = Path(code.co_filename).resolve().relative_to(_BACKEND).as_posix()
        except (ValueError, OSError):
            path = ''
        function = code.co_name
        if path in _FRAME_FILES and function in _FRAME_FUNCTIONS:
            frames.append({'file': path, 'line': tb.tb_lineno, 'function': function})
        tb = tb.tb_next
    return {'class': name, 'frames': frames}


def _event(event_type, component, ids, severity, fields, exception):
    if event_type not in EVENT_TYPES or component not in COMPONENTS or severity not in SEVERITIES:
        raise ValueError('invalid event')
    if event_type == 'ollama.failed' and severity not in {'WARNING', 'ERROR'}:
        raise ValueError('invalid failure severity')
    event = {'timestamp': dt.datetime.now(dt.timezone.utc).isoformat(),
             'event_type': event_type, 'component': component, 'severity': severity}
    for key, value in ids.items():
        if value is not None:
            event[key] = _id(value, request=key == 'request_id')
    if fields is not None:
        if not isinstance(fields, dict):
            raise ValueError('invalid fields')
        safe = {}
        for key, value in fields.items():
            if key in _CATEGORIES and isinstance(value, str) and value in _CATEGORIES[key]:
                safe[key] = value
            elif key in _NUMBERS and type(value) is int:
                low, high = _NUMBERS[key]
                if low <= value <= high:
                    safe[key] = value
        if safe:
            event['fields'] = safe
    if exception is not None:
        event['exception'] = _exception_data(exception)
    return event


def _open(path, flags, mode=0o600):
    if path.is_symlink():
        raise OSError('symlink')
    flags |= (getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
              | getattr(os, 'O_NONBLOCK', 0))
    fd = os.open(path, flags, mode)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError('not a regular file')
        if os.name != 'nt' and flags & (os.O_WRONLY | os.O_RDWR):
            os.fchmod(fd, mode)
        return fd
    except Exception:
        os.close(fd)
        raise


class _Locked:
    def __init__(self, directory, wait_ms, create):
        self.directory, self.wait_ms, self.create = directory, wait_ms, create
        self.fd = None

    def __enter__(self):
        deadline = time.monotonic() + self.wait_ms / 1000
        if not _thread_lock.acquire(timeout=max(0, deadline - time.monotonic())):
            raise TimeoutError('lock')
        try:
            if self.create:
                self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                if os.name != 'nt':
                    os.chmod(self.directory, 0o700)
            flags = os.O_RDWR | (os.O_CREAT if self.create else 0)
            self.fd = _open(self.directory / '.events.lock', flags)
            # A zero wait still allows one nonblocking attempt.
            if self.wait_ms and time.monotonic() >= deadline:
                raise TimeoutError('lock')
            while True:
                try:
                    if os.name == 'nt':
                        import msvcrt
                        os.lseek(self.fd, 0, os.SEEK_SET)
                        msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return self
                except OSError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError('lock')
                    time.sleep(min(0.01, remaining))
        except BaseException:
            try:
                if self.fd is not None:
                    os.close(self.fd)
            finally:
                _thread_lock.release()
            raise

    def __exit__(self, *args):
        try:
            if os.name == 'nt':
                import msvcrt
                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            try:
                os.close(self.fd)
            finally:
                _thread_lock.release()


def _write_all(fd, data):
    remaining = memoryview(data)
    while remaining:
        written = os.write(fd, remaining)
        if written <= 0:
            raise OSError('short write')
        remaining = remaining[written:]


def _repair_tail(fd, size):
    if not size:
        return 0
    take = min(size, _MAX_EVENT + 1)
    os.lseek(fd, size - take, os.SEEK_SET)
    tail = os.read(fd, take)
    if len(tail) != take:
        raise OSError('short read')
    if tail.endswith(b'\n'):
        return size
    # A previous process or legacy file may own these bytes. Never silently
    # erase a fragment; diagnostic failure must not change application work.
    raise OSError('incomplete diagnostic tail')


def _check_backup_layout(directory, backups, maximum=None):
    with os.scandir(directory) as entries:
        for index, entry in enumerate(entries):
            if index >= _SCAN_ENTRIES:
                raise OSError('diagnostic directory limit')
            if not entry.name.startswith(_NAME) or entry.name == _NAME:
                continue
            match = re.fullmatch(r'events\.jsonl\.([1-9][0-9]?)', entry.name)
            if match is None or int(match[1]) > 20:
                raise OSError('unsupported diagnostic backup')
            if int(match[1]) > backups or maximum is not None:
                fd = _open(directory / entry.name, os.O_RDONLY)
                try:
                    size = os.fstat(fd).st_size
                    if int(match[1]) > backups and size:
                        raise OSError('protected previous backup')
                    if maximum is not None and size > maximum:
                        raise OSError('protected oversized backup')
                finally:
                    os.close(fd)


def _check_staging(directory):
    """Reject unresolved names without opening or following directory entries."""
    with os.scandir(directory) as entries:
        for index, entry in enumerate(entries):
            if index >= _SCAN_ENTRIES or entry.name.lower().startswith('.rotation-'):
                raise OSError('diagnostic stream unavailable')


def _rotate(directory, backups, data):
    """Stage an event and preserve old files on recoverable rename failures."""
    from .diagnostic_retention import may_evict
    _check_backup_layout(directory, backups)
    oldest = directory / (_NAME if backups == 0 else f'{_NAME}.{backups}')
    try:
        if not may_evict(directory, oldest):
            raise OSError('protected diagnostic records')
    except FileNotFoundError:
        pass
    stage = Path(tempfile.mkdtemp(prefix='.rotation-', dir=directory))
    new = stage / 'event'
    old = []
    moved = []
    published = []
    committed = False
    rollback_complete = True
    try:
        fd = _open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        try:
            _write_all(fd, data)
        finally:
            os.close(fd)

        # Validate all existing files before moving any of them.
        for index in range(backups + 1):
            original = directory / (_NAME if index == 0 else f'{_NAME}.{index}')
            try:
                fd = _open(original, os.O_RDONLY)
            except FileNotFoundError:
                continue
            os.close(fd)
            old.append((index, original, stage / f'old{index}'))

        for item in old:
            _, original, staged = item
            os.replace(original, staged)
            moved.append(item)
        for item in old:
            index, _, staged = item
            if index < backups:
                target = directory / f'{_NAME}.{index + 1}'
                os.replace(staged, target)
                published.append((item, target))
        os.replace(new, directory / _NAME)
        committed = True
    except BaseException:
        # First clear all new names so restoring originals cannot overwrite one.
        for item, target in reversed(published):
            try:
                os.replace(target, item[2])
            except OSError:
                rollback_complete = False
        if rollback_complete:
            for _, original, staged in reversed(moved):
                try:
                    os.replace(staged, original)
                except OSError:
                    rollback_complete = False
        raise
    finally:
        # Never discard staged history if rollback did not complete.
        if committed or rollback_complete:
            for candidate in [new, *(item[2] for item in old)]:
                try:
                    candidate.unlink()
                except FileNotFoundError:
                    pass
            stage.rmdir()


def _append(data):
    directory, maximum, backups, wait = _config()
    with _Locked(directory, wait, True):
        _check_staging(directory)
        _check_backup_layout(directory, backups, maximum)
        path = directory / _NAME
        fd = _open(path, os.O_RDWR | os.O_CREAT)
        try:
            size = _repair_tail(fd, os.fstat(fd).st_size)
            if size > maximum:
                raise OSError('protected oversized stream')
            if size + len(data) <= maximum:
                os.lseek(fd, size, os.SEEK_SET)
                try:
                    _write_all(fd, data)
                except BaseException:
                    os.ftruncate(fd, size)
                    raise
                return
        finally:
            os.close(fd)
        _rotate(directory, backups, data)


class _EventHandler(logging.Handler):
    def handle(self, record):
        # _Locked bounds thread contention; Handler's default lock would add
        # an unbounded wait before that deadline is even started.
        self.emit(record)
        return True

    def emit(self, record):
        try:
            data = (json.dumps(record.event, ensure_ascii=True, separators=(',', ':'))
                    + '\n').encode('ascii')
            if len(data) > _MAX_EVENT:
                raise ValueError('event too large')
            _append(data)
            record.result[0] = True
        except Exception:
            _warn()


_logger = logging.Logger('personal_ai.diagnostics')
_logger.addHandler(_EventHandler())
_logger.propagate = False


def _terminal_warn():
    """Schedule only a constant warning; never perform caller-thread I/O."""
    global _terminal_warning_time, _terminal_warning_thread
    if not _terminal_warning_lock.acquire(blocking=False):
        return
    try:
        now = time.monotonic()
        if ((_terminal_warning_thread is not None and _terminal_warning_thread.is_alive())
            or (_terminal_warning_time is not None and now - _terminal_warning_time < 60)):
            return
        _terminal_warning_time = now
        stream = sys.stderr

        def write_warning():
            _terminal_local.active = True
            try:
                stream.write(_TERMINAL_WARNING)
            except Exception:
                pass
            finally:
                _terminal_local.active = False

        _terminal_warning_thread = threading.Thread(
            target=write_warning, name='diagnostic-terminal-warning', daemon=True,
        )
        _terminal_warning_thread.start()
    except Exception:
        pass
    finally:
        _terminal_warning_lock.release()


class _TerminalHandler(logging.Handler):
    def __init__(self, stream):
        super().__init__()
        self.stream = stream
        self.users = 0
        self.pending = queue.Queue(maxsize=_TERMINAL_QUEUE_SIZE)
        self.stopped = threading.Event()
        self.thread = threading.Thread(
            target=self._drain, name='diagnostic-terminal-drain', daemon=True,
        )

    def handle(self, record):
        # No Handler lock or stream I/O on the event-emitting thread.
        self.emit(record)
        return True

    def _drain(self):
        _terminal_local.active = True
        try:
            while not self.stopped.is_set() or not self.pending.empty():
                try:
                    line = self.pending.get(timeout=0.01)
                except queue.Empty:
                    continue
                try:
                    self.stream.write(line)
                except Exception:
                    _terminal_warn()
                finally:
                    self.pending.task_done()
        finally:
            _terminal_local.active = False

    def stop(self):
        self.stopped.set()
        if self.thread.ident is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=_TERMINAL_JOIN_SECONDS)
        super().close()

    def emit(self, record):
        if self.stopped.is_set() or getattr(_terminal_local, 'active', False):
            return
        _terminal_local.active = True
        try:
            if record.name != _logger.name:
                return
            # Use the same bounded wire representation as persistence. A valid
            # str/int subclass must never supply its own terminal formatting.
            data = json.dumps(getattr(record, 'event', None), ensure_ascii=True,
                              separators=(',', ':'))
            if len(data) + 1 > _MAX_EVENT:
                return
            event = json.loads(data)
            if (not _valid_stored(event)
                or event['event_type'] not in TERMINAL_EVENT_TYPES):
                return
            parts = [event['event_type']]
            for key in _ID_KEYS:
                if event.get(key) is not None:
                    parts.append(f'{key}={_id(event[key], request=key == "request_id")}')
            fields = event.get('fields') or {}
            for key in ('phase', 'status', 'outcome', 'duration_ms', 'error_category'):
                if key in fields:
                    parts.append(f'{key}={fields[key]}')
            self.pending.put_nowait(' '.join(parts) + '\n')
        except Exception:
            _terminal_warn()
        finally:
            _terminal_local.active = False


@contextmanager
def diagnostic_terminal(stream=None):
    """Observe safe lifecycle DTOs in this process; never persist an event."""
    stream = sys.stderr if stream is None else stream
    handler = None
    try:
        with _terminal_install_lock:
            handler = next((item for item in _logger.handlers
                            if isinstance(item, _TerminalHandler)
                            and item.stream is stream), None)
            if handler is None:
                _terminal_drainers[:] = [item for item in _terminal_drainers if item.thread.is_alive()]
                if len(_terminal_drainers) >= _TERMINAL_MAX_DRAINERS:
                    raise RuntimeError('terminal drainer limit')
                handler = _TerminalHandler(stream)
                handler.thread.start()
                _terminal_drainers.append(handler)
                _logger.addHandler(handler)
            handler.users += 1
    except Exception:
        if handler is not None and handler.users == 0:
            handler.stopped.set()
        handler = None
        _terminal_warn()
    try:
        yield
    finally:
        if handler is not None:
            try:
                with _terminal_install_lock:
                    handler.users -= 1
                    if handler.users == 0:
                        _logger.removeHandler(handler)
                        handler.stopped.set()
                if handler.users == 0:
                    handler.stop()
            except Exception:
                _terminal_warn()


def log_event(event_type, component, *, request_id=None, project_id=None,
              run_id=None, phase_id=None, job_id=None, severity='INFO',
              fields=None, exception=None):
    """Write an allowlisted event; return False on invalid input or failure."""
    try:
        if event_type == 'ollama.failed' and severity in SEVERITIES:
            severity = severity if severity in {'WARNING', 'ERROR'} else 'ERROR'
        ids = dict(request_id=request_id if request_id is not None else request_id_context.get(),
                   project_id=project_id, run_id=run_id, phase_id=phase_id, job_id=job_id)
        for key, value in (_correlation_context.get() or {}).items():
            if ids[key] is None:
                ids[key] = value
        event = _event(event_type, component, ids, severity, fields, exception)
        result = [False]
        record = _logger.makeRecord(_logger.name, logging.INFO, '', 0, '', (), None,
                                    extra={'event': event, 'result': result})
        _logger.handle(record)
        return result[0]
    except Exception:
        return False


def _valid_stored(event):
    """Revalidate disk contents, including nested fields, before returning them."""
    if not isinstance(event, dict):
        return False
    allowed = {'timestamp', 'event_type', 'component', 'severity', 'fields', 'exception', *_ID_KEYS}
    if set(event) - allowed:
        return False
    try:
        timestamp = dt.datetime.fromisoformat(event['timestamp'])
        if timestamp.utcoffset() != dt.timedelta(0):
            return False
        ids = {key: event.get(key) for key in _ID_KEYS}
        clean = _event(event['event_type'], event['component'], ids,
                       event['severity'], event.get('fields'), None)
        if clean.get('fields') != event.get('fields'):
            return False
        exc = event.get('exception')
        if exc is not None:
            if not isinstance(exc, dict) or set(exc) != {'class', 'frames'}:
                return False
            if exc['class'] not in _EXCEPTION_CLASSES:
                return False
            if not isinstance(exc['frames'], list) or len(exc['frames']) > 12:
                return False
            for frame in exc['frames']:
                if (not isinstance(frame, dict) or set(frame) != {'file', 'line', 'function'}
                    or frame['file'] not in _FRAME_FILES or type(frame['line']) is not int
                    or not 1 <= frame['line'] <= 10000000
                    or frame['function'] not in _FRAME_FUNCTIONS):
                    return False
        return True
    except (ValueError, TypeError, KeyError, OverflowError):
        return False


def read_events(*, limit=50, offset=0, event_type=None, component=None,
                severity=None, request_id=None, project_id=None, run_id=None,
                phase_id=None, job_id=None, since=None, until=None):
    limit = _integer(limit, 1, 200)
    offset = _integer(offset, 0, 1000)
    filters = {'event_type': event_type, 'component': component, 'severity': severity,
               'request_id': request_id, 'project_id': project_id, 'run_id': run_id,
               'phase_id': phase_id, 'job_id': job_id}
    for key, choices in [('event_type', EVENT_TYPES), ('component', COMPONENTS),
                         ('severity', SEVERITIES)]:
        if filters[key] is not None and (
            not isinstance(filters[key], str) or filters[key] not in choices
        ):
            raise ValueError('invalid filter')
    for key in _ID_KEYS:
        if filters[key] is not None:
            filters[key] = _id(filters[key], request=key == 'request_id')
    for value in (since, until):
        if value is not None and (not isinstance(value, dt.datetime) or value.utcoffset() is None):
            raise ValueError('date must be aware')
    if since is not None and until is not None and since > until:
        raise ValueError('invalid date range')
    result = {'events': [], 'next_offset': None, 'truncated': False, 'unavailable': False}
    try:
        directory, _, backups, wait = _config()
        if not directory.exists():
            return result
        if (not os.path.lexists(directory / '.events.lock')
            and not os.path.lexists(directory / _NAME)):
            try:
                _check_staging(directory)
            except OSError:
                # A writer may have created the lock and an active stage
                # during the unlocked bootstrap scan. Recheck under its lock.
                if not os.path.lexists(directory / '.events.lock'):
                    raise
            else:
                if (not os.path.lexists(directory / '.events.lock')
                    and not os.path.lexists(directory / _NAME)):
                    return result
        with _Locked(directory, wait, False):
            _check_staging(directory)
            lines = []
            remaining = _READ_BYTES
            # Previously configured canonical backups stay readable after a
            # count reduction. Existing byte/line/page limits remain unchanged.
            for index in range(21):
                path = directory / (_NAME if index == 0 else f'{_NAME}.{index}')
                try:
                    fd = _open(path, os.O_RDONLY)
                except FileNotFoundError:
                    continue
                try:
                    size = os.fstat(fd).st_size
                    take = min(size, remaining)
                    os.lseek(fd, size - take, os.SEEK_SET)
                    data = os.read(fd, take)
                finally:
                    os.close(fd)
                remaining -= take
                parts = data.splitlines()
                if take < size:
                    parts = parts[1:]
                    result['truncated'] = True
                lines.extend(reversed(parts))
                if remaining == 0 or len(lines) > _READ_LINES:
                    result['truncated'] = True
                    break
            if len(lines) > _READ_LINES:
                result['truncated'] = True
            matches = []
            for line in lines[:_READ_LINES]:
                if len(line) > _MAX_EVENT:
                    continue
                try:
                    event = json.loads(line)
                    if not _valid_stored(event):
                        continue
                    timestamp = dt.datetime.fromisoformat(event['timestamp'])
                    if ((since is not None and timestamp < since)
                        or (until is not None and timestamp > until)
                        or any(value is not None and event.get(key) != value
                               for key, value in filters.items())):
                        continue
                    matches.append(event)
                except (ValueError, TypeError, UnicodeError, RecursionError):
                    continue
            result['events'] = matches[offset:offset + limit]
            if len(matches) > offset + limit and offset + limit <= 1000:
                result['next_offset'] = offset + limit
    except Exception:
        _warn()
        result = {'events': [], 'next_offset': None, 'truncated': False, 'unavailable': True}
    return result
