"""Incremental, loss-conservative retention in the existing JSONL namespace.

maintain_diagnostics_tick(dry_run=True, now=None) examines one bounded step of
one file. Counts describe only that candidate, not the entire directory.
request_diagnostic_maintenance() explicitly schedules apply work off the caller
thread; a worker must call it on its own timer. Importing this module does not
start maintenance. No database, provider or media access is involved.

Only fully validated, duplicate-key-free, UTC JSONL records may expire.
Opaque records/fragments are copied verbatim. A private certificate permits
size eviction of large *sealed* files without scanning them on a writer thread.
Certificates assume cooperating processes/private local storage, not hostile
directory owners. Missing/stale certification pins data rather than deleting it.

Preparation has a separate advisory OS lease; publication always uses the
existing diagnostics._Locked. Unowned work and unresolved rotation artifacts
are never automatically removed. Work is bounded by bytes, chunks, files and
memory, not a hard filesystem-operation deadline. One scratch replacement can
temporarily double a supported file's storage. Existing oversized/unsupported
files are preserved and block that candidate. A crash during publication needs
the existing manual recovery procedure; no automatic recovery is promised.
"""
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time
import uuid

from django.conf import settings

from . import diagnostics as d

_CHUNK = 65536
_RECORDS_PER_TICK = 2000
_SUPPORTED_FILE_BYTES = 50 * 1024 * 1024
_CERT_LIMIT = 16384
_CERT_NAME = '.retention-certificates.json'
_gate = threading.Lock()
_states = {}
_cursors = {}
_scheduler_lock = threading.Lock()
_scheduler_thread = None
_next_due = {}


def retention_config():
    raw = settings.DIAGNOSTICS_RETENTION_ENABLED
    if type(raw) is bool:
        enabled = raw
    elif isinstance(raw, str) and raw.lower() in {'true', 'false', '1', '0'}:
        enabled = raw.lower() in {'true', '1'}
    else:
        raise ValueError('invalid retention configuration')
    hours = tuple(d._integer(getattr(settings, name), 1, 720) for name in (
        'DIAGNOSTICS_RETENTION_ROUTINE_HOURS', 'DIAGNOSTICS_RETENTION_WARNING_HOURS',
        'DIAGNOSTICS_RETENTION_CRITICAL_HOURS'))
    if not hours[0] <= hours[1] <= hours[2]:
        raise ValueError('invalid retention configuration')
    interval = d._integer(settings.DIAGNOSTICS_RETENTION_INTERVAL_SECONDS, 10, 3600)
    budget = d._integer(settings.DIAGNOSTICS_RETENTION_TICK_BYTES, _CHUNK, 1048576)
    return enabled, hours, interval, budget


def diagnostic_retention_interval():
    """Return the validated interval, or None when disabled/misconfigured."""
    try:
        enabled, _, interval, _ = retention_config()
        return interval if enabled else None
    except Exception:
        return None


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError('duplicate key')
        result[key] = value
    return result


def known_record(line):
    if not line.endswith(b'\n') or len(line) > d._MAX_EVENT:
        return None
    try:
        event = json.loads(line, object_pairs_hook=_pairs)
        if not d._valid_stored(event):
            return None
        stamp = dt.datetime.fromisoformat(event['timestamp'])
        if stamp.utcoffset() != dt.timedelta(0):
            return None
        return event, stamp
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError, OverflowError):
        return None


def _fingerprint(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def _stat(path):
    fd = d._open(path, os.O_RDONLY)
    try:
        return os.fstat(fd)
    finally:
        os.close(fd)


def _certificates(directory):
    try:
        fd = d._open(directory / _CERT_NAME, os.O_RDONLY)
        try:
            if os.fstat(fd).st_size > _CERT_LIMIT:
                return None
            rows = json.loads(os.read(fd, _CERT_LIMIT), object_pairs_hook=_pairs)
        finally:
            os.close(fd)
        if (not isinstance(rows, list) or len(rows) > 21 or
            any(not isinstance(row, list) or len(row) != 4 or
                any(type(value) is not int or not 0 <= value <= 18446744073709551615
                    for value in row) for row in rows)):
            return None
        return rows
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError, RecursionError):
        return None


def may_evict(directory, path):
    """Called under the existing event lock; at most one 64 KiB scan."""
    info = _stat(path)
    if _fingerprint(info) in (_certificates(directory) or []):
        return True
    if info.st_size > _CHUNK:
        return False
    fd = d._open(path, os.O_RDONLY)
    try:
        data = os.read(fd, _CHUNK)
        return len(data) == info.st_size and all(known_record(line) is not None
                                               for line in data.splitlines(keepends=True))
    finally:
        os.close(fd)


