"""Collect Localie runtime telemetry and sync rolling context snapshots to Stitch Loop.

Streams collected (read-only across all projects in Localie's projects_dir):
  1. runner-telemetry   -- Daily usage table (calls, tokens, latency, failures, quota_hits)
                           + parsed runner.log failover/safety/tail-batch events.
  2. qa-quality         -- SQLite aggregates of unit status, QA flag codes, risk buckets,
                           high-attempt/stuck strings, and glossary counts.
  3. batch-efficiency   -- Tasks table aggregates (batch size distribution, tail batches,
                           tokens/string by model).
  4. storage-compat     -- DB & work/ disk footprint, game engine/format/font verdicts
                           from project.json + source/manifest.json, and `localie doctor`.

Usage:
  python scripts/stitch_sync.py --dry-run          # validate payloads against Stitch CLI
  python scripts/stitch_sync.py                    # create or refresh rolling contexts
  python scripts/stitch_sync.py --streams qa-quality runner-telemetry
  python scripts/stitch_sync.py --create-new       # force new contexts instead of editing
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from localie import __version__, paths  # noqa: E402

STATE_FILE = ROOT / ".stitch-context-ids.json"
ALL_STREAMS = ("runner-telemetry", "qa-quality", "batch-efficiency", "storage-compat")

_ROUND_RE = re.compile(
    r"round\s+(\d+)\s+—\s+(\d+)/(\d+)\s+lines back\s+\((\d+)s,\s+([\d,]+)\s+in\s+/\s+([\d,]+)\s+out\)"
)
_SAVED_RE = re.compile(
    r"saved\s+(\S+)\s+—\s+(\d+)\s+lines,\s+(\d+)\s+back to the queue,\s+(\d+)\s+with warnings"
)
_EVENT_KEYWORDS = ("quota", "rate limit", "429", "refus", "safety", "fallback", "failover", "error", "timeout", "lost its place")


def _stitch_cmd() -> list[str]:
    exe = shutil.which("stitch") or shutil.which("stitch.cmd")
    if not exe:
        raise RuntimeError("`stitch` CLI not found on PATH. Install with: npm install -g @google/stitch")
    exe_path = Path(exe)
    if exe_path.suffix.lower() in (".cmd", ".bat"):
        js = exe_path.parent / "node_modules" / "@google" / "stitch" / "dist" / "stitch.js"
        node = shutil.which("node")
        if js.is_file() and node:
            return [node, str(js)]
    return [exe]


def _iter_projects() -> list[Path]:
    base = paths._projects_dir()
    if not base.is_dir():
        return []
    return sorted(p for p in base.iterdir() if p.is_dir() and (p / "localie.db").is_file())


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    uri = f"file:{db_path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _dir_stats(path: Path) -> dict:
    if not path.is_dir():
        return {"files": 0, "subdirs": 0, "size_mb": 0.0}
    files = 0
    subdirs = 0
    total = 0
    for entry in path.iterdir():
        if entry.is_dir():
            subdirs += 1
        elif entry.is_file():
            files += 1
            total += entry.stat().st_size
    # Walk one level inside work/ for accurate size without being slow on huge trees
    for root_dir, _, fnames in os.walk(path):
        if Path(root_dir) == path:
            continue
        for fn in fnames:
            try:
                total += (Path(root_dir) / fn).stat().st_size
                files += 1
            except OSError:
                pass
    return {"files": files, "subdirs": subdirs, "size_mb": round(total / (1024 * 1024), 2)}


def _tail_lines(path: Path, max_lines: int = 800) -> list[str]:
    if not path.is_file():
        return []
    try:
        # Read at most the last 256 KB so multi-MB logs stay fast
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > 262_144:
                fh.seek(size - 262_144)
                fh.readline()
            text = fh.read().decode("utf-8", errors="replace")
        return text.splitlines()[-max_lines:]
    except OSError:
        return []


def collect_runner_telemetry(projects: list[Path]) -> dict:
    by_project = []
    totals = Counter()
    for pdir in projects:
        proj_meta = _read_json(pdir / "project.json")
        usage_rows = []
        with _connect_ro(pdir / "localie.db") as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "usage" in tables:
                rows = conn.execute(
                    "SELECT engine, model, SUM(calls) calls, SUM(tokens_in) tokens_in, "
                    "SUM(tokens_out) tokens_out, SUM(saved) saved, SUM(failures) failures, "
                    "SUM(quota_hits) quota_hits, ROUND(SUM(seconds), 1) seconds "
                    "FROM usage GROUP BY engine, model ORDER BY calls DESC"
                ).fetchall()
                for r in rows:
                    item = dict(r)
                    saved = item["saved"] or 0
                    item["tokens_in_per_saved"] = round(item["tokens_in"] / saved, 1) if saved else None
                    item["tokens_out_per_saved"] = round(item["tokens_out"] / saved, 1) if saved else None
                    usage_rows.append(item)
                    totals["calls"] += item["calls"]
                    totals["tokens_in"] += item["tokens_in"]
                    totals["tokens_out"] += item["tokens_out"]
                    totals["saved"] += saved
                    totals["failures"] += item["failures"]
                    totals["quota_hits"] += item["quota_hits"]

        log_lines = _tail_lines(pdir / "logs" / "runner.log", max_lines=600)
        notable_events = []
        round_samples = []
        for line in log_lines:
            low = line.lower()
            m = _ROUND_RE.search(line)
            if m:
                round_samples.append({
                    "round": int(m.group(1)),
                    "got": int(m.group(2)),
                    "asked": int(m.group(3)),
                    "sec": int(m.group(4)),
                    "in_tok": int(m.group(5).replace(",", "")),
                    "out_tok": int(m.group(6).replace(",", "")),
                })
            if any(k in low for k in _EVENT_KEYWORDS):
                notable_events.append(line[:220])

        small_rounds = [r for r in round_samples if r["asked"] <= 20]
        by_project.append({
            "slug": pdir.name,
            "game_title": proj_meta.get("game_title") or proj_meta.get("name") or pdir.name,
            "engine": (proj_meta.get("engine") or {}).get("id") or proj_meta.get("game"),
            "configured_model": (proj_meta.get("settings") or {}).get("antigravity_model"),
            "api_fallbacks": (proj_meta.get("settings") or {}).get("api_fallbacks") or "",
            "cli_only": bool((proj_meta.get("settings") or {}).get("cli_only", False)),
            "usage_by_model": usage_rows,
            "recent_log_rounds": len(round_samples),
            "recent_small_rounds_le_20": len(small_rounds),
            "avg_in_tokens_small_rounds": (
                round(sum(r["in_tok"] for r in small_rounds) / len(small_rounds), 1) if small_rounds else None
            ),
            "notable_events_sample": notable_events[-10:],
        })

    return {
        "collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "localie_version": __version__,
        "totals": dict(totals),
        "projects": by_project,
    }


def collect_qa_quality(projects: list[Path]) -> dict:
    by_project = []
    global_flags = Counter()
    for pdir in projects:
        proj_meta = _read_json(pdir / "project.json")
        with _connect_ro(pdir / "localie.db") as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(units)")}
            status_counts = {
                r[0]: r[1] for r in conn.execute("SELECT status, COUNT(*) FROM units GROUP BY status")
            }
            origin_counts = {
                (r[0] or "none"): r[1]
                for r in conn.execute(
                    "SELECT origin, COUNT(*) FROM units WHERE target IS NOT NULL GROUP BY origin ORDER BY COUNT(*) DESC LIMIT 10"
                )
            }
            flag_counts = Counter()
            for (raw,) in conn.execute("SELECT flags FROM units WHERE flags IS NOT NULL AND flags != '' AND flags != '[]'"):
                try:
                    items = json.loads(raw)
                    for issue in items:
                        code = issue.get("code") if isinstance(issue, dict) else str(issue)
                        if code:
                            flag_counts[code] += 1
                            global_flags[code] += 1
                except json.JSONDecodeError:
                    flag_counts["malformed_json"] += 1

            stuck = 0
            retried = 0
            if "attempts" in cols:
                stuck = conn.execute("SELECT COUNT(*) FROM units WHERE attempts >= 3").fetchone()[0]
                retried = conn.execute("SELECT COUNT(*) FROM units WHERE attempts >= 1").fetchone()[0]

            risk_buckets = {}
            if "risk" in cols:
                r = conn.execute(
                    "SELECT "
                    "SUM(CASE WHEN risk >= 60 THEN 1 ELSE 0 END) high, "
                    "SUM(CASE WHEN risk >= 30 AND risk < 60 THEN 1 ELSE 0 END) medium, "
                    "SUM(CASE WHEN risk > 0 AND risk < 30 THEN 1 ELSE 0 END) low, "
                    "SUM(CASE WHEN risk = 0 THEN 1 ELSE 0 END) zero "
                    "FROM units WHERE status IN ('translated', 'checked')"
                ).fetchone()
                risk_buckets = {k: (r[k] or 0) for k in ("high", "medium", "low", "zero")}

            glossary_counts = {
                r[0]: r[1] for r in conn.execute("SELECT status, COUNT(*) FROM glossary GROUP BY status")
            }

        by_project.append({
            "slug": pdir.name,
            "game_title": proj_meta.get("game_title") or pdir.name,
            "total_units": sum(status_counts.values()),
            "status_counts": status_counts,
            "top_origins": origin_counts,
            "qa_flag_counts": dict(flag_counts.most_common(15)),
            "retried_units": retried,
            "stuck_units_ge_3": stuck,
            "risk_buckets": risk_buckets,
            "glossary_counts": glossary_counts,
        })

    return {
        "collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "localie_version": __version__,
        "global_qa_flag_counts": dict(global_flags.most_common(20)),
        "projects": by_project,
    }


def collect_batch_efficiency(projects: list[Path]) -> dict:
    by_project = []
    for pdir in projects:
        with _connect_ro(pdir / "localie.db") as conn:
            rows = conn.execute(
                "SELECT kind, status, COUNT(*) batches, "
                "ROUND(AVG(unit_count), 1) avg_units, MIN(unit_count) min_units, MAX(unit_count) max_units, "
                "SUM(CASE WHEN unit_count <= 20 THEN 1 ELSE 0 END) tail_batches_le_20 "
                "FROM tasks GROUP BY kind, status ORDER BY batches DESC"
            ).fetchall()
            agents = {
                (r[0] or "unknown"): r[1]
                for r in conn.execute("SELECT agent, COUNT(*) FROM tasks GROUP BY agent ORDER BY COUNT(*) DESC LIMIT 10")
            }
        by_project.append({
            "slug": pdir.name,
            "task_summary": [dict(r) for r in rows],
            "tasks_by_agent": agents,
        })

    return {
        "collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "localie_version": __version__,
        "projects": by_project,
    }


def collect_storage_compat(projects: list[Path]) -> dict:
    by_project = []
    total_db_mb = 0.0
    total_work_mb = 0.0
    for pdir in projects:
        proj_meta = _read_json(pdir / "project.json")
        manifest = _read_json(pdir / "source" / "manifest.json")
        db_mb = round((pdir / "localie.db").stat().st_size / (1024 * 1024), 2)
        work_stats = _dir_stats(pdir / "work")
        build_stats = _dir_stats(pdir / "build")
        total_db_mb += db_mb
        total_work_mb += work_stats["size_mb"]

        resources = manifest.get("resources") or []
        formats = Counter(r.get("format") or r.get("kind") or "unknown" for r in resources if isinstance(r, dict))
        by_project.append({
            "slug": pdir.name,
            "game_title": proj_meta.get("game_title") or pdir.name,
            "engine": (proj_meta.get("engine") or {}).get("id") or proj_meta.get("game"),
            "target_code": proj_meta.get("target_code"),
            "db_size_mb": db_mb,
            "work_dir": work_stats,
            "build_dir": build_stats,
            "resource_count": len(resources),
            "formats": dict(formats),
        })

    # Run `localie doctor` to capture local environment capabilities (without keys)
    doctor_out = ""
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "localie", "doctor"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        doctor_out = (proc.stdout or proc.stderr or "").strip()[:2000]
    except Exception as exc:
        doctor_out = f"doctor failed: {exc}"

    return {
        "collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "localie_version": __version__,
        "total_db_mb": round(total_db_mb, 2),
        "total_work_mb": round(total_work_mb, 2),
        "project_count": len(by_project),
        "projects": by_project,
        "doctor_summary": doctor_out,
    }


STREAM_DEFS = {
    "runner-telemetry": {
        "collector": collect_runner_telemetry,
        "dataSource": "localie-runner-telemetry",
        "description": "Localie runner usage metrics (tokens, latency, failures, quota hits) and recent failover/tail-batch log events across live game projects.",
        "schema": "JSON object: {collected_at, localie_version, totals, projects: [{slug, game_title, engine, configured_model, api_fallbacks, cli_only, usage_by_model, recent_log_rounds, recent_small_rounds_le_20, avg_in_tokens_small_rounds, notable_events_sample}]}",
    },
    "qa-quality": {
        "collector": collect_qa_quality,
        "dataSource": "localie-qa-quality",
        "description": "Localie SQLite QA and translation quality aggregates: unit statuses, QA flag codes, risk score distribution, retried/stuck strings, and glossary counts.",
        "schema": "JSON object: {collected_at, localie_version, global_qa_flag_counts, projects: [{slug, game_title, total_units, status_counts, top_origins, qa_flag_counts, retried_units, stuck_units_ge_3, risk_buckets, glossary_counts}]}",
    },
    "batch-efficiency": {
        "collector": collect_batch_efficiency,
        "dataSource": "localie-batch-efficiency",
        "description": "Localie batching and task efficiency aggregates: batch counts by kind/status, min/avg/max unit counts, tail batches (<=20 units), and agent distribution.",
        "schema": "JSON object: {collected_at, localie_version, projects: [{slug, task_summary, tasks_by_agent}]}",
    },
    "storage-compat": {
        "collector": collect_storage_compat,
        "dataSource": "localie-storage-compat",
        "description": "Localie storage footprint (SQLite DB and work/ folder sizes), detected game engines and localization formats, and `localie doctor` capability status.",
        "schema": "JSON object: {collected_at, localie_version, total_db_mb, total_work_mb, project_count, projects, doctor_summary}",
    },
}


def _load_state() -> dict[str, str]:
    return _read_json(STATE_FILE)


def _save_state(state: dict[str, str]) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _send_stream(
    stitch_cmd: list[str],
    stream: str,
    payload: dict,
    existing_id: str | None,
    dry_run: bool,
    workspace: str | None,
) -> tuple[bool, str | None, str]:
    meta = STREAM_DEFS[stream]
    body = {
        "dataSource": meta["dataSource"],
        "description": meta["description"],
        "schema": meta["schema"],
        "annotations": {
            "product": "localie",
            "stream": stream,
            "version": __version__,
        },
        "data": payload,
    }
    body_json = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    if existing_id:
        cmd = [*stitch_cmd, "edit", "context", existing_id, "--json", body_json]
    else:
        cmd = [*stitch_cmd, "create", "context", "--json", body_json]
    if workspace:
        cmd.extend(["-w", workspace])
    if dry_run:
        cmd.append("--dry-run")

    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, timeout=60)
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        return False, existing_id, err or out or f"exit code {proc.returncode}"

    new_id = existing_id
    try:
        parsed = json.loads(out)
        data = parsed.get("data") if isinstance(parsed, dict) else None
        if isinstance(data, dict) and data.get("id"):
            new_id = str(data["id"])
        elif isinstance(parsed, dict) and parsed.get("id"):
            new_id = str(parsed["id"])
    except json.JSONDecodeError:
        pass
    return True, new_id, out


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync Localie telemetry snapshots to Stitch Loop.")
    parser.add_argument("--streams", nargs="+", choices=ALL_STREAMS, default=list(ALL_STREAMS))
    parser.add_argument("--dry-run", action="store_true", help="Validate payloads with `stitch ... --dry-run` without sending.")
    parser.add_argument("--create-new", action="store_true", help="Create fresh contexts instead of editing saved rolling IDs.")
    parser.add_argument("-w", "--workspace", default=None, help="Override Stitch workspace ID (defaults to .stitch.json).")
    parser.add_argument("--dump-json", type=Path, default=None, help="Optional path to write collected payload JSON locally.")
    args = parser.parse_args()

    stitch_cmd = _stitch_cmd()
    projects = _iter_projects()
    if not projects:
        print(f"No Localie projects found under {paths._projects_dir()}", file=sys.stderr)
        return 1

    state = {} if args.create_new else _load_state()
    collected = {}
    ok_all = True

    for stream in args.streams:
        payload = STREAM_DEFS[stream]["collector"](projects)
        collected[stream] = payload
        existing_id = None if args.create_new else state.get(stream)
        ok, ctx_id, msg = _send_stream(stitch_cmd, stream, payload, existing_id, args.dry_run, args.workspace)
        size_kb = round(len(json.dumps(payload, ensure_ascii=False)) / 1024, 1)
        action = "DRY-RUN" if args.dry_run else ("UPDATED" if existing_id else "CREATED")
        if ok:
            print(f"[{action}] {stream} ({size_kb} KB) -> id={ctx_id or 'preview'}")
            if not args.dry_run and ctx_id:
                state[stream] = ctx_id
        else:
            ok_all = False
            print(f"[FAILED] {stream} ({size_kb} KB): {msg}", file=sys.stderr)

    if args.dump_json:
        args.dump_json.write_text(json.dumps(collected, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Wrote local snapshot to {args.dump_json}")

    if not args.dry_run and state:
        _save_state(state)

    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(main())
