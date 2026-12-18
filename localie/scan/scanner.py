"""Find a game's localization files: walk the game folder, recognise the engine, open the archives it
keeps text in, read every candidate with the format readers, work out each file's language, group
the same file in different languages, and check whether the fonts have the target language's letters.

Read-only. Bounded in time and size so a 100 GB game folder still answers in a minute or two.
"""
from __future__ import annotations

import gc
import json
import os
import re
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from .. import archives, formats
from ..formats import language
from . import engines, fonts

TEXT_EXTS = {".csv", ".tsv", ".txt", ".tab", ".json", ".yml", ".yaml", ".po", ".pot", ".mo", ".xml", ".resx", ".xlf",
             ".xliff", ".ini", ".int", ".lang", ".lng", ".cfg", ".properties", ".loc", ".locres", ".strings",
             ".dlstrings", ".ilstrings", ".rpy", ".srt", ".vtt", ".ass", ".ssa", ".unitytext"}
ALWAYS_EXTS = {".locres", ".loc", ".strings", ".dlstrings", ".ilstrings", ".po", ".pot", ".mo", ".rpy", ".srt", ".vtt",
               ".unitytext"}
ARCHIVE_EXTS = {".pak", ".pack", ".zip", ".pk3", ".pk4", ".rpa", ".pck", ".bsa", ".ba2", ".asar"}
FONT_EXTS = {".ttf", ".otf", ".ttc", ".ufont"}
SKIP_DIRS = {"_commonredist", "commonredist", "monobleedingedge", "redist", "redistributables", "directx", "vcredist",
             "__pycache__", ".git", ".svn", "crashreportclient", "logs", "logbackups", "saved", "screenshots",
             "soundtrack", "ost", "artbook", "extras", "support", "il2cpp_data", "d3d12", "prerequisites",
             "easyanticheat", "battleye", "binaries", "thirdparty", "shadercache", "localie-work", "twmm", "launcher",
             "tools", "sdk", "documentation", "docs", "manual", "modding"}
LOC_WORDS = re.compile(r"(?:^|[/_.\-\s])(?:locali[sz]ations?|locali[sz]ed?|languages?|lang|langs|i18n|l10n|translations?"
                       r"|strings?|texts?|dialog(?:ue)?s?|subtitles?|messages?|tl|loc|text_ui\w*|localisation)"
                       r"(?=$|[/_.\-\s])", re.I)
CONFIG_ONLY = re.compile(r"(^|/)(engine/config|config/windows|saved/config)/|(^|/)plugins/(?:[^/]+/)+config/", re.I)
ENGINE_TEXT = re.compile(r"^(engine/|[^/]+/plugins/|engine/plugins/)", re.I)   # Unreal's own strings, not the game's

MAX_FILE = 96 * 1024 * 1024          # loose files or archive members bigger than this are not read
_SCRIPT_LANGS = {"el", "ru", "uk", "bg", "ja", "ko", "zh-hans", "zh-hant", "ar", "th", "he"}
STRONG_WORDS = re.compile(r"locali[sz]|i18n|l10n|translation|(^|[/_.-])(strings?|lang|languages?)([/_.-]|$)", re.I)
MOD_DIR = re.compile(r"(^|/)(~?mods?|workshop|steamworkshop|user ?mods)/", re.I)
MAX_ARCHIVES = 80
MAX_WORKERS = 4


@dataclass
class Resource:
    path: str                         # relative to the game folder ('/' separators)
    member: str = ""                  # file inside an archive
    container: str = ""               # archive kind (zip, tw_pack, ue_pak, rpa, ...)
    format: str = ""                  # format id, '' when it cannot be read
    options: dict = field(default_factory=dict)
    language: str | None = None
    languages: list = field(default_factory=list)
    strings: int = 0
    chars: int = 0
    sample: list = field(default_factory=list)
    support: str = "ready"            # ready | archive | other-language | detected
    why: str = ""
    size: int = 0
    install: str = "replace"
    set: str = ""
    selected: bool = False
    id: str = ""
    prose: float = 0.0                # share of strings with spaces: real text, not identifiers
    engine_text: bool = False         # the engine's own messages (Unreal editor text): never part of a project

    @property
    def label(self) -> str:
        return f"{self.path} › {self.member}" if self.member else self.path


@dataclass
class Report:
    root: str
    title: str = ""
    engine: dict = field(default_factory=dict)
    engines: list = field(default_factory=list)
    adapter: str = "generic"
    source_lang: str = "en"
    target_lang: str = "el"
    resources: list = field(default_factory=list)
    sets: list = field(default_factory=list)
    fonts: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)
    stats: dict = field(default_factory=dict)
    suggested: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["resources"] = [asdict(r) for r in self.resources]
        return d


class _Budget:
    def __init__(self, seconds: float):
        self.end = time.time() + seconds

    def left(self) -> float:
        return self.end - time.time()

    def over(self) -> bool:
        return time.time() > self.end


# ---- walking -------------------------------------------------------------------------------------
def walk(root: Path, max_files: int, budget: _Budget, progress) -> tuple[list[tuple[str, int]], bool]:
    """Every file under ``root`` as (relative path, size). ``os.scandir`` gives the size with the directory
    listing on Windows, so a folder of 100,000 files costs no extra disk access per file."""
    files: list[tuple[str, int]] = []
    truncated = False
    stack = [(str(root), "")]
    shown = 0
    while stack:
        folder, rel_dir = stack.pop()
        try:
            with os.scandir(folder) as it:
                entries = sorted(it, key=lambda e: e.name.lower())
        except OSError:
            continue
        subdirs = []
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    if e.name.lower() not in SKIP_DIRS and not e.name.startswith("."):
                        subdirs.append((e.path, rel_dir + e.name + "/"))
                elif e.is_file(follow_symlinks=False):
                    files.append((rel_dir + e.name, e.stat(follow_symlinks=False).st_size))
            except OSError:
                continue
        stack.extend(reversed(subdirs))
        if len(files) >= max_files or budget.over():
            truncated = True
            break
        if len(files) - shown >= 5000:
            shown = len(files)
            progress(f"Listing files… {len(files):,}")
    return files, truncated


