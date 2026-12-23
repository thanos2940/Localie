"""Write translations back into the game's file format."""
from __future__ import annotations

import json
import shutil
import tempfile
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import db, langs, qa
from .project import EXPORT_MIN_STATUSES, EXPORT_QA_GATES, TRANSLATED, Project

_STATUS_RANK = {name: idx for idx, name in enumerate(EXPORT_MIN_STATUSES)}


class ExportBlockedError(Exception):
    """Raised when export_qa_gate='block' and eligible translated rows have hard QA errors."""

    def __init__(self, total: int, by_code: dict[str, int], min_status: str = "translated") -> None:
        self.total = int(total)
        self.by_code = dict(by_code)
        self.min_status = min_status
        breakdown = ", ".join(f"{count:,} {code}" for code, count in self.by_code.items())
        noun = "string" if self.total == 1 else "strings"
        detail = f" ({breakdown})" if breakdown else ""
        super().__init__(
            f"Export blocked: {self.total:,} translated {noun} with hard QA errors{detail}. "
            f"Resolve them in Quality checks or change the Hard QA errors setting."
        )


def allowed_statuses(min_status: str) -> tuple[str, ...]:
    """Return the tuple of unit statuses eligible for export at or above ``min_status``."""
    if min_status not in _STATUS_RANK:
        raise ValueError(f"export_min_status must be one of {', '.join(EXPORT_MIN_STATUSES)}")
    rank = _STATUS_RANK[min_status]
    return EXPORT_MIN_STATUSES[rank:]


def _validate_qa_gate(qa_gate: str) -> str:
    if qa_gate not in EXPORT_QA_GATES:
        raise ValueError(f"export_qa_gate must be one of {', '.join(EXPORT_QA_GATES)}")
    return qa_gate


def _hard_error_codes(raw_flags: str | None) -> tuple[str, ...]:
    """Return unique hard QA error codes present in a unit's JSON flags column."""
    if not raw_flags:
        return ()
    try:
        parsed = json.loads(raw_flags)
    except (TypeError, ValueError):
        return ()
    if not isinstance(parsed, list):
        return ()
    seen: list[str] = []
    for item in parsed:
        if isinstance(item, dict):
            code = item.get("code")
            if code in qa.ERROR_CODES and code not in seen:
                seen.append(code)
    return tuple(seen)


def _sorted_code_counts(counter: Counter[str]) -> dict[str, int]:
    return dict(sorted(counter.items(), key=lambda kv: (-kv[1], kv[0])))


def hard_qa_error_counts(project: Project, min_status: str | None = None) -> dict:
    """Count active hard QA errors across translated units for the project's status filter."""
    selected = min_status or project.settings.get("export_min_status") or "translated"
    if selected not in _STATUS_RANK:
        selected = "translated"
    totals: dict[str, int] = {ms: 0 for ms in EXPORT_MIN_STATUSES}
    by_code: dict[str, Counter[str]] = {ms: Counter() for ms in EXPORT_MIN_STATUSES}
    rows = project.conn.execute(
        "SELECT status, flags FROM units "
        "WHERE status IN ('translated','checked','reviewed') "
        "AND target IS NOT NULL AND target != '' "
        "AND flags IS NOT NULL AND flags != ''"
    )
    for r in rows:
        codes = _hard_error_codes(r["flags"])
        if not codes:
            continue
        row_rank = _STATUS_RANK.get(r["status"], -1)
        for ms, ms_rank in _STATUS_RANK.items():
            if row_rank >= ms_rank:
                totals[ms] += 1
                for code in codes:
                    by_code[ms][code] += 1
    return {
        "total": totals[selected],
        "by_code": _sorted_code_counts(by_code[selected]),
        "min_status": selected,
        "by_min_status": {
            ms: {"total": totals[ms], "by_code": _sorted_code_counts(by_code[ms])}
            for ms in EXPORT_MIN_STATUSES
        },
    }


def parse_plural_forms(raw: str | None) -> dict[str, str]:
    """The filled-in plural forms stored with a string ({} if there are none)."""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return {str(k): str(v) for k, v in parsed.items() if v} if isinstance(parsed, dict) else {}


def complete_plural_forms(forms: dict[str, str], lang) -> dict[str, str]:
    """``forms`` with every category of the language: a game must never show an empty plural form, so a
    missing one gets the closest that is there."""
    spare = next((forms[c] for c in ("other", "many", "few") if forms.get(c)), None) or langs.primary_plural_text(
        forms, lang.plural_categories)
    return {**forms, **{c: spare for c in lang.plural_categories if not forms.get(c)}}


