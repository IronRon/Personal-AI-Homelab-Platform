"""Job-owned local processes, without a shell or unbounded diagnostic buffers.

POSIX children must remain in their new session/process group. Deliberately
daemonized/setsid descendants are outside this contract. Windows uses a Job
Object, assigning the child *while suspended*, before any descendant can start.
Nested-job restrictions fail closed. External browsers/services are not owned.
"""
import math
import os
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar

from apps.core.diagnostics import log_event

_diagnostic_context = ContextVar('video_process_diagnostic_context', default={})


@contextmanager
def process_diagnostic_context(**ids):
    """Associate supervised children with an already loaded job, not argv."""
    token = _diagnostic_context.set(ids)
    try:
        yield
    finally:
        _diagnostic_context.reset(token)


def _process_event(event_type, *, exception=None):
    try:
        log_event(event_type, 'video_editor', **_diagnostic_context.get(), exception=exception)
    except Exception:
        pass


class ProcessCancelled(Exception):
    """Internal signal: owned processes stopped; caller must clean staging next."""


class _WindowsJob:
    def __init__(self):
        import ctypes
        from ctypes import wintypes as w

        self.ctypes = ctypes
        self.w = w
        self.api = ctypes.WinDLL('kernel32', use_last_error=True)
        signatures = {
            'CreateJobObjectW': ([w.LPVOID, w.LPCWSTR], w.HANDLE),
            'AssignProcessToJobObject': ([w.HANDLE, w.HANDLE], w.BOOL),
            'TerminateJobObject': ([w.HANDLE, w.UINT], w.BOOL),
            'CloseHandle': ([w.HANDLE], w.BOOL),
            'CreateToolhelp32Snapshot': ([w.DWORD, w.DWORD], w.HANDLE),
            'Thread32First': ([w.HANDLE, w.LPVOID], w.BOOL),
            'Thread32Next': ([w.HANDLE, w.LPVOID], w.BOOL),
            'OpenThread': ([w.DWORD, w.BOOL, w.DWORD], w.HANDLE),
            'ResumeThread': ([w.HANDLE], w.DWORD),
            'SetInformationJobObject': ([w.HANDLE, w.INT, w.LPVOID, w.DWORD], w.BOOL),
            'QueryInformationJobObject': ([w.HANDLE, w.INT, w.LPVOID, w.DWORD, w.LPVOID], w.BOOL),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.api, name)
            function.argtypes, function.restype = args, result
        self.handle = self.api.CreateJobObjectW(None, None)
        self.attached = False
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        # Kill-on-close also covers an exceptional supervisor exit. The handle
        # is non-inheritable; the child cannot keep the job alive.
        class BasicLimit(ctypes.Structure):
            _fields_ = [
                ('PerProcessUserTimeLimit', ctypes.c_longlong),
                ('PerJobUserTimeLimit', ctypes.c_longlong), ('LimitFlags', w.DWORD),
                ('MinimumWorkingSetSize', ctypes.c_size_t),
                ('MaximumWorkingSetSize', ctypes.c_size_t),
                ('ActiveProcessLimit', w.DWORD), ('Affinity', ctypes.c_size_t),
                ('PriorityClass', w.DWORD), ('SchedulingClass', w.DWORD),
            ]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in (
                'ReadOperationCount', 'WriteOperationCount', 'OtherOperationCount',
                'ReadTransferCount', 'WriteTransferCount', 'OtherTransferCount',
            )]

        class ExtendedLimit(ctypes.Structure):
            _fields_ = [
                ('BasicLimitInformation', BasicLimit), ('IoInfo', IoCounters),
                ('ProcessMemoryLimit', ctypes.c_size_t), ('JobMemoryLimit', ctypes.c_size_t),
                ('PeakProcessMemoryUsed', ctypes.c_size_t), ('PeakJobMemoryUsed', ctypes.c_size_t),
            ]

        limits = ExtendedLimit()
        limits.BasicLimitInformation.LimitFlags = 0x00002000
        if not self.api.SetInformationJobObject(
            self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits),
        ):
            error = ctypes.get_last_error()
            self.close()
            raise ctypes.WinError(error)

    def attach_and_resume(self, process):
        c, w, api = self.ctypes, self.w, self.api
        if not api.AssignProcessToJobObject(self.handle, w.HANDLE(int(process._handle))):
            raise c.WinError(c.get_last_error())
        self.attached = True

        class ThreadEntry(c.Structure):
            _fields_ = [
                ('dwSize', w.DWORD), ('cntUsage', w.DWORD),
                ('th32ThreadID', w.DWORD), ('th32OwnerProcessID', w.DWORD),
                ('tpBasePri', w.LONG), ('tpDeltaPri', w.LONG), ('dwFlags', w.DWORD),
            ]

        snapshot = api.CreateToolhelp32Snapshot(0x00000004, 0)  # TH32CS_SNAPTHREAD
        if snapshot == c.c_void_p(-1).value:
            raise c.WinError(c.get_last_error())
        try:
            entry = ThreadEntry()
            entry.dwSize = c.sizeof(entry)
            present = api.Thread32First(snapshot, c.byref(entry))
            while present:
                if entry.th32OwnerProcessID == process.pid:
                    thread = api.OpenThread(0x0002, False, entry.th32ThreadID)
                    if not thread:
                        raise c.WinError(c.get_last_error())
                    try:
                        if api.ResumeThread(thread) == 0xFFFFFFFF:
                            raise c.WinError(c.get_last_error())
                        return
                    finally:
                        api.CloseHandle(thread)
                present = api.Thread32Next(snapshot, c.byref(entry))
            raise RuntimeError('Could not resume the supervised Windows child.')
        finally:
            api.CloseHandle(snapshot)

    def stop(self):
        if not self.api.TerminateJobObject(self.handle, 1):
            raise self.ctypes.WinError(self.ctypes.get_last_error())
        c, w = self.ctypes, self.w

        class Accounting(c.Structure):
            _fields_ = [
                ('TotalUserTime', c.c_longlong), ('TotalKernelTime', c.c_longlong),
                ('ThisPeriodTotalUserTime', c.c_longlong),
                ('ThisPeriodTotalKernelTime', c.c_longlong),
                ('TotalPageFaultCount', w.DWORD), ('TotalProcesses', w.DWORD),
                ('ActiveProcesses', w.DWORD), ('TotalTerminatedProcesses', w.DWORD),
            ]

        deadline = time.monotonic() + 10
        while True:
            accounting = Accounting()
            if not self.api.QueryInformationJobObject(
                self.handle, 1, c.byref(accounting), c.sizeof(accounting), None,
            ):
                raise c.WinError(c.get_last_error())
            if accounting.ActiveProcesses == 0:
                return
            if time.monotonic() >= deadline:
                raise RuntimeError('Windows could not confirm owned process-tree shutdown.')
            time.sleep(.01)

    def close(self):
        self.api.CloseHandle(self.handle)


