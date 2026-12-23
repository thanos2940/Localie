"""Layouts of a Unity game's script classes, made in a separate process.

``TypeTreeGeneratorAPI`` reads the game's code (``Managed/*.dll`` or ``GameAssembly.dll`` +
``global-metadata.dat``) and says how a script class's data is laid out. It is native code that ends the
whole process on some classes, so it runs in a worker: the parent asks for one class at a time over a
pipe (one JSON line each way); when the worker dies, that class has no layout and a new worker is started.

Run as a worker: ``python -m localie.archives.unity_layouts <game folder> <unity version>``.
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path

from ..core import subprocess_supervisor

MAX_RESTARTS = 25
START_TIMEOUT = 30.0
READ_TIMEOUT = 15.0
CLOSE_GRACE = 5.0


def _pump_lines(stream, out_q: queue.Queue[bytes]) -> None:
    try:
        while True:
            line = stream.readline()
            out_q.put(line)
            if not line:
                break
    except (OSError, ValueError):
        out_q.put(b"")


class Layouts:
    """Client side: ``nodes(assembly, class) -> UnityPy TypeTreeNode | None``, cached."""

    def __init__(
        self,
        root: Path,
        unity_version: str,
        *,
        start_timeout: float | None = None,
        read_timeout: float | None = None,
    ):
        self.root, self.version = Path(root), unity_version
        self._start_timeout = start_timeout
        self._read_timeout = read_timeout
        self._proc: subprocess.Popen | None = None
        self._lines: queue.Queue[bytes] | None = None
        self._reader: threading.Thread | None = None
        self._cache: dict[tuple[str, str], object] = {}
        self._lock = threading.Lock()
        self._proc_lock = threading.Lock()
        self._restarts = 0
        self.dead = False
        self.error: str = ""

    def _effective_start_timeout(self) -> float:
        return START_TIMEOUT if self._start_timeout is None else self._start_timeout

    def _effective_read_timeout(self) -> float:
        return READ_TIMEOUT if self._read_timeout is None else self._read_timeout

    @staticmethod
    def _readline_bounded(lines: queue.Queue[bytes] | None, timeout: float) -> bytes | None:
        if lines is None:
            return b""
        try:
            return lines.get(timeout=max(0.01, timeout))
        except queue.Empty:
            return None

    def _start(self) -> bool:
        if self.dead or self._restarts > MAX_RESTARTS:
            if not self.error and self._restarts > MAX_RESTARTS:
                self.error = "TypeTreeGenerator worker restarted too many times"
            self.dead = True
            return False
        self._restarts += 1
        start_timeout = self._effective_start_timeout()
        start_exc = ""
        timed_out = False
        ready: object = {}
        try:
            proc = subprocess_supervisor.spawn(
                [sys.executable, "-m", "localie.archives.unity_layouts", str(self.root), self.version],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=False,
                cwd=str(Path(__file__).resolve().parents[2]),
            )
            lines: queue.Queue[bytes] = queue.Queue()
            stdout = getattr(proc, "stdout", None)
            reader: threading.Thread | None = None
            if stdout is not None:
                reader = threading.Thread(
                    target=_pump_lines,
                    args=(stdout, lines),
                    name=f"unity-layouts-{getattr(proc, 'pid', 'worker')}",
                    daemon=True,
                )
                reader.start()
            with self._proc_lock:
                self._proc = proc
                self._lines = lines
                self._reader = reader
            line = self._readline_bounded(lines, start_timeout)
            if line is None:
                timed_out = True
            else:
                ready = json.loads(line or b"{}")
        except (OSError, ValueError) as exc:
            ready = {}
            start_exc = str(exc)
        if timed_out:
            self.error = f"TypeTreeGenerator worker timed out starting after {start_timeout:g}s"[:300]
            self.close()
            self.dead = True
            return False
        if not isinstance(ready, dict) or not ready.get("ready"):
            ready_err = str(ready.get("error") or "").strip() if isinstance(ready, dict) else ""
            stderr_err = self._read_stderr_snippet()
            parts = [p for p in (ready_err, stderr_err) if p]
            if len(parts) == 2 and parts[1] in parts[0]:
                parts.pop()
            self.error = ("; ".join(parts) or start_exc.strip() or "TypeTreeGenerator worker failed to start")[:300]
            self.close()
            self.dead = True          # the game's code cannot be loaded at all
            return False
        return True

    def _read_stderr_snippet(self, limit: int = 300) -> str:
        with self._proc_lock:
            proc = self._proc
        stderr = getattr(proc, "stderr", None)
        if proc is None or stderr is None:
            return ""
        try:
            stdin = getattr(proc, "stdin", None)
            if stdin is not None:
                try:
                    stdin.close()
                except (OSError, ValueError):
                    pass
            wait_fn = getattr(proc, "wait", None)
            if callable(wait_fn):
                try:
                    wait_fn(timeout=1.0)
                except subprocess.TimeoutExpired:
                    subprocess_supervisor.terminate_tree(proc, grace=0.2)
                    try:
                        wait_fn(timeout=1.0)
                    except (OSError, subprocess.TimeoutExpired):
                        return ""
            poll_fn = getattr(proc, "poll", None)
            if callable(poll_fn) and poll_fn() is None:
                return ""
            raw = stderr.read(1024) or b""
            return " ".join(raw.decode("utf-8", "replace").split())[:limit]
        except (OSError, ValueError):
            return ""

    def _ask(self, assembly: str, cls: str) -> list | None:
        with self._proc_lock:
            proc = self._proc
            lines = self._lines
        if proc is None or proc.poll() is not None:
            if proc is not None:
                self.close()
            if not self._start():
                return None
            with self._proc_lock:
                proc = self._proc
                lines = self._lines
        if proc is None:
            return None
        try:
            stdin = getattr(proc, "stdin", None)
            if stdin is None:
                return None
            stdin.write(json.dumps({"a": assembly, "c": cls}).encode() + b"\n")
            stdin.flush()
            line = self._readline_bounded(lines, self._effective_read_timeout())
            if line is None:
                # Worker hung on this class: terminate and reap its process tree; next class gets a fresh worker.
                self.close()
                return None
            if not line:
                # No line: the worker died on this class; reap it cleanly.
                self.close()
                return None
            return json.loads(line).get("nodes")
        except (OSError, ValueError):
            self.close()
            return None

    def nodes(self, assembly: str, cls: str):
        key = (assembly, cls)
        with self._lock:
            if key not in self._cache:
                raw = self._ask(assembly, cls)
                self._cache[key] = _tree(raw) if raw else None
            return self._cache[key]

    def close(self) -> None:
        with self._proc_lock:
            proc = self._proc
            reader = self._reader
            self._proc = None
            self._reader = None
            self._lines = None
        if proc is not None:
            stdin = getattr(proc, "stdin", None)
            if stdin is not None:
                try:
                    stdin.close()
                except (OSError, ValueError):
                    pass
            subprocess_supervisor.terminate_tree(proc)
            subprocess_supervisor.wait_bounded(proc, grace=CLOSE_GRACE)
        if reader is not None and reader.is_alive():
            reader.join(timeout=1.0)


def _tree(raw: list):
    from UnityPy.helpers.TypeTreeNode import TypeTreeNode
    return TypeTreeNode.from_list([TypeTreeNode(level, typ, name, 0, 0, m_MetaFlag=meta) for level, typ, name, meta in raw])


def _worker(root: str, version: str) -> int:
    out = os.fdopen(os.dup(1), "wb")            # our own copy of the pipe: the library prints to fd 1 and 2
    null = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null, 1)
    os.dup2(null, 2)

    def send(obj) -> None:
        out.write(json.dumps(obj).encode() + b"\n")
        out.flush()

    try:
        from UnityPy.helpers.TypeTreeGenerator import TypeTreeGenerator
        gen = TypeTreeGenerator(version, "AssetStudio")
        gen.load_local_game(root)
    except Exception as exc:
        send({"ready": False, "error": str(exc)[:300]})
        return 1
    send({"ready": True})
    for line in sys.stdin.buffer:
        try:
            req = json.loads(line)
            assembly = req["a"] if req["a"].endswith(".dll") else req["a"] + ".dll"
            nodes = [[n.m_Level, n.m_Type, n.m_Name, n.m_MetaFlag] for n in gen.get_nodes(assembly, req["c"])]
        except Exception:
            nodes = None
        send({"nodes": nodes})
    return 0


if __name__ == "__main__":
    sys.exit(_worker(sys.argv[1], sys.argv[2]))