def _ext(name: str) -> str:
    i = name.rfind(".")
    return name[i:].lower() if i >= 0 else ""


def game_title(root: Path) -> str:
    try:
        if root.parent.name.lower() == "common" and root.parent.parent.name.lower() == "steamapps":
            for acf in root.parent.parent.glob("appmanifest_*.acf"):
                text = acf.read_text(encoding="utf-8", errors="ignore")
                m = re.search(r'"installdir"\s+"([^"]+)"', text)
                if m and m.group(1).lower() == root.name.lower():
                    n = re.search(r'"name"\s+"([^"]+)"', text)
                    if n:
                        return n.group(1)
        for info in root.glob("*_Data/app.info"):
            lines = info.read_text(encoding="utf-8", errors="ignore").splitlines()
            if len(lines) >= 2 and lines[1].strip():
                return lines[1].strip()
    except OSError:
        pass
    return re.sub(r"\s+", " ", root.name.replace("_", " ")).strip()


# ---- candidates ------------------------------------------------------------------------------------
def _loose_candidate(rel: str, size: int, engine_ids: set[str]) -> bool:
    low = rel.lower()
    ext = _ext(low)
    if ext not in TEXT_EXTS or size == 0 or size > MAX_FILE:
        return False
    if ext in ALWAYS_EXTS:
        return ext != ".rpy" or "renpy" in engine_ids or "/game/" in f"/{low}"
    if CONFIG_ONLY.search(low):
        return False
    if ext == ".yml" or ext == ".yaml":
        return bool(re.search(r"_l_[a-z_]+\.ya?ml$", low)) or bool(LOC_WORDS.search(low))
    if ext == ".json" and ({"rpgmaker_mv", "rpgmaker_mz"} & engine_ids):
        if re.search(r"(^|/)(www/)?data/[^/]+\.json$", low):
            return True
    if ext == ".int" and "/localization/" in f"/{low}":
        return True
    if ext == ".txt" and re.search(r"(^|/)resource/[^/]+_[a-z]+\.txt$", low) and language.from_path(rel):
        return True    # Source engine: resource/<game>_english.txt, closecaption_english.txt
    has_words = bool(LOC_WORDS.search(low))
    has_lang = language.from_path(rel) is not None
    if ext in (".txt", ".cfg", ".ini"):
        return has_words and size < 40 * 1024 * 1024 or (has_lang and size < 8 * 1024 * 1024 and has_words)
    return has_words or (has_lang and size < 32 * 1024 * 1024)


def _member_candidate(name: str, size: int, archive_hint: bool) -> bool:
    low = name.lower()
    ext = _ext(low)
    if ext not in TEXT_EXTS or size > MAX_FILE:
        return False
    if ext in ALWAYS_EXTS:
        return True
    if archive_hint and ext in (".xml", ".csv", ".json", ".txt", ".ini", ".yml"):
        return True
    return bool(LOC_WORDS.search(low)) and not CONFIG_ONLY.search(low)


def _read_entries(fmt, data: bytes, name: str, source_lang: str):
    opts = fmt.detect(data, name, source_lang)
    entries = fmt.read(data, opts)
    return opts, entries


def _evaluate(res: Resource, data: bytes, name: str, source_lang: str, known_lang: str | None) -> None:
    """Fill in format, options, counts and language from the bytes; mark as detected if unreadable."""
    first_error = ""
    for score, fmt in formats.candidates(name, data[:65536]):
        if score < 0.3:
            break
        try:
            opts, entries = _read_entries(fmt, data, name, source_lang)
        except formats.FormatError as exc:
            if not first_error:
                first_error = str(exc)
            continue
        except Exception:
            continue
        texts = [e.text for e in entries if re.search(r"[^\W\d_]", e.text)]
        if not texts:
            continue
        res.format, res.options = fmt.id, opts
        res.prose = sum(1 for t in texts if " " in t.strip()) / len(texts)
        if not res.container:
            res.install = "replace"   # a loose file goes back where it is (the archive decides otherwise)
        res.strings = len(texts)
        res.chars = sum(len(t) for t in texts)
        res.sample = [t[:90] for t in texts[:3]]
        res.languages = list(opts.get("languages") or [])
        seen = language.detect(texts[:300])
        declared = opts.get("language") or known_lang
        # the text wins over the file name when it is plainly in another script (a Greek mod named english_xml.pak)
        if seen and declared and seen != declared and seen in _SCRIPT_LANGS and not res.languages:
            declared = seen
        res.language = declared or seen
        return
    res.support = "detected"
    res.why = res.why or first_error or "no string table found in this file"


def _inspect_font(label: str, data: bytes, script: str) -> tuple[dict | None, bool]:
    """Compute coverage and family name for one font and let the caller discard raw bytes.
    Returns (entry_or_none, unreadable)."""
    cov = fonts.coverage(data, script)
    name = fonts.font_name(data)
    if cov is None:
        return None, True
    if "lastresort" not in (name + label).lower().replace(" ", ""):  # a placeholder font
        return {"path": label, "name": name, "coverage": round(cov, 2)}, False
    return None, False


