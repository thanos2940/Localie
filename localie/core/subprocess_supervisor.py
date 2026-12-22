"""Shared local subprocess supervisor with process-group isolation and bounded cleanup.

Uses only the Python standard library. On POSIX, child processes are launched in a new
session (``start_new_session=True``) so ``os.killpg()`` terminates the entire process
tree. On Windows, child processes are launched with ``CREATE_NEW_PROCESS_GROUP`` and
(best-effort) attached to a Win32 Job Object configured with
``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``, with ``taskkill /F /T`` as fallback.
"""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

_JOB_LOCK = threading.Lock()
_JOB_HANDLES: dict[int, int] = {}

_IS_WINDOWS = os.name == "nt"
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


def _attach_windows_job(proc: subprocess.Popen) -> int | None:
    """Best-effort attach *proc* to a Windows Job Object that kills all descendants on close."""
    if not _IS_WINDOWS:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
        info.BasicLimitInformation.LimitFlags = 0x2000
        # JobObjectExtendedLimitInformation = 9
        if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            kernel32.CloseHandle(job)
            return None
        proc_handle = int(getattr(proc, "_handle", 0) or 0)
        if not proc_handle or not kernel32.AssignProcessToJobObject(job, proc_handle):
            kernel32.CloseHandle(job)
            return None
        with _JOB_LOCK:
            _JOB_HANDLES[proc.pid] = int(job)
        return int(job)
    except Exception:
        return None


def _close_windows_job(pid: int, *, terminate: bool = False) -> None:
    if not _IS_WINDOWS:
        return
    with _JOB_LOCK:
        job = _JOB_HANDLES.pop(pid, None)
    if not job:
        return
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        if terminate:
            kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            kernel32.TerminateJobObject.restype = wintypes.BOOL
            kernel32.TerminateJobObject(job, 1)
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(job)
    except Exception:
        pass


def spawn(
    cmd: list[str],
    *,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text: bool = True,
    encoding: str = "utf-8",
    errors: str = "replace",
) -> subprocess.Popen:
    """Spawn *cmd* in an isolated process group / session."""
    kwargs: dict = {
        "cwd": str(cwd) if cwd is not None else None,
        "env": env,
        "stdin": stdin,
        "stdout": stdout,
        "stderr": stderr,
        "text": text,
    }
    if text:
        kwargs["encoding"] = encoding
        kwargs["errors"] = errors
    if _IS_WINDOWS:
        kwargs["creationflags"] = _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    if _IS_WINDOWS:
        _attach_windows_job(proc)
    return proc


def _close_pipes(proc: subprocess.Popen) -> None:
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(proc, name, None)
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                pass


def terminate_tree(proc: subprocess.Popen, *, grace: float = 0.25) -> None:
    """Terminate *proc* and every descendant process in its group/job."""
    pid = getattr(proc, "pid", None)
    poll_fn = getattr(proc, "poll", None)
    kill_fn = getattr(proc, "kill", None) or getattr(proc, "terminate", None)
    if _IS_WINDOWS:
        if pid is not None:
            _close_windows_job(pid, terminate=True)
        if (not callable(poll_fn) or poll_fn() is None) and pid is not None:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True,
                    timeout=15,
                    creationflags=_CREATE_NO_WINDOW,
                )
            except Exception:
                pass
        if (not callable(poll_fn) or poll_fn() is None) and callable(kill_fn):
            try:
                kill_fn()
            except OSError:
                pass
        return

    # POSIX: proc was started with start_new_session=True, so pgid == proc.pid.
    if pid is not None:
        try:
            os.killpg(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        deadline = time.monotonic() + max(0.0, grace)
        while callable(poll_fn) and poll_fn() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    if (not callable(poll_fn) or poll_fn() is None) and callable(kill_fn):
        try:
            kill_fn()
        except OSError:
            pass


def wait_bounded(proc: subprocess.Popen, *, grace: float = 5.0) -> int | None:
    """Wait for *proc* up to *grace* seconds; force-kill its tree if it does not exit."""
    wait_fn = getattr(proc, "wait", None)
    poll_fn = getattr(proc, "poll", None)
    try:
        if callable(wait_fn):
            return wait_fn(timeout=max(0.1, grace))
        return poll_fn() if callable(poll_fn) else None
    except subprocess.TimeoutExpired:
        terminate_tree(proc, grace=0.2)
        try:
            return wait_fn(timeout=max(0.5, grace))
        except subprocess.TimeoutExpired:
            return poll_fn() if callable(poll_fn) else None
    finally:
        if _IS_WINDOWS and getattr(proc, "pid", None) is not None:
            _close_windows_job(proc.pid, terminate=False)
        _close_pipes(proc)


def run_streaming(
    cmd: list[str],
    *,
    stdin_text: str = "",
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
    stop: threading.Event | None = None,
    on_proc: Callable[[subprocess.Popen], None] | None = None,
    on_line: Callable[[str], None] | None = None,
    wait_grace: float = 5.0,
) -> tuple[int | None, bool]:
    """Run *cmd* with concurrent stdin feeding, line-by-line stdout reading, and bounded reaping.

    Returns ``(returncode, timed_out)``.
    """
    was_stopped_on_entry = stop is not None and stop.is_set()
    proc = spawn(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if on_proc is not None:
        on_proc(proc)

    done = threading.Event()
    timed_out = threading.Event()

    def _on_timeout() -> None:
        if not done.is_set():
            timed_out.set()
            terminate_tree(proc)

    timer: threading.Timer | None = None
    if timeout is not None and timeout > 0:
        timer = threading.Timer(timeout, _on_timeout)
        timer.daemon = True
        timer.start()

    stop_watcher: threading.Thread | None = None
    if stop is not None and not was_stopped_on_entry:
        def _watch_stop() -> None:
            while not done.is_set():
                if stop.wait(timeout=0.05):
                    if not done.is_set():
                        terminate_tree(proc)
                    return

        stop_watcher = threading.Thread(target=_watch_stop, name=f"stop-watch-{proc.pid}", daemon=True)
        stop_watcher.start()

    def _feed_stdin() -> None:
        stream = proc.stdin
        if stream is None:
            return
        try:
            if stdin_text:
                stream.write(stdin_text)
                stream.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    writer = threading.Thread(target=_feed_stdin, name=f"stdin-writer-{proc.pid}", daemon=True)
    writer.start()

    try:
        if proc.stdout is not None:
            for line in proc.stdout:
                if on_line is not None:
                    on_line(line)
    finally:
        done.set()
        if timer is not None:
            timer.cancel()
        writer.join(timeout=2.0)
        if stop_watcher is not None:
            stop_watcher.join(timeout=0.5)
        rc = wait_bounded(proc, grace=wait_grace)
    return rc, timed_out.is_set()


def run_captured(
    cmd: list[str],
    *,
    stdin_text: str | None = None,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 30.0,
    wait_grace: float = 5.0,
) -> subprocess.CompletedProcess[str]:
    """Run *cmd* in an isolated process group, capture stdout/stderr, and kill the tree on timeout."""
    proc = spawn(
        cmd,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        stdout, stderr = proc.communicate(input=stdin_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        terminate_tree(proc)
        wait_bounded(proc, grace=wait_grace)
        raise
    else:
        if _IS_WINDOWS and getattr(proc, "pid", None) is not None:
            _close_windows_job(proc.pid, terminate=False)
        _close_pipes(proc)
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout or "", stderr or "")