def collect_texts(
    project: Project,
    fallback: str | None = None,
    min_status: str | None = None,
    qa_gate: str | None = None,
) -> tuple[dict[str, str | dict[str, str]], dict]:
    """uid -> text (or plural forms dict) for a build: translations (filtered by approval status and QA
    gate), else reference/original."""
    fallback = fallback or project.settings["build_fallback"]
    min_status = min_status or project.settings.get("export_min_status") or "translated"
    qa_gate = qa_gate or project.settings.get("export_qa_gate") or "off"
    allowed = allowed_statuses(min_status)
    _validate_qa_gate(qa_gate)

    texts: dict[str, str | dict[str, str]] = {}
    counts = {
        "translated": 0,
        "reference": 0,
        "source": 0,
        "feminine_variants": 0,
        "fallback": fallback,
        "min_status": min_status,
        "qa_gate": qa_gate,
        "skipped_status": 0,
        "skipped_qa": 0,
    }
    blocked_units = 0
    blocked_by_code: Counter[str] = Counter()

    def _apply_fallback(row) -> None:
        if fallback == "reference" and row["ref"] and row["status"] != "skip":
            texts[row["uid"]] = row["ref"]
            counts["reference"] += 1
        else:
            counts["source"] += 1

    for r in project.conn.execute(
            "SELECT uid, status, target, target_f, plural_forms, ref, flags FROM units WHERE status != 'obsolete'"):
        if r["status"] in TRANSLATED and (r["target"] or r["plural_forms"]):
            if r["status"] not in allowed:
                counts["skipped_status"] += 1
                _apply_fallback(r)
                continue
            if qa_gate != "off":
                hard_codes = _hard_error_codes(r["flags"])
                if hard_codes:
                    if qa_gate == "block":
                        blocked_units += 1
                        for code in hard_codes:
                            blocked_by_code[code] += 1
                        continue
                    counts["skipped_qa"] += 1
                    _apply_fallback(r)
                    continue
            forms = parse_plural_forms(r["plural_forms"])
            texts[r["uid"]] = complete_plural_forms(forms, project.lang) if forms else r["target"]
            counts["translated"] += 1
            if r["target_f"]:
                counts["feminine_variants"] += 1
        else:
            _apply_fallback(r)

    if qa_gate == "block" and blocked_units > 0:
        raise ExportBlockedError(blocked_units, _sorted_code_counts(blocked_by_code), min_status=min_status)

    return texts, counts


def _norm_nl(text: str | dict[str, str]):
    if isinstance(text, dict):
        return {k: v.replace("\r\n", "\n") for k, v in text.items() if v}
    return text.replace("\r\n", "\n")


def _entry_actual(e, want):
    if isinstance(want, dict):
        pf = getattr(e, "plural_forms", None)
        if isinstance(pf, dict):
            return _norm_nl(pf)
        if isinstance(e.text, dict):
            return _norm_nl(e.text)
        return {}
    return _norm_nl(e.text)


def verify_entries(orig_entries, back_entries, texts: dict[str, str | dict[str, str]]) -> int:
    """Count mismatches between ``back_entries`` and ``orig_entries`` with ``texts`` applied.

    Verifies total entry count, entry order/keys, duplicate keys, translated entries, and
    untranslated entries using CRLF-normalized text comparison.
    """
    expected = [(e.uid, _norm_nl(texts[e.uid] if e.uid in texts else e.text)) for e in orig_entries]
    actual = [(e.uid, _entry_actual(e, texts.get(e.uid))) for e in back_entries]
    if actual == expected:
        exp_keys = {k for k, _ in expected}
        return sum(1 for uid in texts if uid not in exp_keys)
    mismatches = abs(len(actual) - len(expected))
    for exp_item, act_item in zip(expected, actual):
        if exp_item != act_item:
            mismatches += 1
    return max(mismatches, 1)