def _inspect_loose(
    root: Path,
    rel: str,
    size: int,
    source_lang: str,
    target_lang: str,
    loose_index: dict[str, set],
    budget: _Budget,
) -> tuple[Resource | None, bool]:
    if budget.over():
        return None, True
    res = Resource(path=rel, size=size)
    res.set = language.tag(rel)
    path_lang = language.from_path(rel)
    if path_lang and path_lang not in (source_lang, target_lang) and source_lang in loose_index.get(res.set, ()):
        res.language, res.support = path_lang, "other-language"
        return res, False
    try:
        data = (root / rel).read_bytes()
    except OSError as exc:
        res.support, res.why = "detected", f"cannot be read: {exc}"
        return res, False
    _evaluate(res, data, rel, source_lang, path_lang)
    if res.format and not STRONG_WORDS.search(rel.lower()) and res.prose < 0.2 and res.strings < 50 \
            and _ext(rel) not in ALWAYS_EXTS:
        return None, False  # a config or data file with a few words: not the game's text
    if res.format or res.why != "no string table found in this file":
        return res, False
    return None, False


def _inspect_archive(
    root: Path,
    rel: str,
    size: int,
    source_lang: str,
    target_lang: str,
    arch_index: dict[str, set],
    script: str,
    budget: _Budget,
    progress,
    claim_archive: Callable[[], bool],
) -> dict:
    """Read-only inspection of one candidate archive; returns deterministic per-archive results."""
    out_resources: list[Resource] = []
    out_fonts: list[tuple[str, dict | None, bool]] = []
    out_unreadable_fonts = 0
    out_notes: list[str] = []
    if budget.over():
        return {"resources": out_resources, "fonts": out_fonts, "unreadable_fonts": out_unreadable_fonts,
                "notes": out_notes, "opened": False, "stopped": True}

    arch_lang = language.from_path(rel)
    if arch_lang and arch_lang not in (source_lang, target_lang) and source_lang in arch_index.get(language.tag(rel), ()):
        # the same archive exists in the source language: this one is not opened
        out_resources.append(Resource(path=rel, language=arch_lang, support="other-language", size=size,
                                      set=language.tag(rel)))
        return {"resources": out_resources, "fonts": out_fonts, "unreadable_fonts": out_unreadable_fonts,
                "notes": out_notes, "opened": False, "stopped": False}

    try:
        kind, ar = archives.sniff_and_open(root / rel, skip=("lspk", "unity"), game_dir=root, budget=budget)
    except archives.ArchiveError as exc:
        kind = getattr(exc, "kind", "") or ""
        if not claim_archive():
            return {"resources": out_resources, "fonts": out_fonts, "unreadable_fonts": out_unreadable_fonts,
                    "notes": out_notes, "opened": False, "stopped": True}
        locked = kind == "ue_pak" and "encrypted" in str(exc)
        if LOC_WORDS.search(rel.lower()) or arch_lang or (locked and "/paks/" in f"/{rel.lower()}"):
            out_resources.append(Resource(path=rel, container=kind, support="detected", why=str(exc), size=size))
        return {"resources": out_resources, "fonts": out_fonts, "unreadable_fonts": out_unreadable_fonts,
                "notes": out_notes, "opened": True, "stopped": False}

    if ar is None or kind is None:
        return {"resources": out_resources, "fonts": out_fonts, "unreadable_fonts": out_unreadable_fonts,
                "notes": out_notes, "opened": False, "stopped": False}

    if not claim_archive():
        ar.close()
        return {"resources": out_resources, "fonts": out_fonts, "unreadable_fonts": out_unreadable_fonts,
                "notes": out_notes, "opened": False, "stopped": True}

    progress(f"Looking inside {rel}…")
    with ar:
        hint = bool(arch_lang) or bool(LOC_WORDS.search(rel.lower()))
        try:
            members = ar.members()
        except archives.ArchiveError as exc:
            if hint:
                out_resources.append(Resource(path=rel, container=kind, support="detected", why=str(exc), size=size))
            return {"resources": out_resources, "fonts": out_fonts, "unreadable_fonts": out_unreadable_fonts,
                    "notes": out_notes, "opened": True, "stopped": False}
        member_index = _lang_index(m.name for m in members if _member_candidate(m.name, m.size or m.stored, hint))
        font_members = sorted(
            (m for m in members if _ext(m.name) in FONT_EXTS and m.readable and m.size < 40 * 1024 * 1024),
            key=lambda m: bool(ENGINE_TEXT.search(m.name)),
        )
        for m in font_members:
            if len(out_fonts) >= 40 or budget.over():
                break
            try:
                raw_font = ar.read(m.name)
                label = f"{rel} › {m.name}"
                entry, unreadable = _inspect_font(label, raw_font, script)
                out_fonts.append((label, entry, unreadable))
                del raw_font
            except Exception:
                out_unreadable_fonts += 1
        for m in members:
            if budget.over():
                break
            if not _member_candidate(m.name, m.size or m.stored, hint):
                continue
            res = Resource(path=rel, member=m.name, container=kind, size=m.size or m.stored,
                           install=ar.install or "archive")
            res.set = language.tag(f"{rel}::{m.name}")
            mlang = language.from_path(m.name) or arch_lang
            if mlang and mlang not in (source_lang, target_lang) and source_lang in member_index.get(language.tag(m.name), ()):
                res.language, res.support = mlang, "other-language"
                out_resources.append(res)
                continue
            if not m.readable:
                res.language, res.support, res.why = mlang, "detected", m.why
                out_resources.append(res)
                continue
            try:
                data = ar.read(m.name)
            except Exception as exc:
                res.language, res.support, res.why = mlang, "detected", str(exc)[:200]
                out_resources.append(res)
                continue
            _evaluate(res, data, m.name, source_lang, mlang)
            res.support = "archive" if res.format else res.support
            if res.format and not hint and not STRONG_WORDS.search(m.name.lower()) and (res.strings < 10 or res.prose < 0.3):
                continue  # a data file (scripts, configs) with a few words in it: not a string table
            if res.format or res.why != "no string table found in this file":
                out_resources.append(res)
        if kind == "ue_pak" and not budget.over():
            utoc = (root / rel).with_suffix(".utoc")
            if utoc.is_file():
                try:
                    io_ar = archives.open_archive(utoc, "ue_iostore", game_dir=root, budget=budget)
                except archives.ArchiveError:
                    io_ar = None
                if io_ar is not None:
                    with io_ar:
                        found_dt = _iostore_datatables(
                            None, root, utoc, out_resources, source_lang, target_lang, budget, progress, ar=io_ar,
                        )
                        if not found_dt and not budget.over():
                            _asset_text(out_notes, ar, rel, out_resources, source_lang, budget, progress, iostore_io=io_ar.io)
            else:
                _asset_text(out_notes, ar, rel, out_resources, source_lang, budget, progress)
    return {"resources": out_resources, "fonts": out_fonts, "unreadable_fonts": out_unreadable_fonts,
            "notes": out_notes, "opened": True, "stopped": False}


