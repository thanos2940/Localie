"""A localization project: one game source file, one target language, one folder."""
from __future__ import annotations

import copy
import difflib
import gc
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import struct
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from .. import adapters
from ..paths import DEFAULTS_DIR, PROJECTS_DIR
from . import db, langs, pathguard, plurals
from .atomic import atomic_write_text

STUCK_AFTER = db.STUCK_AFTER  # failed batches after which the runner leaves a string to a person
SOURCE_CHANGE_CHUNK = 2000
WAL_CHECKPOINT_ROWS = 10000
_VOCAB: dict[tuple, set[str]] = {}
_VOCAB_LOCK = threading.Lock()
_VOCAB_LOCKS: dict[str, threading.Lock] = {}
_VOCAB_META_KEY = "source_vocab_v2"
_STATS: dict[str, tuple[float, object, dict]] = {}   # project folder -> (when counted, db version, the counts)
_STATS_LOCK = threading.Lock()
_STATS_LOCKS: dict[str, threading.Lock] = {}
_CONFIG_LOCK = threading.Lock()
_CONFIG_LOCKS: dict[str, threading.RLock] = {}


def _config_lock(folder: Path) -> threading.RLock:
    """Return the per-project reentrant lock keyed by resolved project folder path."""
    key = str(Path(folder).resolve())
    with _CONFIG_LOCK:
        lock = _CONFIG_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _CONFIG_LOCKS[key] = lock
        return lock


def read_project_config(folder: Path, known: tuple | None = None) -> tuple[tuple, dict | None]:
    """``project.json`` and its stamp; the content is None when the stamp is still ``known``.

    Under the writer's lock: Windows refuses to replace a file while another thread has it open, and agents
    look at this file constantly."""
    path = Path(folder) / "project.json"
    with _config_lock(folder):
        st = path.stat()
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        text = None if stamp == known else path.read_text(encoding="utf-8")
    return stamp, None if text is None else json.loads(text)


def _write_project_config_atomic(config_path: Path, config: dict) -> None:
    """Replace ``project.json`` in one step, so that a reader never sees half of it."""
    atomic_write_text(config_path, json.dumps(config, indent=2, ensure_ascii=False))


def update_project_config(
    folder: Path,
    changes: dict | None = None,
    *,
    settings: dict | None = None,
    remove_keys: Iterable[str] = (),
    remove_settings: Iterable[str] = (),
    fallback_config: dict | None = None,
) -> dict:
    """Atomically reload ``project.json``, apply only the requested deltas, and replace it on disk."""
    folder = Path(folder)
    config_path = folder / "project.json"
    with _config_lock(folder):
        if config_path.is_file():
            base = json.loads(config_path.read_text(encoding="utf-8"))
            if not isinstance(base, dict):
                base = {}
        elif fallback_config is not None:
            base = copy.deepcopy(fallback_config)
        else:
            base = {}

        disk_settings = base.get("settings")
        merged_settings = dict(DEFAULT_SETTINGS)
        if isinstance(disk_settings, dict):
            merged_settings.update(copy.deepcopy(disk_settings))

        top_changes = dict(changes) if changes else {}
        nested_settings = top_changes.pop("settings", None)

        for key in remove_keys:
            if key != "settings":
                base.pop(key, None)
        for key, value in top_changes.items():
            base[key] = copy.deepcopy(value)

        for key in remove_settings:
            merged_settings.pop(key, None)
        if isinstance(nested_settings, dict):
            for key, value in nested_settings.items():
                merged_settings[key] = copy.deepcopy(value)
        if settings:
            for key, value in settings.items():
                merged_settings[key] = copy.deepcopy(value)

        base["settings"] = merged_settings
        _write_project_config_atomic(config_path, base)
        return base


def _db_version(db_path: Path) -> tuple | None:
    """Lightweight SQLite write-version fingerprint (no queries or persistent handles).

    Combines main DB inode/size + file change counter (bytes 24..28) with the WAL-index
    header when active WAL frames exist (mxFrame > 0), falling back to WAL file metadata.
    Returns ``None`` if the database is missing or cannot be read so callers recompute safely.
    """
    try:
        st = db_path.stat()
    except OSError:
        return None
    db_hdr = b""
    if st.st_size >= 28:
        try:
            with open(db_path, "rb") as f:
                f.seek(24)
                db_hdr = f.read(4)
        except OSError:
            return None
    wal_sig: bytes | tuple[int, int] = b""
    shm_path = Path(f"{db_path}-shm")
    wal_path = Path(f"{db_path}-wal")
    try:
        with open(shm_path, "rb") as f:
            hdr = f.read(48)
        if len(hdr) >= 20:
            mx_frame = struct.unpack_from("<I", hdr, 16)[0]
            if mx_frame > 0:
                wal_sig = hdr
    except FileNotFoundError:
        try:
            wst = wal_path.stat()
            if wst.st_size > 0:
                wal_sig = (wst.st_size, wst.st_mtime_ns)
        except FileNotFoundError:
            pass
        except OSError:
            return None
    except OSError:
        return None
    return (st.st_ino, st.st_size, st.st_mtime_ns, db_hdr, wal_sig)

DEFAULT_SETTINGS = {
    "batch_units": 300,          # max strings per translation batch (bigger = less fixed overhead per string)
    "batch_chars": 20000,        # max source characters per batch
    "review_units": 300,
    "review_chars": 50000,       # max source+target characters per review batch
    "review_share": 20,          # the review phase takes this percent of the translations, riskiest first (100 = all)
    "keep_work_days": 30,        # finished batch folders older than this are packed into a monthly zip
    "keep_history": 3,           # earlier model translations kept per string (your own edits are always kept)
    "keep_builds": 3,            # build folders kept
    "glossary_units": 250,
    "include_reference": False,  # show the old machine translation to agents as a hint
    "stage_notes": True,         # include the game's stage directions for dialogue lines (more tokens, better tone)
    "tm_examples": 18,           # similar already-translated lines shown in each brief
    "tm_example_chars": 4000,    # max total source+target characters across those examples
    "around_chars": 8000,        # max total characters across surrounding neighbor lines per batch
    "share_tm": True,            # sync approved/reviewed strings into the workspace shared TM
    "auto_pretranslate_tm": True,  # fill 100% exact TM matches automatically during source import
    "share_glossary": True,      # sync approved glossary terms into the workspace shared glossary
    "use_workspace_glossary": True,  # inherit approved workspace glossary terms in prompts and QA
    "build_fallback": "reference",  # untranslated strings in a build: reference | source
    "export_min_status": "translated",  # minimum approval status for export: translated | checked | reviewed
    "export_qa_gate": "off",     # hard QA errors on export: off | skip | block
    "game_dir": "",              # the game's install folder; its files are read and written in place
    "game_source_file": "",      # override: the game's localization file (default: from the game folder)
    "game_context_files": "",    # override: ';'-separated data files with conversations
    "work_dir": "",              # scratch folder on the game's disk (default: next to the game folder)
    "export_mode": "manual",     # manual | batch (after translation batches) | interval
    "export_min_gap": 3,         # minutes between automatic exports in 'batch' mode
    "export_interval": 15,       # minutes between exports in 'interval' mode
    "claude_model": "",
    "antigravity_model": "",
    "antigravity_fallbacks": "",  # used while the main model's quota group is used up
    "api_fallbacks": "",         # api:<provider>:<model>, comma-separated: used when the CLI models are out of
                                 # quota or their safety filter refuses lines (keys: environment or localie.json)
    "api_thinking_budget": "",   # optional Gemini 2.5+ thinkingBudget override (empty = model/phase default)
    "api_reasoning_effort": "",  # optional OpenAI reasoning_effort override (empty = default "low")
    "cli_only": False,           # never use an API model, even if one is listed
    "budget_tokens_day": 0,      # max API tokens per day (0 = no limit)
    "budget_tokens_project": 0,  # max API tokens for the whole project (0 = no limit)
    "budget_cost_project": 0.0,  # max API USD spend for the whole project (0 = no limit)
    "claude_fallbacks": "",
    "gemini_fallbacks": "",
    "gemini_model": "",
}
TRANSLATED = ("translated", "checked", "reviewed")
EXPORT_MODES = ("manual", "batch", "interval")
BUILD_FALLBACKS = ("reference", "source")
EXPORT_MIN_STATUSES = ("translated", "checked", "reviewed")
EXPORT_QA_GATES = ("off", "skip", "block")
GAME_PATH_SETTINGS = ("game_dir", "game_source_file", "game_context_files", "work_dir")
SKIP_KINDS = ("dev", "empty")
LEGACY_ANTIGRAVITY_MODELS = ("gemini-3.8-flash-low", "gemini-hydrogen-low")


