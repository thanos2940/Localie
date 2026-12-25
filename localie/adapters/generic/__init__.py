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
from collections.abc import Callable, Iterable
from pathlib import Path

from ... import archives, formats
from ...core import pathguard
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
    __slots__ = ("uid", "version", "text", "note", "kind", "group", "order", "speaker", "plural", "plural_forms")

    def __init__(self, uid, text, note="", kind="", group="", order=None, speaker="", plural=None, plural_forms=None):
        self.uid, self.version, self.text = uid, 1, text
        self.note, self.kind, self.group, self.order, self.speaker = note, kind, group, order, speaker
        self.plural, self.plural_forms = plural, plural_forms


def sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)[-80:] or "file"


def read_resource_bytes(game_dir: Path, res: dict) -> bytes:
    """The resource's current bytes in the game (a loose file or an archive member)."""
    path = pathguard.resolve_contained_relative(game_dir, res.get("path"), label="game resource path")
    if not res.get("member"):
        return path.read_bytes()
    with archives.open_archive(path, res.get("container") or None,
                               **({"game_dir": game_dir} if res.get("container") in ("ue_pak", "ue_iostore") else {})) as ar:
        return ar.read(res["member"])


def create_manifest(project_folder: Path, game_dir: str | Path, resources: list[dict], title: str, engine: dict,
                    source_lang: str = "en", progress=lambda m: None) -> Path:
    """Copy the chosen resources out of the game and write ``source/manifest.json``."""
    game_dir = Path(game_dir)
    src = Path(project_folder) / "source"
    originals = src / "originals"
    prepared: list[tuple[int, dict, Path, str, str, Path]] = []
    for i, r in enumerate(resources, 1):
        if not r.get("format"):
            continue
        full = pathguard.resolve_contained_relative(game_dir, r.get("path"), label="game resource path")
        rid = pathguard.validate_resource_id(r.get("id") or f"r{i:02d}")
        name, orig_target = pathguard.build_original_path(originals, rid, r.get("member") or r["path"])
        prepared.append((i, r, full, rid, name, orig_target))
    if not prepared:
        raise ValueError("no readable resources were chosen")
    originals.mkdir(parents=True, exist_ok=True)
    out = []
    archive_info: dict[str, dict] = {}
    for i, r, full, rid, name, orig_target in prepared:
        progress(f"Copying {r.get('member') or r['path']} ({i}/{len(resources)})…")
        data = read_resource_bytes(game_dir, r)
        # Re-verify containment after originals directory exists so symlinked targets cannot escape.
        _, checked_target = pathguard.build_original_path(originals, rid, r.get("member") or r["path"])
        checked_target.write_bytes(data)
        entry = {"id": rid, "path": r["path"], "member": r.get("member", ""), "container": r.get("container", ""),
                 "format": r["format"], "options": dict(r.get("options") or {}), "language": r.get("language"),
                 "original": f"originals/{name}", "sha1": sha1(data), "install": r.get("install") or "replace",
                 "strings": r.get("strings", 0)}
        if entry["container"] == "ue_iostore" and entry["member"] and "chunk_id" not in entry["options"]:
            with archives.open_archive(full, "ue_iostore", game_dir=game_dir) as ar:
                entry["options"]["chunk_id"] = ar.chunk_id_hex(entry["member"])
        if entry["member"]:
            if r["path"] not in archive_info:
                archive_info[r["path"]] = _archive_facts(game_dir, r)
            entry["archive"] = archive_info[r["path"]]
        out.append(entry)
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