def _inventory(directory):
    paths = []
    with os.scandir(directory) as entries:
        for index, entry in enumerate(entries):
            if index >= d._SCAN_ENTRIES:
                raise ValueError('directory limit')
            if entry.name.startswith('events.jsonl'):
                if entry.name == d._NAME:
                    number = 0
                elif re.fullmatch(r'events\.jsonl\.[1-9][0-9]?', entry.name):
                    number = int(entry.name.rsplit('.', 1)[1])
                    if number > 20:
                        raise ValueError('unsupported log name')
                else:
                    raise ValueError('unsupported log name')
                paths.append((number, directory / entry.name))
    return [path for _, path in sorted(paths, reverse=True)]


def _has_work(directory):
    with os.scandir(directory) as entries:
        for index, entry in enumerate(entries):
            if index >= d._SCAN_ENTRIES:
                raise OSError('directory limit')
            if entry.name.lower().startswith('.retention-work-'):
                return True
    return False


class _Lease:
    def __init__(self, directory):
        self.fd = d._open(directory / '.retention.lock', os.O_RDWR | os.O_CREAT)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException as exc:
            os.close(self.fd)
            if os.name == 'nt' and isinstance(exc, PermissionError):
                import errno
                raise BlockingIOError(
                    errno.EWOULDBLOCK,
                    'retention lease is already held',
                ) from exc
            raise

    def close(self):
        os.close(self.fd)  # Closing releases the advisory lease.


def _result(status, state=None, **extra):
    if status in {'failed', 'blocked'}:
        d._terminal_warn()
    result = dict(status=status, dry_run=True, files_examined=0, files_committed=0,
                  records_examined=0, valid_records=0, expired_candidates=0,
                  expired_committed=0, retained_records=0, opaque_records=0,
                  future_records=0, trailing_fragments_preserved=0,
                  bytes_examined=0, bytes_reclaimed_committed=0,
                  remaining_work=False, cap_exceeded=False, error_category=None)
    if state is not None:
        result.update(state.counts)
        result.update(dry_run=state.dry_run, files_examined=1,
                      remaining_work=state.more)
    result.update(extra)
    return result


class _State:
    def __init__(self, directory, path, info, hours, now, dry_run, more, lease):
        self.directory, self.path, self.info = directory, path, info
        self.hours, self.now, self.dry_run, self.more = hours, now, dry_run, more
        self.lease = lease
        self.offset = 0
        self.pending = b''
        self.unconsumed = b''
        self.output_buffer = bytearray()
        self.long_line = False
        self.original_hash = hashlib.sha256()
        self.output_hash = hashlib.sha256()
        self.output_size = 0
        self.counts = {key: 0 for key in (
            'records_examined', 'valid_records', 'expired_candidates',
            'retained_records', 'opaque_records', 'future_records',
            'trailing_fragments_preserved', 'bytes_examined')}
        self.stage = None
        if not dry_run:
            self.stage = directory / f'.retention-work-{uuid.uuid4()}'
            self.stage.mkdir(mode=0o700)
            self._write('replacement', b'', exclusive=True)

    def _write(self, name, data, exclusive=False):
        flags = os.O_WRONLY | os.O_CREAT | (os.O_EXCL if exclusive else os.O_APPEND)
        fd = d._open(self.stage / name, flags)
        try:
            d._write_all(fd, data)
        finally:
            os.close(fd)

    def keep(self, data):
        self.output_hash.update(data)
        self.output_size += len(data)
        if not self.dry_run:
            self.output_buffer.extend(data)

    def flush_output(self):
        if self.output_buffer:
            self._write('replacement', self.output_buffer)
            self.output_buffer.clear()

    def line(self, line):
        self.counts['records_examined'] += 1
        record = known_record(line)
        if record is None:
            self.counts['opaque_records'] += 1
            self.keep(line)
            return
        event, stamp = record
        self.counts['valid_records'] += 1
        tier = 2 if event['severity'] == 'CRITICAL' else (
            1 if event['severity'] in {'WARNING', 'ERROR'} else 0)
        if stamp > self.now:
            self.counts['future_records'] += 1
        if stamp <= self.now - dt.timedelta(hours=self.hours[tier]):
            self.counts['expired_candidates'] += 1
        else:
            self.counts['retained_records'] += 1
            self.keep(line)

    def consume(self, data, fresh=True, limit=_RECORDS_PER_TICK):
        if fresh:
            self.original_hash.update(data)
            self.counts['bytes_examined'] += len(data)
        # Oversized opaque lines are streamed; never buffer a full huge line.
        start = 0
        baseline = self.counts['records_examined']
        while start < len(data):
            if self.counts['records_examined'] - baseline >= limit:
                self.unconsumed = data[start:]
                break
            end = data.find(b'\n', start)
            end = len(data) if end < 0 else end + 1
            part, start = data[start:end], end
            complete = part.endswith(b'\n')
            if self.long_line:
                self.keep(part)
                if complete:
                    self.counts['records_examined'] += 1
                    self.counts['opaque_records'] += 1
                    self.long_line = False
                continue
            self.pending += part
            if len(self.pending) > d._MAX_EVENT:
                self.keep(self.pending)
                self.pending = b''
                if complete:
                    self.counts['records_examined'] += 1
                    self.counts['opaque_records'] += 1
                else:
                    self.long_line = True
            elif complete:
                self.line(self.pending)
                self.pending = b''
        self.flush_output()

    def finish_tail(self):
        if self.pending or self.long_line:
            self.counts['trailing_fragments_preserved'] += 1
            self.keep(self.pending)
            self.pending = b''
            self.long_line = False
        self.flush_output()

    def cleanup_owned(self):
        # Only our own known preparation, with no unique/moved original.
        for name in ('replacement', 'ledger', 'committed', 'certificate'):
            try:
                (self.stage / name).unlink()
            except FileNotFoundError:
                pass
        self.stage.rmdir()

    def close(self):
        if self.lease is not None:
            lease = self.lease
            self.lease = None
            try:
                lease.close()
            except Exception:
                d._terminal_warn()