def check_cancelled(cancel_check):
    if cancel_check is not None and cancel_check():
        raise ProcessCancelled()


def _darwin_exited_group_leader_only(process):
    """Confirm an unreaped zombie is the group's *only* remaining member.

    Darwin can return EPERM when signalling a group containing only a zombie.
    WNOWAIT pins the owned PID/group against reuse; leader exit alone is not
    sufficient evidence, since live descendants must still receive escalation.
    Any unsupported/ambiguous observation leaves the permission error intact.
    """
    if sys.platform != 'darwin' or process.returncode is not None:
        return False
    try:
        import ctypes
        # A dying task can already reject signals before its wait status is
        # observable. Allow a short, bounded observation window, never a reap
        # or a retry against a potentially reused numeric group identifier.
        deadline = time.monotonic() + .05
        while True:
            exited = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            if exited is not None:
                break
            if time.monotonic() >= deadline:
                return False
            time.sleep(.001)
        if exited.si_pid != process.pid:
            return False
        libproc = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
        listpids = libproc.proc_listpids
        listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
        listpids.restype = ctypes.c_int
        # Two slots suffice: anything except exactly our pinned zombie fails
        # closed, including a full/truncated buffer or a query error.
        members = (ctypes.c_int * 2)()
        size = listpids(2, process.pid, members, ctypes.sizeof(members))  # PROC_PGRP_ONLY
        return size == ctypes.sizeof(ctypes.c_int) and members[0] == process.pid
    except (OSError, AttributeError, ImportError):
        return False


