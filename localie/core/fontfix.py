"""Font compatibility repair: detect game fonts missing target-language glyphs, match them to
stylistically similar fonts in Localie's font library (using the AI agent or a heuristic fallback),
and persist replacement mappings applied automatically during game export."""
from __future__ import annotations

import gc
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Callable

from .. import archives, paths
from ..scan import fonts as fontscan
from ..scan.scanner import ENGINE_TEXT, FONT_EXTS, SKIP_DIRS
from . import db
from .pathguard import resolve_contained_relative
from .project import Project

META_KEY = "font_replacements"
PREPARED_META_KEY = "fonts_prepared"
KEEP_MULTI_ATLAS_ID = "__keep_multi_atlas__"
COVERAGE_OK = 0.9
_UNITY_MAIN_RE = re.compile(
    r"(^|/)[^/]+_data/(resources\.assets|sharedassets\d+\.assets|globalgamemanagers\.assets|level\d+|maindata|data\.unity3d)$",
    re.I,
)
_UNITY_BUNDLE_RE = re.compile(r"\.(bundle|unity3d|assetbundle|ab)$", re.I)


def _diag(diagnostics: list[dict] | None, code: str, message: str, **extra) -> None:
    if diagnostics is None:
        return
    entry = {"code": code, "message": message}
    for k, v in extra.items():
        if v is not None:
            entry[k] = v
    diagnostics.append(entry)


def fonts_dir() -> Path:
    return paths.ROOT / "tools" / "fonts"


