"""Thin wrapper around LSLib's Divine.exe (Norbyte/lslib), used to cross-check
built paks and to unpack game data (e.g. dialog files) for context mining."""
from __future__ import annotations

import subprocess
from pathlib import Path

from ...paths import LSLIB_DIVINE


def available() -> bool:
    return LSLIB_DIVINE.is_file()


def _run(args: list[str], timeout: int = 600) -> str:
    if not available():
        raise FileNotFoundError(f"LSLib not found at {LSLIB_DIVINE}")
    proc = subprocess.run([str(LSLIB_DIVINE), "-g", "bg3", *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).strip()[-2000:])
    return proc.stdout


def list_package(pak: str | Path) -> list[tuple[str, int]]:
    out = []
    for line in _run(["-a", "list-package", "-s", str(Path(pak))]).splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[1].isdigit():
            out.append((parts[0], int(parts[1])))
    return out


def extract_package(pak: str | Path, dest: str | Path, expression: str | None = None) -> None:
    args = ["-a", "extract-package", "-s", str(Path(pak)), "-d", str(Path(dest))]
    if expression:
        args += ["-x", expression]
    _run(args, timeout=3600)


def convert_loca(src: str | Path, dest: str | Path) -> None:
    """.loca <-> .xml, direction chosen by the file extensions."""
    _run(["-a", "convert-loca", "-s", str(Path(src)), "-d", str(Path(dest))])
