"""Generic projects and the game folder: create a project from a scan, export the translation back into
the game, put the originals back.

Each resource goes back the way its install strategy says:
  replace     the loose file is overwritten; the original is kept once as <file>.localie-original
  archive     the archive (zip, Total War pack) is rebuilt with the translated members; original kept as above
  patch-pak      Unreal: one extra '<Paks>/~mods/Localie_<lang>_P.pak' with the translated .locres files
  patch-iostore  Unreal 5: '<Paks>/~mods/Localie_<lang>_P.{utoc,ucas,pak}' with rebuilt DataTable assets
  loose       Ren'Py .rpa / Bethesda .bsa members: written as loose files next to the archive (they override it)
Nothing is written over a file the game changed since the project was made (a patch): re-scan first.
Writes are atomic (temp file + replace); a file the game holds open raises GameLocked.
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Callable, Iterable

from .. import archives, formats
from ..adapters import generic
from . import db, fontfix, markup, pathguard, project as project_mod
from .atomic import atomic_write_bytes, atomic_write_text, replace_file, snapshot_file, staged_file
from .build import collect_texts, hard_qa_error_counts
from .gamefiles import (  # noqa: F401  (the runner waits and retries on GameLocked)
    GameLocked,
    _acquire_lock,
    _lock_key,
    atomic_copy,
    export_destination,
    export_status,
)
from .project import Project, normalize_game_dir

BACKUP = ".localie-original"
FORMAT_LABEL = "The game's file cannot hold this text as written"


def _sha1_file(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---- creation ------------------------------------------------------------------------------------
def create_project(name: str, target_lang: str, target_code: str, game_dir: str, resources: list[dict],
                   title: str, engine: dict, source_lang: str = "en", reference: list[dict] | None = None,
                   reference_path: str | None = None, import_reference_as_editable: bool = False,
                   progress: Callable[[str], None] = lambda m: None) -> dict:
    """A generic project from scanned resources: copies their originals, writes the manifest, imports."""
    from ..formats import language
    if not resources:
        raise ValueError("choose at least one file to translate")
    target_code = pathguard.validate_target_code(target_code)
    for i, r in enumerate(resources, 1):
        if not r.get("format"):
            continue
        resolve_in_game_dir(Path(game_dir), r.get("path"))
        pathguard.validate_resource_id(r.get("id") or f"r{i:02d}")
    for ref in reference or []:
        resolve_in_game_dir(Path(game_dir), ref.get("path"))
    p = Project.create(name, "generic", target_lang, target_code, source_lang=language.name(source_lang),
                       extra_config={"engine": engine, "game_title": title, "settings": {"game_dir": str(game_dir)}})
    try:
        manifest = generic.create_manifest(p.folder, game_dir, resources, title, engine, source_lang, progress)
        try:
            rel_manifest = manifest.resolve().relative_to(p.folder.resolve()).as_posix()
        except ValueError:
            rel_manifest = str(manifest)
        p.update_config({"source_path": rel_manifest}, settings={"game_dir": str(game_dir)})
        (p.folder / "context_guide.md").write_text(generic.context_guide(title, engine, resources), encoding="utf-8")
        slug = p.slug
    finally:
        p.close()
    p = Project(Path(p.folder))
    try:
        progress("Importing the strings…")
        res = p.import_source(progress=progress)
        if reference:
            res["reference"] = import_reference_resources(
                p, game_dir, reference, progress, as_editable=import_reference_as_editable
            )
        if reference_path:
            res["reference_file"] = p.import_reference(
                reference_path, progress=progress, as_editable=import_reference_as_editable
            )
        return {"slug": slug, **res}
    finally:
        p.close()


def import_reference_resources(p: Project, game_dir: str, refs: list[dict], progress=lambda m: None,
                               as_editable: bool = False) -> dict:
    """An existing translation found in the game (e.g. a fan translation mod): matched by resource set and key."""
    man = p.adapter.manifest
    by_set = {}
    for r in man["resources"]:
        by_set.setdefault(r.get("set_tag") or _tag(r), r)
    texts: dict[str, str] = {}
    game_root = Path(game_dir)
    for ref in refs:
        resolve_in_game_dir(game_root, ref.get("path"))
        target = by_set.get(_tag(ref))
        if not target:
            continue
        try:
            data = generic.read_resource_bytes(game_root, ref)
            opts = {**(ref.get("options") or {}), "view": "written"}
            entries = list(formats.get(ref["format"]).read(data, opts))
            if not entries:
                entries = list(formats.get(ref["format"]).read(data, ref.get("options") or {}))
            for e in entries:
                texts[f"{target['id']}:{e.key}"] = e.text
        except Exception as exc:
            progress(f"Reference {ref.get('member') or ref['path']} skipped: {exc}")
    from . import interchange
    matched, editable_imported = interchange.apply_editable_reference(
        p, texts, as_editable=as_editable, progress=progress
    )
    return {"matched": matched, "editable_imported": editable_imported}


def _tag(r: dict) -> str:
    from ..formats import language
    member = r.get("member") or ""
    # the archive path of a mod may differ ('mods/X/Localization/english_xml.pak'): compare the file inside it
    return language.tag(member) if member else language.tag(r["path"])


# ---- status --------------------------------------------------------------------------------------
def _targets(p: Project) -> dict:
    """Physical files in the game, each with the resources it carries."""
    out: dict[tuple, list] = {}
    for r in p.adapter.manifest.get("resources", []):
        out.setdefault((r.get("install") or "replace", r["path"]), []).append(r)
    return out


def _sibling_in_game_dir(game_dir: Path, resolved_target: Path, suffix: str) -> Path:
    resolved_game_dir = Path(game_dir).resolve()
    rel_norm = str(resolved_target.relative_to(resolved_game_dir)).replace("\\", "/")
    return resolve_in_game_dir(game_dir, rel_norm + suffix)


def _patch_pak_path(game_dir: Path, pak_rel: str, code: str) -> Path:
    safe_code = pathguard.validate_target_code(code)
    pak_path = resolve_in_game_dir(game_dir, pak_rel)
    resolved_game_dir = Path(game_dir).resolve()
    pak_parent_rel = pak_path.parent.relative_to(resolved_game_dir)
    rel_out = (pak_parent_rel / "~mods" / f"Localie_{safe_code}_P.pak").as_posix()
    return resolve_in_game_dir(game_dir, rel_out)


def _patch_iostore_paths(game_dir: Path, utoc_rel: str, code: str) -> tuple[Path, Path, Path]:
    safe_code = pathguard.validate_target_code(code)
    utoc_path = resolve_in_game_dir(game_dir, utoc_rel)
    resolved_game_dir = Path(game_dir).resolve()
    utoc_parent_rel = utoc_path.parent.relative_to(resolved_game_dir)
    stem = f"Localie_{safe_code}_P"
    return (
        resolve_in_game_dir(game_dir, (utoc_parent_rel / "~mods" / f"{stem}.utoc").as_posix()),
        resolve_in_game_dir(game_dir, (utoc_parent_rel / "~mods" / f"{stem}.ucas").as_posix()),
        resolve_in_game_dir(game_dir, (utoc_parent_rel / "~mods" / f"{stem}.pak").as_posix()),
    )


def _patch_pak_fonts(font_map: dict, rel: str, problems: list[str]) -> tuple[dict[str, bytes], int]:
    pak_files: dict[str, bytes] = {}
    applied = 0
    pak_parent = Path(rel).parent
    for fentry in font_map.values():
        if fentry.get("install") == "patch-pak" and fentry.get("member"):
            fpath = fentry.get("path") or ""
            if not fpath or fpath == rel or Path(fpath).parent == pak_parent:
                member = archives.base.norm(str(fentry["member"]))
                if not member:
                    raise ValueError(f"invalid font member path: {fentry['member']!r}")
                try:
                    pak_files[member] = fontfix.font_bytes(fentry["font_id"])
                    applied += 1
                except (KeyError, OSError) as exc:
                    problems.append(f"font {member}: {exc}")
    return pak_files, applied


def _unity_font_patch_target(patch: dict) -> tuple[int, int] | None:
    action = patch.get("action")
    if action == "replace_font":
        return (int(patch.get("file_idx", 0)), int(patch["path_id"]))
    if action == "tmp_global_fallback":
        default_fidx = int(patch.get("file_idx", 0))
        return (int(patch.get("font_file_idx", default_fidx)), int(patch["font_path_id"]))
    return None


def _unity_font_patches(font_map: dict, problems: list[str]) -> dict[str, list[dict]]:
    raw_by_file: dict[str, list[dict]] = {}
    for fentry in font_map.values():
        if fentry.get("install") != "unity-font" or not fentry.get("path"):
            continue
        rel = str(fentry["path"])
        action = fentry.get("action") or "replace_font"
        try:
            if action == "tmp_multi_atlas":
                patch = {
                    "action": "tmp_multi_atlas",
                    "path_id": int(fentry["path_id"]),
                }
                if fentry.get("file_idx") is not None:
                    patch["file_idx"] = int(fentry["file_idx"])
                raw_by_file.setdefault(rel, []).append(patch)
            elif action == "tmp_global_fallback":
                patch = {
                    "action": "tmp_global_fallback",
                    "settings_path_id": int(fentry["settings_path_id"]),
                    "fallback_path_id": int(fentry["fallback_path_id"]),
                    "font_path_id": int(fentry["font_path_id"]),
                    "data": fontfix.font_bytes(fentry["font_id"]),
                }
                for key in ("file_idx", "settings_file_idx", "fallback_file_idx", "font_file_idx"):
                    if fentry.get(key) is not None:
                        patch[key] = int(fentry[key])
                raw_by_file.setdefault(rel, []).append(patch)
            else:
                patch = {
                    "action": "replace_font",
                    "path_id": int(fentry["path_id"]),
                    "data": fontfix.font_bytes(fentry["font_id"]),
                }
                if fentry.get("file_idx") is not None:
                    patch["file_idx"] = int(fentry["file_idx"])
                raw_by_file.setdefault(rel, []).append(patch)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            problems.append(f"font {fentry.get('member') or rel}: {exc}")

    by_file: dict[str, list[dict]] = {}
    for rel, patches in raw_by_file.items():
        payloads_by_target: dict[tuple[int, int], list[bytes]] = {}
        has_fallback_target: set[tuple[int, int]] = set()
        for patch in patches:
            target = _unity_font_patch_target(patch)
            if target is None:
                continue
            payloads_by_target.setdefault(target, []).append(patch["data"])
            if patch.get("action") == "tmp_global_fallback":
                has_fallback_target.add(target)

        conflicting_targets: set[tuple[int, int]] = set()
        for target, payloads in payloads_by_target.items():
            if len(set(payloads)) > 1:
                conflicting_targets.add(target)
                problems.append(
                    f"font {rel}: conflicting font replacements target Font {target[1]} "
                    f"(file_idx={target[0]}) — re-scan fonts or remove the conflicting replacement"
                )

        deduped: list[dict] = []
        emitted_targets: set[tuple[int, int]] = set()
        for patch in patches:
            target = _unity_font_patch_target(patch)
            if target is None:
                deduped.append(patch)
                continue
            if target in conflicting_targets:
                continue
            if target in emitted_targets:
                continue
            if target in has_fallback_target and patch.get("action") != "tmp_global_fallback":
                continue
            emitted_targets.add(target)
            deduped.append(patch)

        if deduped:
            by_file[rel] = deduped
    return by_file


def _verify_unity_fonts(check, fpatches: list[dict], rel: str = "", tmp: Path | None = None) -> None:
    """Confirm rebuilt Unity archive contains the expected patched Font blobs / TMP flags before os.replace."""
    if not fpatches:
        return
    errors: list[str] = []
    if hasattr(check, "verify_font_patches"):
        errors = list(check.verify_font_patches(fpatches))
    elif hasattr(check, "font_inventory"):
        from ..archives.unity import verify_font_inventory
        errors = list(verify_font_inventory(check.font_inventory(), fpatches))
    if errors:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        prefix = f"{rel}: " if rel else ""
        raise RuntimeError(f"{prefix}the rebuilt font archive did not verify ({'; '.join(errors)}); the game was not touched")


def _write_pak_atomic(out: Path, pak_files: dict[str, bytes], mount: str, version: int,
                      before_replace: Callable[[str], None] | None = None) -> str:
    with staged_file(out) as tmp:
        archives.write_patch_pak(tmp, pak_files, mount, version=version)
        with archives.open_archive(tmp, "ue_pak") as check:
            for member_name, expected_data in pak_files.items():
                if check.read(member_name) != expected_data:
                    raise RuntimeError("the patch pak did not verify")
        digest = _sha1_file(tmp)
        if before_replace is not None:
            before_replace(digest)
        try:
            os.replace(tmp, out)
        except PermissionError:
            raise GameLocked(f"{out.name} is in use — is the game running?") from None
    return digest


def resolve_in_game_dir(game_dir: Path, rel: str) -> Path:
    return pathguard.resolve_contained_relative(game_dir, rel, allow_root=False, label="game path")


def _loose_path(game_dir: Path, archive_rel: str, member: str) -> Path:
    archive_path = resolve_in_game_dir(game_dir, archive_rel)
    root = Path(game_dir).resolve()
    target = pathguard.resolve_contained_relative(archive_path.parent, member, allow_root=False, label="loose path")
    if target == root or not target.is_relative_to(root):
        raise ValueError(f"loose path escapes game folder: {member!r}")
    return target


def status(p: Project) -> dict:
    game_dir = Path(p.settings.get("game_dir") or p.adapter.manifest.get("game_dir") or "")
    resolved_game_dir = game_dir.resolve()
    last = db.get_meta(p.conn, "game_export") or {}
    files = []
    for (install, rel), res in _targets(p).items():
        live = resolve_in_game_dir(game_dir, rel)
        info = {"path": rel, "install": install, "resources": [r["id"] for r in res],
                "members": [r.get("member") for r in res if r.get("member")],
                "strings": sum(r.get("strings", 0) for r in res), "exists": live.is_file()}
        if install in ("replace", "archive"):
            info["backup"] = _sibling_in_game_dir(game_dir, live, BACKUP).is_file()
        if install == "patch-pak":
            out = _patch_pak_path(game_dir, rel, p.config["target_code"])
            info["writes"] = str(out.relative_to(resolved_game_dir))
            info["installed"] = out.is_file()
        if install == "patch-iostore":
            utoc_out, ucas_out, pak_out = _patch_iostore_paths(game_dir, rel, p.config["target_code"])
            info["writes"] = str(utoc_out.relative_to(resolved_game_dir))
            info["installed"] = utoc_out.is_file() and ucas_out.is_file() and pak_out.is_file()
        if install == "loose":
            loose_paths = [_loose_path(game_dir, rel, r["member"]) for r in res]
            info["writes"] = [str(p_out.relative_to(resolved_game_dir)) for p_out in loose_paths]
            info["installed"] = all(p_out.is_file() for p_out in loose_paths)
        tracked = (*last.get("files", {}), *last.get("pending", {}))
        info["exported"] = any(k.startswith(rel) for k in tracked)
        files.append(info)
    return {"generic": True, "game_dir": str(game_dir), "game_exists": game_dir.is_dir(), "files": files,
            "engine": p.config.get("engine") or p.adapter.manifest.get("engine"), "last_export": last or None,
            "export_mode": p.settings.get("export_mode"), "export_min_gap": p.settings.get("export_min_gap"),
            "export_interval": p.settings.get("export_interval"),
            "export_min_status": p.settings.get("export_min_status", "translated"),
            "export_qa_gate": p.settings.get("export_qa_gate", "off"),
            "qa_hard_errors": hard_qa_error_counts(p)}


# ---- export ----------------------------------------------------------------------------------------
def _atomic_write(path: Path, data: bytes) -> None:
    atomic_write_bytes(
        path,
        data,
        on_permission_error=GameLocked,
        locked_msg=f"{path.name} is in use — is the game running? Export again when it is closed.",
    )


def _original_ok(live: Path, expected_sha1: str | None, last_sha1: str | None,
                 pending_sha1: str | None = None) -> bool:
    """The live file is the original (first export) or our last/pending export (later ones)."""
    if not live.is_file():
        return False
    s = _sha1_file(live)
    return s in (expected_sha1, last_sha1, pending_sha1)


def _write_resource(p: Project, r: dict, base: Path, texts: dict[str, str]) -> tuple[bytes, dict]:
    """A resource's bytes with its translations, and the strings the file format could not hold
    (uid -> what it would have stored). Those keep their original text; if the file still does not read
    back right without them, the whole resource stays in its original language."""
    return p.adapter.write_resource(r, base, texts)


def _flag_not_stored(p: Project, not_stored: dict[str, str | None]) -> None:
    """Record a ``format`` QA issue on every unit whose translation could not be stored on export."""
    if not not_stored:
        return
    uids = list(not_stored)
    with db.Tx(p.conn):
        updates: list[tuple[str, int]] = []
        for i in range(0, len(uids), 500):
            chunk = uids[i:i + 500]
            placeholders = ",".join("?" * len(chunk))
            for row in p.conn.execute(
                f"SELECT id, uid, flags FROM units WHERE uid IN ({placeholders})", chunk
            ):
                flags = json.loads(row["flags"]) if row["flags"] else []
                if any(f.get("code") == "format" for f in flags):
                    continue
                flags.append(markup.format_issue(not_stored[row["uid"]]))
                updates.append((json.dumps(flags, ensure_ascii=False), row["id"]))
        if updates:
            p.conn.executemany("UPDATE units SET flags=? WHERE id=?", updates)


def export(p: Project, fallback: str | None = None, reason: str = "manual",
           progress: Callable[[str], None] = lambda m: None,
           min_status: str | None = None, qa_gate: str | None = None) -> dict:
    game_dir = Path(p.settings.get("game_dir") or "")
    if not game_dir.is_dir():
        raise ValueError("set the game folder first")
    man = p.adapter.manifest
    base = p.adapter.manifest_path.parent
    texts, counts = collect_texts(p, fallback, min_status=min_status, qa_gate=qa_gate)
    last = db.get_meta(p.conn, "game_export") or {}
    written: dict[str, str] = dict(last.get("files") or {})
    pending: dict[str, str] = dict(last.get("pending") or {})
    current_written: list[str] = []
    problems = []
    not_stored: dict[str, str | None] = {}
    code = p.config["target_code"]
    font_map = fontfix.saved_replacements(p)
    unity_fonts = _unity_font_patches(font_map, problems)
    unity_font_sha1: dict[str, str] = {}
    for fentry in font_map.values():
        if fentry.get("install") == "unity-font" and fentry.get("path") and fentry.get("sha1"):
            unity_font_sha1.setdefault(str(fentry["path"]), str(fentry["sha1"]))
    fonts_applied = 0
    wrote_patch_pak: set[Path] = set()
    patch_pak_batches: dict[Path, dict] = {}
    patch_iostore_batches: dict[Path, dict] = {}
    started_at = last.get("at") or db.now()

    def _record_written(key: str) -> None:
        if key not in current_written:
            current_written.append(key)

    def _save_checkpoint(*, in_progress: bool) -> dict:
        state = {
            "at": started_at if in_progress else db.now(),
            "reason": reason,
            "counts": counts,
            "files": {} if in_progress else dict(written),
            "pending": {} if in_progress else dict(pending),
            "in_progress": in_progress,
            "problems": list(problems),
            "not_stored": sorted(not_stored)[:500],
            "fonts_applied": fonts_applied,
        }
        if not in_progress:
            state["status"] = export_status(current_written, problems, fonts_applied)
            state["written_files"] = list(current_written)
            state["destination"] = export_destination(current_written, str(game_dir))
        db.set_meta(p.conn, "game_export", state)
        return state

    with db.Tx(p.conn):
        db.seed_export_file_state(p.conn, written, pending)
        _save_checkpoint(in_progress=True)

    def _promote_if_live_matches(key: str, path: Path) -> None:
        if key in pending and path.is_file() and _sha1_file(path) == pending[key]:
            sha1 = pending.pop(key)
            written[key] = sha1
            db.commit_export_file(p.conn, key, sha1)

    def _checkpoint_pending(key: str, sha1: str) -> None:
        pending[key] = sha1
        db.set_export_file_pending(p.conn, key, sha1)

    def _clear_pending(key: str) -> None:
        pending.pop(key, None)
        db.clear_export_file_pending(p.conn, key)

    def _checkpoint_commit(key: str, sha1: str) -> None:
        written[key] = sha1
        pending.pop(key, None)
        _record_written(key)
        db.commit_export_file(p.conn, key, sha1)

    has_colon_rid = any(":" in r["id"] for r in man.get("resources", []))
    texts_by_res: dict[str, dict[str, str]] = {}
    if not has_colon_rid:
        for uid, text in texts.items():
            rid, sep, _ = uid.partition(":")
            if sep:
                texts_by_res.setdefault(rid, {})[uid] = text

    resolved_game_dir = game_dir.resolve()
    for (install, rel), res in _targets(p).items():
        live = resolve_in_game_dir(game_dir, rel)
        progress(f"Writing {rel}…")
        new = {}
        for r in res:
            scoped = texts if has_colon_rid else texts_by_res.get(r["id"], {})
            data, lost = _write_resource(p, r, base, scoped)
            new[r["id"]] = data
            not_stored.update(lost)
        if install in ("replace", "archive") and not live.is_file():
            problems.append(f"{rel}: not found in the game folder — is the game folder right?")
            continue
        try:
            if install == "replace":
                r = res[0]
                backup = _sibling_in_game_dir(game_dir, live, BACKUP)
                _sibling_in_game_dir(game_dir, live, ".localie-tmp")
                if not backup.is_file():
                    if not _original_ok(live, r["sha1"], None):
                        problems.append(f"{rel}: the game's file changed since the project was made (a patch?) — re-scan the game")
                        continue
                    atomic_copy(live, backup)
                elif live.is_file() and not _original_ok(live, r["sha1"], written.get(rel), pending.get(rel)):
                    problems.append(f"{rel}: changed by someone else since the last export — not overwritten")
                    continue
                target_sha1 = hashlib.sha1(new[r["id"]]).hexdigest()
                _promote_if_live_matches(rel, live)
                _checkpoint_pending(rel, target_sha1)
                try:
                    _atomic_write(live, new[r["id"]])
                except GameLocked:
                    _clear_pending(rel)
                    raise
                _checkpoint_commit(rel, target_sha1)
            elif install == "archive":
                facts = res[0].get("archive") or {}
                backup = _sibling_in_game_dir(game_dir, live, BACKUP)
                if not backup.is_file():
                    if facts.get("sha1") and not _original_ok(live, facts["sha1"], None):
                        problems.append(f"{rel}: the game's archive changed since the project was made — re-scan the game")
                        continue
                    atomic_copy(live, backup)
                elif facts.get("sha1") and live.is_file() and not _original_ok(live, facts["sha1"], written.get(rel), pending.get(rel)):
                    problems.append(f"{rel}: changed by someone else since the last export — not overwritten")
                    continue
                is_unity = res[0].get("container") == "unity"
                fpatches = unity_fonts.pop(rel, []) if is_unity else []
                with staged_file(live, suffix=".build") as tmp:
                    with archives.open_archive(backup, res[0].get("container") or None) as ar:
                        if is_unity and fpatches:
                            ar.rebuild(tmp, {r["member"]: new[r["id"]] for r in res}, font_patches=fpatches)
                        else:
                            ar.rebuild(tmp, {r["member"]: new[r["id"]] for r in res})
                    with archives.open_archive(tmp, res[0].get("container") or None) as check:
                        for r in res:
                            actual = check.read(r["member"])
                            expected = new[r["id"]]
                            if actual != expected and not (is_unity and _unity_i2_legacy_matches(actual, expected)):
                                raise RuntimeError(f"{rel}: the rebuilt archive did not verify; the game was not touched")
                        if is_unity and fpatches:
                            try:
                                _verify_unity_fonts(check, fpatches)
                            except Exception as exc:
                                raise RuntimeError(
                                    f"{rel}: patched fonts did not verify ({exc}); the game was not touched"
                                ) from None
                    target_sha1 = _sha1_file(tmp)
                    _promote_if_live_matches(rel, live)
                    _checkpoint_pending(rel, target_sha1)
                    try:
                        os.replace(tmp, live)
                    except PermissionError:
                        _clear_pending(rel)
                        raise GameLocked(f"{live.name} is in use — is the game running?") from None
                fonts_applied += len(fpatches)
                _checkpoint_commit(rel, target_sha1)
                if is_unity:
                    _unity_catalog(game_dir, rel, written,
                                   on_pending=_checkpoint_pending,
                                   on_commit=_checkpoint_commit,
                                   on_abort=_clear_pending,
                                   on_promote=_promote_if_live_matches)
            elif install == "patch-pak":
                facts = res[0].get("archive") or {}
                out = _patch_pak_path(game_dir, rel, code)
                out_rel = str(out.relative_to(resolved_game_dir)).replace("\\", "/")
                mount = facts.get("mount", "../../../")
                pak_version = min(int(facts.get("pak_version") or 8), 9)
                batch = patch_pak_batches.get(out)
                if batch is None:
                    batch = {
                        "out": out,
                        "out_rel": out_rel,
                        "mount": mount,
                        "mount_src": rel,
                        "version": pak_version,
                        "files": {},
                        "sources": {},
                        "rels": [],
                        "conflict": False,
                    }
                    patch_pak_batches[out] = batch
                else:
                    if batch["mount"] != mount:
                        problems.append(
                            f"{out_rel}: conflicting mount points ({batch['mount']!r} from {batch['mount_src']} "
                            f"vs {mount!r} from {rel})"
                        )
                        batch["conflict"] = True
                    batch["version"] = max(batch["version"], pak_version)
                batch["rels"].append(rel)
                for r in res:
                    member = archives.base.norm(r["member"])
                    data = new[r["id"]]
                    if member in batch["files"]:
                        if batch["files"][member] != data:
                            problems.append(
                                f"{out_rel}: conflicting payload for {member} from {batch['sources'][member]} and {rel}"
                            )
                            batch["conflict"] = True
                    else:
                        batch["files"][member] = data
                        batch["sources"][member] = rel
            elif install == "patch-iostore":
                facts = res[0].get("archive") or {}
                utoc_out, ucas_out, pak_out = _patch_iostore_paths(game_dir, rel, code)
                utoc_rel = str(utoc_out.relative_to(resolved_game_dir)).replace("\\", "/")
                mount = facts.get("mount", "../../../")
                toc_version = facts.get("toc_version", "PerfectHashWithOverflow")
                batch = patch_iostore_batches.get(utoc_out)
                if batch is None:
                    batch = {
                        "utoc_out": utoc_out,
                        "ucas_out": ucas_out,
                        "pak_out": pak_out,
                        "utoc_rel": utoc_rel,
                        "mount": mount,
                        "mount_src": rel,
                        "toc_version": toc_version,
                        "toc_version_src": rel,
                        "chunks": {},
                        "sources": {},
                        "rels": [],
                        "conflict": False,
                    }
                    patch_iostore_batches[utoc_out] = batch
                else:
                    if batch["mount"] != mount:
                        problems.append(
                            f"{utoc_rel}: conflicting mount points ({batch['mount']!r} from {batch['mount_src']} "
                            f"vs {mount!r} from {rel})"
                        )
                        batch["conflict"] = True
                    if batch["toc_version"] != toc_version:
                        problems.append(
                            f"{utoc_rel}: conflicting toc_version ({batch['toc_version']!r} from "
                            f"{batch['toc_version_src']} vs {toc_version!r} from {rel})"
                        )
                        batch["conflict"] = True
                batch["rels"].append(rel)
                missing_cid = [r for r in res if not (r.get("options") or {}).get("chunk_id")]
                live_cids: dict[str, str] = {}
                if missing_cid and live.is_file():
                    with archives.open_archive(live, "ue_iostore", game_dir=game_dir) as ar:
                        for r in missing_cid:
                            live_cids[r["id"]] = ar.chunk_id_hex(r["member"])
                for r in res:
                    cid = (r.get("options") or {}).get("chunk_id") or live_cids.get(r["id"])
                    if not cid:
                        raise RuntimeError(f"{r['member']}: missing IoStore chunk_id")
                    cid_key = cid.lower()
                    data = new[r["id"]]
                    if cid_key in batch["chunks"]:
                        if batch["chunks"][cid_key][1] != data:
                            problems.append(
                                f"{utoc_rel}: conflicting payload for chunk {cid_key} ({r['member']}) "
                                f"from {batch['sources'][cid_key]} and {rel}"
                            )
                            batch["conflict"] = True
                    else:
                        batch["chunks"][cid_key] = (r["member"], data)
                        batch["sources"][cid_key] = rel
            elif install == "loose":
                resolved_game_dir = game_dir.resolve()
                for r in res:
                    out = _loose_path(game_dir, rel, r["member"])
                    key = str(out.relative_to(resolved_game_dir)).replace("\\", "/")
                    if out.is_file():
                        owned = {s for s in (written.get(key), pending.get(key)) if s}
                        if _sha1_file(out) not in owned:
                            problems.append(f"{key}: a file Localie did not write is already there — not overwritten")
                            continue
                    target_sha1 = hashlib.sha1(new[r["id"]]).hexdigest()
                    _promote_if_live_matches(key, out)
                    _checkpoint_pending(key, target_sha1)
                    try:
                        _atomic_write(out, new[r["id"]])
                    except GameLocked:
                        _clear_pending(key)
                        raise
                    _checkpoint_commit(key, target_sha1)
            else:
                problems.append(f"{rel}: unknown install method {install}")
        except GameLocked:
            raise
    for out, batch in patch_pak_batches.items():
        if batch["conflict"]:
            continue
        pak_key = batch["out_rel"]
        pak_files = dict(batch["files"])
        extra_fonts, n_fonts = _patch_pak_fonts(font_map, batch["rels"][0], problems)
        pak_files.update(extra_fonts)
        fonts_applied += n_fonts
        _promote_if_live_matches(pak_key, out)
        try:
            digest = _write_pak_atomic(
                out,
                pak_files,
                batch["mount"],
                batch["version"],
                before_replace=lambda sha1, k=pak_key: _checkpoint_pending(k, sha1),
            )
        except GameLocked:
            _clear_pending(pak_key)
            raise
        wrote_patch_pak.add(out)
        _checkpoint_commit(pak_key, digest)
    for utoc_out, batch in patch_iostore_batches.items():
        if batch["conflict"]:
            continue
        ucas_out = batch["ucas_out"]
        pak_out = batch["pak_out"]
        utoc_key = batch["utoc_rel"]
        ucas_key = str(ucas_out.relative_to(resolved_game_dir)).replace("\\", "/")
        utoc_out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=utoc_out.parent, prefix=".localie-iostore-") as stage_dir:
            stage_utoc = Path(stage_dir) / utoc_out.name
            stage_ucas = Path(stage_dir) / ucas_out.name
            try:
                archives.write_patch_iostore(
                    stage_utoc,
                    batch["chunks"],
                    mount=batch["mount"],
                    toc_version=batch["toc_version"],
                )
            except PermissionError:
                raise GameLocked(f"{utoc_out.name} is in use — is the game running?") from None
            with archives.open_archive(stage_utoc, "ue_iostore", game_dir=game_dir) as check:
                for member, expected in batch["chunks"].values():
                    if check.read(member) != expected:
                        raise RuntimeError("the IoStore patch container did not verify")
            ucas_sha1 = _sha1_file(stage_ucas)
            utoc_sha1 = _sha1_file(stage_utoc)
            _promote_if_live_matches(ucas_key, ucas_out)
            _promote_if_live_matches(utoc_key, utoc_out)
            with db.Tx(p.conn):
                _checkpoint_pending(ucas_key, ucas_sha1)
                _checkpoint_pending(utoc_key, utoc_sha1)
            try:
                archives.replace_iostore_pair(stage_ucas, stage_utoc, ucas_out, utoc_out)
            except PermissionError:
                with db.Tx(p.conn):
                    _clear_pending(ucas_key)
                    _clear_pending(utoc_key)
                raise GameLocked(f"{utoc_out.name} is in use — is the game running?") from None
            except (GameLocked, OSError):
                with db.Tx(p.conn):
                    _clear_pending(ucas_key)
                    _clear_pending(utoc_key)
                raise
            with db.Tx(p.conn):
                _checkpoint_commit(ucas_key, ucas_sha1)
                _checkpoint_commit(utoc_key, utoc_sha1)
        if pak_out not in wrote_patch_pak and pak_out not in patch_pak_batches:
            pak_key = str(pak_out.relative_to(resolved_game_dir)).replace("\\", "/")
            extra_fonts, n_fonts = _patch_pak_fonts(font_map, batch["rels"][0], problems)
            fonts_applied += n_fonts
            _promote_if_live_matches(pak_key, pak_out)
            try:
                digest = _write_pak_atomic(
                    pak_out,
                    extra_fonts,
                    batch["mount"],
                    8,
                    before_replace=lambda sha1, k=pak_key: _checkpoint_pending(k, sha1),
                )
            except GameLocked:
                _clear_pending(pak_key)
                raise
            wrote_patch_pak.add(pak_out)
            _checkpoint_commit(pak_key, digest)
    resolved_game_dir = game_dir.resolve()
    for frel, fpatches in unity_fonts.items():
        flive = resolve_in_game_dir(game_dir, frel)
        frel_norm = str(flive.relative_to(resolved_game_dir)).replace("\\", "/")
        fbackup = resolve_in_game_dir(game_dir, frel_norm + BACKUP)
        if not flive.is_file():
            problems.append(f"{frel}: not found in the game folder — is the game folder right?")
            continue
        expected_sha1 = unity_font_sha1.get(frel)
        if not fbackup.is_file():
            if expected_sha1 and not _original_ok(flive, expected_sha1, None):
                problems.append(f"{frel}: the game's archive changed since the project was made — re-scan the game")
                continue
            atomic_copy(flive, fbackup)
        else:
            orig_sha1 = expected_sha1 or _sha1_file(fbackup)
            if flive.is_file() and not _original_ok(flive, orig_sha1, written.get(frel), pending.get(frel)):
                problems.append(f"{frel}: changed by someone else since the last export — not overwritten")
                continue
        progress(f"Patching fonts in {frel}…")
        try:
            with staged_file(flive, suffix=".build") as ftmp:
                with archives.open_archive(fbackup, "unity") as ar:
                    ar.rebuild(ftmp, {}, font_patches=fpatches)
                with archives.open_archive(ftmp, "unity") as check:
                    _verify_unity_fonts(check, fpatches)
                target_sha1 = _sha1_file(ftmp)
                _promote_if_live_matches(frel, flive)
                _checkpoint_pending(frel, target_sha1)
                try:
                    os.replace(ftmp, flive)
                except PermissionError:
                    _clear_pending(frel)
                    raise GameLocked(f"{flive.name} is in use — is the game running?") from None
            fonts_applied += len(fpatches)
            _checkpoint_commit(frel, target_sha1)
            _unity_catalog(game_dir, frel, written,
                           on_pending=_checkpoint_pending,
                           on_commit=_checkpoint_commit,
                           on_abort=_clear_pending,
                           on_promote=_promote_if_live_matches)
        except GameLocked:
            raise
        except Exception as exc:
            if frel in pending:
                _clear_pending(frel)
            problems.append(f"font {frel}: {exc}")
    for fentry in font_map.values():
        if fentry.get("install") == "replace" and fentry.get("path"):
            frel = fentry["path"]
            flive = resolve_in_game_dir(game_dir, frel)
            frel_norm = str(flive.relative_to(resolved_game_dir)).replace("\\", "/")
            fbackup = resolve_in_game_dir(game_dir, frel_norm + BACKUP)
            if not flive.is_file():
                problems.append(f"font {frel}: not found in the game folder — is the game folder right?")
                continue
            try:
                fdata = fontfix.font_bytes(fentry["font_id"])
            except (KeyError, OSError) as exc:
                problems.append(f"font {frel}: {exc}")
                continue
            expected_sha1 = fentry.get("sha1")
            if not fbackup.is_file():
                if expected_sha1 and not _original_ok(flive, expected_sha1, None):
                    problems.append(f"{frel}: the game's file changed since the project was made (a patch?) — re-scan the game")
                    continue
                atomic_copy(flive, fbackup)
            else:
                orig_sha1 = expected_sha1 or _sha1_file(fbackup)
                if flive.is_file() and not _original_ok(flive, orig_sha1, written.get(frel), pending.get(frel)):
                    problems.append(f"{frel}: changed by someone else since the last export — not overwritten")
                    continue
            target_sha1 = hashlib.sha1(fdata).hexdigest()
            _promote_if_live_matches(frel, flive)
            _checkpoint_pending(frel, target_sha1)
            try:
                _atomic_write(flive, fdata)
            except GameLocked:
                _clear_pending(frel)
                raise
            fonts_applied += 1
            _checkpoint_commit(frel, target_sha1)
    if not_stored:
        problems.append(f"{len(not_stored)} strings could not be stored as written in the game's file format; "
                        f"they were left in the original language (see Quality checks: “{FORMAT_LABEL}”)")
        _flag_not_stored(p, not_stored)
    info = _save_checkpoint(in_progress=False)
    db.set_meta(p.conn, "last_export", {"at": info["at"], "counts": counts, "reason": reason, "status": info["status"]})
    return info


def _unity_i2_legacy_matches(actual: bytes, expected: bytes) -> bool:
    """Allow legacy I2 ``.unitytext`` manifests (created before ``ti``/``li``/``index``/``raw_code``
    fields were added) to verify cleanly against a rebuilt archive whose ``UnityAssets._doc()`` now
    emits those coordinate fields."""
    if not expected.startswith(b'{"unity":1,') or not actual.startswith(b'{"unity":1,'):
        return False
    try:
        exp_doc = json.loads(expected)
        act_doc = json.loads(actual)
    except Exception:
        return False
    if not isinstance(exp_doc, dict) or not isinstance(act_doc, dict):
        return False
    if exp_doc.get("unity") != 1 or exp_doc.get("type") != "i2" or act_doc.get("type") != "i2":
        return False
    exp_rows = exp_doc.get("rows")
    act_rows = act_doc.get("rows")
    if not isinstance(exp_rows, list) or not isinstance(act_rows, list):
        return False
    # Only activate for legacy expected documents that lack the new coordinate/slot metadata
    if any(isinstance(r, dict) and ("ti" in r or "li" in r) for r in exp_rows):
        return False
    exp_langs = exp_doc.get("languages")
    if isinstance(exp_langs, list) and any(
        isinstance(l, dict) and ("index" in l or "raw_code" in l) for l in exp_langs
    ):
        return False
    stripped = dict(act_doc)
    if isinstance(act_doc.get("languages"), list):
        stripped["languages"] = [
            {k: v for k, v in l.items() if k not in ("index", "raw_code")} if isinstance(l, dict) else l
            for l in act_doc["languages"]
        ]
    stripped["rows"] = [
        {k: v for k, v in r.items() if k not in ("ti", "li")} if isinstance(r, dict) else r
        for r in act_rows
    ]
    return stripped == exp_doc


def _unity_catalog(
    game_dir: Path,
    rel: str,
    written: dict,
    on_pending: Callable[[str, str], None] | None = None,
    on_commit: Callable[[str, str], None] | None = None,
    on_abort: Callable[[str], None] | None = None,
    on_promote: Callable[[str, Path], None] | None = None,
) -> None:
    """A rebuilt Addressables bundle no longer matches the checksum in catalog.json: switch the check off
    there (the catalog's original is kept once, like every file Localie replaces)."""
    from ..archives import unity
    catalog = unity.catalog_for(game_dir, rel)
    if catalog is None:
        return
    data = catalog.read_bytes()
    patched, n = unity.patch_catalog_crc(data)
    if n:
        resolved_game_dir = game_dir.resolve()
        key = str(catalog.relative_to(resolved_game_dir)).replace("\\", "/")
        backup = resolve_in_game_dir(game_dir, key + BACKUP)
        if not backup.is_file():
            atomic_copy(catalog, backup)
        target_sha1 = hashlib.sha1(patched).hexdigest()
        if on_promote is not None:
            on_promote(key, catalog)
        if on_pending is not None:
            on_pending(key, target_sha1)
        try:
            _atomic_write(catalog, patched)
        except GameLocked:
            if on_abort is not None:
                on_abort(key)
            raise
        if on_commit is not None:
            on_commit(key, target_sha1)
        else:
            written[key] = target_sha1


def restore(p: Project) -> dict:
    """Put the originals back: backups are copied over, files Localie added are deleted."""
    game_dir = Path(p.settings.get("game_dir") or "")
    last = db.get_meta(p.conn, "game_export") or {}
    files: dict[str, str] = dict(last.get("files") or {})
    pending: dict[str, str] = dict(last.get("pending") or {})
    done, kept = [], []
    done_set: set[str] = set()

    def _persist_progress(key: str) -> None:
        files.pop(key, None)
        pending.pop(key, None)
        db.delete_export_file(p.conn, key)
        if last:
            updated = dict(last)
            updated["files"] = dict(files)
            updated["pending"] = dict(pending)
            db.set_meta(p.conn, "game_export", updated)

    resolved_game_dir = game_dir.resolve()
    for key in list(dict.fromkeys([*files, *pending])):  # Addressables catalogs, loose replaced fonts, and font-only Unity assets
        target = resolve_in_game_dir(game_dir, key)
        key_norm = str(target.relative_to(resolved_game_dir)).replace("\\", "/")
        backup = resolve_in_game_dir(game_dir, key_norm + BACKUP)
        if backup.is_file():
            atomic_copy(backup, target, f"{target.name} is in use — close the game first.")
            done.append(key)
            done_set.add(key)
            _persist_progress(key)
    for (install, rel), res in _targets(p).items():
        live = resolve_in_game_dir(game_dir, rel)
        try:
            if install in ("replace", "archive"):
                if rel in done_set:
                    continue
                backup = _sibling_in_game_dir(game_dir, live, BACKUP)
                if backup.is_file():
                    atomic_copy(backup, live, f"{live.name} is in use — close the game first.")
                    done.append(rel)
                    done_set.add(rel)
                    _persist_progress(rel)
            elif install == "patch-pak":
                out = _patch_pak_path(game_dir, rel, p.config["target_code"])
                key = str(out.relative_to(resolved_game_dir)).replace("\\", "/")
                if out.is_file():
                    out.unlink()
                    done.append(str(out.relative_to(resolved_game_dir)))
                    _persist_progress(key)
            elif install == "patch-iostore":
                for p_out in _patch_iostore_paths(game_dir, rel, p.config["target_code"]):
                    key = str(p_out.relative_to(resolved_game_dir)).replace("\\", "/")
                    if p_out.is_file():
                        p_out.unlink()
                        done.append(str(p_out.relative_to(resolved_game_dir)))
                        _persist_progress(key)
                    for snap in p_out.parent.glob(f".{p_out.name}.*.prev"):
                        if not snap.is_symlink():
                            snap.unlink(missing_ok=True)
                    _sibling_in_game_dir(game_dir, p_out, ".localie-prev").unlink(missing_ok=True)
            elif install == "loose":
                for r in res:
                    out = _loose_path(game_dir, rel, r["member"])
                    key = str(out.relative_to(resolved_game_dir)).replace("\\", "/")
                    if out.is_file():
                        known = {s for s in (files.get(key), pending.get(key)) if s}
                        if _sha1_file(out) in known:
                            out.unlink()
                            done.append(key)
                            _persist_progress(key)
                        else:
                            kept.append(key)
        except PermissionError:
            raise GameLocked(f"{rel} is in use — close the game first.") from None
    db.clear_export_file_state(p.conn)
    db.set_meta(p.conn, "game_export", None)
    db.set_meta(p.conn, "last_export", None)
    return {"restored": done, "kept": kept}


def refresh(
    p: Project,
    progress: Callable[[str], None] = lambda m: None,
    *,
    dry_run: bool = False,
    keep_uids: list[str] | set[str] | tuple[str, ...] | None = None,
    keep_all: bool = False,
    exclude_uids: list[str] | set[str] | tuple[str, ...] | None = None,
    keep_approvals: bool = False,
    diff_offset: int = 0,
    diff_limit: int = 200,
) -> dict:
    """After a game patch: read every resource's original again from the game and re-import.
    Our own exports are recognised (the original is then taken from the backup); a file the game
    replaced becomes the new original (and the new backup).

    When ``dry_run`` is True, reads updated files in memory without overwriting backups, cached
    originals, ``manifest.json``, or database rows."""
    with _acquire_lock(p, blocking=False, action="rescan"):
        return _refresh_locked(
            p, progress=progress, dry_run=dry_run, keep_uids=keep_uids,
            keep_all=keep_all, exclude_uids=exclude_uids,
            keep_approvals=keep_approvals, diff_offset=diff_offset, diff_limit=diff_limit,
        )


class _Undo:
    """Files that are about to be replaced; when the block fails, every one gets its old content back."""

    def __init__(self) -> None:
        self.files: list[tuple[Path, Path | None]] = []

    def remember(self, path: Path) -> None:
        self.files.append((path, snapshot_file(path) if path.is_file() else None))

    def __enter__(self) -> "_Undo":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        for path, snap in reversed(self.files):
            try:
                if exc_type is None:
                    if snap is not None:
                        snap.unlink(missing_ok=True)
                elif snap is not None:
                    replace_file(snap, path)
                else:
                    path.unlink(missing_ok=True)
            except OSError:
                pass


def _write_manifest(path: Path, manifest: dict) -> None:
    atomic_write_text(path, json.dumps(manifest, indent=1, ensure_ascii=False))


def _write_original_atomic(dst: Path, data: bytes) -> None:
    """Write ``data`` to ``dst`` via temp file + atomic replace so hardlinked siblings are never mutated in place."""
    atomic_write_bytes(dst, data)


def _link_or_write_original_atomic(src_file: Path | None, dst: Path, data: bytes) -> None:
    """Atomically replace ``dst`` with a hardlink to ``src_file`` when supported, else write ``data``."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src_file is not None and src_file.is_file():
        tmp = dst.parent / f".orig-link-{os.getpid()}-{hashlib.sha1(str(dst).encode()).hexdigest()[:8]}"
        tmp.unlink(missing_ok=True)
        try:
            os.link(src_file, tmp)
            os.replace(tmp, dst)
            return
        except (OSError, NotImplementedError, AttributeError):
            tmp.unlink(missing_ok=True)
    _write_original_atomic(dst, data)


def _collect_export_hashes(projects: Iterable[Project]) -> tuple[dict[str, set[str]], bool]:
    """Aggregate ``game_export`` ``files``/``pending`` SHA-1 hashes and ``in_progress`` flags."""
    known_ours_by_path: dict[str, set[str]] = {}
    any_in_progress = False
    for proj in projects:
        last_meta = db.get_meta(proj.conn, "game_export") or {}
        if last_meta.get("in_progress"):
            any_in_progress = True
        for mapping in (last_meta.get("files") or {}, last_meta.get("pending") or {}):
            for rel_path, sha in mapping.items():
                if sha:
                    known_ours_by_path.setdefault(rel_path, set()).add(sha)
    return known_ours_by_path, any_in_progress


def _collect_game_dir_export_hashes(p: Project, game_dir: Path) -> tuple[dict[str, set[str]], bool, bool]:
    """Aggregate export hashes across ``p`` and all sibling projects sharing normalized ``game_dir``.

    Returns ``(known_ours_by_path, any_in_progress, unreadable_siblings)``. If a sibling sharing
    ``game_dir`` cannot be opened or its database cannot be inspected, ``unreadable_siblings`` is
    set to ``True`` so callers treat unrecognized live files conservatively.
    """
    known_ours_by_path, any_in_progress = _collect_export_hashes([p])
    unreadable_siblings = False
    norm_dir = normalize_game_dir(game_dir)
    if not norm_dir or not project_mod.PROJECTS_DIR.is_dir():
        return known_ours_by_path, any_in_progress, unreadable_siblings
    try:
        self_folder = p.folder.resolve()
    except OSError:
        self_folder = p.folder
    for d in sorted(project_mod.PROJECTS_DIR.iterdir()):
        if not d.is_dir() or not (d / "project.json").is_file():
            continue
        try:
            if d.resolve() == self_folder:
                continue
        except OSError:
            if d == self_folder:
                continue
        try:
            _, cfg = project_mod.read_project_config(d)
        except Exception:
            continue
        if not isinstance(cfg, dict):
            continue
        sib_settings = cfg.get("settings") if isinstance(cfg.get("settings"), dict) else {}
        sib_dir = normalize_game_dir(sib_settings.get("game_dir") or cfg.get("game_dir") or "")
        if sib_dir != norm_dir:
            continue
        sib: Project | None = None
        try:
            sib = Project(d)
            sib_known, sib_in_progress = _collect_export_hashes([sib])
            if sib_in_progress:
                any_in_progress = True
            for rel_path, shas in sib_known.items():
                known_ours_by_path.setdefault(rel_path, set()).update(shas)
        except Exception:
            unreadable_siblings = True
        finally:
            if sib is not None:
                sib.close()
    return known_ours_by_path, any_in_progress, unreadable_siblings


def _refresh_locked(
    p: Project,
    progress: Callable[[str], None] = lambda m: None,
    *,
    dry_run: bool = False,
    keep_uids: list[str] | set[str] | tuple[str, ...] | None = None,
    keep_all: bool = False,
    exclude_uids: list[str] | set[str] | tuple[str, ...] | None = None,
    keep_approvals: bool = False,
    diff_offset: int = 0,
    diff_limit: int = 200,
) -> dict:
    game_dir = Path(p.settings.get("game_dir") or "")
    if not game_dir.is_dir():
        raise ValueError("set the game folder first")
    old_man = p.adapter.manifest
    staged_man = copy.deepcopy(old_man)
    base = p.adapter.manifest_path.parent
    last_meta = db.get_meta(p.conn, "game_export") or {}
    last_files = dict(last_meta.get("files") or {})
    last_pending = dict(last_meta.get("pending") or {})
    known_ours_by_path, any_in_progress, unreadable_siblings = _collect_game_dir_export_hashes(p, game_dir)
    meta_dirty = False
    backup_decisions: dict[str, tuple[Path, bool]] = {}
    live_archive_facts: dict[str, dict] = {}
    changed: list[str] = []
    overrides: dict[str, bytes] = {}
    backup_updates: dict[Path, Path] = {}        # backup -> the game's new original
    original_updates: list[tuple[Path, bytes]] = []

    # Phase 1: read and hash every resource; backups, cached originals and the manifest stay as they are.
    for r in staged_man["resources"]:
        rel = r["path"]
        live = resolve_in_game_dir(game_dir, rel)
        orig_path = pathguard.resolve_contained_relative(base, r.get("original"), label="manifest original")
        source = live
        backup_replaced = False
        if r.get("install") in ("replace", "archive"):
            if rel in backup_decisions:
                source, backup_replaced = backup_decisions[rel]
            else:
                backup = _sibling_in_game_dir(game_dir, live, BACKUP)
                if backup.is_file() and live.is_file():
                    live_sha1 = _sha1_file(live)
                    known_ours = known_ours_by_path.get(rel, set())
                    orig_sha1 = (r.get("archive") or {}).get("sha1") if r.get("install") == "archive" else r.get("sha1")
                    if live_sha1 in known_ours:
                        source = backup                      # the game still has our export
                    elif any_in_progress or unreadable_siblings:
                        if live_sha1 == orig_sha1:
                            if not dry_run:
                                backup_updates[backup] = live    # live matches recorded original; non-destructive
                        else:
                            source = backup                  # incomplete export or unreadable sibling: keep backup
                    else:
                        if not dry_run:
                            backup_updates[backup] = live        # the game put a new original in place
                            backup_replaced = True
                            if rel in last_files or rel in last_pending:
                                last_files.pop(rel, None)
                                last_pending.pop(rel, None)
                                meta_dirty = True
                backup_decisions[rel] = (source, backup_replaced)
        progress(f"Reading {r.get('member') or rel}…")
        container = r.get("container") or None
        if r.get("member"):
            open_kw = {"game_dir": game_dir} if container in ("ue_pak", "ue_iostore") else {}
            with archives.open_archive(source, container, **open_kw) as ar:
                data = ar.read(r["member"])
                if not dry_run and container == "ue_iostore" and source == live:
                    new_cid = ar.chunk_id_hex(r["member"])
                    if new_cid:
                        r.setdefault("options", {})["chunk_id"] = new_cid
        else:
            data = source.read_bytes()
        digest = hashlib.sha1(data).hexdigest()
        if digest != r["sha1"]:
            if dry_run:
                overrides[r["id"]] = data
            else:
                original_updates.append((orig_path, data))
                r["sha1"] = digest
            changed.append(r.get("member") or rel)
        if not dry_run and r.get("member") and source == live:
            if rel not in live_archive_facts:
                live_archive_facts[rel] = generic._archive_facts(game_dir, {**r, "path": rel})
            facts = live_archive_facts[rel]
            if backup_replaced or r.get("archive") != facts:
                r["archive"] = dict(facts)
    if dry_run:
        if changed:
            entries = p.adapter.extract(p.adapter.manifest_path, overrides=overrides)
            imp = p.import_source(
                progress=progress,
                dry_run=True,
                entries_override=entries,
                diff_offset=diff_offset,
                diff_limit=diff_limit,
            )
            imp["changed_files"] = list(changed)
        else:
            limit = max(1, min(int(diff_limit or 200), 500))
            imp = {
                "dry_run": True,
                "total": 0,
                "added": 0,
                "changed": 0,
                "obsolete": 0,
                "reclassified": 0,
                "changed_files": [],
                "diffs": [],
                "diff_offset": max(0, int(diff_offset or 0)),
                "diff_limit": limit,
                "diff_total": 0,
                "has_more_diffs": False,
                "qa_error_count": 0,
                "qa_error_uids": [],
            }
        return {
            "dry_run": True,
            "changed": changed,
            "changed_files": changed,
            "import": imp,
            "added": imp["added"],
            "obsolete": imp["obsolete"],
            "diffs": imp["diffs"],
            "diff_offset": imp["diff_offset"],
            "diff_limit": imp["diff_limit"],
            "diff_total": imp["diff_total"],
            "has_more_diffs": imp["has_more_diffs"],
            "qa_error_count": imp.get("qa_error_count", 0),
            "qa_error_uids": imp.get("qa_error_uids", []),
        }

    # Phase 2: replace the backups, the cached originals, the manifest and the strings; all or nothing.
    old_man = p.adapter.manifest
    forgets = bool(meta_dirty and last_meta)
    result = {"changed": changed, "changed_files": changed}
    try:
        with _Undo() as undo:
            for backup_path, live_path in backup_updates.items():
                undo.remember(backup_path)
                atomic_copy(live_path, backup_path)
            for orig_path, data in original_updates:
                undo.remember(orig_path)
                atomic_write_bytes(orig_path, data)
            undo.remember(p.adapter.manifest_path)
            _write_manifest(p.adapter.manifest_path, staged_man)
            p.adapter.manifest = staged_man
            if forgets:
                updated_meta = dict(last_meta)
                updated_meta["files"] = last_files
                if "pending" in updated_meta or last_pending:
                    updated_meta["pending"] = last_pending
                db.set_meta(p.conn, "game_export", updated_meta)
            if changed:
                result["import"] = p.import_source(
                    progress=progress,
                    keep_uids=keep_uids,
                    keep_all=keep_all,
                    exclude_uids=exclude_uids,
                    keep_approvals=keep_approvals,
                )
    except BaseException:
        p.adapter.manifest = old_man
        if forgets:
            db.set_meta(p.conn, "game_export", last_meta)
        raise
    return result


def _merge_group_dry_run_diffs(
    per_project_diffs: list[tuple[Project, dict]],
    *,
    diff_offset: int,
    diff_limit: int,
    active_slug: str | None = None,
) -> dict:
    """Merge per-sibling dry-run import results into a single paginated diff preview."""
    offset = max(0, int(diff_offset or 0))
    limit = max(1, min(int(diff_limit or 200), 500))

    qa_error_uids: list[str] = []
    qa_error_uid_set: set[str] = set()
    qa_issues_by_uid: dict[str, list[dict]] = {}
    qa_langs_by_uid: dict[str, list[str]] = {}
    fallback_targets: dict[str, tuple[str, str]] = {}

    for p, imp in per_project_diffs:
        lang_label = p.config.get("target_lang") or p.config.get("target_code") or p.slug
        for uid in imp.get("qa_error_uids") or []:
            if uid not in qa_error_uid_set:
                qa_error_uid_set.add(uid)
                qa_error_uids.append(uid)
            langs_list = qa_langs_by_uid.setdefault(uid, [])
            if lang_label not in langs_list:
                langs_list.append(lang_label)
        for d in imp.get("diffs") or []:
            uid = d["uid"]
            if d.get("has_qa_error") and uid not in qa_issues_by_uid:
                qa_issues_by_uid[uid] = list(d.get("qa_issues") or [])
            if d.get("target") and uid not in fallback_targets:
                fallback_targets[uid] = (d["target"], d.get("status") or "new")

    # Pick the best sibling for the primary diff rows (prefer active_slug if it has diffs, else max diff_total).
    primary: tuple[Project, dict] | None = None
    if active_slug:
        for pair in per_project_diffs:
            if pair[0].slug == active_slug and (pair[1].get("diff_total") or 0) > 0:
                primary = pair
                break
    if primary is None:
        for pair in per_project_diffs:
            if primary is None or (pair[1].get("diff_total") or 0) > (primary[1].get("diff_total") or 0):
                primary = pair

    if primary is None:
        return {
            "diffs": [],
            "diff_offset": offset,
            "diff_limit": limit,
            "diff_total": 0,
            "has_more_diffs": False,
            "qa_error_count": len(qa_error_uids),
            "qa_error_uids": qa_error_uids,
            "preview_lang": "",
        }

    primary_proj, primary_imp = primary
    merged_diffs: list[dict] = []
    for d in primary_imp.get("diffs") or []:
        row = dict(d)
        uid = row["uid"]
        if uid in qa_error_uid_set:
            row["has_qa_error"] = True
            if not row.get("qa_issues") and uid in qa_issues_by_uid:
                row["qa_issues"] = qa_issues_by_uid[uid]
            if uid in qa_langs_by_uid:
                row["qa_languages"] = list(qa_langs_by_uid[uid])
        if not row.get("target") and uid in fallback_targets:
            row["target"], row["status"] = fallback_targets[uid]
        merged_diffs.append(row)

    diff_total = int(primary_imp.get("diff_total") or 0)
    return {
        "diffs": merged_diffs,
        "diff_offset": int(primary_imp.get("diff_offset", offset)),
        "diff_limit": int(primary_imp.get("diff_limit", limit)),
        "diff_total": diff_total,
        "has_more_diffs": bool(primary_imp.get("has_more_diffs", (offset + limit) < diff_total)),
        "qa_error_count": len(qa_error_uids),
        "qa_error_uids": qa_error_uids,
        "preview_lang": primary_proj.config.get("target_lang") or primary_proj.config.get("target_code") or "",
    }


def refresh_group(
    projects: list[Project],
    progress: Callable[[str], None] = lambda m: None,
    *,
    dry_run: bool = False,
    diff_offset: int = 0,
    diff_limit: int = 200,
    active_slug: str | None = None,
    keep_uids: list[str] | set[str] | tuple[str, ...] | None = None,
    keep_all: bool = False,
    exclude_uids: list[str] | set[str] | tuple[str, ...] | None = None,
    keep_approvals: bool = False,
    unreadable_siblings: bool = False,
) -> dict:
    """Sync a game patch across all healthy sibling generic projects by reading ``game_dir`` once.

    Reads every resource's current bytes from ``game_dir`` in a single pass. When ``dry_run`` is
    True, performs the single-pass read without mutating backups, cached originals, manifests,
    export metadata, or databases and returns paginated source diffs. Otherwise updates changed
    ``source/originals/`` atomically (hardlinking from the leader when possible so hardlinked
    inodes are never mutated in place) and runs ``import_source()`` on each sibling.
    """
    if not projects:
        raise ValueError("no projects in game group")

    leader = next((p for p in projects if Path(p.settings.get("game_dir") or "").is_dir()), projects[0])
    game_dir = Path(leader.settings.get("game_dir") or "")
    if not game_dir.is_dir():
        raise ValueError("set the game folder first")

    group_id = leader.game_group

    # Backups and the game folder are shared: acquire each unique lock key once in sorted order.
    by_lock_key: dict[str, Project] = {}
    for p in projects:
        by_lock_key.setdefault(_lock_key(p), p)
    with contextlib.ExitStack() as locks:
        for key in sorted(by_lock_key):
            locks.enter_context(_acquire_lock(by_lock_key[key], blocking=False, action="rescan"))
        return _refresh_group_locked(
            projects,
            game_dir,
            group_id,
            progress,
            dry_run=dry_run,
            diff_offset=diff_offset,
            diff_limit=diff_limit,
            active_slug=active_slug,
            keep_uids=keep_uids,
            keep_all=keep_all,
            exclude_uids=exclude_uids,
            keep_approvals=keep_approvals,
            unreadable_siblings=unreadable_siblings,
        )


def _forget_exports(p: Project, paths: set[str]) -> None:
    """The game replaced these files: the hashes of what was exported there no longer say anything."""
    meta = db.get_meta(p.conn, "game_export") or {}
    if not any(rel in (meta.get(k) or {}) for k in ("files", "pending") for rel in paths):
        return
    meta = dict(meta)
    for k in ("files", "pending"):
        if meta.get(k):
            meta[k] = {rel: sha for rel, sha in meta[k].items() if rel not in paths}
    db.set_meta(p.conn, "game_export", meta)


def _is_job_cancelled(exc: BaseException) -> bool:
    return type(exc).__name__ == "Cancelled" and type(exc).__module__.endswith("jobs")


def _refresh_group_locked(
    projects: list[Project],
    game_dir: Path,
    group_id: str,
    progress: Callable[[str], None],
    *,
    dry_run: bool = False,
    diff_offset: int = 0,
    diff_limit: int = 200,
    active_slug: str | None = None,
    keep_uids: list[str] | set[str] | tuple[str, ...] | None,
    keep_all: bool,
    exclude_uids: list[str] | set[str] | tuple[str, ...] | None,
    keep_approvals: bool,
    unreadable_siblings: bool = False,
) -> dict:
    # Aggregate export hashes from all siblings so any sibling's live export is recognised as ours.
    known_ours_by_path, any_in_progress = _collect_export_hashes(projects)
    conservative = any_in_progress or unreadable_siblings

    # Collect unique resource descriptors across the group (preserving order, keyed by (path, member)).
    unique_resources: dict[tuple[str, str], dict] = {}
    for p in projects:
        for r in p.adapter.manifest.get("resources") or []:
            rk = (r["path"], r.get("member") or "")
            if rk not in unique_resources:
                unique_resources[rk] = r

    # Single pass over game_dir: read each unique resource once.
    fetched: dict[tuple[str, str], tuple[bytes, str, dict | None, str]] = {}
    fetch_errors: dict[tuple[str, str], Exception] = {}
    sources: dict[str, Path] = {}           # which file holds a path's original: the live one or its backup
    archive_facts: dict[str, dict] = {}
    new_originals: set[str] = set()         # paths whose backup will be replaced by the game's new file
    backup_updates: dict[str, tuple[Path, Path]] = {}  # rel -> (backup, live)
    for rk, r in unique_resources.items():
        try:
            rel = r["path"]
            live = resolve_in_game_dir(game_dir, rel)
            source = sources.get(rel)
            if source is None:
                source = live
                backup = _sibling_in_game_dir(game_dir, live, BACKUP)
                if r.get("install") in ("replace", "archive") and backup.is_file() and live.is_file():
                    live_sha1 = _sha1_file(live)
                    orig_sha1 = (r.get("archive") or {}).get("sha1") if r.get("install") == "archive" else r.get("sha1")
                    if live_sha1 in known_ours_by_path.get(rel, set()):
                        source = backup                          # the game still has our export
                    elif conservative and live_sha1 != orig_sha1:
                        source = backup                          # incomplete export or unreadable sibling: keep backup
                    elif not dry_run:
                        backup_updates[rel] = (backup, live)
                        if not conservative:
                            new_originals.add(rel)
                sources[rel] = source
            progress(f"Reading {r.get('member') or rel}…")
            container = r.get("container") or None
            facts: dict | None = None
            chunk_id = ""
            if r.get("member"):
                open_kw = {"game_dir": game_dir} if container in ("ue_pak", "ue_iostore") else {}
                with archives.open_archive(source, container, **open_kw) as ar:
                    data = ar.read(r["member"])
                    if not dry_run and container == "ue_iostore" and source == live:
                        chunk_id = ar.chunk_id_hex(r["member"]) or ""
                if not dry_run and source == live:
                    if rel not in archive_facts:
                        archive_facts[rel] = generic._archive_facts(game_dir, {**r, "path": rel})
                    facts = archive_facts[rel]
            else:
                data = source.read_bytes()
            fetched[rk] = (data, hashlib.sha1(data).hexdigest(), facts, chunk_id)
        except Exception as exc:
            if _is_job_cancelled(exc):
                raise
            fetch_errors[rk] = exc

    # Propagate updated originals and re-import into every healthy sibling (or preview when dry_run=True).
    written_canonical: dict[tuple[str, str], Path] = {}
    cached_entries: dict[tuple, list] = {}
    all_changed_files: list[str] = []
    seen_changed_files: set[str] = set()
    per_project: list[dict] = []
    per_project_diffs: list[tuple[Project, dict]] = []
    errors: list[dict] = []
    committed_paths: set[str] = set()

    if dry_run:
        offset = max(0, int(diff_offset or 0))
        limit = max(1, min(int(diff_limit or 200), 500))
        for p in projects:
            try:
                man = p.adapter.manifest
                changed_files: list[str] = []
                overrides: dict[str, bytes] = {}
                sig_parts: list[tuple] = []
                for r in man.get("resources") or []:
                    rk = (r["path"], r.get("member") or "")
                    if rk in fetch_errors:
                        raise fetch_errors[rk]
                    if rk not in fetched:
                        sig_parts.append((r["id"], r.get("sha1"), r["format"], json.dumps(r.get("options") or {}, sort_keys=True)))
                        continue
                    data, digest, _arch_facts, _chunk_id = fetched[rk]
                    sig_parts.append((r["id"], digest, r["format"], json.dumps(r.get("options") or {}, sort_keys=True)))
                    if digest != r.get("sha1"):
                        overrides[r["id"]] = data
                        label = r.get("member") or r["path"]
                        changed_files.append(label)
                        if label not in seen_changed_files:
                            seen_changed_files.add(label)
                            all_changed_files.append(label)

                if changed_files:
                    sig = tuple(sig_parts)
                    entries = cached_entries.get(sig)
                    if entries is None:
                        progress(f"Extracting updated strings for {p.name}…")
                        entries = p.adapter.extract(p.adapter.manifest_path, overrides=overrides)
                        cached_entries[sig] = entries
                    progress(f"Previewing {p.config['target_lang']} ({p.slug})…")
                    imp = p.import_source(
                        progress=progress,
                        dry_run=True,
                        entries_override=entries,
                        diff_offset=offset,
                        diff_limit=limit,
                    )
                else:
                    imp = {
                        "dry_run": True,
                        "total": 0,
                        "added": 0,
                        "changed": 0,
                        "obsolete": 0,
                        "diffs": [],
                        "diff_offset": offset,
                        "diff_limit": limit,
                        "diff_total": 0,
                        "has_more_diffs": False,
                        "qa_error_count": 0,
                        "qa_error_uids": [],
                    }

                per_project_diffs.append((p, imp))
                per_project.append({
                    "slug": p.slug,
                    "name": p.name,
                    "target_code": p.config["target_code"],
                    "target_lang": p.config["target_lang"],
                    "changed_files": changed_files,
                    "added": imp.get("added", 0),
                    "changed": imp.get("changed", 0),
                    "obsolete": imp.get("obsolete", 0),
                    "total": imp.get("total", 0),
                    "qa_error_count": imp.get("qa_error_count", 0),
                    "qa_error_uids": imp.get("qa_error_uids", []),
                })
            except Exception as exc:
                errors.append({
                    "slug": p.slug,
                    "name": p.name,
                    "target_code": p.config.get("target_code", ""),
                    "target_lang": p.config.get("target_lang", ""),
                    "error": str(exc),
                })

        merged = _merge_group_dry_run_diffs(
            per_project_diffs,
            diff_offset=offset,
            diff_limit=limit,
            active_slug=active_slug,
        )
        return {
            "dry_run": True,
            "group_id": group_id,
            "changed": all_changed_files,
            "changed_files": all_changed_files,
            "projects": per_project,
            "errors": errors,
            **merged,
        }

    for p in projects:
        progress(f"Checking {p.config['target_lang']} ({p.slug})…")
        old_man = p.adapter.manifest
        old_export = db.get_meta(p.conn, "game_export")
        undo = _Undo()
        try:
            man = copy.deepcopy(old_man)
            base = p.adapter.manifest_path.parent
            changed_files: list[str] = []
            overrides: dict[str, bytes] = {}
            for r in man.get("resources") or []:
                rk = (r["path"], r.get("member") or "")
                if rk in fetch_errors:
                    raise fetch_errors[rk]
                if rk not in fetched:
                    continue
                data, digest, arch_facts, chunk_id = fetched[rk]
                if not dry_run:
                    if arch_facts is not None:
                        r["archive"] = dict(arch_facts)
                    if chunk_id:
                        r.setdefault("options", {})["chunk_id"] = chunk_id
                if digest != r.get("sha1"):
                    if dry_run:
                        overrides[r["id"]] = data
                    else:
                        dst_orig = pathguard.resolve_contained_relative(base, r.get("original"), label="manifest original")
                        undo.remember(dst_orig)
                        canon = written_canonical.get(rk)
                        if canon is None:
                            _write_original_atomic(dst_orig, data)
                            written_canonical[rk] = dst_orig
                        else:
                            _link_or_write_original_atomic(canon, dst_orig, data)
                    r["sha1"] = digest
                    label = r.get("member") or r["path"]
                    changed_files.append(label)
                    if label not in seen_changed_files:
                        seen_changed_files.add(label)
                        all_changed_files.append(label)

            if not dry_run:
                _forget_exports(p, new_originals)
                undo.remember(p.adapter.manifest_path)
                _write_manifest(p.adapter.manifest_path, man)
                p.adapter.manifest = man
            if changed_files:
                # Reuse extracted entries across siblings sharing the same resource IDs & hashes.
                sig = tuple((r["id"], r["sha1"], r["format"], json.dumps(r.get("options") or {}, sort_keys=True))
                            for r in man.get("resources") or [])
                entries = cached_entries.get(sig)
                if entries is None:
                    progress(f"Extracting updated strings for {p.name}…")
                    entries = (
                        p.adapter.extract(p.adapter.manifest_path, overrides=overrides)
                        if dry_run
                        else p.adapter.extract(p.adapter.manifest_path)
                    )
                    cached_entries[sig] = entries
                progress(f"{'Previewing' if dry_run else 'Updating'} {p.config['target_lang']} ({p.slug})…")
                if dry_run:
                    imp = p.import_source(
                        progress=progress,
                        dry_run=True,
                        entries_override=entries,
                        diff_offset=0,
                        diff_limit=1,
                    )
                else:
                    imp = p.import_source(
                        progress=progress,
                        keep_uids=keep_uids,
                        keep_all=keep_all,
                        exclude_uids=exclude_uids,
                        keep_approvals=keep_approvals,
                        entries_override=entries,
                    )
            else:
                imp = {"total": 0, "added": 0, "changed": 0, "kept": 0, "demoted": 0, "obsolete": 0, "qa_error_count": 0}

            per_project.append({
                "slug": p.slug,
                "name": p.name,
                "target_code": p.config["target_code"],
                "target_lang": p.config["target_lang"],
                "changed_files": changed_files,
                "added": imp.get("added", 0),
                "changed": imp.get("changed", 0),
                "kept": imp.get("kept", 0),
                "demoted": imp.get("demoted", 0),
                "obsolete": imp.get("obsolete", 0),
                "total": imp.get("total", 0),
                "qa_error_count": imp.get("qa_error_count", 0),
            })
            undo.__exit__(None, None, None)
            for r in man.get("resources") or []:
                committed_paths.add(r["path"])
        except BaseException as exc:
            # this project stays as it was and can be synced again; its files are no source for the others
            undo.__exit__(type(exc), exc, None)
            restored = {path for path, _snap in undo.files}
            written_canonical = {k: v for k, v in written_canonical.items() if v not in restored}
            p.adapter.manifest = old_man
            if not dry_run and old_export and db.get_meta(p.conn, "game_export") != old_export:
                db.set_meta(p.conn, "game_export", old_export)
            if not isinstance(exc, Exception) or _is_job_cancelled(exc):
                raise
            errors.append({
                "slug": p.slug,
                "name": p.name,
                "target_code": p.config.get("target_code", ""),
                "target_lang": p.config.get("target_lang", ""),
                "error": str(exc),
            })

    if per_project and backup_updates:
        with _Undo() as backup_undo:
            for rel, (backup_path, live_path) in backup_updates.items():
                if rel in committed_paths:
                    backup_undo.remember(backup_path)
                    atomic_copy(live_path, backup_path)

    return {
        "dry_run": False,
        "group_id": group_id,
        "changed": all_changed_files,
        "changed_files": all_changed_files,
        "projects": per_project,
        "qa_error_count": sum(row.get("qa_error_count", 0) for row in per_project),
        "errors": errors,
    }


def manifest_json(p: Project) -> str:
    return json.dumps(p.adapter.manifest, indent=1, ensure_ascii=False)