# ---- the scan ---------------------------------------------------------------------------------------
def scan(root: str | Path, source_lang: str = "en", target_lang: str = "el",
         progress: Callable[[str], None] = lambda m: None, seconds: float = 150, max_files: int = 400_000) -> Report:
    root = Path(root)
    if not root.is_dir():
        raise FileNotFoundError(f"folder not found: {root}")
    t0 = time.time()
    budget = _Budget(seconds)
    report = Report(root=str(root), title=game_title(root), source_lang=source_lang, target_lang=target_lang)
    progress_lock = threading.Lock()

    def safe_progress(msg: str) -> None:
        with progress_lock:
            progress(msg)

    safe_progress("Listing the game's files…")
    files, truncated = walk(root, max_files, budget, safe_progress)
    if not files:
        report.notes.append("This folder is empty: the game is not installed here (a launcher leaves such a "
                            "folder behind after uninstalling). Choose the folder that holds the game's program "
                            "and data.")
        report.stats.update({"files": len(files), "truncated": truncated, "seconds": round(time.time() - t0, 1)})
        return report
    lower = [r.lower() for r, _ in files]
    guesses = engines.guess(lower)
    report.engines = [asdict(g) for g in guesses]
    top = guesses[0] if guesses else engines.EngineGuess("unknown", engines.NAMES["unknown"], 0)
    report.engine = asdict(top)
    engine_ids = {g.id for g in guesses}
    if top.id == "bg3":
        return _bg3_report(report, root, files, t0)

    resources: list[Resource] = []
    script = fonts.script_for(target_lang)
    checked_fonts: list[tuple[str, dict | None, bool]] = []
    unreadable_fonts = 0
    seen_archives = 0
    workers = max(1, min(MAX_WORKERS, os.cpu_count() or 1))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        # 1. loose files
        loose = [(r, s) for r, s in files if _loose_candidate(r, s, engine_ids)]
        loose_index = _lang_index(r for r, _ in loose)
        safe_progress(f"Reading {len(loose):,} candidate files…")
        loose_results: list[tuple[Resource | None, bool] | None] = [None] * len(loose)
        done_loose = 0
        loose_stopped = False
        next_loose = 0
        in_flight = {}
        while next_loose < len(loose) or in_flight:
            while next_loose < len(loose) and len(in_flight) < workers and not budget.over():
                idx = next_loose
                next_loose += 1
                rel, size = loose[idx]
                fut = pool.submit(_inspect_loose, root, rel, size, source_lang, target_lang, loose_index, budget)
                in_flight[fut] = idx
            if not in_flight:
                if next_loose < len(loose) and budget.over():
                    loose_stopped = True
                break
            finished, _ = wait(in_flight, return_when=FIRST_COMPLETED)
            for fut in finished:
                idx = in_flight.pop(fut)
                res_item = fut.result()
                loose_results[idx] = res_item
                if res_item[1]:
                    loose_stopped = True
                done_loose += 1
                if done_loose % 25 == 0:
                    safe_progress(f"Reading files… {done_loose:,} / {len(loose):,}")
            if budget.over() and next_loose < len(loose):
                loose_stopped = True
                break
        if in_flight:
            for fut in in_flight:
                fut.cancel()
            for fut, idx in list(in_flight.items()):
                if not fut.cancelled():
                    res_item = fut.result()
                    loose_results[idx] = res_item
                    if res_item[1]:
                        loose_stopped = True
        for item in loose_results:
            if item is not None and item[0] is not None:
                resources.append(item[0])
        if loose_stopped:
            report.notes.append("The scan stopped early (time limit); some files were not read.")

        # 2. archives
        arch = [(r, s) for r, s in files if _ext(r) in ARCHIVE_EXTS]
        arch.sort(key=lambda t: (not (LOC_WORDS.search(t[0].lower()) or language.from_path(t[0])), t[1]))
        arch_index = _lang_index(r for r, _ in arch)
        seen_lock = threading.Lock()
        claimed_archives = 0

        def claim_archive() -> bool:
            nonlocal claimed_archives
            with seen_lock:
                if claimed_archives >= MAX_ARCHIVES:
                    return False
                claimed_archives += 1
                return True

        arch_results: list[dict | None] = [None] * len(arch)
        next_arch = 0
        arch_in_flight = {}
        first_skipped_idx: int | None = None
        while next_arch < len(arch) or arch_in_flight:
            with seen_lock:
                at_limit = claimed_archives >= MAX_ARCHIVES
            while next_arch < len(arch) and len(arch_in_flight) < workers and not at_limit and not budget.over():
                idx = next_arch
                next_arch += 1
                rel, size = arch[idx]
                fut = pool.submit(
                    _inspect_archive, root, rel, size, source_lang, target_lang, arch_index, script,
                    budget, safe_progress, claim_archive,
                )
                arch_in_flight[fut] = idx
                with seen_lock:
                    at_limit = claimed_archives >= MAX_ARCHIVES
            if not arch_in_flight:
                if next_arch < len(arch) and (at_limit or budget.over()):
                    first_skipped_idx = next_arch
                break
            finished, _ = wait(arch_in_flight, return_when=FIRST_COMPLETED)
            for fut in finished:
                idx = arch_in_flight.pop(fut)
                arch_results[idx] = fut.result()
            with seen_lock:
                at_limit = claimed_archives >= MAX_ARCHIVES
            if (at_limit or budget.over()) and next_arch < len(arch):
                first_skipped_idx = next_arch
                break
        if arch_in_flight:
            for fut, idx in list(arch_in_flight.items()):
                arch_results[idx] = fut.result()

        for idx, res_dict in enumerate(arch_results):
            if res_dict is None:
                continue
            if res_dict["stopped"] and first_skipped_idx is None:
                first_skipped_idx = idx
            if res_dict["opened"]:
                seen_archives += 1
            resources.extend(res_dict["resources"])
            report.notes.extend(res_dict["notes"])
            unreadable_fonts += res_dict["unreadable_fonts"]
            if len(checked_fonts) < 40 and res_dict["fonts"]:
                checked_fonts.extend(res_dict["fonts"][:40 - len(checked_fonts)])
        if first_skipped_idx is not None:
            report.notes.append(f"Looked inside the {seen_archives} most likely archives; the other "
                                f"{len(arch) - first_skipped_idx} were skipped.")

    # 3. Unity: the text is inside objects of the asset files (serialized for UnityPy thread safety)
    unity_fonts: list[dict] = []
    if "unity" in engine_ids:
        unreadable_fonts += _unity_pass(report, root, files, resources, source_lang, target_lang, budget, safe_progress, unity_fonts)

    # 4. what Localie sees but cannot read
    _unreadable(report, files, engine_ids, resources)
    _choose(report, resources, source_lang, target_lang)
    _unity_choice(resources)
    report.resources = resources
    report.fonts = _fonts(root, files, checked_fonts, target_lang, unity_fonts, unreadable=unreadable_fonts)
    hint = engines.HINTS.get(top.id)
    chosen = any(r.selected for r in resources)
    why = _why_nothing(files, resources, engine_ids, chosen)
    if why:
        report.notes.append(why)
    elif not chosen:
        report.notes.append(hint or f"No text that Localie can read was found among the {len(files):,} files of this "
                                    "folder. The game may keep its text in a format of its own.")
    if any("Zstandard" in r.why for r in resources):
        report.notes.append("Some archives use Zstandard compression. Install it once with "
                            "'.venv\\Scripts\\python.exe -m pip install zstandard' and scan again.")
    if any("Oodle" in r.why for r in resources):
        report.notes.append("The game's text is Oodle-compressed. Install the decoder once with "
                            "'.venv\\Scripts\\python.exe -m pip install pyooz' and scan again.")
    report.stats.update({"files": len(files), "truncated": truncated, "seconds": round(time.time() - t0, 1),
                         "archives_opened": seen_archives})
    report.suggested = _suggest(report)
    return report