def cached_vocab(project: "Project") -> set[str] | None:
    """Return the currently cached in-memory vocabulary set for ``project``, or None if cold."""
    key = (str(project.folder), project.config.get("imported_at"))
    with _VOCAB_LOCK:
        return _VOCAB.get(key)


def clear_caches(folder: Path, *, include_vocab: bool = False) -> None:
    """Drop in-memory stats, section, and glossary caches (and optionally vocab cache) for a project folder."""
    from . import sections
    key = str(Path(folder))
    with _STATS_LOCK:
        _STATS.pop(key, None)
    sections.clear_cache(folder)
    if include_vocab:
        with _VOCAB_LOCK:
            for k in [k for k in _VOCAB if k[0] == key]:
                _VOCAB.pop(k, None)
    from . import glossary as _glossary
    _glossary.clear_matcher_cache(folder)


def delete_project(folder: Path) -> None:
    """Clear caches and remove a project folder from disk.

    Closes pooled SQLite handles and retries ``shutil.rmtree`` briefly on Windows sharing
    violations while any in-flight SQLite handle finishes closing. Leaves ``project.json``
    intact if removal ultimately fails so the project is never stranded on disk.
    """
    folder = Path(folder)
    resolved_key = str(folder.resolve())
    clear_caches(folder, include_vocab=True)
    from . import glossary as _glossary
    _glossary.clear_matcher_cache(folder, drop_lock=True)
    key = str(folder)
    with _STATS_LOCK:
        _STATS_LOCKS.pop(key, None)
    with _VOCAB_LOCK:
        _VOCAB_LOCKS.pop(key, None)
    db_path = folder / "localie.db"
    if not folder.exists():
        db.close_pool(db_path)
        with _CONFIG_LOCK:
            _CONFIG_LOCKS.pop(resolved_key, None)
        return
    cfg_path = folder / "project.json"
    cfg_bytes: bytes | None = None
    if cfg_path.is_file():
        try:
            cfg_bytes = cfg_path.read_bytes()
        except OSError:
            cfg_bytes = None
    db.close_pool(db_path)
    for attempt in range(25):
        gc.collect()
        try:
            shutil.rmtree(folder)
            with _CONFIG_LOCK:
                _CONFIG_LOCKS.pop(resolved_key, None)
            return
        except PermissionError:
            db.close_pool(db_path)
            if attempt == 24:
                if cfg_bytes is not None and folder.is_dir() and not cfg_path.exists():
                    try:
                        cfg_path.write_bytes(cfg_bytes)
                    except OSError:
                        pass
                raise
            time.sleep(0.1)


_GREEK_LATIN = str.maketrans({
    "α": "a", "β": "v", "γ": "g", "δ": "d", "ε": "e", "ζ": "z", "η": "i", "θ": "th", "ι": "i", "κ": "k", "λ": "l",
    "μ": "m", "ν": "n", "ξ": "x", "ο": "o", "π": "p", "ρ": "r", "σ": "s", "ς": "s", "τ": "t", "υ": "y", "φ": "f",
    "χ": "ch", "ψ": "ps", "ω": "o"})


def slugify(name: str) -> str:
    """A folder name for a project: lower-case ASCII with dashes. Accents are dropped and Greek letters are
    written in Latin ("Μάντισον — Ελληνικά" -> "mantison-ellinika"); a name with no usable letters gets a short
    code of its own, so two such projects never share a folder."""
    plain = "".join(c for c in unicodedata.normalize("NFD", name.lower()) if unicodedata.category(c) != "Mn")
    s = re.sub(r"[^a-z0-9]+", "-", plain.translate(_GREEK_LATIN)).strip("-")
    return s or "project-" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:6]


def unit_hash(source: str, plural: str | None = None) -> str:
    """What makes two strings the same: the source text, and its plural when it has one."""
    return text_hash(f"{source}\x00{plural}" if plural else source)


def text_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def normalize_game_dir(raw: str | Path | None) -> str:
    """Normalize a game install directory path for stable cross-platform game grouping."""
    text = str(raw or "").strip().strip('"')
    if not text:
        return ""
    norm = text.replace("\\", "/")
    while "//" in norm[2:]:
        norm = norm[:2] + norm[2:].replace("//", "/")
    norm = norm.rstrip("/")
    if len(norm) == 2 and norm[1] == ":":
        norm += "/"
    return norm.lower()


def compute_game_group(config: dict, folder: Path | None = None, game_name: str = "") -> str:
    """Compute a deterministic, URL-safe game_group ID from adapter ID and normalized game_dir or title."""
    adapter_id = str(config.get("game") or "generic").strip().lower() or "generic"
    settings = config.get("settings") if isinstance(config.get("settings"), dict) else {}
    norm_dir = normalize_game_dir(settings.get("game_dir") or config.get("game_dir") or "")
    raw_title = str(config.get("game_title") or "").strip()
    if not raw_title and adapter_id != "generic":
        raw_title = str(game_name or "").strip()
    fallback_name = str(config.get("name") or (folder.name if folder else "")).strip()
    label = raw_title or fallback_name or adapter_id
    if norm_dir:
        key = f"{adapter_id}|dir|{norm_dir}"
    elif raw_title:
        key = f"{adapter_id}|title|{slugify(raw_title)}"
    else:
        key = f"{adapter_id}|name|{slugify(fallback_name)}"
    prefix = slugify(label)[:32] or slugify(adapter_id) or "game"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]
    return f"{prefix}-{digest}"