def build(project: Project, fallback: str | None = None, verify_lslib: bool = True,
          progress: Callable[[str], None] = lambda m: None,
          min_status: str | None = None, qa_gate: str | None = None) -> dict:
    source = project.resolve_source_path()
    if not source or not source.is_file():
        raise FileNotFoundError(f"source file not found: {source}")
    texts, counts = collect_texts(project, fallback, min_status=min_status, qa_gate=qa_gate)
    fallback = counts["fallback"]
    not_stored: dict[str, str | None] = {}
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = project.path("build", stamp)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / Path(source).name
    progress(f"Writing {out.name} ({counts['translated']:,} translated strings)…")
    build_verified = getattr(project.adapter, "build_verified", None)
    if callable(build_verified):
        report, not_stored, mismatches = build_verified(source, out, texts, progress=progress)
    else:
        if hasattr(project.adapter, "filter_texts"):
            kept_texts, not_stored = project.adapter.filter_texts(texts)
        else:
            kept_texts = texts
        report = project.adapter.build(source, out, kept_texts)
        progress("Verifying the new file…")
        try:
            orig_entries = project.adapter.extract(source, written=True)
        except TypeError:
            orig_entries = project.adapter.extract(source)
        back_entries = project.adapter.extract(out)
        mismatches = verify_entries(orig_entries, back_entries, kept_texts)
    problems: list[str] = []
    if not_stored:
        from . import gamefolder
        problems.append(
            f"{len(not_stored)} strings could not be stored as written in the game's file format; "
            f"they were left in the original language (see Quality checks: “{gamefolder.FORMAT_LABEL}”)"
        )
        gamefolder._flag_not_stored(project, not_stored)
    report.update(counts=counts, path=str(out), size=out.stat().st_size, verified=mismatches == 0,
                  mismatches=mismatches, fallback=fallback, min_status=counts["min_status"],
                  qa_gate=counts["qa_gate"], at=db.now(),
                  not_stored=sorted(not_stored)[:500], problems=problems)
    verify = getattr(project.adapter, "verify_build", None)
    if verify_lslib and callable(verify):
        try:
            extra = verify(out)
            if isinstance(extra, dict):
                report.update(extra)
        except Exception as exc:  # external verification is a cross-check only
            report["verify_error"] = str(exc)[:300]
    return report


def _is_contained_file(path: Path, base_dir: Path) -> bool:
    """Return True iff ``path`` is a regular non-symlink file resolving within ``base_dir``."""
    if path.is_symlink():
        return False
    base_resolved = base_dir.resolve()
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return False
    if not resolved.is_relative_to(base_resolved) or not resolved.is_file():
        return False
    cur = path.parent
    while True:
        try:
            if cur == base_dir or cur.resolve() == base_resolved:
                break
        except OSError:
            return False
        if cur.is_symlink():
            return False
        if cur.parent == cur:
            return False
        cur = cur.parent
    return True


def _find_build_artifact(build_dir: Path) -> Path | None:
    if build_dir.is_symlink() or not build_dir.is_dir():
        return None
    base = build_dir.resolve()
    for pat in ("*.pak", "*.loca", "*.xml", "manifest.json"):
        matches = sorted(p for p in build_dir.glob(pat) if _is_contained_file(p, base))
        if matches:
            return matches[0]
    files = sorted(f for f in build_dir.iterdir() if _is_contained_file(f, base))
    return files[0] if files else None


def list_builds(project: Project) -> list[dict]:
    root = project.path("build")
    out = []
    if root.is_dir() and not root.is_symlink():
        root_resolved = root.resolve()
        for d in sorted(root.iterdir(), reverse=True):
            if d.is_symlink() or not d.is_dir():
                continue
            try:
                d_resolved = d.resolve(strict=True)
            except OSError:
                continue
            if not d_resolved.is_relative_to(root_resolved) or d_resolved == root_resolved:
                continue
            f = _find_build_artifact(d_resolved)
            if f is None:
                continue
            is_manifest = f.name == "manifest.json"
            if is_manifest:
                files_dir = d_resolved / "files"
                if files_dir.is_dir() and not files_dir.is_symlink():
                    extra_size = sum(
                        p.stat().st_size
                        for p in files_dir.rglob("*")
                        if _is_contained_file(p, d_resolved)
                    )
                else:
                    extra_size = 0
                total_size = f.stat().st_size + extra_size
                file_name = f"{project.slug}-{d.name}.zip"
            else:
                total_size = f.stat().st_size
                file_name = f.name
            out.append({
                "name": d.name,
                "file_name": file_name,
                "path": str(f),
                "size": total_size,
                "is_archive": is_manifest,
                "at": datetime.fromtimestamp(f.stat().st_mtime).isoformat(timespec="seconds"),
            })
    return out