_UNITY_MAIN = re.compile(r"(^|/)[^/]+_data/(resources\.assets|sharedassets\d+\.assets|globalgamemanagers\.assets"
                         r"|level\d+|maindata|data\.unity3d)$", re.I)
_UNITY_BUNDLE = re.compile(r"\.(bundle|unity3d|assetbundle|ab)$", re.I)
MAX_UNITY_FILES = 1500


def _unity_files(files) -> list[tuple[str, int]]:
    """The asset files worth opening, most likely first: bundles named after localization, then the main
    data files (small first: scripts' data is small, textures and meshes are not), then other bundles."""
    named, main, bundles = [], [], []
    for rel, size in files:
        low = rel.lower()
        if size < 200 or low.endswith((".ress", ".resource", ".manifest", ".meta")):
            continue
        if _UNITY_BUNDLE.search(low):
            (named if LOC_WORDS.search(low) or "string-table" in low else bundles).append((rel, size))
        elif _UNITY_MAIN.search(low):
            main.append((rel, size))
    key = lambda t: t[1]  # noqa: E731
    return sorted(named, key=key) + sorted(main, key=key) + sorted(bundles, key=key)


def _unity_pass(report: Report, root: Path, files, resources: list[Resource], source_lang: str, target_lang: str,
                budget: _Budget, progress, unity_fonts: list[dict]) -> int:
    from ..archives import unity
    todo = _unity_files(files)
    if not todo:
        return 0
    if not unity.have_unitypy():
        report.notes.append(unity.INSTALL_HINT + ", then scan again.")
        return 0
    script = fonts.script_for(target_lang)
    problems: set[str] = set()
    secondary_resources: list[Resource] = []    # evaluated during pass 1 while primary < 20; never re-opens files
    primary = opened = 0
    unreadable_fonts = 0

    def take(ar, rel: str, name: str, dest: list[Resource]) -> int:
        res = Resource(path=rel, member=name, container="unity", install="archive")
        res.set = language.tag(f"{rel}::{name}")
        try:
            data = ar.read(name)
        except Exception as exc:
            res.support, res.why = "detected", str(exc)[:200]
            dest.append(res)
            return 0
        res.size = len(data)
        _evaluate(res, data, name, source_lang, None)
        if not res.format or not res.strings:
            return 0
        res.support = "archive"
        kind = name.split("/", 1)[0]
        strong = bool(STRONG_WORDS.search(name.lower()))
        if kind == "TextAsset" and not strong and (res.strings < 10 or res.prose < 0.5 or not res.language):
            return 0    # a config or data file stored as an asset
        if kind in ("Mono", "UIText") and not res.languages and (res.prose < 0.5 or res.strings < 3):
            return 0    # a few labels or identifiers in a script object: not the game's text
        if kind in ("I2", "StringTable") and res.prose < 0.2 and res.strings < 20:
            return 0    # a table of asset ids, not of text
        dest.append(res)
        return res.strings

    lang_index = _lang_index(r for r, _ in todo)
    for i, (rel, size) in enumerate(todo[:MAX_UNITY_FILES]):
        if budget.over():
            report.notes.append(f"The scan stopped early (time limit): {len(todo) - i} Unity asset files were not opened.")
            break
        if i % 10 == 0:
            progress(f"Reading Unity assets… {i + 1:,} / {len(todo):,}")
        file_lang = language.from_path(rel)
        if file_lang and file_lang not in (source_lang, target_lang) and source_lang in lang_index.get(language.tag(rel), ()):
            # the same bundle exists in the source language: this one is not opened
            resources.append(Resource(path=rel, language=file_lang, support="other-language", size=size,
                                      container="unity", set=language.tag(rel)))
            continue
        try:
            ar = archives.open_archive(root / rel, "unity")
        except archives.ArchiveError:
            continue
        opened += 1
        ar.collect_on_close = False     # hundreds of files: one collection at the end instead of one each
        with ar:
            try:
                members = ar.members()
            except Exception as exc:
                problems.add(f"{rel}: {exc}")
                continue
            problems.update(ar.problems)
            other = []
            for m in members:
                kind = ar.member_kind(m.name)
                if kind == "other":
                    other.append(m.name)
                else:
                    n = take(ar, rel, m.name, resources)
                    primary += n if kind == "primary" else 0
            if other and primary < 20:
                try:
                    for name in other:
                        if budget.over():
                            break
                        take(ar, rel, name, secondary_resources)
                except archives.ArchiveError:
                    pass
            if len(unity_fonts) < 60:
                try:
                    for f in ar.fonts():
                        if f.get("data"):
                            cov = fonts.coverage(f["data"], script)
                        else:
                            sample = fonts.SAMPLES[script]
                            cov = sum(1 for cp in sample if cp in f["chars"]) / len(sample)
                        if cov is not None:
                            unity_fonts.append({"path": f"{rel} › {f['name']}", "name": f["name"], "coverage": round(cov, 2)})
                        else:
                            unreadable_fonts += 1
                except Exception:
                    unreadable_fonts += 1
    if primary < 20:
        # no localization system found: use the script objects and UI components collected during pass 1
        resources.extend(secondary_resources)
    gc.collect()                       # lets go of the game's files (see UnityArchive.close)
    for p in sorted(problems)[:3]:
        report.notes.append(f"Unity: {p}.")
    report.stats["unity_files"] = opened
    return unreadable_fonts