def link_or_copy_file(src: Path, dst: Path) -> bool:
    """Hardlink ``src`` to ``dst`` when supported, falling back cleanly to ``shutil.copy2``.

    Returns True when a hardlink was created, False when a regular copy was made.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
        return True
    except (OSError, NotImplementedError, AttributeError):
        shutil.copy2(src, dst)
        return False


@dataclass
class ProjectLoadError:
    """Structured error descriptor for a project folder that could not be opened."""

    folder: Path
    slug: str
    name: str
    error_type: str
    error: str
    hint: str

    def to_dict(self) -> dict:
        return {
            "slug": self.slug,
            "name": self.name,
            "status": "error",
            "error_type": self.error_type,
            "error": self.error,
            "error_hint": self.hint,
            "folder": str(self.folder),
        }


def _best_effort_name(folder: Path, config: dict | None = None) -> str:
    if isinstance(config, dict) and isinstance(config.get("name"), str) and config["name"].strip():
        return config["name"].strip()
    cfg = folder / "project.json"
    if cfg.is_file():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("name"), str) and data["name"].strip():
                return data["name"].strip()
        except Exception:
            pass
    return folder.name


def classify_project_error(folder: Path, exc: Exception, config: dict | None = None) -> ProjectLoadError:
    """Translate a project load/open exception into a plain-language, actionable descriptor."""
    folder = Path(folder)
    slug = folder.name
    name = _best_effort_name(folder, config)
    detail = str(exc).strip() or exc.__class__.__name__

    if isinstance(exc, db.SchemaError):
        return ProjectLoadError(
            folder=folder,
            slug=slug,
            name=name,
            error_type="schema_version",
            error=f"Project folder '{slug}' uses a newer database version: {detail}",
            hint="Update Localie to a newer version to open this project.",
        )

    if isinstance(exc, sqlite3.OperationalError) and ("locked" in detail.lower() or "busy" in detail.lower()):
        return ProjectLoadError(
            folder=folder,
            slug=slug,
            name=name,
            error_type="database_locked",
            error=f"Project folder '{slug}' could not open localie.db because the database is locked ({detail}).",
            hint="Close any other Localie window or tool accessing localie.db, then retry.",
        )

    if isinstance(exc, sqlite3.DatabaseError):
        return ProjectLoadError(
            folder=folder,
            slug=slug,
            name=name,
            error_type="database_corrupt",
            error=f"Project folder '{slug}' has a damaged or unreadable localie.db ({detail}).",
            hint="Restore localie.db from a backup, or delete this broken project folder if you no longer need it.",
        )

    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError, KeyError, TypeError, AttributeError)):
        return ProjectLoadError(
            folder=folder,
            slug=slug,
            name=name,
            error_type="config_invalid",
            error=f"Project folder '{slug}' has an invalid or incomplete project.json ({detail}).",
            hint="Check or restore project.json in this folder, or delete the broken project.",
        )

    if isinstance(exc, (FileNotFoundError, ValueError, LookupError)):
        return ProjectLoadError(
            folder=folder,
            slug=slug,
            name=name,
            error_type="adapter_error",
            error=f"Project folder '{slug}' could not be loaded ({detail}).",
            hint="Check the project folder's configuration and source manifest, or delete the broken project.",
        )

    return ProjectLoadError(
        folder=folder,
        slug=slug,
        name=name,
        error_type="unknown",
        error=f"Project folder '{slug}' could not be opened ({detail}).",
        hint="Inspect the project folder on disk and retry, or delete the broken project.",
    )


def resolve_source_lang(raw: str | None) -> langs.Language:
    """Resolve a project's configured source language to its canonical Language profile, defaulting to English."""
    if not raw or not isinstance(raw, str) or not raw.strip():
        return langs.get("en")
    profiles = langs.all_profiles()
    raw_s = raw.strip()
    prof = langs.get(raw_s)
    if prof.code in profiles:
        return prof
    from . import tm
    code = tm.normalize_source_lang(raw_s)
    prof = langs.get(code)
    if prof.code in profiles:
        return prof
    raw_low = raw_s.lower()
    for p in profiles.values():
        if p.name.lower() == raw_low:
            return p
    return langs.get("en")


