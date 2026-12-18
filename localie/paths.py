"""Well-known locations inside the Localie folder, plus the user's location settings (localie.json)."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = ROOT / "localie.json"
DEFAULTS_DIR = Path(__file__).resolve().parent / "defaults"
STATIC_DIR = Path(__file__).resolve().parent / "server" / "static"
LSLIB_DIVINE = ROOT / "tools" / "lslib" / "Packed" / "Tools" / "Divine.exe"
AESDUMPSTER = ROOT / "tools" / "aesdumpster" / "AESDumpster-Win64.exe"
RETOC = ROOT / "tools" / "retoc" / "retoc.exe"
FONTS_DIR = ROOT / "tools" / "fonts"
VENV_PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"


def load_config() -> dict:
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_config(**changes) -> dict:
    cfg = {**load_config(), **changes}
    payload = json.dumps(cfg, indent=2)
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(CONFIG_FILE.parent), prefix=".localie.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        if os.name != "nt":
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, CONFIG_FILE)
        if os.name != "nt":
            try:
                os.chmod(CONFIG_FILE, 0o600)
            except OSError:
                pass
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return cfg


def _projects_dir() -> Path:
    """LOCALIE_PROJECTS, else localie.json's projects_dir (e.g. on a bigger disk), else ./projects."""
    return Path(os.environ.get("LOCALIE_PROJECTS") or load_config().get("projects_dir") or ROOT / "projects")


PROJECTS_DIR = _projects_dir()


def find_executable(name: str, extra: list[Path] | None = None) -> str | None:
    """Locate a CLI on PATH or in a few well-known install folders."""
    for candidate in extra or []:
        if candidate.is_file():
            return str(candidate)
    return shutil.which(name)


def claude_cli() -> str | None:
    home = Path.home()
    return find_executable("claude", [home / ".local" / "bin" / "claude.exe"])


def antigravity_cli() -> str | None:
    local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    return find_executable("agy", [local / "agy" / "bin" / "agy.exe"])


def gemini_cli() -> str | None:
    appdata = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    return find_executable("gemini", [appdata / "npm" / "gemini.cmd"])


def aesdumpster_exe() -> str | None:
    env = os.environ.get("LOCALIE_AESDUMPSTER")
    if env:
        return str(Path(env)) if Path(env).is_file() else None
    return find_executable("AESDumpster-Win64", [ROOT / "tools" / "aesdumpster" / "AESDumpster-Win64.exe"])


def retoc_exe() -> str | None:
    env = os.environ.get("LOCALIE_RETOC")
    if env:
        return str(Path(env)) if Path(env).is_file() else None
    return find_executable("retoc", [ROOT / "tools" / "retoc" / "retoc.exe"])