def _unity_choice(resources: list[Resource]) -> None:
    """A Unity game with a localization system (I2, string tables, per-language fields) is translated there;
    text typed into UI components and other script objects is then listed but not ticked."""
    unity = [r for r in resources if r.container == "unity" and r.selected]
    primary = [r for r in unity if r.member.startswith(("I2/", "StringTable/")) or r.languages]
    if primary:
        for r in unity:
            if r not in primary and not r.member.startswith("TextAsset/"):
                r.selected = False


def _lang_index(paths) -> dict[str, set]:
    """language tag -> languages present: is there a source-language twin of a file (so it can be skipped)?"""
    out: dict[str, set] = {}
    for p in paths:
        lang = language.from_path(p)
        if lang:
            out.setdefault(language.tag(p), set()).add(lang)
    return out


def _unreadable(report: Report, files, engine_ids: set[str], resources: list[Resource]) -> None:
    low = [(r, r.lower(), s) for r, s in files]
    if "unity" in engine_ids and not any(r.format for r in resources):
        assets = [r for r, l, _ in low if l.endswith("resources.assets") or l.endswith("data.unity3d")]
        if assets:
            resources.append(Resource(path=assets[0], container="unity", support="detected",
                                      why="no text was found in the Unity assets Localie could read (the game may build "
                                          "its text in code, or keep it in a format of its own)"))
    if "renpy" in engine_ids:
        rpyc = [r for r, l, _ in low if l.endswith(".rpyc")]
        rpy = {l[:-1] for _, l, _ in low if l.endswith(".rpy")}
        missing = [r for r in rpyc if r.lower()[:-1] not in rpy]
        if missing and not any(r.format == "renpy" for r in resources):
            resources.append(Resource(path=missing[0], support="detected",
                                      why=f"{len(missing)} compiled scripts (.rpyc) without their .rpy sources"))
    for eid, pattern, why in (("gamemaker", r"(^|/)data\.win$", "GameMaker data.win is not supported yet"),
                              ("rpgmaker_old", r"\.(rvdata2?|rxdata|rgss3a|rgss2a|rgssad)$", "RPG Maker XP/VX/Ace data is not supported yet"),
                              ("kirikiri", r"\.xp3$", "KiriKiri .xp3 archives are not supported yet"),
                              ("wolfrpg", r"\.wolf$", "WOLF RPG data is not supported yet")):
        if eid in engine_ids:
            hit = next((r for r, l, _ in low if re.search(pattern, l)), None)
            if hit:
                resources.append(Resource(path=hit, support="detected", why=why))


_IOSTORE_SKIP = re.compile(
    r"/(?:art|textures?|meshes?|audio|sound|movies?|vfx|fx|animations?|materials?|shaders?|particles?|ui/umg)/",
    re.I,
)
_IOSTORE_TEXT = re.compile(r"(?:message|messagedata|stringtable)", re.I)