def _certify(state):
    if state.counts['opaque_records'] or state.counts['trailing_fragments_preserved']:
        return
    rows = _certificates(state.directory)
    if rows is None:
        raise OSError('unrecognized retention certificate')
    fingerprint = _fingerprint(_stat(state.path))
    rows = [row for row in rows if row != fingerprint][-20:] + [fingerprint]
    state._write('certificate', json.dumps(rows).encode('ascii'), exclusive=True)
    os.replace(state.stage / 'certificate', state.directory / _CERT_NAME)


def _publish(state):
    """Caller holds _Locked. All bulk writing/verification is already done."""
    target = state.directory / f'.rotation-retention-{uuid.uuid4()}'
    os.replace(state.stage, target)
    state.stage = target
    moved = published = False
    try:
        os.replace(state.path, target / 'original')
        moved = True
        os.replace(target / 'replacement', state.path)
        published = True
        state._write('committed', b'committed\n', exclusive=True)
    except BaseException:
        rollback = True
        if published:
            try:
                os.replace(state.path, target / 'replacement')
            except OSError:
                rollback = False
        if moved and rollback:
            try:
                os.replace(target / 'original', state.path)
            except OSError:
                rollback = False
        if rollback:
            state.cleanup_owned()
            state.stage = None
        raise
    # No deletion before publication/commit. Opaque and retained bytes survive
    # verbatim in the replacement; only validated expiry is intentional.
    (target / 'original').unlink()
    state.cleanup_owned()
    state.stage = None


def _follow_rotated_source(state):
    """Caller holds _Locked; follow only an unambiguous original file identity."""
    for path in _inventory(state.directory):
        info = _stat(path)
        if ((info.st_dev, info.st_ino) == (state.info.st_dev, state.info.st_ino)
            and info.st_size >= state.info.st_size
            and (info.st_size > state.info.st_size
                 or info.st_mtime_ns == state.info.st_mtime_ns)):
            state.path, state.info = path, info
            return _result('deferred', state, error_category='source_rotated',
                           remaining_work=True)
    return _result('blocked', state, error_category='source_changed', remaining_work=True)


