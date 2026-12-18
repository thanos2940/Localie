"""Projects made from a game folder scan: any engine whose text Localie's format readers understand.

The project's source is ``source/manifest.json``: the list of resources (a loose file, or a file
inside an archive) with their format and options. The original bytes of every resource are copied
to ``source/originals/`` when the project is created, so the project never depends on the game
staying unpatched. Unit ids are ``<resource id>:<key>``.

Unlike the BG3 module adapter, this adapter is an object made per project (``for_project``); it has
the same attributes (PROTECTED, MARKUP_HELP, extract, build, classify, ...).
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import struct
from pathlib import Path

from ... import archives, formats
from ...formats import base as fbase
from ...formats import language
from . import sequence

GAME_ID = "generic"
GAME_NAME = "Game (from its folder)"
SOURCE_HINT = "the game's install folder"
MANIFEST = Path("source") / "manifest.json"

KIND_NOTES = {
    "name": "Names and labels: items, places, characters, buttons, menu entries, short UI texts. Short, consistent "
            "with the glossary; follow the target language's conventions for menus and buttons; no final full stop.",
    "rules": "Game-mechanics text (skills, effects, battle or system messages). Precise, consistent wording; keep "
             "every placeholder exactly.",
    "description": "Descriptions, tooltips, journal, quest and lore text. Written register, consistent tense.",
    "dialogue": "Spoken lines and player choices. Natural spoken language for the speaker; keep the address form "
                "(familiar/polite, singular/plural) consistent between the same characters.",
    "narration": "Narration addressed to the player. Keep the narrator's literary tone and any surrounding symbols.",
    "book": "Long texts (books, letters, notes, help pages). Keep line breaks where they are and the document's register.",
}

_FIRST_SECOND = re.compile(r"\b(I|I'm|I'll|I've|me|my|we|we're|us|our|you|you're|your)\b", re.I)
_KEY_KIND = [(re.compile(r"(desc|description|tooltip|lore|info|body|text_long|summary|codex|journal)", re.I), "description"),
             (re.compile(r"(dialog|dialogue|line|say|speech|conversation|chat|bark|subtitle)", re.I), "dialogue"),
             (re.compile(r"(name|title|label|button|menu|btn|header|caption|option|tab)", re.I), "name")]


class Unit:
    """What ``extract`` returns: one string with the context the reader found."""
    __slots__ = ("uid", "version", "text", "note", "kind", "group", "order", "speaker")

    def __init__(self, uid, text, note="", kind="", group="", order=None, speaker=""):
        self.uid, self.version, self.text = uid, 1, text
        self.note, self.kind, self.group, self.order, self.speaker = note, kind, group, order, speaker


def sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)[-80:] or "file"


def read_resource_bytes(game_dir: Path, res: dict) -> bytes:
    """The resource's current bytes in the game (a loose file or an archive member)."""
    path = Path(game_dir) / res["path"]
    if not res.get("member"):
        return path.read_bytes()
    with archives.open_archive(path, res.get("container") or None,
                               **({"game_dir": game_dir} if res.get("container") in ("ue_pak", "ue_iostore") else {})) as ar:
        return ar.read(res["member"])