def _iostore_datatables(report: Report | None, root: Path, utoc: Path, resources: list[Resource],
                        source_lang: str, target_lang: str, budget: _Budget, progress, *, ar=None) -> bool:
    """Scan a UE5 ``.utoc`` container for localized ``FString`` DataTable assets (e.g. ``messageData.uasset``)."""
    owned = ar is None
    if owned:
        try:
            ar = archives.open_archive(utoc, "ue_iostore", game_dir=root, budget=budget)
        except archives.ArchiveError:
            return False
    utoc_rel = str(utoc.relative_to(root)).replace("\\", "/")
    try:
        try:
            all_members = ar.members()
        except archives.ArchiveError:
            return False
        candidates = []
        for m in all_members:
            low = m.name.lower()
            if not low.endswith(".uasset") or low.startswith("engine/") or _IOSTORE_SKIP.search(f"/{low}"):
                continue
            if not (512 <= m.size <= 50 * 1024 * 1024):
                continue
            if language.from_path(m.name) or LOC_WORDS.search(low) or _IOSTORE_TEXT.search(low):
                candidates.append(m)
        if not candidates:
            return False
        member_index = _lang_index(m.name for m in candidates)
        found_res: list[Resource] = []
        found_tags: set[str] = set()
        pending_others: dict[str, list[Resource]] = {}
        for m in candidates:
            if budget.over():
                break
            tag = language.tag(m.name)
            res = Resource(path=utoc_rel, member=m.name, container="ue_iostore", size=m.size, install="patch-iostore")
            res.set = language.tag(f"{utoc_rel}::{m.name}")
            mlang = language.from_path(m.name)
            if mlang and mlang not in (source_lang, target_lang) and source_lang in member_index.get(tag, ()):
                res.language, res.support = mlang, "other-language"
                pending_others.setdefault(tag, []).append(res)
                continue
            progress(f"Reading {m.name}…")
            try:
                data = ar.read(m.name)
            except Exception:
                continue
            _evaluate(res, data, m.name, source_lang, mlang)
            if res.format == "uedatatable" and res.strings >= 10:
                res.support = "archive"
                found_tags.add(tag)
                found_res.append(res)
        if not found_res:
            return False
        resources.extend(found_res)
        for tag in found_tags:
            resources.extend(pending_others.get(tag, ()))
        return True
    finally:
        if owned:
            ar.close()


def _asset_text(report_or_notes, ar, rel: str, resources: list[Resource], source_lang: str, budget, progress, *, iostore_io=None) -> None:
    """An Unreal game without string tables of its own: its text is collected from the assets of this pak."""
    try:
        found = ar.asset_text(source_lang, progress, budget.over, iostore_io=iostore_io)
    except Exception:
        return
    if not found:
        return
    member, doc = found
    res = Resource(path=rel, member=member, container="ue_pak", size=len(doc), install="patch-pak")
    res.set = language.tag(f"{rel}::{member}")
    _evaluate(res, doc, member, source_lang, source_lang)
    if not res.format:
        return
    res.support = "archive"
    resources.append(res)
    notes = report_or_notes.notes if isinstance(report_or_notes, Report) else report_or_notes
    notes.append(
        f"This game has no string tables of its own: {res.strings:,} texts were collected from its assets. The "
        "translation goes into a new string table in an extra pak (no game file is changed). Whether the game "
        "shows it has to be checked in the running game: play in the original language after exporting.")


def _why_nothing(files, resources: list[Resource], engine_ids: set[str], chosen: bool) -> str:
    """Why an Unreal game's text was not found, or only part of it (so the user is not left with a generic
    hint). '' when the scan has nothing specific to say."""
    if not engine_ids & {"unreal4", "unreal5"} and not any(r.container == "ue_pak" for r in resources):
        return ""
    locked = [r for r in resources if r.container == "ue_pak" and r.support == "detected" and "encrypted" in r.why]
    if locked:
        return (("Most of the game's text is probably not in this list: " if chosen else "")
                + f"{len(locked)} of the game's .pak archives {'is' if len(locked) == 1 else 'are'} encrypted and "
                "Localie did not find the key in the game's program. With the key (0x + 64 hex digits) in a file "
                "named aes.key next to the .pak files, scan again.")
    if chosen:
        return ""
    game_tables = [r for r in resources if (r.member or r.path).lower().endswith(".locres")
                   and not ENGINE_TEXT.search(r.member or r.path)]
    if not game_tables and any(r.lower().endswith((".utoc", ".ucas", ".pak")) for r, _ in files):
        return ("This game has no string tables (.locres) of its own: its text is stored inside the game's assets "
                "(.uasset in the .pak / .ucas archives), usually because it was released in one language. Localie "
                "cannot read text from Unreal assets yet. The engine's own tables are listed below but are not the "
                "game's text.")
    others = sorted({r.language for r in game_tables if r.language})
    if game_tables and others:
        return ("The game's string tables exist only for " + ", ".join(language.name(c) for c in others[:8])
                + ": the original text is inside the game's assets, which Localie cannot read yet. "
                  "Scanning with one of those languages as the source would translate from it.")
    return ""


def _choose(report: Report, resources: list[Resource], source_lang: str, target_lang: str) -> None:
    """Group resources by language set and pick the source-language ones."""
    has_source = any(
        r.format and r.support in ("ready", "archive") and not ENGINE_TEXT.search(r.member or r.path)
        and (r.language == source_lang or source_lang in (r.languages or []))
        for r in resources
    )
    if has_source:
        for r in resources:
            if (r.format and r.support in ("ready", "archive") and not ENGINE_TEXT.search(r.member or r.path)
                    and r.language and r.language not in (source_lang, target_lang) and not r.languages):
                r.support = "other-language"
    sets: dict[str, list[Resource]] = {}
    for r in resources:
        sets.setdefault(r.set or language.tag(r.label), []).append(r)
    out = []
    for tag, members in sets.items():
        langs = sorted({r.language for r in members if r.language})
        readable = [r for r in members if r.format and r.support in ("ready", "archive") and not MOD_DIR.search(r.path)]
        pick = [r for r in readable if r.language == source_lang or source_lang in (r.languages or [])]
        if not pick and len(readable) == 1 and readable[0].language is None and readable[0].strings >= 20 \
                and readable[0].prose >= 0.5:
            pick = readable
        for r in pick:
            r.selected = True
        has_target = any(r.language == target_lang for r in members)
        out.append({"tag": tag, "languages": langs, "has_target": has_target,
                    "strings": sum(r.strings for r in pick), "selected": len(pick)})
    # Unreal: the engine's and its plugins' own string tables (editor and system messages, tens of thousands
    # of them) are never the game's text. They stay listed, and can be ticked by hand.
    for r in resources:
        if r.format and ENGINE_TEXT.search(r.member or r.path):
            r.selected = False
            r.engine_text = True
            r.why = r.why or "the engine's own messages (editor and system text), not the game's"
    for s in out:
        s["selected"] = sum(1 for r in sets[s["tag"]] if r.selected)
        s["strings"] = sum(r.strings for r in sets[s["tag"]] if r.selected)
    for i, r in enumerate(resources, 1):
        r.id = f"r{i:02d}"
    report.sets = sorted(out, key=lambda s: -s["strings"])
    if any(s["has_target"] for s in report.sets):
        report.notes.append(f"The game already contains {language.name(target_lang)} text in some files.")