def _tick(state, maximum, wait, budget):
    # Worst-case preparation writes no more than the source read; reserve half
    # the tick for writes (including the bounded record buffered from last tick).
    allowance = max(1, (budget - d._MAX_EVENT - _CERT_LIMIT - 8192) // 2)
    if state.unconsumed:
        data, rest = state.unconsumed[:allowance], state.unconsumed[allowance:]
        state.unconsumed = b''
        state.consume(data, fresh=False)
        state.unconsumed += rest
        return _result('progress', state, remaining_work=True)
    baseline = state.counts['records_examined']
    while allowance > 0:
        with d._Locked(state.directory, min(wait, 25), False):
            d._check_staging(state.directory)
            try:
                current = _stat(state.path)
            except FileNotFoundError:
                return _follow_rotated_source(state)
            if (current.st_dev, current.st_ino) != (state.info.st_dev, state.info.st_ino):
                return _follow_rotated_source(state)
            if (current.st_size < state.info.st_size
                or (current.st_size == state.info.st_size
                    and current.st_mtime_ns != state.info.st_mtime_ns)):
                return _result('blocked', state, error_category='source_changed',
                               remaining_work=True)
            if current.st_size > _SUPPORTED_FILE_BYTES:
                return _result('blocked', state, error_category='file_limit')
            state.info = current
            take = min(_CHUNK, allowance, current.st_size - state.offset)
            if take:
                fd = d._open(state.path, os.O_RDONLY)
                try:
                    os.lseek(fd, state.offset, os.SEEK_SET)
                    data = os.read(fd, take)
                finally:
                    os.close(fd)
                if len(data) != take:
                    raise OSError('short retention read')
            else:
                data = b''
        if not data:
            break
        state.consume(data, limit=_RECORDS_PER_TICK -
                      (state.counts['records_examined'] - baseline))
        state.offset += len(data)
        allowance -= len(data)
        if state.unconsumed or state.counts['records_examined'] - baseline >= _RECORDS_PER_TICK:
            return _result('progress', state, remaining_work=True)
    if state.offset < state.info.st_size:
        return _result('progress', state, remaining_work=True)
    # Do not finalize a tail until the same source has been rechecked.
    with d._Locked(state.directory, min(wait, 25), False):
        d._check_staging(state.directory)
        current = _stat(state.path)
        if _fingerprint(current) != _fingerprint(state.info):
            return _result('progress', state, remaining_work=True)
    state.finish_tail()
    if state.dry_run:
        return _result('completed', state, cap_exceeded=state.output_size > maximum)
    fd = d._open(state.stage / 'replacement', os.O_RDWR)
    try:
        if os.fstat(fd).st_size != state.output_size:
            raise OSError('replacement size')
        os.fsync(fd)
    finally:
        os.close(fd)
    ledger = dict(version=1, source=state.path.name, fingerprint=_fingerprint(state.info),
                  original_sha256=state.original_hash.hexdigest(),
                  replacement_sha256=state.output_hash.hexdigest(), counts=state.counts,
                  replacement_bytes=state.output_size)
    state._write('ledger', json.dumps(ledger).encode('ascii'), exclusive=True)
    with d._Locked(state.directory, min(wait, 25), False):
        d._check_staging(state.directory)
        if _fingerprint(_stat(state.path)) != _fingerprint(state.info):
            current = _stat(state.path)
            if ((current.st_dev, current.st_ino) == (state.info.st_dev, state.info.st_ino)
                and current.st_size > state.info.st_size):
                # Our preparation still contains a preserved prefix. Resume
                # bounded suffix scanning in the same scratch directory.
                (state.stage / 'ledger').unlink()
                return _result('progress', state, remaining_work=True)
            # Preserve prepared artifacts: never erase uncertain preparation.
            return _result('blocked', state, error_category='source_changed',
                           remaining_work=True)
        expired = state.counts['expired_candidates']
        if expired:
            _publish(state)
        else:
            _certify(state)
            state.cleanup_owned()
            state.stage = None
    if state.output_size > maximum:
        d._terminal_warn()
    return _result('completed', state, files_committed=int(bool(expired)),
                   expired_committed=expired,
                   cap_exceeded=state.output_size > maximum,
                   bytes_reclaimed_committed=state.info.st_size - state.output_size)


def maintain_diagnostics_tick(*, dry_run=True, now=None):
    """Nonfatal bounded step; default is dry-run. Never return private paths."""
    if type(dry_run) is not bool:
        return _result('failed', error_category='invalid_request')
    if not _gate.acquire(blocking=False):
        return _result('deferred', dry_run=dry_run, error_category='busy', remaining_work=True)
    state = None
    key = None
    try:
        try:
            enabled, hours, _, budget = retention_config()
        except Exception:
            return _result('failed', dry_run=dry_run, error_category='configuration')
        if not enabled:
            return _result('idle', dry_run=dry_run)
        directory, maximum, _, wait = d._config()
        if not directory.exists():
            return _result('idle', dry_run=dry_run)
        if not os.path.lexists(directory / '.events.lock'):
            d._check_staging(directory)
            if not _inventory(directory):
                if not dry_run and _has_work(directory):
                    return _result('blocked', dry_run=dry_run, error_category='work_artifact')
                return _result('idle', dry_run=dry_run)
        stamp = now if now is not None else dt.datetime.now(dt.timezone.utc)
        if not isinstance(stamp, dt.datetime) or stamp.utcoffset() != dt.timedelta(0):
            raise ValueError('invalid maintenance time')
        key = (str(directory), dry_run)
        state = _states.get(key)
        if state is None:
            if len(_states) >= 2:
                return _result('deferred', dry_run=dry_run, error_category='busy',
                               remaining_work=True)
            with d._Locked(directory, min(wait, 25), not dry_run):
                d._check_staging(directory)
                paths = _inventory(directory)
                if not paths:
                    if not dry_run and _has_work(directory):
                        return _result('blocked', dry_run=dry_run, error_category='work_artifact')
                    return _result('idle', dry_run=dry_run)
                index = _cursors.get(key, 0) % len(paths)
                path = paths[index]
                info = _stat(path)
                if info.st_size > _SUPPORTED_FILE_BYTES:
                    return _result('blocked', dry_run=dry_run, error_category='file_limit')
                lease = None if dry_run else _Lease(directory)
                try:
                    # Acquire the lease before deciding whether work is orphaned:
                    # an active maintainer in another process means defer.
                    if not dry_run and _has_work(directory):
                        lease.close()
                        return _result('blocked', dry_run=dry_run, error_category='work_artifact')
                    state = _State(directory, path, info, hours, stamp, dry_run,
                                   index < len(paths) - 1, lease)
                except BaseException:
                    if lease is not None:
                        lease.close()
                    raise
                _states[key] = state
        elif state.hours != hours:
            state.close()
            _states.pop(key, None)
            return _result('blocked', state, error_category='configuration_changed')
        result = _tick(state, maximum, wait, budget)
        if result['status'] in {'completed', 'blocked'}:
            state.close()
            _states.pop(key, None)
            if result['status'] == 'completed':
                if len(_cursors) >= 32 and key not in _cursors:
                    _cursors.pop(next(iter(_cursors)))
                _cursors[key] = _cursors.get(key, 0) + 1
            else:
                d._terminal_warn()
        return result
    except (TimeoutError, BlockingIOError):
        return _result('deferred', state, dry_run=dry_run, error_category='busy',
                       remaining_work=True)
    except Exception:
        if state is not None:
            state.close()
            _states.pop(key, None)
        d._terminal_warn()
        return _result('failed', state, dry_run=dry_run, error_category='storage',
                    expired_committed=None, bytes_reclaimed_committed=None,
                    remaining_work=True)
    finally:
        _gate.release()


def request_diagnostic_maintenance():
    """Worker timer API: schedule apply ticks without doing caller-thread I/O."""
    global _scheduler_thread
    if not _scheduler_lock.acquire(blocking=False):
        return False
    try:
        enabled, _, interval, _ = retention_config()
        if not enabled or (_scheduler_thread is not None and _scheduler_thread.is_alive()):
            return False
        directory = str(settings.DIAGNOSTICS_DIR)
        now = time.monotonic()
        if now < _next_due.get(directory, 0):
            return False
        _next_due[directory] = now + interval
        if len(_next_due) > 32:
            _next_due.pop(next(iter(_next_due)))

        def run():
            # Bound one scheduled run; unfinished preparation resumes next time.
            for _ in range(60):
                result = maintain_diagnostics_tick(dry_run=False)
                if (result['status'] != 'progress' and not
                    (result['status'] == 'deferred' and
                     result.get('error_category') == 'source_rotated')):
                    break
                time.sleep(1)

        _scheduler_thread = threading.Thread(target=run, name='diagnostic-retention', daemon=True)
        _scheduler_thread.start()
        return True
    except Exception:
        d._terminal_warn()
        return False
    finally:
        _scheduler_lock.release()


def release_diagnostic_preparation(*, dry_run=True):
    """Command shutdown: discard only provably redundant *owned* preparation.

    A changed/missing source or any publication artifact is preserved for manual
    recovery. This never deletes a log or an unowned work directory.
    """
    if type(dry_run) is not bool or not _gate.acquire(blocking=False):
        return False
    state = None
    try:
        directory, _, _, wait = d._config()
        key = (str(directory), dry_run)
        state = _states.pop(key, None)
        if state is None:
            return True
        if state.dry_run:
            return True
        with d._Locked(directory, min(wait, 25), False):
            d._check_staging(directory)
            current = _stat(state.path)
            if ((current.st_dev, current.st_ino) != (state.info.st_dev, state.info.st_ino)
                or current.st_size < state.info.st_size
                or (current.st_size == state.info.st_size
                    and current.st_mtime_ns != state.info.st_mtime_ns)
                or not state.stage.name.startswith('.retention-work-')):
                return False
            state.cleanup_owned()
            state.stage = None
        return True
    except Exception:
        d._terminal_warn()
        return False
    finally:
        if state is not None:
            state.close()
        _gate.release()
