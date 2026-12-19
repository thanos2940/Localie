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
import subprocess
import sys
import threading
from pathlib import Path

MAX_RESTARTS = 25


class Layouts:
    """Client side: ``nodes(assembly, class) -> UnityPy TypeTreeNode | None``, cached."""

    def __init__(self, root: Path, unity_version: str):
        self.root, self.version = Path(root), unity_version
        self._proc: subprocess.Popen | None = None
        self._cache: dict[tuple[str, str], object] = {}
        self._lock = threading.Lock()
        self._restarts = 0
        self.dead = False
        self.error: str = ""

    def _start(self) -> bool:
        if self.dead or self._restarts > MAX_RESTARTS:
            if not self.error and self._restarts > MAX_RESTARTS:
                self.error = "TypeTreeGenerator worker restarted too many times"
            self.dead = True
            return False
        self._restarts += 1
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        start_exc = ""
        try:
            self._proc = subprocess.Popen(
                [sys.executable, "-m", "localie.archives.unity_layouts", str(self.root), self.version],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags,
                cwd=str(Path(__file__).resolve().parents[2]))
            ready = json.loads(self._proc.stdout.readline() or b"{}")
        except (OSError, ValueError) as exc:
            ready = {}
            start_exc = str(exc)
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
        proc = self._proc
        stderr = getattr(proc, "stderr", None)
        if proc is None or stderr is None:
            return ""
        try:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except (OSError, subprocess.TimeoutExpired):
                    return ""
            raw = proc.stderr.read(1024) or b""
            return " ".join(raw.decode("utf-8", "replace").split())[:limit]
        except OSError:
            return ""

    def _ask(self, assembly: str, cls: str) -> list | None:
        if self._proc is None or self._proc.poll() is not None:
            if not self._start():
                return None
        try:
            self._proc.stdin.write(json.dumps({"a": assembly, "c": cls}).encode() + b"\n")
            self._proc.stdin.flush()
            line = self._proc.stdout.readline()
            return json.loads(line).get("nodes") if line else None      # no line: the worker died on this class
        except (OSError, ValueError):
            return None

    def nodes(self, assembly: str, cls: str):
        key = (assembly, cls)
        with self._lock:
            if key not in self._cache:
                raw = self._ask(assembly, cls)
                self._cache[key] = _tree(raw) if raw else None
            return self._cache[key]

    def close(self) -> None:
        if self._proc is not None:
            for stream in (
            getattr(self._proc, "stdin", None),
            getattr(self._proc, "stdout", None),
            getattr(self._proc, "stderr", None),
        ):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            try:
                self._proc.terminate()
            except OSError:
                pass
            self._proc = None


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