def resolve_build_artifact(project: Project, build_name: str) -> tuple[Path, str, bool]:
    """Safely resolve a standalone build directory and primary artifact for download.

    Returns ``(artifact_path, download_filename, is_manifest_bundle)``.
    Raises ``ValueError`` on invalid/unsafe names or symlinks and ``FileNotFoundError`` if missing.
    """
    import re
    if not build_name or not re.fullmatch(r"[A-Za-z0-9._-]+", build_name) or build_name in (".", ".."):
        raise ValueError("invalid build name")
    root = project.path("build").resolve()
    raw_target = root / build_name
    if raw_target.is_symlink():
        raise ValueError(f"build directory cannot be a symlink: {build_name}")
    target_dir = raw_target.resolve()
    if not target_dir.is_relative_to(root) or target_dir == root or not target_dir.is_dir():
        raise FileNotFoundError(f"build not found: {build_name}")
    artifact = _find_build_artifact(target_dir)
    if artifact is None:
        raise FileNotFoundError(f"no build artifact in {build_name}")
    if artifact.is_symlink() or not artifact.resolve().is_relative_to(target_dir):
        raise ValueError(f"build artifact escapes build directory: {build_name}")
    is_manifest = artifact.name == "manifest.json"
    download_name = f"{project.slug}-{build_name}.zip" if is_manifest else artifact.name
    return artifact, download_name, is_manifest


def build_manifest_archive(artifact: Path) -> Path:
    """Create a disk-backed temporary ZIP archive for a manifest build directory.

    Validates that ``artifact`` and every entry under ``files/`` are non-symlink paths
    resolving inside ``artifact.parent.resolve()``. Deletes the temporary file on error.
    """
    if artifact.is_symlink() or not artifact.is_file():
        raise ValueError("build manifest artifact is missing or unsafe")
    build_dir = artifact.parent.resolve()
    resolved_artifact = artifact.resolve(strict=True)
    if not resolved_artifact.is_relative_to(build_dir):
        raise ValueError("build manifest artifact escapes build directory")

    tmp = tempfile.NamedTemporaryFile(prefix="localie-build-", suffix=".zip", delete=False)
    tmp_path = Path(tmp.name)
    tmp.close()
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(resolved_artifact, arcname="manifest.json")
            files_dir = build_dir / "files"
            if files_dir.is_symlink():
                raise ValueError("build files directory cannot be a symlink")
            if files_dir.is_dir():
                for entry in sorted(files_dir.rglob("*")):
                    if entry.is_symlink():
                        raise ValueError(f"build contains unsafe symlink: {entry.name}")
                    resolved = entry.resolve(strict=True)
                    if not resolved.is_relative_to(build_dir):
                        raise ValueError(f"build entry escapes build directory: {entry.name}")
                    if resolved.is_file():
                        zf.write(resolved, arcname=entry.relative_to(build_dir).as_posix())
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return tmp_path


def install(project: Project, built: str, game_dir: str) -> dict:
    """Copy a built file into the game, keeping a one-time backup of the original."""
    hook = getattr(project.adapter, "install", None)
    if callable(hook):
        return hook(project, built, game_dir)
    if not built or "\x00" in str(built):
        raise ValueError("build path is invalid")
    build_root = project.path("build").resolve()
    try:
        built_path = Path(built).resolve()
    except OSError as exc:
        raise ValueError(f"invalid build path: {built}") from exc
    if build_root not in built_path.parents:
        raise ValueError("build artifact must reside inside the project's build directory")
    if not built_path.exists():
        raise FileNotFoundError(built)
    if not built_path.is_file():
        raise ValueError(f"build artifact is not a regular file: {built}")
    dest = project.adapter.install_target(Path(game_dir), built_path.name)
    if not dest.parent.is_dir():
        raise FileNotFoundError(f"{dest.parent} does not exist — is the game folder right?")
    from .gamefiles import atomic_copy
    backup = dest.with_name(dest.name + ".localie-original")
    made_backup = False
    if dest.is_file() and not backup.exists():
        atomic_copy(dest, backup)
        made_backup = True
    atomic_copy(built_path, dest)
    return {"installed": str(dest), "backup": str(backup) if backup.exists() else None, "backup_created": made_backup}


def restore(project: Project, game_dir: str, name: str) -> dict:
    hook = getattr(project.adapter, "restore", None)
    if callable(hook):
        return hook(project, game_dir, name)
    dest = project.adapter.install_target(Path(game_dir), name)
    backup = dest.with_name(dest.name + ".localie-original")
    if not backup.is_file():
        raise FileNotFoundError(f"no backup at {backup}")
    from .gamefiles import atomic_copy
    atomic_copy(backup, dest)
    return {"restored": str(dest)}