def create_manifest(project_folder: Path, game_dir: str | Path, resources: list[dict], title: str, engine: dict,
                    source_lang: str = "en", progress=lambda m: None) -> Path:
    """Copy the chosen resources out of the game and write ``source/manifest.json``."""
    game_dir = Path(game_dir)
    resolved_game_dir = game_dir.resolve()
    src = Path(project_folder) / "source"
    originals = src / "originals"
    originals.mkdir(parents=True, exist_ok=True)

    valid: list[tuple[int, dict, Path]] = []
    for i, r in enumerate(resources, 1):
        if not r.get("format"):
            continue
        full = (game_dir / r["path"]).resolve()
        if resolved_game_dir not in full.parents:
            raise ValueError(f"{r['path']} is outside the game folder")
        valid.append((i, r, full))

    if not valid:
        raise ValueError("no readable resources were chosen")

    entries_by_pos: list[dict | None] = [None] * len(valid)
    archive_groups: dict[tuple[str, str], list[tuple[int, int, dict, Path]]] = {}
    loose_items: list[tuple[int, int, dict, Path]] = []
    for pos, (i, r, full) in enumerate(valid):
        if r.get("member"):
            key = (r["path"], r.get("container") or "")
            archive_groups.setdefault(key, []).append((pos, i, r, full))
        else:
            loose_items.append((pos, i, r, full))

    done = 0
    for pos, i, r, full in loose_items:
        done += 1
        progress(f"Copying {r['path']} ({done}/{len(resources)})…")
        data = full.read_bytes()
        rid = r.get("id") or f"r{i:02d}"
        name = f"{rid}__{_safe(Path(r['path']).name)}"
        (originals / name).write_bytes(data)
        entries_by_pos[pos] = {
            "id": rid, "path": r["path"], "member": "", "container": r.get("container", ""),
            "format": r["format"], "options": dict(r.get("options") or {}), "language": r.get("language"),
            "original": f"originals/{name}", "sha1": sha1(data), "install": r.get("install") or "replace",
            "strings": r.get("strings", 0),
        }

    for (rel_path, container_kind), items in archive_groups.items():
        first_r = items[0][2]
        full = items[0][3]
        container = container_kind or None
        open_kw = {"game_dir": game_dir} if container in ("ue_pak", "ue_iostore") else {}
        with archives.open_archive(full, container, **open_kw) as ar:
            facts = _archive_facts(game_dir, first_r, ar=ar)
            for pos, i, r, _ in items:
                done += 1
                progress(f"Copying {r.get('member') or r['path']} ({done}/{len(resources)})…")
                data = ar.read(r["member"])
                rid = r.get("id") or f"r{i:02d}"
                name = f"{rid}__{_safe(Path(r.get('member') or r['path']).name)}"
                (originals / name).write_bytes(data)
                entry = {
                    "id": rid, "path": r["path"], "member": r.get("member", ""), "container": r.get("container", ""),
                    "format": r["format"], "options": dict(r.get("options") or {}), "language": r.get("language"),
                    "original": f"originals/{name}", "sha1": sha1(data), "install": r.get("install") or "replace",
                    "strings": r.get("strings", 0),
                }
                if entry["container"] == "ue_iostore" and entry["member"] and "chunk_id" not in entry["options"]:
                    entry["options"]["chunk_id"] = ar.chunk_id_hex(entry["member"])
                entry["archive"] = facts
                entries_by_pos[pos] = entry

    out = [e for e in entries_by_pos if e is not None]
    manifest = {"version": 1, "title": title, "engine": engine, "game_dir": str(game_dir), "source_lang": source_lang,
                "resources": out}
    if any(r["format"] == "renpy" for r in out):
        manifest["renpy_speakers"] = renpy_speakers(game_dir)
    path = src / "manifest.json"
    path.write_text(json.dumps(manifest, indent=1, ensure_ascii=False), encoding="utf-8")
    return path


def renpy_speakers(game_dir: Path) -> dict[str, str]:
    """Every `define x = Character("Name")` of a Ren'Py game (they often sit in a file without dialogue)."""
    fmt = formats.get("renpy")
    out: dict[str, str] = {}
    for f in sorted(Path(game_dir).rglob("*.rpy"))[:2000]:
        try:
            out.update(fmt.speakers(f.read_bytes()))
        except OSError:
            continue
    return out