def _sha1_file(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def library(script: str | None = None) -> list[dict]:
    """Available replacement fonts in ``tools/fonts/`` (catalog.json + any extra font files)."""
    fdir = fonts_dir()
    if not fdir.is_dir():
        return []
    out: list[dict] = []
    seen_files: set[str] = set()
    cat_path = fdir / "catalog.json"
    if cat_path.is_file():
        try:
            items = json.loads(cat_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            items = []
        for item in items if isinstance(items, list) else []:
            fname = item.get("file") or ""
            fpath = fdir / fname
            if not fname or not fpath.is_file():
                continue
            seen_files.add(fname.lower())
            if script:
                cov = item.get(f"{script}_coverage")
                if cov is None:
                    try:
                        cov = fontscan.coverage(fpath.read_bytes(), script)
                    except OSError:
                        cov = None
                if cov is None or cov < COVERAGE_OK:
                    continue
            out.append({
                "id": item.get("id") or fpath.stem.lower(),
                "file": fname,
                "name": item.get("name") or fpath.stem,
                "style": item.get("style") or "sans",
                "weight": item.get("weight") or "regular",
                "description": item.get("description") or "",
            })
    # Pick up any user-dropped TTF/OTF files not listed in catalog.json
    for fpath in sorted(fdir.iterdir()):
        if not fpath.is_file() or fpath.suffix.lower() not in (".ttf", ".otf", ".ttc"):
            continue
        if fpath.name.lower() in seen_files:
            continue
        try:
            data = fpath.read_bytes()
        except OSError:
            continue
        if script:
            cov = fontscan.coverage(data, script)
            if cov is None or cov < COVERAGE_OK:
                continue
        out.append({
            "id": re.sub(r"[^a-z0-9]+", "-", fpath.stem.lower()).strip("-") or fpath.stem.lower(),
            "file": fpath.name,
            "name": fontscan.font_name(data) or fpath.stem,
            "style": "custom",
            "weight": "bold" if "bold" in fpath.stem.lower() else "regular",
            "description": "Custom font placed in tools/fonts/",
        })
    return out


def font_bytes(font_id: str) -> bytes:
    """Raw TTF/OTF bytes for a library font id."""
    for item in library():
        if item["id"] == font_id:
            return (fonts_dir() / item["file"]).read_bytes()
    raise KeyError(f"unknown font id: {font_id}")


def scan_status(fonts: list[dict], diagnostics: list[dict]) -> str:
    """Classify a font scan outcome as 'complete', 'partial', or 'failed'."""
    if not diagnostics:
        return "complete"
    if fonts or all(d.get("code") == "truncated" for d in diagnostics):
        return "partial"
    return "failed"


def scan_project_fonts(
    p: Project,
    progress: Callable[[str], None] = lambda m: None,
    diagnostics: list[dict] | None = None,
) -> list[dict]:
    """Find fonts in the project's game folder that lack glyphs for the target language."""
    game_dir = Path(p.settings.get("game_dir") or getattr(p.adapter, "manifest", {}).get("game_dir") or "")
    if not game_dir.is_dir():
        return []
    script = fontscan.script_for(p.config.get("target_code") or "el")
    found: list[dict] = []
    seen: set[str] = set()

    # 1. Unreal .pak archives referenced by the project manifest
    man = getattr(p.adapter, "manifest", None) or {}
    pak_rels: list[str] = []
    for r in man.get("resources") or []:
        if r.get("container") == "ue_pak" and r.get("path") and r["path"] not in pak_rels:
            pak_rels.append(r["path"])
        elif r.get("container") == "ue_iostore" and r.get("path"):
            sib = str(Path(r["path"]).with_suffix(".pak")).replace("\\", "/")
            if sib not in pak_rels:
                pak_rels.append(sib)

    for rel in pak_rels:
        try:
            pak_path = resolve_contained_relative(game_dir, rel, label="manifest archive path")
        except ValueError as exc:
            _diag(diagnostics, "unsafe_path", f"Skipped archive path outside game folder ({rel}): {exc}", path=rel)
            continue
        raw_pak = game_dir.resolve() / rel.replace("\\", "/")
        if raw_pak.is_symlink():
            _diag(diagnostics, "unsafe_path", f"Skipped symlinked archive {rel}", path=rel)
            continue
        if not pak_path.is_file():
            continue
        progress(f"Checking fonts in {pak_path.name}…")
        try:
            with archives.open_archive(pak_path, "ue_pak", game_dir=game_dir) as ar:
                for m in ar.members():
                    ext = Path(m.name).suffix.lower()
                    if ext not in FONT_EXTS or not m.readable or m.size >= 40 * 1024 * 1024:
                        continue
                    is_engine = bool(ENGINE_TEXT.search(m.name))
                    is_fallback = m.name.lower().endswith("/droidsansfallback.ttf")
                    if is_engine and not is_fallback:
                        continue
                    try:
                        data = ar.read(m.name)
                    except Exception as exc:
                        _diag(diagnostics, "archive_read_error", f"Could not read font {m.name} from {rel}: {exc}", path=rel, member=m.name)
                        continue
                    cov = fontscan.coverage(data, script)
                    if cov is None:
                        _diag(diagnostics, "unreadable_font", f"Could not parse font cmap for {m.name} in {rel}", path=rel, member=m.name)
                        continue
                    if cov >= COVERAGE_OK:
                        continue
                    key = f"{rel}::{m.name}"
                    if key in seen:
                        continue
                    seen.add(key)
                    fname = fontscan.font_name(data) or Path(m.name).stem
                    found.append({
                        "key": key,
                        "path": rel,
                        "member": m.name,
                        "container": "ue_pak",
                        "install": "patch-pak",
                        "name": fname,
                        "coverage": round(cov, 2),
                        "size": len(data),
                        "engine_fallback": is_fallback,
                    })
        except Exception as exc:
            _diag(diagnostics, "archive_read_error", f"Could not read archive {rel}: {exc}", path=rel)
            continue

    # 2. Loose font files in the game folder (skip backups and SKIP_DIRS)
    stack = [(str(game_dir), "")]
    loose_truncated = False
    while stack and len(found) < 80:
        folder, rel_dir = stack.pop()
        try:
            with os.scandir(folder) as it:
                entries = sorted(it, key=lambda e: e.name.lower())
        except OSError as exc:
            _diag(diagnostics, "read_error", f"Could not scan directory {rel_dir or '.'}: {exc}", path=rel_dir or ".")
            continue
        subdirs = []
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    if e.name.lower() not in SKIP_DIRS and not e.name.startswith("."):
                        subdirs.append((e.path, rel_dir + e.name + "/"))
                elif e.is_file(follow_symlinks=False):
                    low = e.name.lower()
                    if low.endswith(".localie-original"):
                        continue
                    ext = Path(low).suffix
                    if ext not in FONT_EXTS:
                        continue
                    rel = rel_dir + e.name
                    if rel in seen or ENGINE_TEXT.search(rel):
                        continue
                    if len(found) >= 80:
                        loose_truncated = True
                        break
                    st = e.stat(follow_symlinks=False)
                    if st.st_size >= 40 * 1024 * 1024:
                        continue
                    font_path = Path(e.path)
                    if font_path.is_symlink():
                        _diag(diagnostics, "unsafe_path", f"Skipped symlinked font {rel}", path=rel)
                        continue
                    # Read from backup if Localie already replaced this loose font
                    bak = font_path.with_name(e.name + ".localie-original")
                    if bak.is_symlink():
                        _diag(diagnostics, "unsafe_path", f"Skipped symlinked backup for {rel}", path=rel)
                        continue
                    data = bak.read_bytes() if bak.is_file() else font_path.read_bytes()
                    cov = fontscan.coverage(data, script)
                    if cov is None:
                        _diag(diagnostics, "unreadable_font", f"Could not parse font cmap for {rel}", path=rel)
                        continue
                    if cov >= COVERAGE_OK:
                        continue
                    seen.add(rel)
                    found.append({
                        "key": rel,
                        "path": rel,
                        "member": "",
                        "container": "",
                        "install": "replace",
                        "name": fontscan.font_name(data) or Path(rel).stem,
                        "coverage": round(cov, 2),
                        "size": len(data),
                        "sha1": hashlib.sha1(data).hexdigest(),
                        "engine_fallback": False,
                    })
            except OSError as exc:
                _diag(diagnostics, "read_error", f"Could not read font {rel_dir + e.name}: {exc}", path=rel_dir + e.name)
                continue
        stack.extend(reversed(subdirs))
    if loose_truncated or (stack and len(found) >= 80):
        _diag(
            diagnostics,
            "truncated",
            "Loose font scan truncated at 80 fonts; additional fonts were not scanned",
            scope="loose",
            limit=80,
        )

    # 3. Unity assets (Fonts lacking target-script glyphs, full dynamic TMP atlases, static TMP global fallback)
    if _should_scan_unity(p, game_dir, man):
        _scan_unity_fonts(game_dir, man, script, found, seen, progress, diagnostics=diagnostics)

    found.sort(key=lambda x: (bool(x.get("engine_fallback")), x["coverage"], x["name"].lower()))
    return found


def _should_scan_unity(p: Project, game_dir: Path, man: dict) -> bool:
    if (p.config.get("engine") or {}).get("id") == "unity":
        return True
    if any(r.get("container") == "unity" for r in (man.get("resources") or [])):
        return True
    try:
        return any(c.is_dir() and c.name.lower().endswith("_data") for c in game_dir.iterdir())
    except OSError:
        return False


def _unity_font_candidates(game_dir: Path, man: dict, diagnostics: list[dict] | None = None) -> list[str]:
    """Candidate Unity asset files / bundles, prioritizing main resources and sharedassets."""
    rels: list[str] = []
    seen: set[str] = set()
    for r in man.get("resources") or []:
        if r.get("container") == "unity" and r.get("path"):
            rel = str(r["path"]).replace("\\", "/")
            if rel not in seen:
                seen.add(rel)
                rels.append(rel)
    found_main: list[tuple[int, int, str]] = []
    found_bundle: list[tuple[int, str]] = []
    stack = [(str(game_dir), "")]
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
                    rel = rel_dir + e.name
                    low = rel.lower()
                    if low.endswith((".localie-original", ".ress", ".resource", ".manifest", ".meta")) or rel in seen:
                        continue
                    size = e.stat(follow_symlinks=False).st_size
                    if size < 200:
                        continue
                    if _UNITY_MAIN_RE.search(low):
                        pri = 0 if low.endswith("resources.assets") else 1 if "sharedassets" in low else 2
                        found_main.append((pri, size, rel))
                    elif _UNITY_BUNDLE_RE.search(low):
                        found_bundle.append((size, rel))
            except OSError:
                continue
        stack.extend(reversed(subdirs))
    found_main.sort(key=lambda t: (t[0], t[1]))
    found_bundle.sort(key=lambda t: t[0])
    rels.extend(rel for _, _, rel in found_main)
    rels.extend(rel for _, rel in found_bundle)
    if len(rels) > 100:
        _diag(
            diagnostics,
            "truncated",
            f"Unity font scan truncated at 100 asset files ({len(rels)} found)",
            scope="unity",
            limit=100,
            total=len(rels),
        )
    return rels[:100]


def _scan_unity_fonts(game_dir: Path, man: dict, script: str, found: list[dict], seen: set[str],
                      progress: Callable[[str], None], diagnostics: list[dict] | None = None) -> None:
    from ..archives import unity
    if not unity.have_unitypy():
        _diag(diagnostics, "missing_unitypy", "UnityPy is not installed; Unity asset fonts were not scanned")
        return
    sample = fontscan.SAMPLES[script]
    candidates = _unity_font_candidates(game_dir, man, diagnostics=diagnostics)
    if not candidates:
        return

    per_file: list[tuple[str, dict]] = []
    all_fonts_by_file: dict[str, dict[tuple[int, int], float]] = {}
    subfile_fonts_by_file: dict[str, dict[tuple[str, int], tuple[int, float]]] = {}
    fonts_by_basename: dict[str, dict[int, float]] = {}
    file_sha1: dict[str, str] = {}
    static_missing_names: list[str] = []
    settings_candidates: list[tuple[str, dict]] = []

    resolved_sources: dict[str, Path] = {}
    game_dir_resolved = game_dir.resolve()

    def _resolve_safe_source(rel: str, record_diag: bool = True) -> Path | None:
        try:
            live = resolve_contained_relative(game_dir_resolved, rel, label="Unity asset path")
        except ValueError as exc:
            if record_diag:
                _diag(diagnostics, "unsafe_path", f"Skipped Unity asset path outside game folder ({rel}): {exc}", path=rel)
            return None
        cleaned = rel.replace("\\", "/")
        raw_live = game_dir_resolved / cleaned
        if raw_live.is_symlink():
            if record_diag:
                _diag(diagnostics, "unsafe_path", f"Skipped symlinked Unity asset {rel}", path=rel)
            return None
        bak_rel = cleaned + ".localie-original"
        raw_bak = game_dir_resolved / bak_rel
        if raw_bak.is_symlink():
            if record_diag:
                _diag(diagnostics, "unsafe_path", f"Skipped symlinked backup for Unity asset {rel}", path=rel)
            return None
        if raw_bak.exists():
            try:
                bak = resolve_contained_relative(game_dir_resolved, bak_rel, label="Unity asset backup path")
            except ValueError as exc:
                if record_diag:
                    _diag(diagnostics, "unsafe_path", f"Skipped Unity backup outside game folder ({rel}): {exc}", path=rel)
                return None
            if bak.is_file():
                return bak
        return live if live.is_file() else None

    def _source_sha1(rel: str) -> str:
        if rel not in file_sha1:
            src = resolved_sources.get(rel)
            if src is None:
                src = _resolve_safe_source(rel, record_diag=False)
            file_sha1[rel] = _sha1_file(src) if src is not None and src.is_file() else ""
        return file_sha1[rel]

    for i, rel in enumerate(candidates):
        source = _resolve_safe_source(rel, record_diag=True)
        if source is None:
            continue
        resolved_sources[rel] = source
        if i % 8 == 0:
            progress(f"Checking Unity fonts ({i + 1}/{len(candidates)})…")
        try:
            ar = unity.UnityAssets(source)
        except Exception as exc:
            _diag(diagnostics, "archive_read_error", f"Could not open Unity asset {rel}: {exc}", path=rel)
            continue
        ar.collect_on_close = False
        try:
            inv = ar.font_inventory()
        except Exception as exc:
            _diag(diagnostics, "archive_read_error", f"Could not read fonts from Unity asset {rel}: {exc}", path=rel)
            inv = {"fonts": [], "tmp_fonts": [], "tmp_settings": None}
        finally:
            ar.close()

        multi = bool(inv.get("multi_file"))
        rel_base = Path(rel).name.lower()
        cov_map: dict[tuple[int, int], float] = {}
        subfile_map: dict[tuple[str, int], tuple[int, float]] = {}
        for f in inv["fonts"]:
            cov = fontscan.coverage(f["data"], script)
            if cov is None:
                _diag(
                    diagnostics,
                    "unreadable_font",
                    f"Could not parse Unity font {f.get('name') or f['path_id']} in {rel}",
                    path=rel,
                    path_id=f["path_id"],
                )
                continue
            fidx = int(f.get("file_idx") or 0)
            cov_map[(fidx, f["path_id"])] = cov
            fonts_by_basename.setdefault(rel_base, {})[f["path_id"]] = cov
            fname = (f.get("file_name") or "").lower()
            if fname:
                subfile_map[(fname, f["path_id"])] = (fidx, cov)
                fonts_by_basename.setdefault(fname, {})[f["path_id"]] = cov
            if cov < COVERAGE_OK:
                key = f"{rel}::font:{fidx}:{f['path_id']}" if multi else f"{rel}::font:{f['path_id']}"
                if key not in seen:
                    seen.add(key)
                    disp = f["ttf_name"] or f["name"] or Path(rel).stem
                    entry = {
                        "key": key,
                        "path": rel,
                        "member": f"Font/{f['name'] or disp} ({f['path_id']})",
                        "container": "unity",
                        "install": "unity-font",
                        "action": "replace_font",
                        "path_id": f["path_id"],
                        "name": disp,
                        "coverage": round(cov, 2),
                        "size": f["size"],
                        "sha1": _source_sha1(rel),
                        "engine_fallback": False,
                    }
                    if multi or fidx:
                        entry["file_idx"] = fidx
                    found.append(entry)
        all_fonts_by_file[rel] = cov_map
        subfile_fonts_by_file[rel] = subfile_map
        per_file.append((rel, inv))
        if inv.get("tmp_settings"):
            settings_candidates.append((rel, inv))

    gc.collect()

    def _resolve_src_cov(t: dict, rel: str) -> float | None:
        src = t["src_font"] or {}
        src_pid = int(src.get("m_PathID") or 0)
        if not src_pid:
            return None
        src_fid = int(src.get("m_FileID") or 0)
        if src_fid == 0:
            return all_fonts_by_file.get(rel, {}).get((int(t.get("file_idx") or 0), src_pid))
        ext_name = (t.get("src_font_file") or "").lower()
        if not ext_name:
            return None
        hit = subfile_fonts_by_file.get(rel, {}).get((ext_name, src_pid))
        if hit is not None:
            return hit[1]
        return fonts_by_basename.get(ext_name, {}).get(src_pid)

    def _resolve_same_archive_font(t: dict, rel: str) -> tuple[int, int] | None:
        src = t["src_font"] or {}
        src_pid = int(src.get("m_PathID") or 0)
        if not src_pid:
            return None
        src_fid = int(src.get("m_FileID") or 0)
        if src_fid == 0:
            key = (int(t.get("file_idx") or 0), src_pid)
            return key if key in all_fonts_by_file.get(rel, {}) else None
        ext_name = (t.get("src_font_file") or "").lower()
        if not ext_name:
            return None
        hit = subfile_fonts_by_file.get(rel, {}).get((ext_name, src_pid))
        return (hit[0], src_pid) if hit is not None else None

    for rel, inv in per_file:
        multi = bool(inv.get("multi_file"))
        has_primary_dynamic = any(
            t["pop_mode"] == 1 and not str(t["name"]).startswith("[Partial Font]")
            for t in inv["tmp_fonts"]
        )
        for t in inv["tmp_fonts"]:
            tname = t["name"] or f"TMP_{t['path_id']}"
            tmp_cov = sum(1 for cp in sample if cp in t["chars"]) / len(sample)
            src_cov = _resolve_src_cov(t, rel)
            tfidx = int(t.get("file_idx") or 0)

            if t["pop_mode"] == 1 and src_cov is not None and src_cov >= COVERAGE_OK and tmp_cov < COVERAGE_OK:
                if str(tname).startswith("[Partial Font]") and has_primary_dynamic:
                    continue
                if not t["multi_atlas"] and t["free_big_rects"] < 40:
                    key = f"{rel}::tmp-multi:{tfidx}:{t['path_id']}" if multi else f"{rel}::tmp-multi:{t['path_id']}"
                    if key not in seen:
                        seen.add(key)
                        entry = {
                            "key": key,
                            "path": rel,
                            "member": f"TMP_FontAsset/{tname} ({t['path_id']})",
                            "container": "unity",
                            "install": "unity-font",
                            "action": "tmp_multi_atlas",
                            "path_id": t["path_id"],
                            "name": tname,
                            "coverage": round(tmp_cov, 2),
                            "source_coverage": round(src_cov, 2),
                            "size": 0,
                            "sha1": _source_sha1(rel),
                            "engine_fallback": False,
                        }
                        if multi or tfidx:
                            entry["file_idx"] = tfidx
                        found.append(entry)
            elif t["pop_mode"] == 0 and tmp_cov < COVERAGE_OK and not t["fallbacks"]:
                if tname not in static_missing_names:
                    static_missing_names.append(tname)

    if static_missing_names and settings_candidates:
        for s_rel, s_inv in settings_candidates:
            st = s_inv["tmp_settings"]
            if not st:
                continue
            s_multi = bool(s_inv.get("multi_file"))
            st_fidx = int(st.get("file_idx") or 0)
            st_externals = st.get("externals") or []
            s_file_names = s_inv.get("file_names") or {}
            # Pick a dynamic TMP_FontAsset in the same archive backed by a Font object in this archive
            # and reachable from TMP_Settings (m_FileID == 0 or matching externals entry).
            dyn: list[tuple[dict, tuple[int, int], int]] = []
            for t in s_inv["tmp_fonts"]:
                if t["pop_mode"] == 1:
                    fkey = _resolve_same_archive_font(t, s_rel)
                    if fkey is not None:
                        t_fidx = int(t.get("file_idx") or 0)
                        t_fname = t.get("file_name") or s_file_names.get(t_fidx, "")
                        ext_fid = unity.resolve_inventory_file_id(st_externals, st_fidx, t_fidx, t_fname)
                        if ext_fid is not None:
                            dyn.append((t, fkey, ext_fid))
            if not dyn:
                continue
            dyn.sort(key=lambda item: (
                item[2] != 0,
                "fallback" not in (item[0]["name"] or "").lower(),
                len(item[0]["chars"]) > 0,
                item[0]["path_id"],
            ))
            fb, (font_fidx, font_pid), fb_ext_fid = dyn[0]
            fb_pid = fb["path_id"]
            fb_fidx = int(fb.get("file_idx") or 0)
            already_wired = any(
                isinstance(x, dict)
                and int(x.get("m_FileID") or 0) == fb_ext_fid
                and int(x.get("m_PathID") or 0) == fb_pid
                for x in (st.get("fallbacks") or [])
            )
            fb_font_cov = all_fonts_by_file.get(s_rel, {}).get((font_fidx, font_pid), 0.0)
            if already_wired and fb_font_cov >= COVERAGE_OK and fb.get("multi_atlas"):
                continue
            key = f"{s_rel}::tmp-fallback:{st['path_id']}:{fb_pid}:{font_pid}"
            if key in seen:
                continue
            seen.add(key)
            # tmp_global_fallback already turns on multi-atlas on fb_pid and replaces font_pid;
            # drop any separate tmp-multi or replace_font entries targeting them.
            multi_key = f"{s_rel}::tmp-multi:{fb_fidx}:{fb_pid}" if s_multi else f"{s_rel}::tmp-multi:{fb_pid}"
            font_key = f"{s_rel}::font:{font_fidx}:{font_pid}" if s_multi else f"{s_rel}::font:{font_pid}"
            removed_keys: set[str] = {multi_key, font_key}
            kept: list[dict] = []
            for item in found:
                if item.get("key") == multi_key:
                    continue
                if (
                    item.get("action") == "replace_font"
                    and item.get("path") == s_rel
                    and int(item.get("file_idx") or 0) == font_fidx
                    and int(item.get("path_id") or 0) == font_pid
                ):
                    if item.get("key"):
                        removed_keys.add(str(item["key"]))
                    continue
                kept.append(item)
            found[:] = kept
            seen.difference_update(removed_keys)
            preview = ", ".join(static_missing_names[:4]) + ("…" if len(static_missing_names) > 4 else "")
            entry = {
                "key": key,
                "path": s_rel,
                "member": f"TMP_Settings → {fb['name'] or fb_pid}",
                "container": "unity",
                "install": "unity-font",
                "action": "tmp_global_fallback",
                "settings_path_id": st["path_id"],
                "fallback_path_id": fb_pid,
                "font_path_id": font_pid,
                "name": f"TMP Global Fallback ({preview})",
                "static_fonts": static_missing_names[:12],
                "coverage": 0.0,
                "size": 0,
                "sha1": _source_sha1(s_rel),
                "engine_fallback": True,
            }
            if s_multi or st_fidx or fb_fidx or font_fidx:
                entry["settings_file_idx"] = st_fidx
                entry["fallback_file_idx"] = fb_fidx
                entry["font_file_idx"] = font_fidx
            found.append(entry)
            break


def saved_replacements(p: Project) -> dict[str, dict]:
    raw = db.get_meta(p.conn, META_KEY, {}) or {}
    return dict(raw) if isinstance(raw, dict) else {}


ALLOWED_INSTALLS = frozenset({"replace", "unity-font", "patch-pak"})


def _validate_rel_path(raw: str, label: str = "font path") -> str:
    if "\x00" in raw:
        raise ValueError(f"invalid {label}: {raw!r}")
    cleaned = raw.replace("\\", "/")
    if cleaned.startswith("/"):
        raise ValueError(f"{label} escapes game folder: {raw!r}")
    try:
        normalized = archives.base.norm(cleaned)
    except archives.ArchiveError as exc:
        raise ValueError(str(exc)) from None
    if not normalized:
        raise ValueError(f"invalid {label}: {raw!r}")
    return normalized


def save_replacements(p: Project, mapping: dict[str, dict]) -> dict[str, dict]:
    """Save font replacements (font_key -> {font_id, reason, path, member, container, install, name, ...})."""
    from .gamefolder import BACKUP, resolve_in_game_dir

    script = fontscan.script_for(p.config.get("target_code") or "el")
    valid_ids = {f["id"] for f in library(script)}
    game_dir_str = p.settings.get("game_dir") or (getattr(p.adapter, "manifest", None) or {}).get("game_dir") or ""
    game_dir = Path(game_dir_str) if game_dir_str else None
    resolved_game_dir = game_dir.resolve() if game_dir is not None else None
    clean: dict[str, dict] = {}
    unity_font_targets: dict[tuple[str, int, int], str] = {}
    for key, val in (mapping or {}).items():
        if not isinstance(val, dict):
            continue
        action = str(val.get("action") or "")
        fid = (val.get("font_id") or "").strip()
        if action == "tmp_multi_atlas":
            if fid in ("", KEEP_MULTI_ATLAS_ID):
                fid = KEEP_MULTI_ATLAS_ID
            elif fid not in valid_ids:
                continue
        elif not fid or fid not in valid_ids:
            continue
        install = str(val.get("install") or ("patch-pak" if val.get("member") else "replace"))
        if install not in ALLOWED_INSTALLS:
            raise ValueError(f"invalid font install mode: {install!r}")
        raw_path = str(val.get("path") or "")
        if install in ("replace", "unity-font"):
            norm_path = _validate_rel_path(raw_path, "font path")
        elif raw_path:
            norm_path = _validate_rel_path(raw_path, "font path")
        else:
            norm_path = ""
        raw_member = str(val.get("member") or "")
        if install == "patch-pak":
            if not raw_member:
                raise ValueError("patch-pak font replacement requires a member path")
            norm_member = _validate_rel_path(raw_member, "font member path")
        else:
            norm_member = raw_member
        entry = {
            "font_id": fid,
            "reason": str(val.get("reason") or "")[:300],
            "path": norm_path,
            "member": norm_member,
            "container": str(val.get("container") or ""),
            "install": install,
            "name": str(val.get("name") or ""),
        }
        for extra in ("action", "path_id", "file_idx", "settings_path_id", "settings_file_idx",
                      "fallback_path_id", "fallback_file_idx", "font_path_id", "font_file_idx", "sha1"):
            if val.get(extra) not in (None, ""):
                entry[extra] = val[extra]
        if game_dir is not None and resolved_game_dir is not None and entry["path"]:
            live = resolve_in_game_dir(game_dir, entry["path"])
            if entry["install"] in ("replace", "unity-font"):
                rel_norm = str(live.relative_to(resolved_game_dir)).replace("\\", "/")
                bak = resolve_in_game_dir(game_dir, rel_norm + BACKUP)
                if "sha1" not in entry:
                    src = bak if bak.is_file() else live
                    if src.is_file():
                        try:
                            entry["sha1"] = _sha1_file(src)
                        except OSError:
                            pass
        if install == "unity-font":
            eff_action = str(entry.get("action") or "replace_font")
            target: tuple[str, int, int] | None = None
            if eff_action == "replace_font" and entry.get("path_id") is not None:
                target = (norm_path, int(entry.get("file_idx") or 0), int(entry["path_id"]))
            elif eff_action == "tmp_global_fallback" and entry.get("font_path_id") is not None:
                default_fidx = int(entry.get("file_idx") or 0)
                font_fidx = int(entry["font_file_idx"]) if entry.get("font_file_idx") is not None else default_fidx
                target = (norm_path, font_fidx, int(entry["font_path_id"]))
            if target is not None:
                prev_fid = unity_font_targets.get(target)
                if prev_fid is not None and prev_fid != fid:
                    raise ValueError(
                        f"conflicting Unity font replacements for {target[0]} "
                        f"(file_idx={target[1]}, path_id={target[2]}): {prev_fid!r} vs {fid!r}"
                    )
                unity_font_targets[target] = fid
        clean[str(key)] = entry
    db.set_meta(p.conn, META_KEY, clean)
    return clean


# ---- matching (heuristic + AI agent) -------------------------------------------------------------
def _pick_from(lib: list[dict], preferred_ids: list[str], fallback_style: str | None = None) -> str:
    by_id = {f["id"]: f for f in lib}
    for pid in preferred_ids:
        if pid in by_id:
            return pid
    if fallback_style:
        for f in lib:
            if f.get("style") == fallback_style:
                return f["id"]
    return lib[0]["id"] if lib else ""


def _entry_from_match(f: dict, fid: str, reason: str) -> dict:
    entry = {
        "font_id": fid,
        "reason": reason[:300],
        "path": f["path"],
        "member": f["member"],
        "container": f["container"],
        "install": f["install"],
        "name": f["name"],
    }
    for extra in ("action", "path_id", "file_idx", "settings_path_id", "settings_file_idx",
                  "fallback_path_id", "fallback_file_idx", "font_path_id", "font_file_idx", "sha1"):
        if f.get(extra) not in (None, ""):
            entry[extra] = f[extra]
    return entry


def match_heuristic(missing_fonts: list[dict], lib: list[dict]) -> dict[str, dict]:
    """Deterministic style matching based on font name and filename clues."""
    if not lib:
        return {}
    out: dict[str, dict] = {}
    for f in missing_fonts:
        if f.get("action") == "tmp_multi_atlas":
            out[f["key"]] = _entry_from_match(
                f,
                KEEP_MULTI_ATLAS_ID,
                "Original font already includes target-script glyphs; enable TMP multi-atlas so dynamic glyphs do not overflow",
            )
            continue
        if f.get("action") == "tmp_global_fallback":
            hint = " ".join(f.get("static_fonts") or []).lower()
            if "opensans" in hint or "open sans" in hint:
                fid = _pick_from(lib, ["open-sans-regular", "noto-sans-regular"], "sans")
                reason = "Humanist UI sans-serif global fallback matching Open Sans"
            else:
                fid = _pick_from(lib, ["noto-sans-regular", "open-sans-regular", "roboto-regular"], "sans")
                reason = "Clean universal target-script global fallback font"
            out[f["key"]] = _entry_from_match(f, fid, reason)
            continue
        blob = f"{f.get('name', '')} {f.get('member', '')} {f.get('path', '')}".lower()
        bold = any(w in blob for w in ("bold", "black", "heavy", "demi", "semibold"))
        if any(w in blob for w in ("dos", "vga", "vcr", "osd", "pixel", "8bit", "retro", "arcade", "crt")):
            fid = _pick_from(lib, ["press-start-2p", "roboto-mono-regular"], "pixel")
            reason = "Retro/CRT pixel style match"
        elif any(w in blob for w in ("mono", "console", "code", "terminal", "courier", "typewriter")):
            prefs = ["roboto-mono-bold", "roboto-mono-regular"] if bold else ["roboto-mono-regular", "press-start-2p"]
            fid = _pick_from(lib, prefs, "mono")
            reason = "Monospace / terminal style match"
        elif any(w in blob for w in ("hand", "script", "brush", "cursive", "charlotte", "lemon", "lefty", "caveat", "diary", "letter", "note")):
            fid = _pick_from(lib, ["playpen-sans", "alegreya-regular"], "handwriting")
            reason = "Handwritten / script style match"
        elif any(w in blob for w in ("scifi", "sci-fi", "tech", "cyber", "future", "jura", "orbitron", "eurostile")):
            fid = _pick_from(lib, ["jura-bold", "roboto-bold", "noto-sans-bold"], "sans-scifi")
            reason = "Geometric sci-fi / tech sans-serif match"
        elif any(w in blob for w in ("condensed", "compressed", "narrow", "anton", "oswald", "impact")):
            prefs = ["roboto-condensed-bold", "roboto-condensed-regular"] if bold else ["roboto-condensed-regular", "roboto-condensed-bold"]
            fid = _pick_from(lib, prefs, "sans-condensed")
            reason = "Condensed sans-serif display match"
        elif any(w in blob for w in ("cinzel", "trajan", "sc", "smallcaps", "monument", "engraved", "roman")):
            prefs = ["alegreya-sc-bold", "caudex-bold", "gfs-neohellenic-bold"] if bold else ["alegreya-sc-regular", "gfs-didot", "caudex-regular"]
            fid = _pick_from(lib, prefs, "serif-display")
            reason = "Classical engraved small-caps serif match"
        elif any(w in blob for w in ("constantine", "gothic", "fears", "horror", "oldstyle", "medieval", "antique", "blackletter")):
            prefs = ["caudex-bold", "alegreya-sc-bold"] if bold else ["caudex-regular", "eb-garamond-regular", "gfs-didot"]
            fid = _pick_from(lib, prefs, "serif-display")
            reason = "Antique / gothic horror serif match"
        elif any(w in blob for w in ("nyala", "garamond", "serif", "palatino", "times", "georgia", "didot", "baskerville", "caslon", "book")):
            prefs = ["eb-garamond-bold", "noto-serif-bold", "gfs-neohellenic-bold", "caudex-bold"] if bold else ["eb-garamond-regular", "gfs-neohellenic-regular", "alegreya-regular"]
            fid = _pick_from(lib, prefs, "serif")
            reason = "Classic literary serif match"
        elif any(w in blob for w in ("round", "comfortaa", "nunito", "quicksand")):
            prefs = ["comfortaa-bold", "comfortaa-regular"] if bold else ["comfortaa-regular", "comfortaa-bold"]
            fid = _pick_from(lib, prefs, "sans-rounded")
            reason = "Rounded modern sans-serif match"
        elif any(w in blob for w in ("opensans", "open sans", "open-sans")):
            prefs = ["open-sans-bold", "open-sans-regular"] if (bold and "regular" not in blob) else ["open-sans-regular", "noto-sans-regular"]
            fid = _pick_from(lib, prefs, "sans")
            reason = "Humanist UI sans-serif match (Open Sans)"
        elif f.get("engine_fallback"):
            fid = _pick_from(lib, ["open-sans-regular", "noto-sans-regular", "roboto-regular"], "sans")
            reason = "Clean universal target-script fallback font"
        elif bold:
            fid = _pick_from(lib, ["noto-sans-bold", "roboto-bold", "open-sans-bold"], "sans")
            reason = "Bold legible UI sans-serif match"
        else:
            fid = _pick_from(lib, ["noto-sans-regular", "roboto-regular", "open-sans-regular", "gfs-neohellenic-regular"], "sans")
            reason = "Clean legible UI sans-serif font"
        out[f["key"]] = _entry_from_match(f, fid, reason)
    return out


def _describe_missing_font(f: dict) -> str:
    extra = []
    if f.get("engine_fallback"):
        extra.append("(engine fallback font)")
    if f.get("static_fonts"):
        extra.append(f"covers static TMP fonts: {', '.join(f['static_fonts'])}")
    suffix = (" | " + " | ".join(extra)) if extra else ""
    return f'- key: "{f["key"]}" | font_name: "{f["name"]}" | file: "{f["member"] or f["path"]}" | coverage: {int(f["coverage"] * 100)}%{suffix}'


def _build_ai_prompt(p: Project, missing_fonts: list[dict], lib: list[dict]) -> str:
    guide = (p.read_text("context_guide.md") or "").strip()[:600]
    target_lang = p.config.get("target_lang") or "Greek"
    game_name = p.config.get("game_title") or p.name
    fonts_desc = "\n".join(_describe_missing_font(f) for f in missing_fonts)
    lib_desc = "\n".join(
        f'- id: "{c["id"]}" | name: "{c["name"]}" | style: {c["style"]} | weight: {c["weight"]} | {c["description"]}'
        for c in lib
    )
    return (
        f"You are a game localization typography expert helping pick {target_lang}-compatible replacement fonts "
        f"for the video game \"{game_name}\".\n\n"
        + (f"Game context:\n{guide}\n\n" if guide else "")
        + "Incompatible game fonts that need replacement:\n"
        + fonts_desc
        + "\n\nAvailable replacement fonts (all have 100% glyph coverage):\n"
        + lib_desc
        + "\n\nFor EACH incompatible game font key above, pick the single `id` from the available replacement fonts "
        "whose visual style, weight (bold vs regular), and mood best match the original font in this game. "
        "Reply with ONLY a valid JSON object mapping each exact `key` string to "
        "`{\"font_id\": \"<id>\", \"reason\": \"<concise 1-sentence reason>\"}`."
    )


def _parse_ai_json(text: str) -> dict:
    raw = (text or "").strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.S)
    if m:
        raw = m.group(1)
    else:
        start, end = raw.find("{"), raw.rfind("}")
        if start != -1 and end > start:
            raw = raw[start:end + 1]
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except json.JSONDecodeError:
        return {}


FONT_MATCH_TIMEOUT = 45.0


def prepare_ai_match(
    p: Project,
    missing_fonts: list[dict] | None = None,
    progress: Callable[[str], None] = lambda m: None,
    diagnostics: list[dict] | None = None,
) -> dict:
    """Scan/validate fonts and build the AI prompt while ``p`` is open."""
    script = fontscan.script_for(p.config.get("target_code") or "el")
    lib = library(script)
    if not lib:
        raise ValueError("no compatible replacement fonts found in tools/fonts/")
    diags: list[dict] = diagnostics if diagnostics is not None else []
    if missing_fonts is None:
        missing_fonts = scan_project_fonts(p, progress=progress, diagnostics=diags)
    status = scan_status(missing_fonts, diags)
    if not missing_fonts:
        if not diags:
            db.set_meta(p.conn, PREPARED_META_KEY, {"at": db.now(), "used_ai": False, "model": "", "count": 0})
        return {
            "done": True,
            "result": {
                "matched": {},
                "used_ai": False,
                "model": "",
                "count": 0,
                "diagnostics": list(diags),
                "scan_status": status,
            },
        }

    fallback = match_heuristic(missing_fonts, lib)
    replaceable = [f for f in missing_fonts if f.get("action") != "tmp_multi_atlas"]
    prompt = _build_ai_prompt(p, replaceable, lib) if replaceable else ""
    return {
        "done": False,
        "folder": p.folder,
        "settings": dict(p.settings),
        "lib": lib,
        "fallback": fallback,
        "replaceable": replaceable,
        "prompt": prompt,
        "diagnostics": list(diags),
        "scan_status": status,
    }


def call_ai_match(
    folder: Path,
    settings: dict,
    prompt: str,
    replaceable_count: int,
    *,
    progress: Callable[[str], None] = lambda m: None,
    timeout: float = FONT_MATCH_TIMEOUT,
) -> tuple[str, str]:
    """Execute an interactive font-matching prompt through ``Runner.call_single``."""
    from ..server import runner

    progress(f"Asking AI agent to match {replaceable_count} font(s)…")
    rn = runner.get(folder)
    reply, model = rn.call_single(
        prompt,
        phase="translate",
        settings=settings,
        timeout=timeout,
        cwd=folder,
        cache_static=False,
    )
    if not reply.failure and reply.text:
        return reply.text, model or ""
    reason = reply.message or reply.failure or "empty response"
    progress(f"AI font matching unavailable ({reason}); falling back to style matching…")
    return "", ""


def apply_ai_match(
    p: Project,
    plan: dict,
    reply_text: str,
    model_used: str,
    *,
    progress: Callable[[str], None] = lambda m: None,
) -> dict:
    """Parse AI font-matching output, merge with heuristic fallback, and persist results."""
    valid_ids = {c["id"] for c in plan["lib"]}
    by_key = {f["key"]: f for f in plan["replaceable"]}
    chosen: dict[str, dict] = {}

    if reply_text:
        parsed = _parse_ai_json(reply_text)
        for key, item in parsed.items():
            if key not in by_key or not isinstance(item, dict):
                continue
            fid = (item.get("font_id") or "").strip()
            if fid in valid_ids:
                chosen[key] = _entry_from_match(by_key[key], fid, str(item.get("reason") or "Matched by AI agent"))
        if not chosen:
            progress("AI reply had no valid font matches; falling back to style matching…")

    used_ai = bool(chosen)
    recorded_model = model_used if used_ai else ""

    # Fill any unmatched / multi-atlas fonts with heuristic / deterministic entries
    merged = {**plan["fallback"], **chosen}
    saved = save_replacements(p, merged)
    diags = list(plan.get("diagnostics") or [])
    status = plan.get("scan_status") or scan_status(plan.get("replaceable") or [], diags)
    if not diags:
        db.set_meta(p.conn, PREPARED_META_KEY, {"at": db.now(), "used_ai": used_ai, "model": recorded_model, "count": len(saved)})
    return {
        "matched": saved,
        "used_ai": used_ai,
        "model": recorded_model,
        "count": len(saved),
        "diagnostics": diags,
        "scan_status": status,
    }


def match_with_ai(p: Project, missing_fonts: list[dict] | None = None,
                  progress: Callable[[str], None] = lambda m: None,
                  call_fn: Callable[[str], tuple[str, str]] | None = None,
                  diagnostics: list[dict] | None = None,
                  *,
                  timeout: float = FONT_MATCH_TIMEOUT) -> dict:
    """Ask the configured AI agent to match each incompatible game font to the closest library font.
    Falls back cleanly to heuristic matching if no model is available, the call fails, or the reply cannot be parsed."""
    plan = prepare_ai_match(p, missing_fonts=missing_fonts, progress=progress, diagnostics=diagnostics)
    if plan["done"]:
        return plan["result"]

    reply_text = ""
    model_used = ""
    if plan["replaceable"]:
        if call_fn is not None:
            progress(f"Asking AI agent to match {len(plan['replaceable'])} font(s)…")
            reply_text, model_used = call_fn(plan["prompt"])
        else:
            reply_text, model_used = call_ai_match(
                plan["folder"],
                plan["settings"],
                plan["prompt"],
                len(plan["replaceable"]),
                progress=progress,
                timeout=timeout,
            )

    return apply_ai_match(p, plan, reply_text, model_used, progress=progress)
