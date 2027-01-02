"""Attempt-owned Guided source copies. Never delete an uncertain attempt."""
import hashlib
import os
import shutil
import stat
import threading
from contextlib import contextmanager
from pathlib import Path

from .media import SUPPORTED_VIDEO_EXTENSIONS, inbox_path, storage_root


class PreparationError(ValueError):
    pass


class PreparationBusy(RuntimeError):
    pass


_active_lock = threading.Lock()
_active_claims = {}


@contextmanager
def track_active(preparation_id, identity):
    """Track only this process's live request, never infer remote ownership."""
    claim = (os.getpid(), threading.current_thread(), str(identity.st_dev), str(identity.st_ino))
    with _active_lock:
        _active_claims[preparation_id] = claim
    try:
        yield
    finally:
        with _active_lock:
            if _active_claims.get(preparation_id) is claim:
                del _active_claims[preparation_id]


def is_locally_active(preparation):
    with _active_lock:
        claim = _active_claims.get(preparation.pk)
        return bool(claim and claim[0] == os.getpid() and claim[1].is_alive() and
                    claim[2:] == (preparation.lock_device, preparation.lock_inode))


def _directory(project_id, preparation_id):
    root = storage_root()
    directory = root / 'projects' / str(project_id) / 'create-preparations' / str(preparation_id)
    if directory.resolve() != directory or root not in directory.parents:
        raise PreparationError('Preparation storage must remain inside managed storage without symbolic links.')
    return directory


@contextmanager
def claim_lock(project_id, key):
    """Lock a stable inode before inserting the durable claim; never unlink it."""
    root = storage_root()
    directory = root / 'projects' / str(project_id) / 'create-locks'
    if directory.resolve() != directory or root not in directory.parents:
        raise PreparationError('Preparation lock storage is invalid.')
    directory.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(key.encode('utf-8')).hexdigest() + '.lock'
    path = directory / name
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    acquired = False
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(opened, path.stat(follow_symlinks=False)):
            raise PreparationError('Preparation lock identity changed.')
        if os.name == 'posix':
            import fcntl
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise PreparationBusy from exc
        elif os.name == 'nt':
            import msvcrt
            os.lseek(descriptor, 0, os.SEEK_SET)
            try:
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise PreparationBusy from exc
        else:
            raise PreparationError('This platform cannot establish preparation ownership.')
        acquired = True
        initial = os.fstat(descriptor)
        if not stat.S_ISREG(initial.st_mode) or not os.path.samestat(initial, path.stat(follow_symlinks=False)):
            raise PreparationError('Preparation lock identity changed.')
        yield path, descriptor, initial
    finally:
        if acquired:
            if os.name == 'posix':
                import fcntl
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            else:
                import msvcrt
                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
        os.close(descriptor)


def verify_lock(path, descriptor, initial):
    current = os.fstat(descriptor)
    if not os.path.samestat(initial, current) or not os.path.samestat(current, path.stat(follow_symlinks=False)):
        raise PreparationError('Preparation ownership is uncertain; operator inspection is required.')


def _identity(value):
    identity = (
        value.st_dev,
        value.st_ino,
        value.st_size,
        value.st_mtime_ns,
    )
    if os.name == 'posix':
        return (*identity, value.st_ctime_ns)
    return identity


def _open_source(path):
    descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    return os.fdopen(descriptor, 'rb')


def capture_sources(filenames, managed_fallbacks=None):
    """Observe source identity before claiming or copying; does not read bytes."""
    inbox = inbox_path()
    managed_fallbacks = managed_fallbacks or {}
    observations = []
    for name in filenames:
        source = inbox / name
        expected_hash = None
        if not source.exists() and not source.is_symlink() and name in managed_fallbacks:
            source, expected_hash = managed_fallbacks[name]
        suffix = Path(name).suffix.lower()
        if suffix not in SUPPORTED_VIDEO_EXTENSIONS or source.is_symlink():
            raise PreparationError('A selected recording is unavailable or unsupported.')
        before = source.stat(follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode) or before.st_size <= 0:
            raise PreparationError('A selected recording is unavailable or empty.')
        observations.append((source, _identity(before), expected_hash))
    return observations