def _archive_facts(game_dir: Path, r: dict, ar=None) -> dict:
    path = Path(game_dir) / r["path"]
    st = path.stat()
    facts = {"size": st.st_size, "mtime": st.st_mtime}
    if st.st_size <= 1 << 30:
        h = hashlib.sha1()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        facts["sha1"] = h.hexdigest()
    if r.get("container") == "ue_pak":
        if ar is not None:
            facts.update(mount=ar.mount, pak_version=ar.version)
        else:
            with archives.open_archive(path, "ue_pak", game_dir=game_dir) as opened:
                facts.update(mount=opened.mount, pak_version=opened.version)
    elif r.get("container") == "ue_iostore":
        if ar is not None:
            facts.update(mount=ar.mount, toc_version=ar.toc_version)
        else:
            with archives.open_archive(path, "ue_iostore", game_dir=game_dir) as opened:
                facts.update(mount=opened.mount, toc_version=opened.toc_version)
    return facts


class GenericAdapter:
    GAME_ID = GAME_ID
    SOURCE_HINT = SOURCE_HINT
    OPENERS = fbase.STYLE_OPENERS
    CLOSERS = fbase.STYLE_CLOSERS
    KIND_NOTES = KIND_NOTES
    PROMPT_EXTRAS: dict[str, str] = {}
    NOTE_LABEL = "context"
    PROMPT_NOTE_LABEL = "context (id, comment or column from the game's file)"
    GLOSSARY_SEEDS: dict = {}
    BACKUP_SUFFIX = ".localie-original"

    def __init__(self, config: dict, folder: Path):
        self.folder = Path(folder)
        self.config = config
        self.manifest_path = Path(config.get("source_path") or self.folder / MANIFEST)
        self.manifest = self._load(self.manifest_path) if self.manifest_path.is_file() else {"resources": []}
        self._free_breaks = {r["id"] for r in self.manifest.get("resources", [])
                             if formats.get(r["format"]).free_line_breaks}
        fids = sorted({r["format"] for r in self.manifest.get("resources", [])}) or ["json"]
        self.PROTECTED = formats.protected_pattern(fids)
        self.HIGHLIGHT = self.PROTECTED.pattern
        self.MARKUP_HELP = formats.markup_help(fids)
        self.GAME_NAME = self.manifest.get("title") or config.get("name") or GAME_NAME

    @staticmethod
    def _load(path: Path) -> dict:
        return json.loads(Path(path).read_text(encoding="utf-8"))

    # ---- reading --------------------------------------------------------------------------------
    def _resource_data(self, base: Path, r: dict) -> bytes:
        return (base / r["original"]).read_bytes()

    def extract(self, path, written: bool | None = None) -> list[Unit]:
        man_path = Path(path)
        man = self._load(man_path)
        base = man_path.parent
        use_written = man.get("view") == "written" if written is None else written
        speakers: dict = dict(man.get("renpy_speakers") or {})
        renpy_fmt = formats.get("renpy")
        for r in man["resources"]:
            if r["format"] == "renpy":
                speakers.update(renpy_fmt.speakers(self._resource_data(base, r)))
        out: list[Unit] = []
        for r in man["resources"]:
            fmt = formats.get(r["format"])
            opts = dict(r.get("options") or {})
            if use_written:
                opts["view"] = "written"
            if r["format"] == "renpy":
                opts["speakers"] = speakers
            try:
                entries = list(fmt.read(self._resource_data(base, r), opts))
            except fbase.FormatError:
                raise
            except (ValueError, KeyError, IndexError, LookupError, TypeError, UnicodeError, struct.error) as exc:
                raise fbase.FormatError(f"{r.get('member') or r['path']} ({r['format']}): {exc}") from exc
            for e, (scene, order) in zip(entries, sequence.assign(entries)):
                group = f"{r['id']}:{scene}" if scene else ""
                out.append(Unit(f"{r['id']}:{e.key}", e.text, e.note, self._kind(e), group, order, e.speaker))
        return out

    GROUP_LABEL = "Section"   # what a group of lines is called in briefs and prompts

    def group_title(self, grp: str) -> str:
        """'r3:Dialogue/Tavern' -> 'Dialogue/Tavern (dialogue_en.json)': a group as shown to the translator."""
        rid, _, scene = grp.partition(":")
        r = next((x for x in self.manifest.get("resources", []) if x["id"] == rid), None)
        name = Path(r.get("member") or r["path"]).name if r else ""
        return f"{scene} ({name})" if name and name not in scene else scene or grp

    def _kind(self, e) -> str:
        if e.kind == "dev":
            return "dev"
        k = self.classify(e.text)
        if k in ("empty", "dev"):
            return k
        if e.kind:
            return "book" if k == "book" and e.kind in ("description", "dialogue") else e.kind
        for rx, kind in _KEY_KIND:
            if rx.search(e.key.split("#")[0]) and k not in ("book",):
                if kind == "name" and len(e.text.split()) > 12:
                    break
                return kind
        return k

    def classify(self, text: str) -> str:
        t = (text or "").strip()
        if not t:
            return "empty"
        visible = self.PROTECTED.sub(" ", t)
        if not re.search(r"[^\W\d_]", visible):
            return "empty"
        v = visible.strip()
        if " " not in v and (re.fullmatch(r"[A-Za-z0-9]+(?:[_./:-][A-Za-z0-9]+)+", v) or re.fullmatch(r"[a-z]+[A-Z][A-Za-z0-9]*\d+", v)):
            return "dev"   # devText_01, ui.button.ok, path/like/this
        if len(t) > 500 or t.count("\n") >= 3:
            return "book"
        words = v.split()
        if len(words) <= 5 and not re.search(r"[.!?…:;]$", t.rstrip("\"'”’ ")):
            return "name"
        if _FIRST_SECOND.search(visible) or re.search(r"[!?]", visible) or t.startswith(("\"", "“", "'", "-", "—")):
            return "dialogue"
        return "description"

    # ---- writing --------------------------------------------------------------------------------
    def free_line_breaks(self, uid: str) -> bool:
        """May this string's translation have a different number of line breaks than its source?"""
        return uid.split(":", 1)[0] in self._free_breaks

    @staticmethod
    def _norm(text: str) -> str:
        return text.replace("\r\n", "\n")

    def _check_resource_roundtrip(
        self,
        fmt,
        orig_data: bytes,
        opts: dict,
        read_opts: dict,
        baseline: list[tuple[str, str]],
        baseline_has_dups: bool,
        baseline_valid: bool,
        subset: dict[str, str],
    ) -> tuple[bool, dict[str, str | None]]:
        if not subset:
            return True, {}
        try:
            new = fmt.write(orig_data, subset, opts)
            back_entries = list(fmt.read(new, read_opts))
        except Exception:
            return False, {}

        back_list = [(e.key, self._norm(e.text)) for e in back_entries]
        expected = [(k, self._norm(subset[k]) if k in subset else t) for k, t in baseline]

        key_counts: dict[str, int] = {}
        back_map: dict[str, str] = {}
        for k, t in back_list:
            key_counts[k] = key_counts.get(k, 0) + 1
            back_map[k] = t

        has_duplicates = any(c > 1 for c in key_counts.values()) and not baseline_has_dups
        baseline_keys = {k for k, _ in baseline}
        direct_bad: dict[str, str | None] = {}
        for key, text in subset.items():
            if key_counts.get(key, 0) != 1:
                direct_bad[key] = None
            else:
                got = back_map[key]
                if got != self._norm(text):
                    direct_bad[key] = got

        valid_syntax = True
        if baseline_valid:
            try:
                fmt.validate(new, opts)
            except Exception:
                valid_syntax = False

        ok = (
            valid_syntax
            and not direct_bad
            and not has_duplicates
            and back_list == expected
            and all(k in baseline_keys for k in subset)
        )
        return ok, direct_bad

    def stored_as(self, texts: dict[str, str]) -> dict[str, str | None]:
        """What the game's file would hold for these translations, for the ones it cannot hold exactly.

        ``texts``: unit uid -> translation. Each resource that has one of these uids is written (a copy in
        memory, from its original) with them, read back, and compared against the full baseline entry list
        (including untranslated siblings, entry count, order, duplicate keys, and baseline-gated strict
        syntax validation). Returns uid -> the text read back, for every uid that cannot be stored cleanly;
        ``None`` when the entry is lost, breaks syntax, or corrupts sibling entries. An empty dict means
        every text can be stored as written."""
        base = self.manifest_path.parent
        out: dict[str, str | None] = {}
        for r in self.manifest.get("resources", []):
            prefix = r["id"] + ":"
            own = {uid[len(prefix):]: t for uid, t in texts.items() if uid.startswith(prefix)}
            if not own:
                continue
            fmt = formats.get(r["format"])
            opts = dict(r.get("options") or {})
            read_opts = {**opts, "view": "written"}
            try:
                orig_data = self._resource_data(base, r)
                baseline = [(e.key, self._norm(e.text)) for e in fmt.read(orig_data, read_opts)]
            except Exception:
                for key in own:
                    out[prefix + key] = None
                continue
            baseline_has_dups = len({k for k, _ in baseline}) != len(baseline)
            try:
                fmt.validate(orig_data, opts)
                baseline_valid = True
            except Exception:
                baseline_valid = False

            ok, direct_bad = self._check_resource_roundtrip(
                fmt, orig_data, opts, read_opts, baseline, baseline_has_dups, baseline_valid, own
            )
            if ok:
                continue

            if direct_bad:
                remaining = {k: v for k, v in own.items() if k not in direct_bad}
                if not remaining:
                    for key, got in direct_bad.items():
                        out[prefix + key] = got
                    continue
                rem_ok, _ = self._check_resource_roundtrip(
                    fmt, orig_data, opts, read_opts, baseline, baseline_has_dups, baseline_valid, remaining
                )
                if rem_ok:
                    for key, got in direct_bad.items():
                        out[prefix + key] = got
                    continue

            budget = [128]

            def isolate(suspects: list[str]) -> None:
                if not suspects:
                    return
                if len(suspects) == 1:
                    k = suspects[0]
                    _, dbad = self._check_resource_roundtrip(
                        fmt, orig_data, opts, read_opts, baseline, baseline_has_dups, baseline_valid, {k: own[k]}
                    )
                    out[prefix + k] = dbad.get(k, None)
                    return
                if budget[0] <= 0:
                    for k in suspects:
                        out[prefix + k] = None
                    return
                mid = len(suspects) // 2
                left, right = suspects[:mid], suspects[mid:]
                budget[0] -= 2
                left_ok, _ = self._check_resource_roundtrip(
                    fmt, orig_data, opts, read_opts, baseline, baseline_has_dups, baseline_valid,
                    {k: own[k] for k in left},
                )
                right_ok, _ = self._check_resource_roundtrip(
                    fmt, orig_data, opts, read_opts, baseline, baseline_has_dups, baseline_valid,
                    {k: own[k] for k in right},
                )
                if left_ok and right_ok:
                    for k in suspects:
                        out[prefix + k] = None
                    return
                if not left_ok:
                    isolate(left)
                if not right_ok:
                    isolate(right)

            isolate(list(own))
        return out

    def write_resource(self, r: dict, base: Path, texts: dict[str, str]) -> tuple[bytes, dict[str, str | None]]:
        """A resource's bytes with its storable translations, and the strings the file format could not hold
        (uid -> what it would have stored, or None). Unstorable strings keep their original text; if the
        remaining translations still do not verify cleanly, the whole resource stays in its original language."""
        prefix = r["id"] + ":"
        own = {u: t for u, t in texts.items() if u.startswith(prefix)}
        if not own:
            return self.translated_bytes(r, base, {}), {}
        lost = self.stored_as(own)
        if not lost:
            return self.translated_bytes(r, base, own), {}
        keep = {u: t for u, t in own.items() if u not in lost}
        if keep and self.stored_as(keep):
            return self.translated_bytes(r, base, {}), {u: None for u in own}
        return self.translated_bytes(r, base, keep), lost

    def filter_texts(self, texts: dict[str, str]) -> tuple[dict[str, str], dict[str, str | None]]:
        """Filter ``texts`` across all manifest resources using the same round-trip rules as export.

        Returns ``(kept_texts, not_stored)``.
        """
        kept: dict[str, str] = {}
        not_stored: dict[str, str | None] = {}
        for r in self.manifest.get("resources", []):
            prefix = r["id"] + ":"
            own = {u: t for u, t in texts.items() if u.startswith(prefix)}
            if not own:
                continue
            lost = self.stored_as(own)
            if not lost:
                kept.update(own)
                continue
            keep = {u: t for u, t in own.items() if u not in lost}
            if keep and self.stored_as(keep):
                not_stored.update({u: None for u in own})
            else:
                kept.update(keep)
                not_stored.update(lost)
        return kept, not_stored

    def translated_bytes(self, r: dict, base: Path, texts: dict[str, str]) -> bytes:
        prefix = r["id"] + ":"
        own = {uid[len(prefix):]: t for uid, t in texts.items() if uid.startswith(prefix)}
        data = self._resource_data(base, r)
        return formats.get(r["format"]).write(data, own, r.get("options") or {}) if own else data

    def build(self, source_path, out_path, texts: dict[str, str], fast: bool = False) -> dict:
        """Translated copies of every resource in ``<out dir>/files/`` and a manifest at ``out_path``
        pointing at them (so ``extract(out_path)`` reads the result back for verification)."""
        man_path = Path(source_path)
        man = self._load(man_path)
        base = man_path.parent
        out_path = Path(out_path)
        files = out_path.parent / "files"
        files.mkdir(parents=True, exist_ok=True)
        new_resources = []
        replaced = entries = 0
        for r in man["resources"]:
            data = self.translated_bytes(r, base, texts)
            name = Path(r["original"]).name
            (files / name).write_bytes(data)
            n = sum(1 for uid in texts if uid.startswith(r["id"] + ":"))
            replaced += n
            entries += r.get("strings", 0)
            new_resources.append({**r, "original": f"files/{name}"})
        out_path.write_text(json.dumps({**man, "view": "written", "resources": new_resources}, indent=1,
                                       ensure_ascii=False), encoding="utf-8")
        return {"entries": entries, "replaced": replaced, "main": f"{len(new_resources)} files",
                "files": len(new_resources)}

    def install(self, project, built: str, game_dir: str) -> dict:
        """Export all translated files into the game folder."""
        from ...core import gamefiles
        project.update_settings({"game_dir": game_dir})
        return gamefiles.export_to_game(project, reason="install")

    def restore(self, project, game_dir: str, name: str) -> dict:
        """Restore backed-up original files in the game folder."""
        from ...core import gamefiles
        return gamefiles.restore_original(project)

    def install_target(self, game_dir: Path, file_name: str) -> Path:   # used by single-file install only
        return Path(game_dir) / file_name

    def detect_game_dirs(self) -> list[str]:
        d = self.manifest.get("game_dir")
        return [d] if d and Path(d).is_dir() else []


def for_project(config: dict, folder: Path) -> GenericAdapter:
    return GenericAdapter(config, folder)


def context_guide(title: str, engine: dict, resources: list[dict]) -> str:
    """A starter context guide for a game Localie knows nothing about yet."""
    langs = sorted({language.name(r.get("language") or "") for r in resources if r.get("language")})
    files = ", ".join(sorted({Path(r.get("member") or r["path"]).name for r in resources})[:12])
    return (f"# {title}\n\n"
            f"Engine: {engine.get('name', 'unknown')}. Text files: {files}.\n\n"
            "## Setting and tone\n_Describe the game: genre, world, era, tone (serious, humorous, dark…), who the player is._\n\n"
            "## Characters\n_Main characters, how they speak, who uses familiar or polite address with whom._\n\n"
            "## Terminology\n_Game terms and names that must stay consistent (the glossary holds the renderings)._\n"
            + (f"\nThe original text is in {', '.join(langs)}.\n" if langs else ""))