def run_process(command, *, cancel_check=None, timeout=14400, grace_seconds=2,
                poll_seconds=0.1, cwd=None, env=None):
    """Run trusted argv; stop/reap before return or raise (also on callback errors).

    No stdout contract: stdout is discarded; stderr retains only the last 16 KiB.
    No JobCancellationAcknowledged here: the staging owner must clean up first.
    Windows requires console process-group signaling for graceful CTRL_BREAK;
    where unavailable it falls back to forced Job Object termination after grace.
    """
    if (not command or isinstance(command, (str, bytes))
            or not all(math.isfinite(x) for x in (timeout, grace_seconds, poll_seconds))
            or timeout <= 0 or grace_seconds < 0 or poll_seconds <= 0):
        raise ValueError('Expected argv and positive process limits.')
    check_cancelled(cancel_check)
    windows_job = _WindowsJob() if os.name == 'nt' else None
    process = None
    reader = None
    tail = deque(maxlen=4)
    stopped = False
    timed_out = False
    failure_event = None
    failure_exception = None

    def drain():
        while True:
            chunk = process.stderr.read(4096)
            if not chunk:
                break
            tail.append(chunk)

    def stop_tree(graceful):
        if windows_job:
            if not windows_job.attached and process.poll() is None:
                process.kill()
            if graceful and process.poll() is None:
                try:
                    process.send_signal(signal.CTRL_BREAK_EVENT)
                except OSError:
                    pass
                time.sleep(grace_seconds)
            windows_job.stop()
        else:
            def send(sig):
                try:
                    os.killpg(process.pid, sig)
                    return True
                except ProcessLookupError:
                    return False
                except PermissionError:
                    if _darwin_exited_group_leader_only(process):
                        return False
                    raise
            if graceful and send(signal.SIGTERM):
                deadline = time.monotonic() + grace_seconds
                while time.monotonic() < deadline:
                    process.poll()  # reap the direct child even if it exits early
                    # Do not probe killpg(..., 0): macOS/sandbox permission for
                    # that probe can differ from sending the actual signals.
                    # Keep the grace period for descendants even if the direct
                    # child exited, then escalate the owned group unconditionally.
                    time.sleep(min(poll_seconds, max(0, deadline - time.monotonic())))
            send(signal.SIGKILL)
        process.wait()

    try:
        options = (
            {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP | 0x00000004}
            if windows_job else {'start_new_session': True}
        )
        process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, shell=False, cwd=cwd, env=env, **options,
        )
        if windows_job:
            windows_job.attach_and_resume(process)
        _process_event('process.started')
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        deadline = time.monotonic() + timeout
        while True:
            check_cancelled(cancel_check)
            if process.poll() is not None:
                break
            if time.monotonic() >= deadline:
                timed_out = True
                raise RuntimeError('Render process exceeded its time limit.')
            time.sleep(poll_seconds)
        # A successful parent must not leave background descendants behind.
        stop_tree(graceful=True)
        stopped = True
        reader.join()
        check_cancelled(cancel_check)
        if process.returncode:
            diagnostic = b''.join(tail).decode('utf-8', errors='replace')[-3000:]
            raise RuntimeError(diagnostic or 'Render process failed.')
        _process_event('process.completed')
    except ProcessCancelled as exc:
        failure_event, failure_exception = 'process.cancelled', exc
        raise
    except KeyboardInterrupt as exc:
        if process is not None:
            failure_event, failure_exception = 'process.cancelled', exc
        raise
    except Exception as exc:
        failure_event = 'process.timed_out' if timed_out else 'process.failed'
        failure_exception = exc
        raise
    finally:
        try:
            if process is not None and not stopped:
                stop_tree(graceful=True)
        finally:
            if windows_job:
                # Kill-on-close must happen even if shutdown confirmation failed,
                # before waiting on a pipe potentially inherited by descendants.
                windows_job.close()
            if process is not None:
                # If assignment/resume failed, the still-suspended child is owned too.
                if process.poll() is None:
                    process.kill()
                    process.wait()
                if reader:
                    reader.join()
                process.stderr.close()
        if failure_event:
            _process_event(failure_event, exception=failure_exception)