def _archive_facts(game_dir: Path, r: dict) -> dict:
    path = pathguard.resolve_contained_relative(game_dir, r.get("path"), label="game archive path")
    st = path.stat()
    facts = {"size": st.st_size, "mtime": st.st_mtime}
    if st.st_size <= 1 << 30:
        h = hashlib.sha1()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        facts["sha1"] = h.hexdigest()
    if r.get("container") == "ue_pak":
        with archives.open_archive(path, "ue_pak", game_dir=game_dir) as ar:
            facts.update(mount=ar.mount, pak_version=ar.version)
    elif r.get("container") == "ue_iostore":
        with archives.open_archive(path, "ue_iostore", game_dir=game_dir) as ar:
            facts.update(mount=ar.mount, toc_version=ar.toc_version)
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
        self.manifest_path = self._resolve_manifest_path(config.get("source_path"))
        self.manifest = self._load(self.manifest_path) if self.manifest_path.is_file() else {"resources": []}
        resources = self.manifest.get("resources", [])
        self._resource_formats: dict[str, fbase.Format] = {
            r["id"]: formats.get(r["format"]) for r in resources
        }
        self._free_breaks = {r["id"] for r in resources
                             if self._resource_formats[r["id"]].free_line_breaks}
        fids = sorted({r["format"] for r in resources}) or ["json"]
        self._formats = [formats.get(fid) for fid in fids]
        self._protected_by_fid: dict[str, re.Pattern] = {
            fid: formats.protected_pattern([fid]) for fid in fids
        }
        self._markup_validators = self._collect_markup_validators(self._formats)
        self._text_extractors = self._collect_text_extractors(self._formats)
        self.PROTECTED = formats.protected_pattern(fids)
        self.HIGHLIGHT = self.PROTECTED.pattern
        self.MARKUP_HELP = formats.markup_help(fids)
        self.GAME_NAME = self.manifest.get("title") or config.get("name") or GAME_NAME

    def _format_for(self, uid: str | None) -> fbase.Format | None:
        if not uid:
            return None
        return self._resource_formats.get(uid.split(":", 1)[0])

    def protected_for(self, uid: str | None = None) -> re.Pattern:
        fmt = self._format_for(uid)
        if fmt is not None:
            return self._protected_by_fid[fmt.id]
        return self.PROTECTED

    @staticmethod
    def _collect_markup_validators(fmts: list[fbase.Format]) -> tuple:
        validators = []
        seen: set = set()
        for fmt in fmts:
            fn = type(fmt).validate_markup
            if fn is fbase.Format.validate_markup:
                if fbase.PH_PRINTF not in fmt.placeholders:
                    continue
                idx = fmt.placeholders.index(fbase.PH_PRINTF)
                key = (fn, fmt.placeholders[:idx])
            else:
                key = (fn, ())
            if key not in seen:
                seen.add(key)
                validators.append(fmt.validate_markup)
        return tuple(validators)

    @staticmethod
    def _collect_text_extractors(fmts: list[fbase.Format]) -> tuple:
        extractors = []
        seen: set = set()
        for fmt in fmts:
            fn = type(fmt).extract_translatable
            if fn is fbase.Format.extract_translatable or fn in seen:
                continue
            seen.add(fn)
            extractors.append(fmt.extract_translatable)
        return tuple(extractors)

    def validate_markup(self, source: str, target: str, uid: str | None = None) -> tuple[list[dict], set[str]]:
        fmt = self._format_for(uid)
        if fmt is not None:
            res = fmt.validate_markup(source, target)
            if not res:
                return [], set()
            fmt_issues, fmt_handled = res
            return list(fmt_issues), set(fmt_handled) if fmt_handled else set()
        if not self._markup_validators:
            return [], set()
        issues: list[dict] = []
        seen_issues: set[tuple[str, str, str]] = set()
        handled: set[str] = set()
        for fn in self._markup_validators:
            res = fn(source, target)
            if not res:
                continue
            fmt_issues, fmt_handled = res
            for item in fmt_issues:
                sig = (item["level"], item["code"], item["msg"])
                if sig not in seen_issues:
                    seen_issues.add(sig)
                    issues.append(item)
            if fmt_handled:
                handled.update(fmt_handled)
        return issues, handled

    def extract_translatable(self, text: str, uid: str | None = None) -> str:
        fmt = self._format_for(uid)
        if fmt is not None:
            return fmt.extract_translatable(text)
        out = text
        for fn in self._text_extractors:
            out = fn(out)
        return out

    def _resolve_manifest_path(self, path: str | Path | None) -> Path:
        if not path:
            return self.folder / MANIFEST
        p = Path(path)
        if not p.is_absolute():
            return self.folder / p
        return p

    @staticmethod
    def _load(path: Path) -> dict:
        return json.loads(Path(path).read_text(encoding="utf-8"))

    # ---- reading --------------------------------------------------------------------------------
    def _resource_data(self, base: Path, r: dict, overrides: dict[str, bytes] | None = None) -> bytes:
        if overrides:
            if r["id"] in overrides:
                return overrides[r["id"]]
            if r["original"] in overrides:
                return overrides[r["original"]]
        return pathguard.resolve_contained_relative(base, r["original"], label="manifest original").read_bytes()

    def extract(self, path, written: bool | None = None, overrides: dict[str, bytes] | None = None) -> list[Unit]:
        man_path = self._resolve_manifest_path(path)
        man = self._load(man_path)
        base = man_path.parent
        use_written = man.get("view") == "written" if written is None else written
        speakers: dict = dict(man.get("renpy_speakers") or {})
        renpy_fmt = formats.get("renpy")
        for r in man["resources"]:
            if r["format"] == "renpy":
                speakers.update(renpy_fmt.speakers(self._resource_data(base, r, overrides)))
        out: list[Unit] = []
        for r in man["resources"]:
            fmt = formats.get(r["format"])
            opts = dict(r.get("options") or {})
            if self.config.get("target_code") and "target_code" not in opts:
                opts["target_code"] = self.config["target_code"]
            if use_written:
                opts["view"] = "written"
            if r["format"] == "renpy":
                opts["speakers"] = speakers
            try:
                entries = list(fmt.read(self._resource_data(base, r, overrides), opts))
            except fbase.FormatError:
                raise
            except (ValueError, KeyError, IndexError, LookupError, TypeError, UnicodeError, struct.error) as exc:
                raise fbase.FormatError(f"{r.get('member') or r['path']} ({r['format']}): {exc}") from exc
            for e, (scene, order) in zip(entries, sequence.assign(entries)):
                group = f"{r['id']}:{scene}" if scene else ""
                out.append(Unit(
                    f"{r['id']}:{e.key}", e.text, e.note, self._kind(e), group, order, e.speaker,
                    plural=getattr(e, "plural", None), plural_forms=getattr(e, "plural_forms", None),
                ))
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
        visible = self.PROTECTED.sub(" ", self.extract_translatable(t))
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
    def _norm(text: str | dict[str, str]):
        if isinstance(text, dict):
            return {k: v.replace("\r\n", "\n") for k, v in text.items() if v}
        return text.replace("\r\n", "\n")

    @classmethod
    def _entry_val(cls, e, want=None):
        if isinstance(want, dict):
            pf = getattr(e, "plural_forms", None)
            return cls._norm(pf) if isinstance(pf, dict) else {}
        return cls._norm(e.text)

    @staticmethod
    def _group_texts_by_resource(texts: dict[str, str], resources: list[dict] | None = None) -> dict[str, dict[str, str]]:
        """Partition ``{rid:key -> text}`` into ``{rid -> {key -> text}}`` in a single O(N) pass."""
        if not texts:
            return {}
        if resources and any(":" in r["id"] for r in resources):
            grouped: dict[str, dict[str, str]] = {}
            for r in resources:
                prefix = r["id"] + ":"
                own = {uid[len(prefix):]: t for uid, t in texts.items() if uid.startswith(prefix)}
                if own:
                    grouped[r["id"]] = own
            return grouped
        grouped = {}
        for uid, text in texts.items():
            rid, sep, key = uid.partition(":")
            if sep:
                grouped.setdefault(rid, {})[key] = text
        return grouped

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
    ) -> tuple[bool, dict[str, str | None], bytes | None, list[tuple[str, str]] | None]:
        if not subset:
            return True, {}, orig_data, baseline
        try:
            new = fmt.write(orig_data, subset, opts)
            back_entries = list(fmt.read(new, read_opts))
        except Exception:
            return False, {}, None, None

        back_by_key_entries: dict[str, list] = {}
        for e in back_entries:
            back_by_key_entries.setdefault(e.key, []).append(e)

        back_list = [(e.key, self._entry_val(e, subset.get(e.key))) for e in back_entries]
        expected = [
            (k, self._norm(subset[k]) if k in subset else t)
            for k, t in baseline
        ]

        baseline_counts: dict[str, int] = {}
        for k, _ in baseline:
            baseline_counts[k] = baseline_counts.get(k, 0) + 1

        back_values: dict[str, list] = {}
        for k, t in back_list:
            back_values.setdefault(k, []).append(t)

        has_duplicates = any(
            len(vals) > 1 and len(vals) != baseline_counts.get(k, 0)
            for k, vals in back_values.items()
        )
        direct_bad: dict[str, str | None] = {}
        for key, text in subset.items():
            expected_count = baseline_counts.get(key, 0)
            vals = back_values.get(key, [])
            if expected_count == 0 or len(vals) != expected_count:
                direct_bad[key] = None
            else:
                want = self._norm(text)
                mismatch = next((v for v in vals if v != want), None)
                if mismatch is not None:
                    direct_bad[key] = json.dumps(mismatch, ensure_ascii=False) if isinstance(mismatch, dict) else mismatch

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
            and all(k in baseline_counts for k in subset)
        )
        return ok, direct_bad, (new if ok else None), (back_list if ok else None)

    def _verify_resource(
        self,
        r: dict,
        base: Path,
        own: dict[str, str],
        *,
        keep_fallback: bool = True,
        catch_read_errors: bool = False,
    ) -> tuple[bytes | None, dict[str, str], dict[str, str | None], list[tuple[str, str]] | None, list[tuple[str, str]] | None]:
        """Verify and render one resource with its unprefixed translations ``own``.

        Returns ``(verified_bytes, kept_own, lost_prefixed, baseline, back_list)``.
        Clean resources are written and parsed once, returning the verified bytes directly.
        """
        prefix = r["id"] + ":"
        if catch_read_errors:
            try:
                orig_data = self._resource_data(base, r)
            except Exception:
                return None, {}, {prefix + k: None for k in own}, None, None
        else:
            orig_data = self._resource_data(base, r)

        if not own:
            return orig_data, {}, {}, None, None

        fmt = formats.get(r["format"])
        opts = dict(r.get("options") or {})
        if self.config.get("target_code") and "target_code" not in opts:
            opts["target_code"] = self.config["target_code"]
        read_opts = {**opts, "view": "written"}
        try:
            baseline = [(e.key, self._norm(e.text)) for e in fmt.read(orig_data, read_opts)]
        except Exception:
            return orig_data, {}, {prefix + k: None for k in own}, None, None

        baseline_has_dups = len({k for k, _ in baseline}) != len(baseline)
        try:
            fmt.validate(orig_data, opts)
            baseline_valid = True
        except Exception:
            baseline_valid = False

        ok, direct_bad, verified_bytes, back_list = self._check_resource_roundtrip(
            fmt, orig_data, opts, read_opts, baseline, baseline_has_dups, baseline_valid, own
        )
        if ok:
            return verified_bytes, own, {}, baseline, back_list

        if direct_bad:
            remaining = {k: v for k, v in own.items() if k not in direct_bad}
            lost_prefixed = {prefix + k: got for k, got in direct_bad.items()}
            if not remaining:
                return orig_data, {}, lost_prefixed, baseline, baseline
            rem_ok, _, rem_bytes, rem_back = self._check_resource_roundtrip(
                fmt, orig_data, opts, read_opts, baseline, baseline_has_dups, baseline_valid, remaining
            )
            if rem_ok:
                return rem_bytes, remaining, lost_prefixed, baseline, rem_back

        lost_keys: dict[str, str | None] = {}
        budget = [128]

        def isolate(suspects: list[str]) -> None:
            if not suspects:
                return
            if len(suspects) == 1:
                k = suspects[0]
                _, dbad, _, _ = self._check_resource_roundtrip(
                    fmt, orig_data, opts, read_opts, baseline, baseline_has_dups, baseline_valid, {k: own[k]}
                )
                lost_keys[k] = dbad.get(k, None)
                return
            if budget[0] <= 0:
                for k in suspects:
                    lost_keys[k] = None
                return
            mid = len(suspects) // 2
            left, right = suspects[:mid], suspects[mid:]
            budget[0] -= 2
            left_ok, _, _, _ = self._check_resource_roundtrip(
                fmt, orig_data, opts, read_opts, baseline, baseline_has_dups, baseline_valid,
                {k: own[k] for k in left},
            )
            right_ok, _, _, _ = self._check_resource_roundtrip(
                fmt, orig_data, opts, read_opts, baseline, baseline_has_dups, baseline_valid,
                {k: own[k] for k in right},
            )
            if left_ok and right_ok:
                for k in suspects:
                    lost_keys[k] = None
                return
            if not left_ok:
                isolate(left)
            if not right_ok:
                isolate(right)

        isolate(list(own))
        lost_prefixed = {prefix + k: got for k, got in lost_keys.items()}
        if not keep_fallback:
            return orig_data, {}, lost_prefixed, baseline, None

        keep = {k: v for k, v in own.items() if k not in lost_keys}
        if not keep:
            return orig_data, {}, lost_prefixed, baseline, baseline
        keep_ok, _, keep_bytes, keep_back = self._check_resource_roundtrip(
            fmt, orig_data, opts, read_opts, baseline, baseline_has_dups, baseline_valid, keep
        )
        if keep_ok:
            return keep_bytes, keep, lost_prefixed, baseline, keep_back
        return orig_data, {}, {prefix + k: None for k in own}, baseline, baseline

    def stored_as(self, texts: dict[str, str]) -> dict[str, str | None]:
        """What the game's file would hold for these translations, for the ones it cannot hold exactly.

        ``texts``: unit uid -> translation. Each resource that has one of these uids is written (a copy in
        memory, from its original) with them, read back, and compared against the full baseline entry list
        (including untranslated siblings, entry count, order, duplicate keys, and baseline-gated strict
        syntax validation). Returns uid -> the text read back, for every uid that cannot be stored cleanly;
        ``None`` when the entry is lost, breaks syntax, or corrupts sibling entries. An empty dict means
        every text can be stored as written."""
        base = self.manifest_path.parent
        resources = self.manifest.get("resources", [])
        by_res = self._group_texts_by_resource(texts, resources)
        out: dict[str, str | None] = {}
        for r in resources:
            own = by_res.get(r["id"])
            if not own:
                continue
            _, _, lost, _, _ = self._verify_resource(
                r, base, own, keep_fallback=False, catch_read_errors=True
            )
            out.update(lost)
        return out

    def stored_as_stream(
        self,
        fetch_prefix: Callable[[str, str], Iterable[tuple[str, str]]],
    ) -> dict[str, str | None]:
        """Verify translated texts one manifest resource at a time.

        Calls ``fetch_prefix(lower_bound, upper_bound)`` for each resource prefix ``f"{rid}:"``
        (with exclusive upper bound ``f"{rid};"``) to stream ``(uid, target)`` pairs for that
        resource only, verifies that resource, records only failing uids, and discards the
        resource's text dictionary before moving to the next resource.
        """
        base = self.manifest_path.parent
        resources = self.manifest.get("resources", [])
        out: dict[str, str | None] = {}
        for r in resources:
            rid = r["id"]
            prefix = rid + ":"
            upper = rid + ";"
            own = {
                uid[len(prefix):]: target
                for uid, target in fetch_prefix(prefix, upper)
                if uid.startswith(prefix)
            }
            if not own:
                continue
            _, _, lost, _, _ = self._verify_resource(
                r, base, own, keep_fallback=False, catch_read_errors=True
            )
            del own
            out.update(lost)
        return out

    def write_resource(self, r: dict, base: Path, texts: dict[str, str]) -> tuple[bytes, dict[str, str | None]]:
        """A resource's bytes with its storable translations, and the strings the file format could not hold
        (uid -> what it would have stored, or None). Unstorable strings keep their original text; if the
        remaining translations still do not verify cleanly, the whole resource stays in its original language."""
        prefix = r["id"] + ":"
        own = {uid[len(prefix):]: t for uid, t in texts.items() if uid.startswith(prefix)}
        if not own:
            return self._resource_data(base, r), {}
        verified_bytes, _, lost, _, _ = self._verify_resource(r, base, own, keep_fallback=True)
        assert verified_bytes is not None
        return verified_bytes, lost

    def filter_texts(self, texts: dict[str, str]) -> tuple[dict[str, str], dict[str, str | None]]:
        """Filter ``texts`` across all manifest resources using the same round-trip rules as export.

        Returns ``(kept_texts, not_stored)``.
        """
        base = self.manifest_path.parent
        resources = self.manifest.get("resources", [])
        by_res = self._group_texts_by_resource(texts, resources)
        kept: dict[str, str] = {}
        not_stored: dict[str, str | None] = {}
        for r in resources:
            own = by_res.get(r["id"])
            if not own:
                continue
            prefix = r["id"] + ":"
            _, kept_own, lost, _, _ = self._verify_resource(
                r, base, own, keep_fallback=True, catch_read_errors=True
            )
            for k, v in kept_own.items():
                kept[prefix + k] = v
            not_stored.update(lost)
        return kept, not_stored

    def translated_bytes(self, r: dict, base: Path, texts: dict[str, str], *, _own: dict[str, str] | None = None) -> bytes:
        if _own is None:
            prefix = r["id"] + ":"
            own = {uid[len(prefix):]: t for uid, t in texts.items() if uid.startswith(prefix)}
        else:
            own = _own
        data = self._resource_data(base, r)
        opts = dict(r.get("options") or {})
        if self.config.get("target_code") and "target_code" not in opts:
            opts["target_code"] = self.config["target_code"]
        return formats.get(r["format"]).write(data, own, opts) if own else data

    def build(self, source_path, out_path, texts: dict[str, str], fast: bool = False) -> dict:
        """Translated copies of every resource in ``<out dir>/files/`` and a manifest at ``out_path``
        pointing at them (so ``extract(out_path)`` reads the result back for verification)."""
        man_path = self._resolve_manifest_path(source_path)
        man = self._load(man_path)
        base = man_path.parent
        out_path = Path(out_path)
        files = out_path.parent / "files"
        files.mkdir(parents=True, exist_ok=True)
        resources = man["resources"]
        by_res = self._group_texts_by_resource(texts, resources)
        new_resources = []
        replaced = entries = 0
        for r in resources:
            own = by_res.get(r["id"], {})
            data = self.translated_bytes(r, base, texts, _own=own)
            name = Path(r["original"]).name
            out_file = pathguard.resolve_contained_relative(files, name, label="build output file")
            out_file.write_bytes(data)
            replaced += len(own)
            entries += r.get("strings", 0)
            new_resources.append({**r, "original": f"files/{name}"})
        out_path.write_text(json.dumps({**man, "view": "written", "resources": new_resources}, indent=1,
                                       ensure_ascii=False), encoding="utf-8")
        return {"entries": entries, "replaced": replaced, "main": f"{len(new_resources)} files",
                "files": len(new_resources)}

    def build_verified(
        self,
        source_path,
        out_path,
        texts: dict[str, str],
        progress=lambda m: None,
    ) -> tuple[dict, dict[str, str | None], int]:
        """Single-pass verified build: filters, writes, and verifies each resource once without
        running ``sequence.assign()`` or ``classify()``."""
        from ...core.build import verify_entries

        class _Pair:
            __slots__ = ("uid", "text")

            def __init__(self, uid: str, text: str):
                self.uid = uid
                self.text = text

        man_path = Path(source_path)
        man = self._load(man_path)
        base = man_path.parent
        out_path = Path(out_path)
        files = out_path.parent / "files"
        files.mkdir(parents=True, exist_ok=True)
        resources = man["resources"]
        by_res = self._group_texts_by_resource(texts, resources)

        new_resources = []
        not_stored: dict[str, str | None] = {}
        replaced = entries = mismatches = 0
        for r in resources:
            own = by_res.get(r["id"], {})
            verified_bytes, kept_own, lost, baseline, back_list = self._verify_resource(
                r, base, own, keep_fallback=True
            )
            assert verified_bytes is not None
            name = Path(r["original"]).name
            out_file = pathguard.resolve_contained_relative(files, name, label="build output file")
            out_file.write_bytes(verified_bytes)
            replaced += len(kept_own)
            entries += r.get("strings", 0)
            not_stored.update(lost)
            if baseline is not None and back_list is not None:
                prefix = r["id"] + ":"
                orig_pairs = [_Pair(prefix + k, t) for k, t in baseline]
                back_pairs = [_Pair(prefix + k, t) for k, t in back_list]
                kept_prefixed = {prefix + k: v for k, v in kept_own.items()}
                mismatches += verify_entries(orig_pairs, back_pairs, kept_prefixed)
            new_resources.append({**r, "original": f"files/{name}"})

        progress("Verifying the new file…")
        out_path.write_text(
            json.dumps({**man, "view": "written", "resources": new_resources}, indent=1, ensure_ascii=False),
            encoding="utf-8",
        )
        report = {
            "entries": entries,
            "replaced": replaced,
            "main": f"{len(new_resources)} files",
            "files": len(new_resources),
        }
        return report, not_stored, mismatches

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
        return pathguard.resolve_contained_relative(game_dir, file_name, label="install target")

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
