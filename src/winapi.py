"""Every operating-system call the program needs, in one place.

On Windows each function uses a typed Win32 call. Elsewhere it has a plain equivalent, so tests can run
on any system. A failed call never stops a job. It returns None or False and the caller decides.
"""

import os
import sys
import time
from contextlib import contextmanager
from datetime import datetime

WINDOWS = os.name == 'nt'

if WINDOWS:
    import ctypes
    import msvcrt
    import subprocess
    from ctypes import wintypes

    _k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _k32.GetCurrentProcess.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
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
    """Yield the workstation to interactive programs and never raise a system error dialog."""
    if WINDOWS:
        _k32.SetErrorMode(1 | 2 | 32768)
        _k32.SetPriorityClass(_k32.GetCurrentProcess(), 0x4000)  # BELOW_NORMAL_PRIORITY_CLASS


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


def process_started(pid):
    """Start time (seconds since 1970) of a running process, or None if it has ended."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if WINDOWS:
        handle = _k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            code = wintypes.DWORD()
            if not _k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:  # STILL_ACTIVE
                return None
            times = [wintypes.FILETIME() for _ in range(4)]
            if not _k32.GetProcessTimes(handle, *map(ctypes.byref, times)):
                return 0.0
            ticks = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
            return ticks / 1e7 - 11644473600.0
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


def still_running(pid, recorded):
    """True if `pid` is the process that noted the time `recorded` after it started.

    Windows reuses process numbers. After a crash or a restart the number may belong to an unrelated
    program, which can only have started later than the recorded time. `recorded` is seconds since 1970,
    or an ISO local time in records written by version 1.0.
    """
    began = process_started(pid)
    if began is None:
        return False
    try:
        if not isinstance(recorded, (int, float)):
            recorded = datetime.fromisoformat(recorded).timestamp()
        return began <= recorded + 5
    except (TypeError, ValueError):
        return True


def stop_process(pid, recorded):
    """End a job that no longer reacts to a cancel request. Only ever the process that wrote the record."""
    if not still_running(pid, recorded):
        return False
    if WINDOWS:
        handle = _k32.OpenProcess(0x0001, False, int(pid))  # PROCESS_TERMINATE
        if not handle:
            return False
        try:
            return bool(_k32.TerminateProcess(handle, 1))
        finally:
            _k32.CloseHandle(handle)
    os.kill(int(pid), signal.SIGKILL)
    return True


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