def prepare_sources(project_id, preparation_id, filenames, observations):
    """Copy and verify selected files; no paths or processes come from clients."""
    if len(filenames) != len(observations):
        raise PreparationError('The selected source observations are incomplete.')
    directory = _directory(project_id, preparation_id)
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    manifest = []
    for index, (name, observation) in enumerate(zip(filenames, observations)):
        source, expected_identity, expected_hash = observation
        before = source.stat(follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode) or _identity(before) != expected_identity:
            raise PreparationError('A selected recording changed before preparation.')
        if shutil.disk_usage(directory).free * 100 < before.st_size * 105:
            raise PreparationError('There is not enough space to copy the selected recording.')
        suffix = Path(name).suffix.lower()
        staged_name = f'{index:02d}{suffix}'
        target = directory / staged_name
        digest = hashlib.sha256()
        descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY |
                             getattr(os, 'O_NOFOLLOW', 0), 0o600)
        with os.fdopen(descriptor, 'wb') as output, _open_source(source) as original:
            if _identity(os.fstat(original.fileno())) != _identity(before):
                raise PreparationError('A selected recording changed before preparation.')
            for block in iter(lambda: original.read(1024 * 1024), b''):
                digest.update(block)
                output.write(block)
            output.flush()
            os.fsync(output.fileno())
            if _identity(os.fstat(original.fileno())) != _identity(before):
                raise PreparationError('A selected recording changed during preparation.')
        if _identity(source.stat(follow_symlinks=False)) != _identity(before):
            raise PreparationError('A selected recording was replaced during preparation.')
        copied = hashlib.sha256()
        with target.open('rb') as item:
            for block in iter(lambda: item.read(1024 * 1024), b''):
                copied.update(block)
        if target.stat().st_size != before.st_size or copied.digest() != digest.digest():
            raise PreparationError('The prepared recording failed copy verification.')
        # A second source read detects persistent changes even when size remains equal.
        original_digest = hashlib.sha256()
        with _open_source(source) as item:
            if _identity(os.fstat(item.fileno())) != _identity(before):
                raise PreparationError('A selected recording was replaced during preparation.')
            for block in iter(lambda: item.read(1024 * 1024), b''):
                original_digest.update(block)
            if _identity(os.fstat(item.fileno())) != _identity(before):
                raise PreparationError('A selected recording changed during preparation.')
        if original_digest.digest() != digest.digest() or _identity(source.stat(follow_symlinks=False)) != _identity(before):
            raise PreparationError('A selected recording changed during preparation.')
        if expected_hash is not None and digest.hexdigest() != expected_hash:
            raise PreparationError('The managed recording differs from its recorded hash.')
        manifest.append({'filename': name, 'stage': staged_name,
                         'size': before.st_size, 'sha256': digest.hexdigest()})
    if os.name == 'posix':
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    return manifest


def prepared_path(project_id, preparation_id, entry):
    path = _directory(project_id, preparation_id) / entry['stage']
    if path.resolve() != path or path.is_symlink() or not path.is_file():
        raise PreparationError('The prepared recording is missing or changed.')
    return path


def verify_prepared(project_id, preparation_id, filenames, observations, manifest):
    """Recheck every selected original and prepared copy before the DB commit."""
    if not len(filenames) == len(observations) == len(manifest):
        raise PreparationError('The prepared source manifest is incomplete.')
    for name, (source, identity, _), entry in zip(filenames, observations, manifest):
        if entry['filename'] != name or _identity(source.stat(follow_symlinks=False)) != identity:
            raise PreparationError('A selected recording changed after preparation.')
        digest = hashlib.sha256()
        with _open_source(source) as item:
            if _identity(os.fstat(item.fileno())) != identity:
                raise PreparationError('A selected recording changed after preparation.')
            for block in iter(lambda: item.read(1024 * 1024), b''):
                digest.update(block)
            if _identity(os.fstat(item.fileno())) != identity:
                raise PreparationError('A selected recording changed after preparation.')
        if _identity(source.stat(follow_symlinks=False)) != identity or digest.hexdigest() != entry['sha256']:
            raise PreparationError('A selected recording changed after preparation.')
        path = prepared_path(project_id, preparation_id, entry)
        staged_identity = _identity(path.stat(follow_symlinks=False))
        digest = hashlib.sha256()
        with _open_source(path) as item:
            opened_identity = _identity(os.fstat(item.fileno()))
            if opened_identity != staged_identity:
                raise PreparationError('A prepared recording was replaced before enqueue.')
            for block in iter(lambda: item.read(1024 * 1024), b''):
                digest.update(block)
            if _identity(os.fstat(item.fileno())) != staged_identity:
                raise PreparationError('A prepared recording changed before enqueue.')
        if (_identity(path.stat(follow_symlinks=False)) != staged_identity
                or staged_identity[2] != entry['size'] or digest.hexdigest() != entry['sha256']):
            raise PreparationError('A prepared recording changed before enqueue.')
