"""Every operating-system call the program needs, in one place.

On Windows each function uses a typed Win32 call. Elsewhere it has a plain equivalent, so tests can run
on any system. A failed call never stops a job. It returns None or False and the caller decides.
"""

import math
import os
import socket
import sys
import time
from contextlib import contextmanager
from datetime import datetime

WINDOWS = os.name == 'nt'
MACHINE = os.environ.get('COMPUTERNAME') or socket.gethostname()

if WINDOWS:
    import ctypes
    import msvcrt
    import subprocess
    from ctypes import wintypes

    _k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _k32.CreateFileW.restype = wintypes.HANDLE
    _k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    _k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
    _k32.SetThreadExecutionState.restype = wintypes.DWORD
    # Start a job without a console window and keep it alive after the main window closes.
    DETACHED = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    HIDDEN = subprocess.CREATE_NO_WINDOW

    class _Memory(ctypes.Structure):
        _fields_ = [
            ('length', wintypes.DWORD),
            ('load', wintypes.DWORD),
            *[
                (name, ctypes.c_uint64)
                for name in ('total', 'available', 'page', 'page_free', 'virtual', 'vfree', 'ext')
            ],
        ]
else:
    import fcntl
    import signal

    DETACHED = HIDDEN = 0


def quiet_worker():
    """Suppress error dialogs. Limit workers via parallel.threads so a busy host still schedules the job."""
    if WINDOWS:
        _k32.SetErrorMode(1 | 2 | 32768)


def keep_awake(on=True):
    """Stop idle sleep while a job runs. The screen may still turn off. Ends with the process."""
    if WINDOWS:
        _k32.SetThreadExecutionState(0x80000001 if on else 0x80000000)  # ES_CONTINUOUS | ES_SYSTEM_REQUIRED


def available_memory():
    """Physical memory in bytes that is free now, or None when unknown."""
    try:
        if WINDOWS:
            m = _Memory(length=ctypes.sizeof(_Memory))
            return int(m.available) if _k32.GlobalMemoryStatusEx(ctypes.byref(m)) else None
        return os.sysconf('SC_AVPHYS_PAGES') * os.sysconf('SC_PAGE_SIZE')
    except (OSError, ValueError, AttributeError):
        return None


def _created(handle):
    """Read creation time from an open Windows handle. Fail closed if the time is unavailable."""
    code = wintypes.DWORD()
    if not _k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:  # STILL_ACTIVE
        return None
    times = [wintypes.FILETIME() for _ in range(4)]
    if not _k32.GetProcessTimes(handle, *map(ctypes.byref, times)):
        return None
    ticks = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    return ticks / 1e7 - 11644473600.0


def legacy_log_in_use(path):
    """In 1.0 the worker held its log open for writing throughout the job, even during a scan."""
    if not WINDOWS:
        return True
    # Open for read, sharing reads and deletes but not writes. Never change the log.
    handle = _k32.CreateFileW(str(path), 0x80000000, 1 | 4, None, 3, 0, None)
    if handle == wintypes.HANDLE(-1).value:
        return ctypes.get_last_error() == 32  # sharing violation
    _k32.CloseHandle(handle)
    return False


def valid_pid(pid):
    # Win32 receives a DWORD. Reject values that would silently wrap to another process number.
    return type(pid) is int and 0 < pid <= 0xFFFFFFFF


def valid_time(value):
    return type(value) in (int, float) and 0 < value < 1e12 and math.isfinite(value)


def process_started(pid):
    """Start time (seconds since 1970) of a running process, or None if it has ended."""
    if not valid_pid(pid):
        return None
    if WINDOWS:
        handle = _k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            return _created(handle)
        finally:
            _k32.CloseHandle(handle)
    try:
        with open(f'/proc/{pid}/stat', encoding='utf-8', errors='replace') as f:
            fields = f.read().rsplit(')', 1)[1].split()
        if fields[0] == 'Z':
            return None
        with open('/proc/uptime', encoding='ascii') as f:
            boot = time.time() - float(f.read().split()[0])
        return boot + int(fields[19]) / os.sysconf('SC_CLK_TCK')
    except (OSError, IndexError, ValueError):
        return None


def still_running(pid, recorded, created=None):
    """Use the process creation time when available. Reporting times only support legacy display."""
    began = process_started(pid)
    if began is None:
        return False
    if created is not None:
        return valid_time(created) and (began == created if WINDOWS else abs(began - created) <= 0.02)
    try:
        if isinstance(recorded, str):
            return began < datetime.fromisoformat(recorded).timestamp() + 1
        return valid_time(recorded) and began <= recorded + (0.0 if WINDOWS else 0.1)
    except (TypeError, ValueError, OverflowError, OSError):
        return False


def stop_process(pid, created):
    """Require the exact recorded identity and use one handle for both check and termination."""
    if not valid_pid(pid) or not valid_time(created):
        return False
    if WINDOWS:
        handle = _k32.OpenProcess(0x1000 | 0x0001, False, pid)  # query + terminate
        if not handle:
            return False
        try:
            return _created(handle) == created and bool(_k32.TerminateProcess(handle, 1))
        finally:
            _k32.CloseHandle(handle)
    # Linux test hosts expose start times through /proc with tick precision.
    if not hasattr(os, 'pidfd_open') or not hasattr(signal, 'pidfd_send_signal'):
        return False
    try:
        fd = os.pidfd_open(pid)
        try:
            began = process_started(pid)
            if began is None or abs(began - created) > 0.02:
                return False
            signal.pidfd_send_signal(fd, signal.SIGKILL)
            return True
        finally:
            os.close(fd)
    except OSError:
        return False


@contextmanager
def single_instance(path, wait=0.0):
    """Hold an exclusive lock file. Yields False if another process still holds it after `wait` seconds."""
    path.parent.mkdir(exist_ok=True, parents=True)
    with path.open('a+b') as file:
        if file.tell() == 0:
            file.write(b'\0')
            file.flush()
        until = time.monotonic() + wait
        while True:
            file.seek(0)
            try:
                if WINDOWS:
                    msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.lockf(file, fcntl.LOCK_EX | fcntl.LOCK_NB, 1)
                break
            except OSError:
                if time.monotonic() >= until:
                    yield False
                    return
                time.sleep(0.2)
        try:
            yield True
        finally:
            file.seek(0)
            if WINDOWS:
                msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.lockf(file, fcntl.LOCK_UN, 1)


def open_folder(path):
    if WINDOWS:
        os.startfile(str(path))
    else:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


def name_application(name):
    """Give the window its own taskbar button."""
    if WINDOWS:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(name)


def startup_message(title, text):
    """Show a plain system dialog when the program cannot open its own window."""
    if not WINDOWS:
        print(title, text, file=sys.stderr)
        return
    session = wintypes.DWORD()
    if _k32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session)) and session.value:
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x10)