def _fonts(root: Path, files, font_data, target_lang: str, known: list[dict] | None = None, unreadable: int = 0) -> dict:
    script = fonts.script_for(target_lang)
    found = list(known or [])
    checked: list[tuple[str, dict | None, bool]] = []
    unreadable_count = unreadable
    for item in font_data:
        if len(item) == 3:
            label, entry, is_unreadable = item
            checked.append((label, entry, is_unreadable))
        else:
            label, payload = item
            if isinstance(payload, (bytes, bytearray)):
                entry, is_unreadable = _inspect_font(label, payload, script)
                checked.append((label, entry, is_unreadable))
            else:
                checked.append((label, payload, False))
    loose = [(r, s) for r, s in files if _ext(r) in FONT_EXTS and s < 40 * 1024 * 1024][:60]
    for rel, _ in loose:
        try:
            data = (root / rel).read_bytes()
        except OSError:
            unreadable_count += 1
            continue
        entry, is_unreadable = _inspect_font(rel, data, script)
        checked.append((rel, entry, is_unreadable))
        del data
    game_fonts = [item for item in checked if not ENGINE_TEXT.search(item[0].split(" › ", 1)[-1])]
    if game_fonts:
        checked = game_fonts
    for _, entry, is_unreadable in checked:
        if is_unreadable:
            unreadable_count += 1
        elif entry is not None:
            found.append(entry)
    if not found:
        verdict = "unknown"
    elif all(f["coverage"] >= 0.9 for f in found):
        verdict = "ok"
    elif any(f["coverage"] >= 0.9 for f in found):
        verdict = "partial"
    else:
        verdict = "missing"
    return {"script": script, "verdict": verdict, "fonts": found, "unreadable": unreadable_count}


def _suggest(report: Report) -> dict:
    chosen = [r for r in report.resources if r.selected]
    strings = sum(r.strings for r in chosen)
    return {"resources": [r.id for r in chosen], "strings": strings,
            "name": f"{report.title} — {language.name(report.target_lang)}"}


def _bg3_report(report: Report, root: Path, files, t0) -> Report:
    report.adapter = "bg3"
    loc = root / "Data" / "Localization"
    english = loc / "English.pak"
    backup = loc / "English.pak.localie-original"
    report.suggested = {"source_path": str(backup if backup.is_file() else english), "game_dir": str(root),
                        "name": f"Baldur's Gate 3 — {language.name(report.target_lang)}"}
    report.notes.append("Baldur's Gate 3 has its own adapter (conversations, speakers, LSLib checks): the project "
                        "uses Data/Localization/English.pak.")
    report.stats = {"files": len(files), "seconds": round(time.time() - t0, 1)}
    return report


def scan_file(path: str | Path, source_lang: str = "en", target_lang: str = "el") -> Report:
    """One localization file the user picked: a report with that file as the only resource
    (its folder counts as the game folder)."""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"file not found: {path}")
    root = path.parent
    report = Report(root=str(root), title=game_title(root), source_lang=source_lang, target_lang=target_lang)
    report.engine = asdict(engines.EngineGuess("unknown", engines.NAMES["unknown"], 0))
    res = Resource(path=path.name, size=path.stat().st_size)
    kind = archives.sniff(path) if path.suffix.lower() in ARCHIVE_EXTS else None
    if kind == "lspk":
        report.adapter = "bg3"
        report.suggested = {"source_path": str(path), "game_dir": "", "name": f"Baldur's Gate 3 — {language.name(target_lang)}"}
        return report
    if kind:
        report.notes.append("This is an archive: scan the game folder to choose the files inside it.")
        return scan(root, source_lang, target_lang)
    _evaluate(res, path.read_bytes(), path.name, source_lang, language.from_path(path.name))
    res.set = language.tag(res.path)
    report.resources = [res]
    _choose(report, report.resources, source_lang, target_lang)
    if res.format:
        res.selected = True
    report.suggested = _suggest(report)
    return report


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Find a game's localization files.")
    ap.add_argument("folder")
    ap.add_argument("--source", default="en")
    ap.add_argument("--lang", default="el")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    rep = scan(a.folder, a.source, a.lang, progress=lambda m: None)
    if a.json:
        print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=1))
    else:
        print_report(rep)
    return 0


def print_report(rep: Report) -> None:
    e = rep.engine
    print(f"{rep.title}  —  {e.get('name')} ({', '.join(e.get('evidence') or [])})")
    print(f"{rep.stats.get('files', 0):,} files in {rep.stats.get('seconds')} s")
    for r in rep.resources:
        mark = "*" if r.selected else " "
        info = f"{r.format or '-':16} {r.language or '?':7} {r.strings:>7,} strings" if r.format else f"{r.support}: {r.why}"
        if r.support == "other-language":
            info = f"other language ({r.language})"
        print(f" {mark} {r.id} {r.label[:90]:90} {info}")
    f = rep.fonts
    if f:
        print(f"Fonts ({f.get('script')}): {f.get('verdict')}  " + ", ".join(f"{x['name'] or x['path']}={x['coverage']}" for x in f.get("fonts", [])[:6]))
    for n in rep.notes:
        print(f"Note: {n}")