class Project:
    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.config_path = self.folder / "project.json"
        if not self.config_path.is_file():
            raise FileNotFoundError(f"no project at {self.folder}")
        _, self.config = read_project_config(self.folder)
        self.config["settings"] = {**DEFAULT_SETTINGS, **self.config.get("settings", {})}
        self._config_snapshot = copy.deepcopy(self.config)
        self.adapter = adapters.for_project(self.config, self.folder)
        self.lang = langs.get(self.config["target_code"], self.config["target_lang"])
        self._conn: sqlite3.Connection | None = None

    # ---- basics -------------------------------------------------------------
    @property
    def slug(self) -> str:
        return self.folder.name

    @property
    def name(self) -> str:
        return self.config["name"]

    @property
    def source_lang(self) -> langs.Language:
        return resolve_source_lang(self.config.get("source_lang"))

    @property
    def game_title(self) -> str:
        title = str(self.config.get("game_title") or "").strip()
        if title:
            return title
        if self.config.get("game") != "generic":
            return self.adapter.GAME_NAME
        man = getattr(self.adapter, "manifest", None)
        if isinstance(man, dict):
            man_title = str(man.get("title") or "").strip()
            if man_title:
                return man_title
        return self.name

    @property
    def game_group(self) -> str:
        existing = str(self.config.get("game_group") or "").strip()
        if existing:
            return existing
        return compute_game_group(self.config, self.folder, self.adapter.GAME_NAME)

    @property
    def settings(self) -> dict:
        return self.config["settings"]

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = db.acquire(self.folder / "localie.db")
            self._conn_changes = self._conn.total_changes
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            conn, self._conn = self._conn, None
            dirty = conn.total_changes != getattr(self, "_conn_changes", 0)
            db.release(conn)
            if dirty:
                key = str(self.folder)
                with _STATS_LOCK:
                    hit = _STATS.get(key)
                    if hit is not None:
                        _STATS[key] = (hit[0], None, hit[2])

    @staticmethod
    def delete(folder: Path) -> None:
        delete_project(folder)

    def _sync_config(self, merged: dict) -> None:
        merged_settings = {**DEFAULT_SETTINGS, **(merged.get("settings") or {})}
        existing_settings = self.config.get("settings")
        if isinstance(existing_settings, dict):
            existing_settings.clear()
            existing_settings.update(merged_settings)
            settings_dict = existing_settings
        else:
            settings_dict = dict(merged_settings)
        self.config.clear()
        self.config.update(merged)
        self.config["settings"] = settings_dict
        self._config_snapshot = copy.deepcopy(self.config)

    def update_config(self, changes: dict | None = None, *, settings: dict | None = None) -> dict:
        merged = update_project_config(
            self.folder,
            changes,
            settings=settings,
            fallback_config=self._config_snapshot,
        )
        self._sync_config(merged)
        return self.config

    def save_config(self) -> None:
        snap = self._config_snapshot
        top_changes = {
            k: v
            for k, v in self.config.items()
            if k != "settings" and (k not in snap or snap[k] != v)
        }
        removed_keys = [k for k in snap if k != "settings" and k not in self.config]

        snap_settings = snap.get("settings") if isinstance(snap.get("settings"), dict) else {}
        cur_settings = self.config.get("settings") if isinstance(self.config.get("settings"), dict) else {}
        settings_changes = {
            k: v
            for k, v in cur_settings.items()
            if k not in snap_settings or snap_settings[k] != v
        }
        removed_settings = [k for k in snap_settings if k not in cur_settings]

        merged = update_project_config(
            self.folder,
            top_changes,
            settings=settings_changes,
            remove_keys=removed_keys,
            remove_settings=removed_settings,
            fallback_config=snap,
        )
        self._sync_config(merged)

    def update_settings(self, changes: dict) -> dict:
        if not isinstance(changes, dict):
            raise ValueError("settings payload must be an object")
        validated: dict = {}
        for k, v in changes.items():
            if k not in DEFAULT_SETTINGS:
                continue
            default = DEFAULT_SETTINGS[k]
            if isinstance(default, bool):
                if isinstance(v, bool):
                    pass
                elif isinstance(v, str) and v.strip().lower() in ("1", "true", "yes", "on", "0", "false", "no", "off"):
                    v = v.strip().lower() in ("1", "true", "yes", "on")
                else:
                    raise ValueError(f"{k} must be a boolean")
            elif isinstance(default, int):
                if isinstance(v, bool) or not isinstance(v, (int, str)):
                    raise ValueError(f"{k} must be a non-negative integer")
                if isinstance(v, str):
                    raw = v.strip()
                    if not raw:
                        raise ValueError(f"{k} must be a non-negative integer")
                    try:
                        v = int(raw)
                    except ValueError:
                        raise ValueError(f"{k} must be a non-negative integer") from None
                if v < 0:
                    raise ValueError(f"{k} must be non-negative")
            elif isinstance(default, float):
                if isinstance(v, bool) or not isinstance(v, (int, float, str)):
                    raise ValueError(f"{k} must be a non-negative number")
                if isinstance(v, str):
                    raw = v.strip()
                    if not raw:
                        raise ValueError(f"{k} must be a non-negative number")
                    try:
                        v = float(raw)
                    except ValueError:
                        raise ValueError(f"{k} must be a non-negative number") from None
                else:
                    v = float(v)
                if not math.isfinite(v) or v < 0:
                    raise ValueError(f"{k} must be a non-negative number")
            else:
                if not isinstance(v, str):
                    raise ValueError(f"{k} must be a string")
                if k in GAME_PATH_SETTINGS:
                    v = v.strip().strip('"').strip()
                if k == "export_mode" and v not in EXPORT_MODES:
                    raise ValueError(f"export_mode must be one of {', '.join(EXPORT_MODES)}")
                if k == "build_fallback" and v not in BUILD_FALLBACKS:
                    raise ValueError(f"build_fallback must be one of {', '.join(BUILD_FALLBACKS)}")
                if k == "export_min_status" and v not in EXPORT_MIN_STATUSES:
                    raise ValueError(f"export_min_status must be one of {', '.join(EXPORT_MIN_STATUSES)}")
                if k == "export_qa_gate" and v not in EXPORT_QA_GATES:
                    raise ValueError(f"export_qa_gate must be one of {', '.join(EXPORT_QA_GATES)}")
            validated[k] = v
        if any(k in validated for k in GAME_PATH_SETTINGS):
            game_dir = validated.get("game_dir")
            if game_dir and ("\x00" in game_dir or not Path(game_dir).is_dir()):
                raise ValueError(f"folder not found: {game_dir}")
            from . import gamefiles
            gamefiles.validate_settings(self, {**self.settings, **validated})
        self.update_config(settings=validated)
        return self.settings

    def path(self, *parts: str) -> Path:
        return self.folder.joinpath(*parts)

    def resolve_source_path(self, path: str | Path | None = None) -> Path | None:
        raw = path if path is not None else self.config.get("source_path")
        if not raw:
            return None
        p = Path(raw)
        if not p.is_absolute():
            return self.folder / p
        return p

    def read_text(self, name: str) -> str:
        p = self.path(name)
        return p.read_text(encoding="utf-8") if p.is_file() else ""

    def write_text(self, name: str, text: str) -> None:
        atomic_write_text(self.path(name), text)

    def summary(self) -> dict:
        c = self.config
        return {"slug": self.slug, "name": c["name"], "game": c["game"], "game_name": self.adapter.GAME_NAME,
                "game_title": self.game_title, "game_group": self.game_group,
                "source_lang": c.get("source_lang", "English"), "target_lang": c["target_lang"],
                "target_code": c["target_code"], "source_path": c.get("source_path", ""),
                "reference_path": c.get("reference_path", ""), "created_at": c.get("created_at"),
                "imported_at": c.get("imported_at")}

    # ---- creation / lookup --------------------------------------------------
    @classmethod
    def create(cls, name: str, game: str, target_lang: str, target_code: str,
               source_path: str = "", reference_path: str = "", source_lang: str = "English",
               extra_config: dict | None = None) -> "Project":
        if not isinstance(target_code, str):
            raise ValueError(f"invalid target language code: {target_code!r}")
        target_code = pathguard.validate_target_code(target_code.strip().lower())
        adapter_cls = adapters.get(game)
        folder = PROJECTS_DIR / slugify(name)
        if folder.exists():
            raise FileExistsError(f"a project named '{folder.name}' already exists")
        folder.mkdir(parents=True)
        (folder / "work").mkdir()
        (folder / "build").mkdir()
        config = {"name": name, "game": game, "source_lang": source_lang, "target_lang": target_lang,
                  "target_code": target_code, "source_path": source_path, "reference_path": reference_path,
                  "created_at": db.now(), "settings": dict(DEFAULT_SETTINGS)}
        if extra_config:
            extra = dict(extra_config)
            extra_settings = extra.pop("settings", None)
            config.update(extra)
            if isinstance(extra_settings, dict):
                config["settings"] = {**config["settings"], **extra_settings}
        if not config.get("game_group"):
            config["game_group"] = compute_game_group(config, folder, getattr(adapter_cls, "GAME_NAME", ""))
        with _config_lock(folder):
            _write_project_config_atomic(folder / "project.json", config)
        style = next((s for s in (f"style_{target_code}_{game}.md", f"style_{target_code}.md")
                      if (DEFAULTS_DIR / s).is_file()), "style_default.md")
        for src, dst in ((f"context_{game}.md", "context_guide.md"), (style, "style_rules.md")):
            default = DEFAULTS_DIR / src
            if default.is_file():
                shutil.copyfile(default, folder / dst)
            else:
                (folder / dst).write_text("", encoding="utf-8")
        p = cls(folder)
        p.conn  # creates the database
        return p

    @staticmethod
    def all() -> list["Project"]:
        if not PROJECTS_DIR.is_dir():
            return []
        return [Project(d) for d in sorted(PROJECTS_DIR.iterdir()) if (d / "project.json").is_file()]

    @staticmethod
    def all_safe() -> list["Project | ProjectLoadError"]:
        """Enumerate project folders without letting one invalid project abort the scan."""
        if not PROJECTS_DIR.is_dir():
            return []
        items: list[Project | ProjectLoadError] = []
        for d in sorted(PROJECTS_DIR.iterdir()):
            if not d.is_dir() or not (d / "project.json").is_file():
                continue
            try:
                items.append(Project(d))
            except Exception as exc:
                items.append(classify_project_error(d, exc))
        return items

    @staticmethod
    def find(query: str | None) -> "Project":
        projects = Project.all()
        if not projects:
            raise LookupError("no projects yet — create one in the Localie GUI")
        if not query:
            if len(projects) == 1:
                return projects[0]
            raise LookupError("several projects exist; pass -p <name>: " + ", ".join(p.slug for p in projects))
        q = query.lower()
        for p in projects:
            if q in (p.slug, p.name.lower()):
                return p
        hits = [p for p in projects if q in p.slug or q in p.name.lower()]
        if len(hits) == 1:
            return hits[0]
        close = difflib.get_close_matches(q, [p.slug for p in projects], n=1, cutoff=0.4)
        if close:
            return next(p for p in projects if p.slug == close[0])
        raise LookupError(f"no project matches '{query}'")

    # ---- import -------------------------------------------------------------
    def check_source_language(self, entries) -> None:
        """Refuse a 'source' file that is already in the target language."""
        tgt_lang = self.lang
        if tgt_lang.script is None:
            return
        src_lang = self.source_lang
        if src_lang.code == tgt_lang.code:
            return
        sample = [e.text for e in entries[:: max(1, len(entries) // 2000)] if e.text.strip()]
        if not sample:
            return
        if not langs.scripts_overlap(src_lang, tgt_lang):
            in_target = sum(1 for t in sample if tgt_lang.script.search(t))
            if in_target / len(sample) > 0.2:
                raise ValueError(
                    f"{in_target}/{len(sample)} sampled strings are already in {tgt_lang.name}. "
                    f"This file looks like a translation, not the {self.config.get('source_lang', 'English')} source. "
                    f"Use it as the reference file instead.")
            return

        src_only = src_lang.stopwords - tgt_lang.stopwords
        tgt_only = tgt_lang.stopwords - src_lang.stopwords
        src_only_script = langs.exclusive_script_pattern(src_lang, tgt_lang)
        tgt_only_script = langs.exclusive_script_pattern(tgt_lang, src_lang)
        src_chars = langs.unique_script_chars(src_lang, tgt_lang)
        tgt_chars = langs.unique_script_chars(tgt_lang, src_lang)
        in_target = 0
        in_source = 0
        for t in sample:
            if not tgt_lang.script.search(t) and not (src_only_script and src_only_script.search(t)):
                continue
            src_score = 0
            tgt_score = 0
            if src_only_script and src_only_script.search(t):
                src_score += 2
            if tgt_only_script and tgt_only_script.search(t):
                tgt_score += 2
            if src_chars or tgt_chars:
                tl = t.lower()
                if src_chars and any(c in tl for c in src_chars):
                    src_score += 1
                if tgt_chars and any(c in tl for c in tgt_chars):
                    tgt_score += 1
            if langs.has_unsegmented_script(t):
                if src_only:
                    src_score += sum(1 for w in src_only if w in t)
                if tgt_only:
                    tgt_score += sum(1 for w in tgt_only if w in t)
            else:
                ws = [w.lower() for w in langs.words(t)]
                if src_only:
                    src_score += sum(1 for w in ws if w in src_only)
                if tgt_only:
                    tgt_score += sum(1 for w in ws if w in tgt_only)
            if tgt_score > src_score:
                in_target += 1
            elif src_score > tgt_score:
                in_source += 1
        if in_target / len(sample) > 0.2 and in_target > in_source:
            raise ValueError(
                f"{in_target}/{len(sample)} sampled strings are already in {tgt_lang.name}. "
                f"This file looks like a translation, not the {self.config.get('source_lang', 'English')} source. "
                f"Use it as the reference file instead.")

    def import_source(
        self,
        path: str | None = None,
        progress: Callable[[str], None] = lambda m: None,
        *,
        dry_run: bool = False,
        keep_uids: list[str] | set[str] | tuple[str, ...] | None = None,
        keep_all: bool = False,
        exclude_uids: list[str] | set[str] | tuple[str, ...] | None = None,
        keep_approvals: bool = False,
        entries_override: list | None = None,
        diff_offset: int = 0,
        diff_limit: int = 200,
    ) -> dict:
        path = path or self.config.get("source_path")
        if not path and entries_override is None:
            raise ValueError("no source file set for this project")
        if entries_override is not None:
            entries = list(entries_override)
        else:
            progress(f"Reading {Path(path).name}…")
            entries = self.adapter.extract(path)
        self.check_source_language(entries)
        latest: dict = {}
        for e in entries:  # a handle can appear twice; keep the highest version
            if e.uid not in latest or e.version >= latest[e.uid].version:
                latest[e.uid] = e
        entries = list(latest.values())
        progress(f"{'Previewing' if dry_run else 'Syncing'} {len(entries):,} strings…")
        conn = self.conn
        existing = {
            r["uid"]: r
            for r in conn.execute(
                "SELECT id, uid, version, source, source_hash, source_plural, target, target_f, plural_forms, status, "
                "kind, context, grp, ord, speaker, origin, attempts FROM units"
            )
        }
        seen = set()
        stamp = db.now()
        keep_set = set(keep_uids or ())
        exclude_set = set(exclude_uids or ())
        inserts, changes, versions, reclass, extras, adopted = [], [], [], [], [], []
        archived_history: list[tuple] = []
        changed_diffs: list[dict] = []
        changed_ids: list[int] = []
        stored_texts: dict[str, str | dict[str, str]] = {}
        pending_kept_eval: list[tuple] = []
        kept = 0
        demoted = 0
        qa_error_count = 0
        qa_error_uids: list[str] = []

        # Lazy QA helpers initialized at most once per import_source call when changed units have targets.
        qa_ready = False
        val_ctx = None
        matcher = None
        free = None
        history_counts: dict[int, int] | None = None
        markup_mod = None
        glossary_mod = None
        qa_mod = None
        risk_mod = None

        def _ensure_qa(need_glossary: bool = True) -> None:
            nonlocal qa_ready, val_ctx, matcher, free, markup_mod, glossary_mod, qa_mod, risk_mod
            if not qa_ready:
                from . import glossary as _glossary, markup as _markup, qa as _qa, risk as _risk
                markup_mod, glossary_mod, qa_mod, risk_mod = _markup, _glossary, _qa, _risk
                vocab = self.vocab()
                keep_orig = {r["term"] for r in glossary_mod.usable_rows(conn, project=self) if r["keep_original"]}
                val_ctx = markup_mod.context(
                    self.adapter, self.lang, allow_latin=keep_orig, vocab=vocab,
                    source_lang=self.source_lang,
                )
                free = getattr(self.adapter, "free_line_breaks", None)
                qa_ready = True
            if need_glossary and matcher is None:
                matcher = glossary_mod.matcher(conn, val_ctx.vocab, project=self)

        def _ensure_history_counts() -> dict[int, int]:
            nonlocal history_counts
            if history_counts is None:
                history_counts = {
                    r[0]: r[1]
                    for r in conn.execute("SELECT unit_id, count(*) FROM history GROUP BY unit_id")
                }
            return history_counts

        def _validate_changed(src_text: str, src_plural: str | None, tgt_text: str, row, kind_val: str, *,
                              include_glossary: bool = True) -> tuple[list[dict], str | dict[str, str] | None]:
            _ensure_qa(need_glossary=include_glossary)
            issues = qa_mod.validate_unit(
                row,
                self,
                source=src_text,
                source_plural=src_plural,
                target=tgt_text,
                kind=kind_val,
                val_ctx=val_ctx,
                matcher=matcher,
                free=free,
                include_glossary=include_glossary,
                include_kept=True,
                check_stored=False,
            )
            payload = qa_mod.stored_payload(
                row,
                self.lang,
                source=src_text,
                source_plural=src_plural,
                target=tgt_text,
            )
            return issues, payload

        for e in entries:
            seen.add(e.uid)
            source_plural = getattr(e, "plural", None) or None
            h = unit_hash(e.text, source_plural)
            row = existing.get(e.uid)
            # generic projects: the reader already judged the kind and knows context, group and speaker
            kind = getattr(e, "kind", "") or self.adapter.classify(e.text)
            status = "skip" if kind in SKIP_KINDS else "new"
            has_extra = hasattr(e, "note")
            ctx = (e.note or None) if has_extra else None
            grp = (e.group or None) if has_extra else None
            ord_val = e.order if has_extra else None
            speaker = (e.speaker or None) if has_extra else None
            same_text = row is not None and row["source_hash"] == h
            old_forms: dict[str, str] = {}
            if source_plural and (row is None or (row["source_plural"] is None and row["source"] == e.text)):
                # plural forms used to be strings of their own: keep what was translated then
                old_forms = self._legacy_plural_forms(existing, e.uid, row)
            if row is None:
                init_plurals = plurals.dump(old_forms) if status != "skip" else None
                init_target = langs.primary_plural_text(old_forms, self.lang.plural_categories) if init_plurals else None
                init_status = "translated" if init_target else status
                init_origin = "import" if init_target else None
                inserts.append((
                    e.uid, e.version, e.text, h, source_plural, init_target, init_plurals,
                    kind, init_status, init_origin, stamp, ctx, grp, ord_val, speaker,
                ))
            else:
                if (has_extra and (row["context"], row["grp"], row["ord"], row["speaker"]) != (ctx, grp, ord_val, speaker)) or (
                    row["source_plural"] != source_plural
                ):
                    extras.append((ctx, grp, ord_val, speaker, source_plural, row["id"]))
                if source_plural and row["source_plural"] is None and row["source"] == e.text:
                    adopted.append((h, source_plural, plurals.dump(old_forms), row["id"]))
                    same_text = True
                if not same_text:
                    tgt = row["target"] or ""
                    if dry_run:
                        if tgt.strip() and kind not in SKIP_KINDS:
                            preview_issues, stored_payload = _validate_changed(
                                e.text, source_plural, tgt, row, kind, include_glossary=True
                            )
                            if stored_payload is not None:
                                stored_texts[e.uid] = stored_payload
                        else:
                            preview_issues = []
                        changed_diffs.append({
                            "id": row["id"],
                            "uid": e.uid,
                            "old_source": plurals.source_line(row),
                            "new_source": f"{e.text} {plurals.MARK} {source_plural}" if source_plural else e.text,
                            "target": tgt,
                            "status": row["status"],
                            "kind": kind,
                            "qa_issues": preview_issues,
                            "has_qa_error": False,
                        })
                        continue
                    changed_ids.append(row["id"])
                    should_keep = (kind not in SKIP_KINDS) and (
                        (keep_all and e.uid not in exclude_set) or (e.uid in keep_set)
                    )
                    if should_keep and tgt.strip():
                        issues, stored_payload = _validate_changed(
                            e.text, source_plural, tgt, row, kind, include_glossary=True
                        )
                        if stored_payload is not None:
                            stored_texts[e.uid] = stored_payload
                        pending_kept_eval.append((e, h, source_plural, kind, row, tgt, issues))
                    else:
                        new_status = "new" if should_keep else status
                        clear_target = new_status == "new"
                        if clear_target and ((row["target"] and row["target"].strip()) or row["target_f"] or row["plural_forms"]):
                            archived_history.append((
                                row["id"], row["target"], row["target_f"], row["plural_forms"],
                                row["status"], row["origin"], stamp,
                            ))
                        new_target = None if clear_target else row["target"]
                        new_target_f = None if clear_target else row["target_f"]
                        new_plural_forms = None if clear_target else row["plural_forms"]
                        new_origin = None if clear_target else row["origin"]
                        changes.append((
                            e.version, e.text, h, source_plural, kind, new_status,
                            new_target, new_target_f, new_plural_forms, new_origin,
                            None, 0,
                            row["source"], stamp, stamp[:10], stamp, row["id"],
                        ))
                else:
                    if row["version"] != e.version:
                        versions.append((e.version, row["id"]))
                    # classification rules improve over time: re-sort strings nobody has worked on yet.
                    # Lines placed in a conversation keep the kind the conversation gave them (unless they are
                    # developer text) — the game's own data knows better than text heuristics.
                    if row["kind"] != kind and row["status"] in ("new", "skip") and (not row["grp"] or kind in SKIP_KINDS):
                        reclass.append((kind, status, row["id"]))
        gone = [r["id"] for uid, r in existing.items() if uid not in seen and r["status"] != "obsolete"]
        if stored_texts:
            _ensure_qa(need_glossary=False)
            format_issues = qa_mod.check_stored_batch(self, stored_texts)
        else:
            format_issues = {}
        if dry_run:
            if changed_diffs and not qa_ready:
                _ensure_qa(need_glossary=False)
            for diff in changed_diffs:
                fmt_issue = format_issues.get(diff["uid"])
                if fmt_issue is not None:
                    diff["qa_issues"].append(fmt_issue)
                has_err = markup_mod.has_errors(diff["qa_issues"]) if diff["qa_issues"] else False
                diff["has_qa_error"] = has_err
                if has_err:
                    qa_error_count += 1
                    qa_error_uids.append(diff["uid"])
            offset = max(0, int(diff_offset or 0))
            limit = max(1, min(int(diff_limit or 200), 500))
            total_diffs = len(changed_diffs)
            changed_files = [Path(path).name] if (path and (inserts or changed_diffs or gone)) else []
            return {
                "dry_run": True,
                "total": len(entries),
                "added": len(inserts),
                "changed": total_diffs,
                "obsolete": len(gone),
                "reclassified": len(reclass),
                "changed_files": changed_files,
                "diffs": changed_diffs[offset:offset + limit],
                "diff_offset": offset,
                "diff_limit": limit,
                "diff_total": total_diffs,
                "has_more_diffs": (offset + limit) < total_diffs,
                "qa_error_count": qa_error_count,
                "qa_error_uids": qa_error_uids,
            }
        for e, h, source_plural, kind, row, tgt, issues in pending_kept_eval:
            fmt_issue = format_issues.get(e.uid)
            if fmt_issue is not None:
                issues.append(fmt_issue)
            hist = _ensure_history_counts().get(row["id"], 0)
            if markup_mod.has_errors(issues):
                new_status = "new"
                demoted += 1
                archived_history.append((
                    row["id"], row["target"], row["target_f"], row["plural_forms"],
                    row["status"], row["origin"], stamp,
                ))
                new_target = None
                new_target_f = None
                new_plural_forms = None
                new_origin = None
            elif row["status"] == "reviewed" and keep_approvals:
                new_status = "reviewed"
                kept += 1
                new_target = row["target"]
                new_target_f = row["target_f"]
                new_plural_forms = row["plural_forms"]
                new_origin = row["origin"]
            else:
                new_status = "translated"
                kept += 1
                new_target = row["target"]
                new_target_f = row["target_f"]
                new_plural_forms = row["plural_forms"]
                new_origin = row["origin"]
            new_flags = json.dumps(issues, ensure_ascii=False) if issues else None
            # Source changed, so prior human origin no longer exempts this translation from risk scoring.
            new_risk = risk_mod.score(
                issues, e.text, tgt,
                origin=None, status=new_status, attempts=row["attempts"], history=hist,
                expansion=self.lang.expansion,
            )
            changes.append((
                e.version, e.text, h, source_plural, kind, new_status,
                new_target, new_target_f, new_plural_forms, new_origin,
                new_flags, new_risk,
                row["source"], stamp, stamp[:10], stamp, row["id"],
            ))
        bulk = len(inserts) > 5000
        chunk_changes = len(changes) > SOURCE_CHANGE_CHUNK
        has_base_writes = bool(
            inserts or archived_history or versions or reclass or gone or adopted or extras
            or (changes and not chunk_changes)
        )
        if has_base_writes:
            with db.Tx(conn):
                if bulk:  # indexing row by row is slow; rebuild the search index and stats once instead
                    conn.execute("DROP TRIGGER IF EXISTS units_ai")
                    conn.execute("DROP TRIGGER IF EXISTS units_stats_ai")
                    conn.execute("DROP TRIGGER IF EXISTS units_pending_ai")
                conn.executemany(
                    "INSERT INTO units(uid, version, source, source_hash, source_plural, target, plural_forms, "
                    "kind, status, origin, updated_at, context, grp, ord, speaker) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    inserts)
                if bulk:
                    progress("Building the search index…")
                    db.rebuild_units_fts(conn)
                    db.rebuild_unit_stats(conn)
                if archived_history:
                    conn.executemany(
                        "INSERT INTO history(unit_id, target, target_f, plural_forms, status, origin, at) "
                        "VALUES (?,?,?,?,?,?,?)",
                        archived_history,
                    )
                if changes and not chunk_changes:
                    conn.executemany(
                        "UPDATE units SET version=?, source=?, source_hash=?, source_plural=?, kind=?, status=?, "
                        "target=?, target_f=?, plural_forms=?, origin=?, flags=?, risk=?, task_id=NULL, "
                        "previous_source=?, source_changed_at=?, "
                        "note=trim(coalesce(note,'') || ' [source changed ' || ? || ']'), updated_at=? WHERE id=?", changes)
                    if changed_ids:
                        for i in range(0, len(changed_ids), 500):
                            chunk = changed_ids[i:i + 500]
                            placeholders = ",".join("?" * len(chunk))
                            conn.execute(f"DELETE FROM dismissed_flags WHERE unit_id IN ({placeholders})", chunk)
                conn.executemany("UPDATE units SET version=? WHERE id=?", versions)
                conn.executemany("UPDATE units SET kind=?, status=? WHERE id=? AND task_id IS NULL", reclass)
                conn.executemany("UPDATE units SET status='obsolete' WHERE id=?", [(i,) for i in gone])
                if adopted:
                    conn.executemany("UPDATE units SET source_hash=?, source_plural=?, plural_forms=? WHERE id=?", adopted)
                if extras:
                    conn.executemany("UPDATE units SET context=?, grp=?, ord=?, speaker=?, source_plural=? WHERE id=?", extras)
        if bulk:
            db.create_units_fts_triggers(conn)  # restores the insert trigger
            db.create_unit_stats_triggers(conn)
        if chunk_changes:
            since_checkpoint = 0
            for i in range(0, len(changes), SOURCE_CHANGE_CHUNK):
                change_chunk = changes[i:i + SOURCE_CHANGE_CHUNK]
                chunk_ids = [c[-1] for c in change_chunk]
                with db.Tx(conn):
                    conn.executemany(
                        "UPDATE units SET version=?, source=?, source_hash=?, source_plural=?, kind=?, status=?, "
                        "target=?, target_f=?, plural_forms=?, origin=?, flags=?, risk=?, task_id=NULL, "
                        "previous_source=?, source_changed_at=?, "
                        "note=trim(coalesce(note,'') || ' [source changed ' || ? || ']'), updated_at=? WHERE id=?",
                        change_chunk,
                    )
                    for j in range(0, len(chunk_ids), 500):
                        id_batch = chunk_ids[j:j + 500]
                        placeholders = ",".join("?" * len(id_batch))
                        conn.execute(f"DELETE FROM dismissed_flags WHERE unit_id IN ({placeholders})", id_batch)
                since_checkpoint += len(change_chunk)
                if since_checkpoint >= WAL_CHECKPOINT_ROWS:
                    try:
                        conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                    except sqlite3.Error:
                        pass
                    since_checkpoint = 0
                progress(f"Updating changed strings… {min(i + len(change_chunk), len(changes)):,} / {len(changes):,}")
        clear_caches(self.folder)
        added, changed = len(inserts), len(changes)
        updates: dict = {"imported_at": db.now()}
        if path:
            updates["source_path"] = str(path)
        self.update_config(updates)
        pretranslated = 0
        tm_invalid = 0
        if self.settings.get("auto_pretranslate_tm", True):
            from . import tm

            if tm.tm_db_path(self).is_file():
                progress("Checking shared TM for 100% matches…")
                pre = tm.pretranslate_project(self, conflict_mode="fill_empty", dry_run=False)
                pretranslated = pre["updated"]
                tm_invalid = pre["invalid"]
        return {"total": len(entries), "added": added, "changed": changed, "kept": kept, "demoted": demoted,
                "obsolete": len(gone), "reclassified": len(reclass),
                "pretranslated": pretranslated, "tm_invalid": tm_invalid}

    def _legacy_plural_forms(self, existing: dict, uid: str, row) -> dict[str, str]:
        """Translations of a plural string from when each of its forms was a string of its own
        (``key`` + ``key#plural`` in gettext, ``name[one]``, ``name[other]`` in Android files)."""
        forms: dict[str, str] = {}
        second = existing.get(f"{uid}#plural")
        if row is not None and row["target"]:
            forms[self.lang.primary_plural_category] = row["target"]
        if second is not None and second["target"]:
            forms["other"] = second["target"]
        for cat in langs.CLDR_PLURAL_ORDER:
            item = existing.get(f"{uid}[{cat}]")
            if item is not None and item["target"]:
                forms[cat] = item["target"]
        return forms

    def _extract_reference_texts(self, path: str) -> dict[str, str]:
        """Extract uid -> text from a reference translation file for both BG3 and generic projects."""
        p = Path(path)
        if self.config.get("game") != "generic" or p.name == "manifest.json":
            return {e.uid: e.text for e in self.adapter.extract(path)}
        from .. import formats
        data = p.read_bytes()
        man = getattr(self.adapter, "manifest", None) or {}
        resources = man.get("resources") or []
        fmt = formats.best(p.name, data)
        if fmt is None and resources:
            fmt = formats.get(resources[0]["format"])
        if fmt is None:
            raise ValueError(f"cannot read reference file format: {p.name}")
        opts = dict(fmt.detect(data, p.name, source_lang=self.config.get("target_code") or "el") or {})
        opts["view"] = "written"
        entries = list(fmt.read(data, opts))
        if not entries:
            opts.pop("view", None)
            entries = list(fmt.read(data, opts))
        out: dict[str, str] = {}
        for e in entries:
            out[e.key] = e.text
        return out

    def import_reference(self, path: str | None = None, progress: Callable[[str], None] = lambda m: None,
                         as_editable: bool = False) -> dict:
        path = path or self.config.get("reference_path")
        if not path:
            return {"matched": 0, "editable_imported": 0}
        if not Path(path).is_file():  # already imported earlier; the file itself is not needed any more
            return {"matched": 0, "editable_imported": 0, "missing": str(path)}
        progress(f"Reading reference {Path(path).name}…")
        ref = self._extract_reference_texts(path)
        resource_ids: list[str] | None = None
        if self.config.get("game") == "generic" and Path(path).name != "manifest.json":
            man = getattr(self.adapter, "manifest", None) or {}
            resource_ids = [r["id"] for r in (man.get("resources") or []) if r.get("id")]
        from . import interchange
        matched, editable_imported = interchange.apply_editable_reference(
            self,
            ref,
            as_editable=as_editable,
            resource_ids=resource_ids,
            progress=progress,
        )
        self.update_config({"reference_path": str(path)})
        return {
            "matched": matched,
            "reference_total": len(ref),
            "editable_imported": editable_imported,
        }

    def _compute_vocab(self) -> set[str]:
        from collections import Counter

        counts: Counter = Counter()
        total = 0
        for (src,) in self.conn.execute("SELECT source FROM units WHERE kind NOT IN ('dev','empty')"):
            ws = [w for w in langs.words(src) if len(w) >= 2 and w == w.lower() and not w.isupper()]
            counts.update(ws)
            total += len(ws)
        floor = max(5, total // 200_000)
        return {w for w, n in counts.items() if n >= floor}

    def vocab(self) -> set[str]:
        """Frequent lowercase words of the source text (cached per project in memory and SQLite meta)."""
        folder_key = str(self.folder)
        imported_at = self.config.get("imported_at")
        key = (folder_key, imported_at)

        with _VOCAB_LOCK:
            hit = _VOCAB.get(key)
            if hit is not None:
                return hit
            proj_lock = _VOCAB_LOCKS.setdefault(folder_key, threading.Lock())

        with proj_lock:
            with _VOCAB_LOCK:
                hit = _VOCAB.get(key)
                if hit is not None:
                    return hit

            conn = self.conn
            words: set[str] | None = None
            try:
                cached = db.get_meta(conn, _VOCAB_META_KEY)
            except (ValueError, TypeError, sqlite3.Error):
                cached = None
            if (
                isinstance(cached, dict)
                and "imported_at" in cached
                and cached.get("imported_at") == imported_at
                and isinstance(cached.get("words"), list)
                and all(isinstance(w, str) for w in cached["words"])
            ):
                words = set(cached["words"])

            if words is None:
                words = self._compute_vocab()
                if not conn.in_transaction:
                    try:
                        db.set_meta(conn, _VOCAB_META_KEY, {"imported_at": imported_at, "words": sorted(words)})
                    except sqlite3.OperationalError:
                        pass

            with _VOCAB_LOCK:
                for stale in [k for k in _VOCAB if k[0] == folder_key]:
                    _VOCAB.pop(stale, None)
                _VOCAB[key] = words
            return words

    # ---- stats --------------------------------------------------------------
    def stats(self, max_age: float = 0) -> dict:
        """Counts for the overview, cached per project with thread-safe single-flight recomputation.

        Cache entries stay valid while the SQLite database write version is unchanged. Callers that
        only show progress (project list, runner status poll, SSE) may also pass ``max_age`` seconds
        to throttle recomputation while the database is actively being written.
        """
        if self._conn is not None and self._conn.in_transaction:
            return self._count()

        key = str(self.folder)
        db_path = self.folder / "localie.db"
        version = _db_version(db_path)
        now = time.time()

        with _STATS_LOCK:
            hit = _STATS.get(key)
            if hit is not None:
                ts, cached_ver, cached_stats = hit
                if (version is not None and cached_ver == version) or (max_age > 0 and now - ts <= max_age):
                    return cached_stats
            proj_lock = _STATS_LOCKS.setdefault(key, threading.Lock())

        with proj_lock:
            version = _db_version(db_path)
            now = time.time()
            with _STATS_LOCK:
                hit = _STATS.get(key)
                if hit is not None:
                    ts, cached_ver, cached_stats = hit
                    if (version is not None and cached_ver == version) or (max_age > 0 and now - ts <= max_age):
                        return cached_stats

            if version is None:
                _ = self.conn
                version = _db_version(db_path)
            out = self._count()
            with _STATS_LOCK:
                _STATS[key] = (time.time(), version, out)
            return out

    def _count(self) -> dict:
        conn = self.conn
        by_status: dict[str, int] = {}
        by_kind: dict[str, dict] = {}
        words = 0
        flagged = 0
        stuck = 0
        for kind, status, n, chars, w, fl, st in conn.execute(
            "SELECT kind, status, n, chars, words, flagged, stuck FROM unit_stats WHERE n > 0"
        ):
            by_status[status] = by_status.get(status, 0) + n
            k = by_kind.setdefault(kind, {"total": 0, "chars": 0})
            k[status] = n
            k["total"] += n
            k["chars"] += chars or 0
            words += w or 0
            flagged += fl or 0
            stuck += st or 0
        total = sum(v for k, v in by_status.items() if k != "obsolete")
        active = total - by_status.get("skip", 0)
        done = sum(by_status.get(s, 0) for s in TRANSLATED)
        row = conn.execute("SELECT unique_left FROM unit_stats_meta WHERE id = 1").fetchone()
        unique_left = row[0] if row else 0
        gloss = {r[0]: r[1] for r in conn.execute("SELECT status, count(*) FROM glossary GROUP BY status")}
        tasks = {r[0]: r[1] for r in conn.execute("SELECT status, count(*) FROM tasks GROUP BY status")}
        return {"total": total, "active": active, "done": done, "by_status": by_status, "by_kind": by_kind,
                "words": words, "unique_left": unique_left, "glossary": gloss, "tasks": tasks, "flagged": flagged,
                "stuck": stuck, "percent": round(100 * done / active, 2) if active else 0.0}


_CLONE_SETTINGS_KEYS = ("game_dir", "game_source_file", "game_context_files", "work_dir")


def clone_project_language(
    src: Project,
    target_lang: str,
    target_code: str,
    *,
    name: str | None = None,
    copy_context_guide: bool = True,
    copy_glossary: bool = True,
) -> dict:
    """Create a sibling project for another target language by cloning source data from ``src``.

    Hardlinks ``source/originals/`` when supported (falling back to regular copy), copies
    ``source/manifest.json``, clones ``units`` source columns, ``dialogs``, ``context_guide.md``,
    and optional untranslated ``glossary`` source terms. Never copies translations, ``history``,
    ``tasks``, ``usage``, or ``style_rules.md``.
    """
    if not isinstance(target_code, str):
        raise ValueError(f"invalid target language code: {target_code!r}")
    code = target_code.strip().lower()
    if not code:
        raise ValueError("choose a target language")
    code = pathguard.validate_target_code(code)
    lang_label = (target_lang or "").strip() or code
    group_id = src.game_group

    for item in Project.all_safe():
        if not isinstance(item, Project):
            continue
        try:
            if item.game_group == group_id and str(item.config.get("target_code") or "").strip().lower() == code:
                raise FileExistsError(f"A {lang_label} ({code}) project already exists for this game.")
        finally:
            item.close()

    base_title = src.game_title
    explicit_name = (name or "").strip()
    if explicit_name:
        new_name = explicit_name
    else:
        new_name = f"{base_title} — {lang_label}"
        if (PROJECTS_DIR / slugify(new_name)).exists():
            new_name = f"{base_title} — {lang_label} ({code})"
            suffix = 2
            while (PROJECTS_DIR / slugify(new_name)).exists():
                new_name = f"{base_title} — {lang_label} ({code} {suffix})"
                suffix += 1

    game_id = src.config["game"]
    source_lang = src.config.get("source_lang", "English")
    shared_settings = {k: src.settings[k] for k in _CLONE_SETTINGS_KEYS if src.settings.get(k)}
    extra_config: dict = {
        "game_group": group_id,
        "game_title": base_title,
        "settings": shared_settings,
    }
    if "engine" in src.config:
        extra_config["engine"] = src.config["engine"]
    if src.config.get("imported_at"):
        extra_config["imported_at"] = src.config["imported_at"]

    src_source_dir = src.folder / "source"
    src_manifest = src_source_dir / "manifest.json"
    if game_id == "generic" and src_manifest.is_file():
        dst_source_path = "source/manifest.json"
    else:
        dst_source_path = src.config.get("source_path", "")

    dst = Project.create(
        new_name,
        game_id,
        lang_label,
        code,
        source_path=dst_source_path,
        reference_path="",
        source_lang=source_lang,
        extra_config=extra_config,
    )
    dst_folder = dst.folder
    try:
        # 1. Copy context_guide.md if requested; style_rules.md is already initialized from DEFAULTS_DIR.
        if copy_context_guide:
            src_ctx = src.folder / "context_guide.md"
            if src_ctx.is_file():
                shutil.copy2(src_ctx, dst_folder / "context_guide.md")

        # 2. Copy source/manifest.json (never hardlinked) and hardlink/copy source/originals/.
        hardlinked = 0
        copied = 0
        if src_source_dir.is_dir():
            dst_source_dir = dst_folder / "source"
            dst_source_dir.mkdir(parents=True, exist_ok=True)
            if src_manifest.is_file():
                shutil.copy2(src_manifest, dst_source_dir / "manifest.json")
            src_originals = src_source_dir / "originals"
            if src_originals.is_dir():
                dst_originals = dst_source_dir / "originals"
                dst_originals.mkdir(parents=True, exist_ok=True)
                for src_file in sorted(src_originals.rglob("*")):
                    if not src_file.is_file():
                        continue
                    rel = src_file.relative_to(src_originals)
                    if link_or_copy_file(src_file, dst_originals / rel):
                        hardlinked += 1
                    else:
                        copied += 1

        # 3. Clone units (source columns only), dialogs, and optional glossary source terms.
        stamp = db.now()
        src_conn = src.conn
        dst_conn = dst.conn
        unit_count = 0
        dialog_count = 0
        glossary_count = 0

        with db.Tx(dst_conn):
            dst_conn.execute("DROP TRIGGER IF EXISTS units_ai")
            dst_conn.execute("DROP TRIGGER IF EXISTS units_stats_ai")
            dst_conn.execute("DROP TRIGGER IF EXISTS units_pending_ai")
            cur = src_conn.execute(
                "SELECT uid, version, source, source_hash, source_plural, kind, grp, ord, speaker, context, status "
                "FROM units WHERE status != 'obsolete' ORDER BY id"
            )
            while True:
                chunk = cur.fetchmany(5000)
                if not chunk:
                    break
                rows = [
                    (
                        r["uid"],
                        r["version"],
                        r["source"],
                        r["source_hash"],
                        r["source_plural"],
                        r["kind"],
                        "skip" if (r["status"] == "skip" or r["kind"] in SKIP_KINDS) else "new",
                        r["grp"],
                        r["ord"],
                        r["speaker"],
                        r["context"],
                        stamp,
                    )
                    for r in chunk
                ]
                dst_conn.executemany(
                    "INSERT INTO units(uid, version, source, source_hash, source_plural, kind, status, grp, ord, speaker, "
                    "context, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    rows,
                )
                unit_count += len(rows)

            db.rebuild_units_fts(dst_conn)
            db.rebuild_unit_stats(dst_conn)

            dialog_rows = [
                (r["grp"], r["path"], r["synopsis"], r["trigger"], r["category"], r["lines"])
                for r in src_conn.execute("SELECT grp, path, synopsis, trigger, category, lines FROM dialogs")
            ]
            if dialog_rows:
                dst_conn.executemany(
                    "INSERT INTO dialogs(grp, path, synopsis, trigger, category, lines) VALUES (?,?,?,?,?,?)",
                    dialog_rows,
                )
                dialog_count = len(dialog_rows)

            if copy_glossary:
                gloss_rows = [
                    (
                        r["term"],
                        r["type"],
                        r["note"],
                        "candidate",
                        r["case_sensitive"],
                        r["keep_original"],
                        r["freq"],
                        r["examples"],
                        "cloned",
                        stamp,
                    )
                    for r in src_conn.execute(
                        "SELECT term, type, note, case_sensitive, keep_original, freq, examples "
                        "FROM glossary WHERE status != 'rejected'"
                    )
                ]
                if gloss_rows:
                    dst_conn.executemany(
                        "INSERT INTO glossary(term, type, note, status, case_sensitive, keep_original, freq, examples, origin, updated_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        gloss_rows,
                    )
                    glossary_count = len(gloss_rows)

        db.create_units_fts_triggers(dst_conn)
        db.create_unit_stats_triggers(dst_conn)
        dst.close()

        # Re-open cleanly so GenericAdapter loads the copied manifest.json and fresh stats.
        reopened = Project(dst_folder)
        try:
            st = reopened.stats()
            return {
                **reopened.summary(),
                "percent": st["percent"],
                "done": st["done"],
                "active": st["active"],
                "total": st["total"],
                "by_status": st["by_status"],
                "game_dir": reopened.settings.get("game_dir", ""),
                "cloned": {
                    "from": src.slug,
                    "units": unit_count,
                    "dialogs": dialog_count,
                    "glossary": glossary_count,
                    "hardlinked": hardlinked,
                    "copied": copied,
                    "context_guide": bool(copy_context_guide and (dst_folder / "context_guide.md").is_file()),
                },
            }
        finally:
            reopened.close()
    except Exception:
        dst.close()
        delete_project(dst_folder)
        raise
