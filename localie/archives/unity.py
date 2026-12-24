"""Unity serialized files (``resources.assets``, ``sharedassetsN.assets``, ``levelN``, ``data.unity3d``) and
asset bundles, seen as archives of text documents.

Unity keeps text inside objects, not files, so the "members" here are made up:

  ``I2/<name>.<id>.unitytext``           an I2 Localization language source (every term in every language)
  ``StringTable/<name>.<id>.unitytext``  a Unity Localization string table (one language)
  ``Mono/<Class>.unitytext``             the string fields of every object of one script class in this file
  ``UIText/<Class>.unitytext``           text typed straight into UI components (Text, TextMeshPro, TextMesh)
  ``TextAsset/<name>.<id>.<ext>``        a text file stored as an asset (CSV, JSON, XML, plain text), as it is

A ``.unitytext`` member is a small JSON document (see ``formats/unitytext.py``) with one row per string:
the object it is in, the field path (or the term), its language when the field is per language, the text.
``rebuild`` puts changed rows back into the objects and saves the file; everything else is written by
UnityPy as it was read.

Script objects (MonoBehaviours) do not say how their data is laid out. The layout comes from the game's
own code: ``Managed/*.dll`` (Mono) or ``GameAssembly.dll`` + ``global-metadata.dat`` (IL2CPP), read by
the ``TypeTreeGeneratorAPI`` package. Needs ``UnityPy``; both are optional installs.
"""
from __future__ import annotations

import atexit
import json
import os
import re
import struct
import tempfile
import threading
import time
from pathlib import Path

from ..formats import language
from .base import Archive, ArchiveError, Member

INSTALL_HINT = ("Unity assets: install the reader once with "
                "'.venv\\Scripts\\python.exe -m pip install UnityPy TypeTreeGeneratorAPI'")
DOC_EXT = ".unitytext"
UI_CLASSES = {"Text": ("m_Text",), "TextMeshProUGUI": ("m_text",), "TextMeshPro": ("m_text",), "TextMesh": ("m_Text",),
              "UILabel": ("mText",), "SuperTextMesh": ("_text",)}
NATIVE_TEXT_TYPES = {"TextMesh"}
I2_CLASSES = {"LanguageSourceAsset", "LanguageSource"}
MAX_TEXT_ASSET = 64 * 1024 * 1024
# a script class is worth reading when its own name or one of its string fields says "text for the player"
TEXT_WORDS = re.compile(r"text|message|dialog|subtitle|locali[sz]|translat|caption|descri|title|tooltip|label|sentence"
                        r"|story|quest|lore|hint|tutorial|content|speech|line|note|journal|letter|credit|objective"
                        r"|question|answer|choice|option|prompt|display|header|body|name", re.I)
_SKIP_FIELDS = {"m_Name", "m_AssemblyName", "m_ClassName", "m_Namespace"}
_GENERATORS_LOCK = threading.Lock()
_GENERATORS: dict[str, object] = {}
_GENERATOR_LAST_USED: dict[str, float] = {}
_MAX_GENERATORS = 4
_GENERATOR_IDLE_TTL = 300.0


def have_unitypy() -> bool:
    try:
        import UnityPy  # noqa: F401
        return True
    except Exception:
        return False


def dumps(doc: dict) -> bytes:
    """The one way a document is written, so that reading a rebuilt file gives the same bytes."""
    return json.dumps(doc, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def looks_like_unity(path: Path, head: bytes) -> bool:
    if head[:7] in (b"UnityFS", b"UnityWe", b"UnityRa", b"UnityAr"):
        return True
    name = path.name.lower()
    in_data = path.parent.name.lower().endswith("_data")
    return name.endswith(".assets") or (in_data and (re.fullmatch(r"level\d+|maindata|globalgamemanagers", name) is not None))


def game_root(path: Path) -> Path | None:
    """The folder with ``<Game>_Data`` in it, going up from a file inside the game."""
    for d in Path(path).resolve().parents:
        if d.name.lower().endswith("_data"):
            return d.parent
        try:
            if any(c.name.lower().endswith("_data") and c.is_dir() for c in d.iterdir()):
                return d
        except OSError:
            return None
    return None


def _close_generator_quietly(gen: object) -> None:
    close_fn = getattr(gen, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass


def _evict_generators_locked(now: float, *, keep_key: str | None = None) -> list[object]:
    to_close: list[object] = []
    # Prune timestamps for entries removed externally (e.g., in tests)
    for stale in [k for k in _GENERATOR_LAST_USED if k not in _GENERATORS]:
        _GENERATOR_LAST_USED.pop(stale, None)

    if _GENERATOR_IDLE_TTL >= 0:
        expired = [
            k for k in list(_GENERATORS)
            if k != keep_key and k in _GENERATOR_LAST_USED and (now - _GENERATOR_LAST_USED[k]) > _GENERATOR_IDLE_TTL
        ]
        for k in expired:
            gen = _GENERATORS.pop(k, None)
            _GENERATOR_LAST_USED.pop(k, None)
            if gen is not None:
                to_close.append(gen)

    max_entries = max(1, int(_MAX_GENERATORS))
    while len(_GENERATORS) > max_entries:
        evict_key = next((k for k in _GENERATORS if k != keep_key), None)
        if evict_key is None:
            break
        gen = _GENERATORS.pop(evict_key, None)
        _GENERATOR_LAST_USED.pop(evict_key, None)
        if gen is not None:
            to_close.append(gen)

    return to_close


def close_all_generators() -> int:
    """Close and remove all cached Unity layout workers. Returns the number closed."""
    with _GENERATORS_LOCK:
        gens = list(_GENERATORS.values())
        _GENERATORS.clear()
        _GENERATOR_LAST_USED.clear()
    for gen in gens:
        _close_generator_quietly(gen)
    return len(gens)


def prune_idle_generators() -> int:
    """Close any cached Unity layout workers that have been idle longer than ``_GENERATOR_IDLE_TTL``."""
    now = time.monotonic()
    with _GENERATORS_LOCK:
        to_close = _evict_generators_locked(now)
    for gen in to_close:
        _close_generator_quietly(gen)
    return len(to_close)


atexit.register(close_all_generators)


def _generator(root: Path | None, unity_version: str):
    """The layout source for a game's script classes (cached per game, bounded & idle-evicted), or None."""
    if root is None:
        return None
    key = str(root).lower()
    now = time.monotonic()
    with _GENERATORS_LOCK:
        gen = _GENERATORS.pop(key, None)
        if gen is None:
            from .unity_layouts import Layouts
            gen = Layouts(root, unity_version)
        _GENERATORS[key] = gen
        _GENERATOR_LAST_USED[key] = now
        to_close = _evict_generators_locked(now, keep_key=key)
    for old in to_close:
        _close_generator_quietly(old)
    return gen


def _safe(name: str) -> str:
    return re.sub(r"[^\w.()\- ]+", "_", name or "").strip()[:80] or "unnamed"


def _string_fields(node, prefix: str = "", out: list | None = None, depth: int = 0) -> list[str]:
    """Paths of the string fields in a type tree ('Messages.*.English')."""
    out = [] if out is None else out
    if depth > 12 or len(out) > 400:
        return out
    for child in getattr(node, "m_Children", None) or []:
        name, typ = child.m_Name, child.m_Type
        if name in _SKIP_FIELDS and not prefix:
            continue
        if typ == "string":
            out.append(prefix + name)
        elif name == "Array":
            for item in child.m_Children[1:]:
                if item.m_Type == "string":
                    out.append(prefix + "*")
                else:
                    _string_fields(item, prefix + "*.", out, depth + 1)
        elif not typ.startswith("PPtr"):
            _string_fields(child, prefix + name + ".", out, depth + 1)
    return out


_ENGINE_CLASSES = re.compile(r"^(UnityEngine|UnityEditor|Unity|TMPro|Cinemachine|DG|Rewired|I2|Steamworks|FMOD|FMODUnity"
                             r"|AK|Photon|Sirenix|UnityStandardAssets|Febucci)\.")


def _wanted(full_name: str, fields: list[str]) -> bool:
    """Is this script class worth reading: it has string fields and it (or one of them) is named like text."""
    if not fields or _ENGINE_CLASSES.match(full_name):
        return False
    cls = full_name.rsplit(".", 1)[-1]
    if TEXT_WORDS.search(cls):
        return True
    last = [f.rsplit(".", 1)[-1] for f in fields]
    if sum(1 for f in last if language.from_token(f.lower())) >= 2:
        return True
    return any(TEXT_WORDS.search(f) for f in last)


def _strings(value, path: str, out: list) -> None:
    if isinstance(value, str):
        if value.strip():
            out.append((path, value))
    elif isinstance(value, dict):
        for k, v in value.items():
            if not (k in _SKIP_FIELDS and not path) and not (isinstance(v, dict) and "m_PathID" in v):
                _strings(v, f"{path}.{k}" if path else k, out)
    elif isinstance(value, list):
        for i, v in enumerate(value):
            if isinstance(v, (str, dict, list)):
                _strings(v, f"{path}.{i}" if path else str(i), out)


def _set_path(tree, path: str, text: str) -> bool:
    parts = path.split(".")
    node = tree
    try:
        for p in parts[:-1]:
            node = node[int(p)] if isinstance(node, list) else node[p]
        last = parts[-1]
        if isinstance(node, list):
            if not isinstance(node[int(last)], str):
                return False
            node[int(last)] = text
        else:
            if not isinstance(node.get(last), str):
                return False
            node[last] = text
        return True
    except (KeyError, IndexError, ValueError, TypeError, AttributeError):
        return False


def _lang_fields(rows: list[dict]) -> None:
    """Mark rows whose last field is a language name when the same parent has several of them
    (``Messages.3.English`` / ``Messages.3.French``): add ``"l": code`` and drop the language from the path."""
    groups: dict[tuple, list] = {}
    for r in rows:
        parent, _, last = r["p"].rpartition(".")
        code = language.from_token(last.lower())
        if code and parent:
            groups.setdefault((r.get("f", 0), r["o"], parent), []).append((r, code))
    per_language = set()
    for key, members in groups.items():
        if len({c for _, c in members}) >= 2:
            per_language.add(key)
            for r, code in members:
                r["l"] = code
    for r in rows:      # a sibling of language fields with a name this module does not know: still not the source
        parent, _, last = r["p"].rpartition(".")
        if "l" not in r and (r.get("f", 0), r["o"], parent) in per_language:
            r["l"] = "?" + last.lower()


def _guess_ext(data: bytes) -> str:
    head = data[:2000].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head[:1] in (b"{", b"["):
        return ".json"
    if head[:1] == b"<":
        return ".xml"
    lines = head.split(b"\n")[:8]
    if len(lines) >= 2 and all(line.count(b"\t") >= 1 for line in lines[:-1] if line.strip()):
        return ".tsv"
    if len(lines) >= 2 and all(line.count(b",") >= 1 or line.count(b";") >= 1 for line in lines[:-1] if line.strip()):
        return ".csv"
    return ".txt"


class UnityAssets(Archive):
    kind = "unity"
    label = "Unity assets"
    install = "archive"

    collect_on_close = True    # a scan of hundreds of files sets this to False and collects once at the end
    _script_errors = 0
    _reported_script_errors = 0

    def __init__(self, path):
        super().__init__(path)
        try:
            import UnityPy
            from UnityPy.helpers import TypeTreeHelper
        except Exception:
            raise ArchiveError(INSTALL_HINT) from None
        # UnityPy's C reader crashes the whole process when a generated layout does not fit an object;
        # the Python reader raises an error instead, which costs speed but never takes Localie down
        TypeTreeHelper.read_typetree_boost = False
        try:
            # from memory, not from an open file: the game's file must stay free to be replaced; other files
            # this one points to (the scripts in globalgamemanagers.assets) are found next to it
            self.env = UnityPy.Environment()
            self.env.path = str(self.path.parent)
            loaded = self.env.load_file(self.path.read_bytes(), self.env, str(self.path))
            if loaded is not None:
                self.env.files[self.path.name] = loaded
        except Exception as exc:
            raise ArchiveError(f"{self.path.name}: not a Unity file UnityPy can read ({exc})") from None
        if not hasattr(loaded, "save") or not hasattr(loaded, "files") and not hasattr(loaded, "objects"):
            raise ArchiveError(f"{self.path.name}: not a Unity file")
        self.file = loaded
        self.root = game_root(self.path)
        self.problems: list[str] = []
        self._script_errors = 0
        self._reported_script_errors = 0
        self._index: dict[str, dict] | None = None
        self._file_idx: dict[int, int] = {}
        self._scripts: dict[tuple, tuple] = {}
        self._obj_script: dict[tuple, tuple | None] = {}
        self._nodes: dict[tuple, object] = {}

    def _record_problem(self, msg: str) -> None:
        if msg and msg not in self.problems and len(self.problems) < 12:
            self.problems.append(msg)

    def _record_skips(self, label: str, count: int) -> None:
        if count > 0:
            noun = label if count == 1 else f"{label}s"
            self._record_problem(f"{self.path.name}: skipped {count} unreadable {noun}")

    def _flush_script_errors(self) -> None:
        delta = self._script_errors - self._reported_script_errors
        if delta > 0:
            self._reported_script_errors = self._script_errors
            self._record_skips("script reference", delta)

    def close(self) -> None:
        """Let go of the files UnityPy opened (this one's neighbours) so they can be replaced or deleted."""
        import gc
        self.env = self.file = None
        self._index = None
        self._file_idx.clear()
        self._scripts.clear()
        self._obj_script.clear()
        self._nodes.clear()
        if self.collect_on_close:
            gc.collect()

    # ---- finding the text objects ---------------------------------------------------------------
    def _script(self, obj) -> tuple[str, str, str] | None:
        """(assembly, full class name, class name) of a MonoBehaviour. Asked twice per object (text, then
        fonts), so the answer is kept: reading an object's header again costs as much as the first time."""
        own = (id(obj.assets_file), obj.path_id)
        if own in self._obj_script:
            return self._obj_script[own]
        try:
            ptr = obj.read(check_read=False).m_Script
            key = (id(obj.assets_file), ptr.m_FileID, ptr.m_PathID)
            if key not in self._scripts:
                shared = self._shared_key(obj, ptr)
                if shared is not None and shared in _SCRIPT_NAMES:
                    self._scripts[key] = _SCRIPT_NAMES[shared]
                else:
                    s = ptr.read()   # opens the file that holds the script, for every asset file anew
                    ns = getattr(s, "m_Namespace", "") or ""
                    self._scripts[key] = (s.m_AssemblyName, f"{ns}.{s.m_ClassName}" if ns else s.m_ClassName, s.m_ClassName)
                    if shared is not None:
                        if len(_SCRIPT_NAMES) > 400_000:
                            _SCRIPT_NAMES.clear()
                        _SCRIPT_NAMES[shared] = self._scripts[key]
            found = self._scripts[key]
        except Exception:
            self._script_errors += 1
            found = None
        self._obj_script[own] = found
        return found

    def _shared_key(self, obj, ptr) -> tuple | None:
        """A script's identity across the asset files of one game: (game folder, file that holds it, id).
        A game's hundreds of asset files point at the same few script files; without this each of them
        opens and parses those files again. ``None`` when the holding file cannot be named."""
        try:
            if ptr.m_FileID == 0:
                name = getattr(obj.assets_file, "name", "") or ""
            else:
                ext = obj.assets_file.externals[ptr.m_FileID - 1]
                name = getattr(ext, "path", "") or getattr(ext, "name", "") or ""
            name = name.replace("\\", "/").rsplit("/", 1)[-1].lower()
            return (str(self.root), name, ptr.m_PathID) if name else None
        except Exception:
            return None

    def _class_nodes(self, obj, script: tuple[str, str, str]):
        """The layout of a script class: stored with the object, or made from the game's code."""
        own = getattr(obj.serialized_type, "node", None) if obj.serialized_type else None
        if own:
            return own
        key = script[:2]
        if key not in self._nodes:
            nodes = None
            gen = _generator(self.root, obj.assets_file.unity_version)
            if gen is not None and key[0]:
                nodes = gen.nodes(*key)
                err = getattr(gen, "error", "")
                if err:
                    self._record_problem(f"TypeTreeGenerator: {err}")
            self._nodes[key] = nodes
        return self._nodes[key]

    def _unique_objects(self):
        """Iterate objects in this asset file or bundle once (``env.objects`` can yield duplicates)
        and assign a deterministic ``file_idx`` per ``SerializedFile``."""
        if hasattr(self.file, "objects") and isinstance(self.file.objects, dict):
            file_idx: dict[int, int] = {id(self.file): 0}
            objs = list(self.file.objects.values())
            for obj in objs:
                af = getattr(obj, "assets_file", None)
                if af is not None and id(af) not in file_idx:
                    file_idx[id(af)] = 0
            self._file_idx = file_idx
            return objs
        file_idx = {}
        seen: set[tuple[int, int]] = set()
        out = []
        for obj in self.env.objects:
            af = getattr(obj, "assets_file", None)
            af_id = id(af)
            if af_id not in file_idx:
                file_idx[af_id] = len(file_idx)
            key = (af_id, obj.path_id)
            if key not in seen:
                seen.add(key)
                out.append(obj)
        self._file_idx = file_idx
        return out

    def _obj_file_idx(self, obj) -> int:
        return self._file_idx.get(id(getattr(obj, "assets_file", None)), 0)

    def _is_multi_file(self) -> bool:
        return len(self._file_idx) > 1

    def _scan(self) -> dict[str, dict]:
        if self._index is not None:
            return self._index
        index: dict[str, dict] = {}
        no_layout: set[str] = set()
        skipped_text_assets = 0
        skipped_mono_headers = 0
        objs = self._unique_objects()
        multi = self._is_multi_file()
        for obj in objs:
            tname = obj.type.name
            id_tag = f"{self._obj_file_idx(obj)}.{obj.path_id}" if multi else str(obj.path_id)
            if tname == "TextAsset":
                try:
                    asset = obj.read()
                    raw = asset.m_Script
                    data = raw.encode("utf-8", "surrogateescape") if isinstance(raw, str) else bytes(raw)
                except Exception:
                    skipped_text_assets += 1
                    continue
                if 16 <= len(data) <= MAX_TEXT_ASSET and b"\0" not in data[:4096]:
                    name = f"TextAsset/{_safe(asset.m_Name)}.{id_tag}{_guess_ext(data)}"
                    index[name] = {"type": "textasset", "objs": [obj], "size": len(data)}
            elif tname in NATIVE_TEXT_TYPES:
                spec = index.setdefault(f"UIText/{tname}{DOC_EXT}", {"type": "mono", "class": tname, "objs": [], "nodes": None})
                spec["objs"].append(obj)
            elif tname == "MonoBehaviour":
                script = self._script(obj)
                if script is None:
                    # the script is in a file that is not here (usual for bundles): a layout stored with the
                    # object is still enough; the class is then only known by its script's id
                    if not (obj.serialized_type and getattr(obj.serialized_type, "node", None)):
                        continue
                    try:
                        sid = obj.read(check_read=False).m_Script.m_PathID
                    except Exception:
                        skipped_mono_headers += 1
                        continue
                    script = ("", f"Script{sid}", f"Script{sid}")
                cls = script[2]
                nodes = self._class_nodes(obj, script)
                if nodes is None:
                    if cls in I2_CLASSES or cls in ("StringTable", "TranslatedMessageProvider"):
                        no_layout.add(cls)
                    continue
                fields = self._fields(script, nodes)
                if any(f.endswith("mTerms.*.Term") for f in fields) and any(f.endswith("mTerms.*.Languages.*") for f in fields):
                    name = f"I2/{_safe(obj.peek_name() or cls)}.{id_tag}{DOC_EXT}"
                    index[name] = {"type": "i2", "class": cls, "objs": [obj], "nodes": nodes}
                elif any(f == "m_TableData.*.m_Localized" for f in fields):
                    name = f"StringTable/{_safe(obj.peek_name() or cls)}.{id_tag}{DOC_EXT}"
                    index[name] = {"type": "stringtable", "class": cls, "objs": [obj], "nodes": nodes}
                elif cls in UI_CLASSES:
                    spec = index.setdefault(f"UIText/{cls}{DOC_EXT}", {"type": "mono", "class": cls, "objs": [], "nodes": nodes})
                    spec["objs"].append(obj)
                elif _wanted(script[1], fields):
                    last = [f.rsplit(".", 1)[-1].lower() for f in fields]
                    spec = index.setdefault(f"Mono/{_safe(script[1])}{DOC_EXT}",
                                            {"type": "mono", "class": cls, "objs": [], "nodes": nodes,
                                             "per_language": sum(1 for f in last if language.from_token(f)) >= 2})
                    spec["objs"].append(obj)
        if no_layout:
            self._record_problem("no layout for the script classes " + ", ".join(sorted(no_layout)[:8])
                                 + " (the game's code could not be read)")
        self._record_skips("TextAsset object", skipped_text_assets)
        self._record_skips("MonoBehaviour header", skipped_mono_headers)
        self._flush_script_errors()
        self._index = index
        return index

    def _fields(self, script: tuple, nodes) -> list[str]:
        key = ("fields", id(nodes))
        if key not in self._nodes:
            self._nodes[key] = _string_fields(nodes)
        return self._nodes[key]

    def member_kind(self, name: str) -> str:
        """``primary`` for a localization system's own data (I2, string tables, per-language fields),
        ``textasset``, or ``other`` (strings of script objects and UI components)."""
        spec = self._scan().get(name) or {}
        if spec.get("type") in ("i2", "stringtable") or spec.get("per_language"):
            return "primary"
        return "textasset" if spec.get("type") == "textasset" else "other"

    # ---- documents --------------------------------------------------------------------------------
    @staticmethod
    def _tree(obj, nodes) -> dict:
        return obj.read_typetree(nodes) if nodes is not None else obj.read_typetree()

    def _doc(self, spec: dict) -> dict:
        rows: list[dict] = []
        doc: dict = {"unity": 1, "type": spec["type"], "class": spec.get("class", "")}
        multi = self._is_multi_file()
        if spec["type"] == "i2":
            obj = spec["objs"][0]
            fidx = self._obj_file_idx(obj)
            tree = self._tree(obj, spec["nodes"])
            src = tree.get("mSource") if isinstance(tree.get("mSource"), dict) else tree
            langs = [
                {
                    "index": i,
                    "name": l.get("Name") or "",
                    "code": _i2_code(l),
                    "raw_code": l.get("Code") or "",
                }
                for i, l in enumerate(src.get("mLanguages", []))
            ]
            doc["languages"] = langs
            for ti, term in enumerate(src.get("mTerms", [])):
                for li, text in enumerate(term.get("Languages", [])):
                    if li < len(langs) and isinstance(text, str) and text.strip():
                        row = {
                            "o": obj.path_id,
                            "p": term.get("Term", ""),
                            "l": langs[li]["code"],
                            "li": li,
                            "ti": ti,
                            "v": text,
                        }
                        if multi:
                            row["f"] = fidx
                        rows.append(row)
        elif spec["type"] == "stringtable":
            obj = spec["objs"][0]
            fidx = self._obj_file_idx(obj)
            tree = self._tree(obj, spec["nodes"])
            code = ((tree.get("m_LocaleId") or {}).get("m_Code") or "").lower()
            doc["lang"] = language.from_token(code) or code
            doc["name"] = tree.get("m_Name", "")
            for e in tree.get("m_TableData", []):
                if isinstance(e.get("m_Localized"), str) and e["m_Localized"].strip():
                    row = {"o": obj.path_id, "p": str(e.get("m_Id")), "v": e["m_Localized"]}
                    if multi:
                        row["f"] = fidx
                    rows.append(row)
        else:
            only = UI_CLASSES.get(spec["class"])
            failed = 0
            first_err = ""
            for obj in spec["objs"]:
                try:
                    tree = self._tree(obj, spec["nodes"])
                except Exception as exc:
                    failed += 1
                    if not first_err:
                        first_err = str(exc)[:200]
                    continue
                found: list = []
                _strings(tree, "", found)
                name = tree.get("m_Name") or ""
                fidx = self._obj_file_idx(obj)
                for path, text in found:
                    if only and path not in only:
                        continue
                    row = {"o": obj.path_id, "p": path, "v": text}
                    if multi:
                        row["f"] = fidx
                    if name:
                        row["n"] = name
                    rows.append(row)
            if failed:
                cls = spec.get("class") or "MonoBehaviour"
                msg = f"{self.path.name}: {failed} {cls} object(s) could not be read ({first_err})"
                self._record_problem(msg)
            _lang_fields(rows)
        doc["rows"] = rows
        return doc

    def members(self) -> list[Member]:
        out = []
        for name, spec in self._scan().items():
            size = spec.get("size") or 64 * len(spec["objs"])
            out.append(Member(name, size, size))
        return out

    def read(self, name: str) -> bytes:
        spec = self._scan().get(name)
        if spec is None:
            raise ArchiveError(f"{name} is not in {self.path.name}")
        if spec["type"] == "textasset":
            raw = spec["objs"][0].read().m_Script
            return raw.encode("utf-8", "surrogateescape") if isinstance(raw, str) else bytes(raw)
        try:
            return dumps(self._doc(spec))
        except ArchiveError:
            raise
        except Exception as exc:
            raise ArchiveError(f"{name}: the objects could not be read ({exc})") from None

    # ---- writing ----------------------------------------------------------------------------------
    def _apply(self, spec: dict, data: bytes) -> int:
        if spec["type"] == "textasset":
            obj = spec["objs"][0]
            asset = obj.read()
            asset.m_Script = data.decode("utf-8", "surrogateescape")
            asset.save()
            return 1
        doc = json.loads(data)
        doc_rows = doc.get("rows", [])
        has_file_idx = any("f" in row for row in doc_rows)
        by_obj: dict[tuple[int, int], list[dict]] = {}
        for row in doc_rows:
            key = (int(row.get("f", 0)), row["o"])
            by_obj.setdefault(key, []).append(row)
        changed = 0
        for obj in spec["objs"]:
            key = (self._obj_file_idx(obj), obj.path_id) if has_file_idx else (0, obj.path_id)
            rows = by_obj.get(key)
            if not rows:
                continue
            tree = self._tree(obj, spec["nodes"])
            n = 0
            if spec["type"] == "i2":
                src = tree.get("mSource") if isinstance(tree.get("mSource"), dict) else tree
                m_langs = src.get("mLanguages", [])
                m_terms = src.get("mTerms", [])
                codes = [_i2_code(l) for l in m_langs]
                terms_by_name: dict[str, list[int]] = {}
                for idx, t in enumerate(m_terms):
                    terms_by_name.setdefault(t.get("Term", ""), []).append(idx)
                slots_by_code: dict[str, list[int]] = {}
                for idx, code in enumerate(codes):
                    slots_by_code.setdefault(code, []).append(idx)
                legacy_pair_pos: dict[tuple[str, str], int] = {}
                legacy_pair_cache: dict[tuple[str, str], list[tuple[int, int]]] = {}
                legacy_term_pos: dict[tuple[str, int], int] = {}
                legacy_lang_pos: dict[tuple[int, str], int] = {}
                for row in rows:
                    has_ti = "ti" in row
                    has_li = "li" in row
                    ti: int | None = None
                    li: int | None = None
                    if has_ti and has_li:
                        raw_ti, raw_li = row["ti"], row["li"]
                        if (isinstance(raw_ti, int) and not isinstance(raw_ti, bool)
                                and isinstance(raw_li, int) and not isinstance(raw_li, bool)
                                and 0 <= raw_ti < len(m_terms) and 0 <= raw_li < len(m_langs)
                                and m_terms[raw_ti].get("Term", "") == row["p"]):
                            ti, li = raw_ti, raw_li
                    elif has_ti:
                        raw_ti = row["ti"]
                        if (isinstance(raw_ti, int) and not isinstance(raw_ti, bool)
                                and 0 <= raw_ti < len(m_terms)
                                and m_terms[raw_ti].get("Term", "") == row["p"]):
                            lang_code = row.get("l", "")
                            cand_slots = slots_by_code.get(lang_code, [])
                            pos = legacy_lang_pos.get((raw_ti, lang_code), 0)
                            t_langs = m_terms[raw_ti].get("Languages", [])
                            while pos < len(cand_slots):
                                cand_li = cand_slots[pos]
                                pos += 1
                                if cand_li < len(t_langs) and isinstance(t_langs[cand_li], str) and t_langs[cand_li].strip():
                                    ti, li = raw_ti, cand_li
                                    break
                            legacy_lang_pos[(raw_ti, lang_code)] = pos
                    elif has_li:
                        raw_li = row["li"]
                        if (isinstance(raw_li, int) and not isinstance(raw_li, bool)
                                and 0 <= raw_li < len(m_langs)):
                            cand_terms = terms_by_name.get(row["p"], [])
                            pos = legacy_term_pos.get((row["p"], raw_li), 0)
                            while pos < len(cand_terms):
                                cand_ti = cand_terms[pos]
                                pos += 1
                                t_langs = m_terms[cand_ti].get("Languages", [])
                                if raw_li < len(t_langs) and isinstance(t_langs[raw_li], str) and t_langs[raw_li].strip():
                                    ti, li = cand_ti, raw_li
                                    break
                            legacy_term_pos[(row["p"], raw_li)] = pos
                    else:
                        lang_code = row.get("l", "")
                        pkey = (row["p"], lang_code)
                        if pkey not in legacy_pair_cache:
                            pairs: list[tuple[int, int]] = []
                            for cand_ti in terms_by_name.get(row["p"], []):
                                t_langs = m_terms[cand_ti].get("Languages", [])
                                for cand_li in slots_by_code.get(lang_code, []):
                                    if cand_li < len(t_langs) and isinstance(t_langs[cand_li], str) and t_langs[cand_li].strip():
                                        pairs.append((cand_ti, cand_li))
                            legacy_pair_cache[pkey] = pairs
                        pairs = legacy_pair_cache[pkey]
                        pos = legacy_pair_pos.get(pkey, 0)
                        if pos < len(pairs):
                            ti, li = pairs[pos]
                            legacy_pair_pos[pkey] = pos + 1
                    if ti is not None and li is not None:
                        t_langs = m_terms[ti].get("Languages", [])
                        if li < len(t_langs) and t_langs[li] != row["v"]:
                            t_langs[li] = row["v"]
                            n += 1
            elif spec["type"] == "stringtable":
                entries = {str(e.get("m_Id")): e for e in tree.get("m_TableData", [])}
                for row in rows:
                    e = entries.get(row["p"])
                    if e is not None and e.get("m_Localized") != row["v"]:
                        e["m_Localized"] = row["v"]
                        n += 1
            else:
                current: list = []
                _strings(tree, "", current)
                now = dict(current)
                for row in rows:
                    if now.get(row["p"]) != row["v"] and _set_path(tree, row["p"], row["v"]):
                        n += 1
            if n:
                if spec["nodes"] is not None:
                    obj.save_typetree(tree, spec["nodes"])
                else:
                    obj.save_typetree(tree)
                changed += n
        return changed

    def rebuild(self, out_path, replace: dict[str, bytes], font_patches: list[dict] | None = None) -> dict:
        index = self._scan() if replace else {}
        changed = 0
        for name, data in replace.items():
            spec = index.get(name)
            if spec is None:
                raise ArchiveError(f"{name} is not in {self.path.name}")
            changed += self._apply(spec, data)
        fonts_changed = self.patch_fonts(font_patches) if font_patches else 0
        f = self.file
        try:
            try:
                out = f.save(packer="original") if type(f).__name__ == "BundleFile" else f.save()
            except Exception:
                out = f.save(packer="lz4") if type(f).__name__ == "BundleFile" else f.save()
        except Exception as exc:
            raise ArchiveError(f"{self.path.name}: could not be written back ({exc})") from None
        target = Path(out_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
        tmp_path = Path(tmp_name)
        try:
            try:
                fh = os.fdopen(fd, "wb")
            except Exception:
                os.close(fd)
                raise
            with fh:
                fh.write(out)
            os.replace(tmp_path, target)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        return {"path": str(out_path), "replaced": len(replace), "strings": changed, "fonts": fonts_changed}

    def _record_object_problem(self, obj, obj_type: str, exc: Exception, file_idx: int | None = None) -> None:
        fidx = self._obj_file_idx(obj) if file_idx is None else int(file_idx)
        pid = getattr(obj, "path_id", "?")
        exc_summary = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        self._record_problem(
            f"{self.path.name}: failed to read {obj_type} (file_idx={fidx}, path_id={pid}): {exc_summary}"
        )

    # ---- fonts --------------------------------------------------------------------------------------
    def fonts(self, limit: int = 40) -> list[dict]:
        """Fonts in this file: ``{"name", "data"}`` for fonts that carry their TTF/OTF, ``{"name", "chars"}``
        (the code points) for TextMesh Pro font assets."""
        out: list[dict] = []
        skipped_fonts = 0
        for obj in self._unique_objects():
            if len(out) >= limit:
                break
            obj_type = getattr(getattr(obj, "type", None), "name", "Object")
            try:
                if obj.type.name == "Font":
                    name, data = _font_blob(bytes(obj.get_raw_data()), endian=_obj_endian(obj))
                    if data:
                        out.append({"name": name, "data": data})
                elif obj.type.name == "MonoBehaviour":
                    script = self._script(obj)
                    if script and script[2] == "TMP_FontAsset":
                        obj_type = "TMP_FontAsset"
                        nodes = self._class_nodes(obj, script)
                        tree = self._tree(obj, nodes) if nodes is not None else None
                        if tree:
                            table = tree.get("m_CharacterTable") or tree.get("m_glyphInfoList") or []
                            chars = {c.get("m_Unicode", c.get("id", 0)) for c in table if isinstance(c, dict)}
                            if chars:
                                out.append({"name": tree.get("m_Name", ""), "chars": chars})
            except Exception as exc:
                skipped_fonts += 1
                self._record_object_problem(obj, obj_type, exc)
                continue
        self._record_skips("font object", skipped_fonts)
        self._flush_script_errors()
        return out

    def font_inventory(self) -> dict:
        """Detailed font inventory for this file: embedded Fonts, TMP_FontAssets, and TMP_Settings."""
        from ..scan import fonts as fontscan
        fonts_list: list[dict] = []
        tmp_fonts: list[dict] = []
        tmp_settings: dict | None = None
        skipped_fonts = 0
        file_names: dict[int, str] = {}
        objs = self._unique_objects()
        multi = self._is_multi_file()
        for obj in objs:
            fidx = self._obj_file_idx(obj)
            fname = _assets_file_name(getattr(obj, "assets_file", None))
            if fname and fidx not in file_names:
                file_names[fidx] = fname
            obj_type = getattr(getattr(obj, "type", None), "name", "Object")
            try:
                if obj.type.name == "Font":
                    name, data = _font_blob(bytes(obj.get_raw_data()), endian=_obj_endian(obj))
                    if data:
                        fonts_list.append({
                            "path_id": obj.path_id,
                            "file_idx": fidx,
                            "file_name": fname,
                            "name": name,
                            "ttf_name": fontscan.font_name(data),
                            "data": data,
                            "size": len(data),
                        })
                elif obj.type.name == "MonoBehaviour":
                    script = self._script(obj)
                    if not script:
                        continue
                    cls = script[2]
                    if cls == "TMP_FontAsset":
                        obj_type = "TMP_FontAsset"
                        nodes = self._class_nodes(obj, script)
                        tree = self._tree(obj, nodes) if nodes is not None else None
                        if not tree:
                            continue
                        table = tree.get("m_CharacterTable") or tree.get("m_glyphInfoList") or []
                        chars = {c.get("m_Unicode", c.get("id", 0)) for c in table if isinstance(c, dict)}
                        ps = (tree.get("m_FaceInfo") or {}).get("m_PointSize") or 0
                        min_dim = max(24, min(56, int(ps * 0.45))) if ps else 32
                        free_rects = tree.get("m_FreeGlyphRects") or []
                        free_big = sum(
                            1 for r in free_rects
                            if isinstance(r, dict) and (r.get("m_Width") or 0) >= min_dim and (r.get("m_Height") or 0) >= min_dim
                        )
                        src_font = tree.get("m_SourceFontFile") or {}
                        src_fid = int(src_font.get("m_FileID") or 0)
                        src_font_file = _resolve_external_name(obj, src_fid) if src_fid > 0 else ""
                        tmp_fonts.append({
                            "path_id": obj.path_id,
                            "file_idx": fidx,
                            "file_name": fname,
                            "name": tree.get("m_Name", ""),
                            "chars": chars,
                            "pop_mode": int(tree.get("m_AtlasPopulationMode") or 0),
                            "multi_atlas": bool(tree.get("m_IsMultiAtlasTexturesEnabled")),
                            "atlas_w": int(tree.get("m_AtlasWidth") or 0),
                            "atlas_h": int(tree.get("m_AtlasHeight") or 0),
                            "point_size": ps,
                            "free_big_rects": free_big,
                            "src_font": src_font,
                            "src_font_file": src_font_file or "",
                            "fallbacks": list(tree.get("m_FallbackFontAssetTable") or tree.get("fallbackFontAssets") or []),
                        })
                    elif cls == "TMP_Settings" and tmp_settings is None:
                        obj_type = "TMP_Settings"
                        nodes = self._class_nodes(obj, script)
                        tree = self._tree(obj, nodes) if nodes is not None else None
                        if tree:
                            tmp_settings = {
                                "path_id": obj.path_id,
                                "file_idx": fidx,
                                "file_name": fname,
                                "externals": _external_names(getattr(obj, "assets_file", None)),
                                "default_font": tree.get("m_defaultFontAsset") or {},
                                "fallbacks": list(tree.get("m_fallbackFontAssets") or []),
                            }
            except Exception as exc:
                skipped_fonts += 1
                self._record_object_problem(obj, obj_type, exc, file_idx=fidx)
                continue
        self._record_skips("font object", skipped_fonts)
        self._flush_script_errors()
        return {
            "fonts": fonts_list,
            "tmp_fonts": tmp_fonts,
            "tmp_settings": tmp_settings,
            "multi_file": multi,
            "file_names": file_names,
        }

    def patch_fonts(self, patches: list[dict]) -> int:
        """Apply font and TextMeshPro patches to objects in this file."""
        if not patches:
            return 0
        font_payloads: dict[tuple[int, int], bytes] = {}
        for p in patches:
            action = p.get("action")
            if action == "replace_font":
                fidx = int(p["file_idx"]) if p.get("file_idx") is not None else 0
                key = (fidx, int(p["path_id"]))
                data = p["data"]
            elif action == "tmp_global_fallback":
                default_fidx = int(p["file_idx"]) if p.get("file_idx") is not None else 0
                fidx = int(p["font_file_idx"]) if p.get("font_file_idx") is not None else default_fidx
                key = (fidx, int(p["font_path_id"]))
                data = p["data"]
            else:
                continue
            prev = font_payloads.get(key)
            if prev is not None and prev != data:
                raise ArchiveError(
                    f"Conflicting font patches for Font {key[1]} (file_idx={key[0]}) in {self.path.name}"
                )
            font_payloads[key] = data
        objs: dict[tuple[int, int], object] = {}
        file_by_name: dict[str, int] = {}
        name_by_file: dict[int, str] = {}
        for obj in self._unique_objects():
            fidx = self._obj_file_idx(obj)
            objs[(fidx, obj.path_id)] = obj
            fname = _assets_file_name(obj.assets_file)
            if fname:
                if fname not in file_by_name:
                    file_by_name[fname] = fidx
                if fidx not in name_by_file:
                    name_by_file[fidx] = fname

        tmp_by_src: dict[tuple[int, int], list] = {}
        for (fidx, _), obj in objs.items():
            if obj.type.name != "MonoBehaviour":
                continue
            obj_type = "MonoBehaviour"
            try:
                script = self._script(obj)
                if not script or script[2] != "TMP_FontAsset":
                    continue
                obj_type = "TMP_FontAsset"
                nodes = self._class_nodes(obj, script)
                tree = self._tree(obj, nodes) if nodes is not None else None
            except Exception as exc:
                self._record_object_problem(obj, obj_type, exc, file_idx=fidx)
                continue
            if not tree:
                continue
            src = tree.get("m_SourceFontFile") or {}
            src_pid = int(src.get("m_PathID") or 0)
            src_fid = int(src.get("m_FileID") or 0)
            if not src_pid:
                continue
            if src_fid == 0:
                tmp_by_src.setdefault((fidx, src_pid), []).append((obj, nodes, tree))
            else:
                ext_name = _resolve_external_name(obj, src_fid)
                if ext_name and ext_name in file_by_name:
                    tmp_by_src.setdefault((file_by_name[ext_name], src_pid), []).append((obj, nodes, tree))

        def _apply_replace_font(key: tuple[int, int], new_data: bytes) -> bool:
            fobj = objs.get(key)
            if fobj is None or fobj.type.name != "Font":
                raise ArchiveError(f"Font object {key[1]} not found in {self.path.name}")
            patched = patch_font_raw(bytes(fobj.get_raw_data()), new_data, endian=_obj_endian(fobj))
            fobj.set_raw_data(patched)
            for tobj, tnodes, ttree in tmp_by_src.get(key, ()):
                _reset_tmp_dynamic(ttree)
                if tnodes is not None:
                    tobj.save_typetree(ttree, tnodes)
                else:
                    tobj.save_typetree(ttree)
            return True

        changed = 0
        for p in patches:
            action = p.get("action")
            if action == "replace_font":
                key = (int(p.get("file_idx", 0)), int(p["path_id"]))
                if _apply_replace_font(key, p["data"]):
                    changed += 1
            elif action == "tmp_multi_atlas":
                pid = int(p["path_id"])
                fidx = int(p.get("file_idx", 0))
                tobj = objs.get((fidx, pid))
                if tobj is None or tobj.type.name != "MonoBehaviour":
                    raise ArchiveError(f"TMP_FontAsset {pid} not found in {self.path.name}")
                script = self._script(tobj)
                nodes = self._class_nodes(tobj, script) if script else None
                if nodes is None and not (tobj.serialized_type and getattr(tobj.serialized_type, "node", None)):
                    raise ArchiveError(f"No type layout available for TMP_FontAsset {pid}")
                try:
                    tree = self._tree(tobj, nodes)
                except Exception as exc:
                    self._record_object_problem(tobj, "TMP_FontAsset", exc, file_idx=fidx)
                    raise
                tree["m_IsMultiAtlasTexturesEnabled"] = True
                src = tree.get("m_SourceFontFile") or {}
                if src.get("m_PathID"):
                    tree["m_AtlasPopulationMode"] = 1
                if nodes is not None:
                    tobj.save_typetree(tree, nodes)
                else:
                    tobj.save_typetree(tree)
                changed += 1
            elif action == "tmp_global_fallback":
                font_pid = int(p["font_path_id"])
                fb_pid = int(p["fallback_path_id"])
                settings_pid = int(p["settings_path_id"])
                default_fidx = int(p.get("file_idx", 0))
                font_fidx = int(p.get("font_file_idx", default_fidx))
                fb_fidx = int(p.get("fallback_file_idx", default_fidx))
                settings_fidx = int(p.get("settings_file_idx", default_fidx))
                sobj = objs.get((settings_fidx, settings_pid))
                if sobj is None or sobj.type.name != "MonoBehaviour":
                    raise ArchiveError(f"TMP_Settings {settings_pid} not found in {self.path.name}")
                fb_file_id = _resolve_external_file_id(sobj, settings_fidx, fb_fidx, name_by_file)
                if fb_file_id is None:
                    raise ArchiveError(
                        f"TMP_Settings {settings_pid} (file_idx={settings_fidx}) has no external reference "
                        f"to fallback file_idx={fb_fidx} in {self.path.name}"
                    )
                font_key = (font_fidx, font_pid)
                _apply_replace_font(font_key, p["data"])
                if not any(self._obj_file_idx(tobj) == fb_fidx and tobj.path_id == fb_pid for tobj, _, _ in tmp_by_src.get(font_key, ())):
                    fb_obj = objs.get((fb_fidx, fb_pid))
                    if fb_obj is None or fb_obj.type.name != "MonoBehaviour":
                        raise ArchiveError(f"Fallback TMP_FontAsset {fb_pid} not found in {self.path.name}")
                    fb_script = self._script(fb_obj)
                    fb_nodes = self._class_nodes(fb_obj, fb_script) if fb_script else None
                    if fb_nodes is None and not (fb_obj.serialized_type and getattr(fb_obj.serialized_type, "node", None)):
                        raise ArchiveError(f"No type layout available for fallback TMP_FontAsset {fb_pid}")
                    try:
                        fb_tree = self._tree(fb_obj, fb_nodes)
                    except Exception as exc:
                        self._record_object_problem(fb_obj, "TMP_FontAsset", exc, file_idx=fb_fidx)
                        raise
                    _reset_tmp_dynamic(fb_tree)
                    if fb_nodes is not None:
                        fb_obj.save_typetree(fb_tree, fb_nodes)
                    else:
                        fb_obj.save_typetree(fb_tree)
                sscript = self._script(sobj)
                snodes = self._class_nodes(sobj, sscript) if sscript else None
                if snodes is None and not (sobj.serialized_type and getattr(sobj.serialized_type, "node", None)):
                    raise ArchiveError(f"No type layout available for TMP_Settings {settings_pid}")
                try:
                    stree = self._tree(sobj, snodes)
                except Exception as exc:
                    self._record_object_problem(sobj, "TMP_Settings", exc, file_idx=settings_fidx)
                    raise
                fbs = list(stree.get("m_fallbackFontAssets") or [])
                if not any(
                    isinstance(x, dict)
                    and int(x.get("m_FileID") or 0) == fb_file_id
                    and int(x.get("m_PathID") or 0) == fb_pid
                    for x in fbs
                ):
                    fbs.append({"m_FileID": fb_file_id, "m_PathID": fb_pid})
                stree["m_fallbackFontAssets"] = fbs
                if snodes is not None:
                    sobj.save_typetree(stree, snodes)
                else:
                    sobj.save_typetree(stree)
                changed += 1
            else:
                raise ArchiveError(f"unknown Unity font patch action: {action!r}")
        return changed

    def verify_font_patches(self, patches: list[dict]) -> list[str]:
        """Confirm each applied font / TMP patch is present in this re-opened archive. Returns error strings."""
        errors: list[str] = []
        if not patches:
            return errors
        objs: dict[tuple[int, int], object] = {}
        name_by_file: dict[int, str] = {}
        for obj in self._unique_objects():
            fidx = self._obj_file_idx(obj)
            objs[(fidx, obj.path_id)] = obj
            fname = _assets_file_name(obj.assets_file)
            if fname and fidx not in name_by_file:
                name_by_file[fidx] = fname
        for p in patches:
            action = p.get("action")
            if action == "replace_font":
                key = (int(p.get("file_idx", 0)), int(p["path_id"]))
                fobj = objs.get(key)
                if fobj is None or fobj.type.name != "Font":
                    errors.append(f"Font {key[1]} missing")
                    continue
                _, blob = _font_blob(bytes(fobj.get_raw_data()), endian=_obj_endian(fobj))
                if blob != p["data"]:
                    errors.append(f"Font {key[1]} bytes mismatch")
            elif action == "tmp_multi_atlas":
                key = (int(p.get("file_idx", 0)), int(p["path_id"]))
                tobj = objs.get(key)
                if tobj is None or tobj.type.name != "MonoBehaviour":
                    errors.append(f"TMP_FontAsset {key[1]} missing")
                    continue
                try:
                    script = self._script(tobj)
                    nodes = self._class_nodes(tobj, script) if script else None
                    tree = self._tree(tobj, nodes)
                except Exception as exc:
                    errors.append(f"TMP_FontAsset {key[1]} unreadable ({exc})")
                    continue
                if not tree.get("m_IsMultiAtlasTexturesEnabled"):
                    errors.append(f"TMP_FontAsset {key[1]} multi-atlas not enabled")
                src = tree.get("m_SourceFontFile") or {}
                if src.get("m_PathID") and int(tree.get("m_AtlasPopulationMode") or 0) != 1:
                    errors.append(f"TMP_FontAsset {key[1]} atlas mode not dynamic")
            elif action == "tmp_global_fallback":
                default_fidx = int(p.get("file_idx", 0))
                font_key = (int(p.get("font_file_idx", default_fidx)), int(p["font_path_id"]))
                fb_key = (int(p.get("fallback_file_idx", default_fidx)), int(p["fallback_path_id"]))
                settings_key = (int(p.get("settings_file_idx", default_fidx)), int(p["settings_path_id"]))
                fobj = objs.get(font_key)
                if fobj is None or fobj.type.name != "Font":
                    errors.append(f"Font {font_key[1]} missing")
                else:
                    _, blob = _font_blob(bytes(fobj.get_raw_data()), endian=_obj_endian(fobj))
                    if blob != p["data"]:
                        errors.append(f"Font {font_key[1]} bytes mismatch")
                fb_obj = objs.get(fb_key)
                if fb_obj is None or fb_obj.type.name != "MonoBehaviour":
                    errors.append(f"Fallback TMP_FontAsset {fb_key[1]} missing")
                else:
                    try:
                        fb_script = self._script(fb_obj)
                        fb_nodes = self._class_nodes(fb_obj, fb_script) if fb_script else None
                        fb_tree = self._tree(fb_obj, fb_nodes)
                        if not fb_tree.get("m_IsMultiAtlasTexturesEnabled") or int(fb_tree.get("m_AtlasPopulationMode") or 0) != 1:
                            errors.append(f"Fallback TMP_FontAsset {fb_key[1]} not dynamic multi-atlas")
                    except Exception as exc:
                        errors.append(f"Fallback TMP_FontAsset {fb_key[1]} unreadable ({exc})")
                sobj = objs.get(settings_key)
                if sobj is None or sobj.type.name != "MonoBehaviour":
                    errors.append(f"TMP_Settings {settings_key[1]} missing")
                else:
                    expected_fid = _resolve_external_file_id(sobj, settings_key[0], fb_key[0], name_by_file)
                    if expected_fid is None:
                        errors.append(
                            f"TMP_Settings {settings_key[1]} (file_idx={settings_key[0]}) has no external reference "
                            f"to fallback file_idx={fb_key[0]}"
                        )
                    else:
                        try:
                            sscript = self._script(sobj)
                            snodes = self._class_nodes(sobj, sscript) if sscript else None
                            stree = self._tree(sobj, snodes)
                            fbs = stree.get("m_fallbackFontAssets") or []
                            if not any(
                                isinstance(x, dict)
                                and int(x.get("m_FileID") or 0) == expected_fid
                                and int(x.get("m_PathID") or 0) == fb_key[1]
                                for x in fbs
                            ):
                                errors.append(
                                    f"TMP_Settings {settings_key[1]} missing fallback "
                                    f"(m_FileID={expected_fid}, m_PathID={fb_key[1]})"
                                )
                        except Exception as exc:
                            errors.append(f"TMP_Settings {settings_key[1]} unreadable ({exc})")
            else:
                errors.append(f"unknown Unity font patch action: {action!r}")
        return errors


def verify_font_inventory(inv: dict, patches: list[dict]) -> list[str]:
    """Check that every patch in ``patches`` took effect in a rebuilt archive's ``font_inventory()``.

    Returns a list of error strings (empty when all patched fonts and TextMeshPro targets verified).
    """
    errors: list[str] = []
    fonts_by_id = {
        (int(f.get("file_idx") or 0), int(f["path_id"])): f
        for f in (inv.get("fonts") or [])
        if "path_id" in f
    }
    tmp_by_id = {
        (int(t.get("file_idx") or 0), int(t["path_id"])): t
        for t in (inv.get("tmp_fonts") or [])
        if "path_id" in t
    }
    tmp_settings = inv.get("tmp_settings")
    file_names: dict[int, str] = {
        int(k): str(v) for k, v in (inv.get("file_names") or {}).items()
    }
    for item in (inv.get("fonts") or []) + (inv.get("tmp_fonts") or []):
        fname = item.get("file_name")
        if fname:
            file_names.setdefault(int(item.get("file_idx") or 0), str(fname))

    for p in patches:
        action = p.get("action")
        if action == "replace_font":
            key = (int(p.get("file_idx", 0)), int(p["path_id"]))
            f = fonts_by_id.get(key)
            if f is None:
                errors.append(f"Font object {key[1]} (file_idx={key[0]}) missing after rebuild")
            elif f.get("data") != p["data"]:
                errors.append(f"Font object {key[1]} (file_idx={key[0]}) data mismatch after rebuild")
        elif action == "tmp_multi_atlas":
            key = (int(p.get("file_idx", 0)), int(p["path_id"]))
            t = tmp_by_id.get(key)
            if t is None:
                errors.append(f"TMP_FontAsset {key[1]} (file_idx={key[0]}) missing after rebuild")
            else:
                if not t.get("multi_atlas"):
                    errors.append(f"TMP_FontAsset {key[1]} (file_idx={key[0]}) multi-atlas not enabled after rebuild")
                src = t.get("src_font") or {}
                if src.get("m_PathID") and int(t.get("pop_mode") or 0) != 1:
                    errors.append(f"TMP_FontAsset {key[1]} (file_idx={key[0]}) atlas population mode not dynamic after rebuild")
        elif action == "tmp_global_fallback":
            default_fidx = int(p.get("file_idx", 0))
            font_key = (int(p.get("font_file_idx", default_fidx)), int(p["font_path_id"]))
            fb_key = (int(p.get("fallback_file_idx", default_fidx)), int(p["fallback_path_id"]))
            settings_key = (int(p.get("settings_file_idx", default_fidx)), int(p["settings_path_id"]))
            f = fonts_by_id.get(font_key)
            if f is None:
                errors.append(f"Fallback Font object {font_key[1]} (file_idx={font_key[0]}) missing after rebuild")
            elif f.get("data") != p["data"]:
                errors.append(f"Fallback Font object {font_key[1]} (file_idx={font_key[0]}) data mismatch after rebuild")
            t = tmp_by_id.get(fb_key)
            if t is None:
                errors.append(f"Fallback TMP_FontAsset {fb_key[1]} (file_idx={fb_key[0]}) missing after rebuild")
            else:
                if int(t.get("pop_mode") or 0) != 1 or not t.get("multi_atlas"):
                    errors.append(f"Fallback TMP_FontAsset {fb_key[1]} (file_idx={fb_key[0]}) not dynamic multi-atlas after rebuild")
            if (
                not tmp_settings
                or int(tmp_settings.get("file_idx") or 0) != settings_key[0]
                or int(tmp_settings.get("path_id") or 0) != settings_key[1]
            ):
                errors.append(f"TMP_Settings {settings_key[1]} (file_idx={settings_key[0]}) missing after rebuild")
            else:
                fb_file_name = (t.get("file_name") if t else "") or file_names.get(fb_key[0], "")
                expected_fid = resolve_inventory_file_id(
                    tmp_settings.get("externals"),
                    settings_key[0],
                    fb_key[0],
                    fb_file_name,
                )
                if expected_fid is None:
                    errors.append(
                        f"TMP_Settings {settings_key[1]} (file_idx={settings_key[0]}) has no external reference "
                        f"to fallback file_idx={fb_key[0]}"
                    )
                else:
                    wired = any(
                        isinstance(x, dict)
                        and int(x.get("m_FileID") or 0) == expected_fid
                        and int(x.get("m_PathID") or 0) == fb_key[1]
                        for x in (tmp_settings.get("fallbacks") or [])
                    )
                    if not wired:
                        errors.append(
                            f"TMP_Settings {settings_key[1]} does not reference fallback TMP_FontAsset "
                            f"(m_FileID={expected_fid}, m_PathID={fb_key[1]})"
                        )
        else:
            errors.append(f"unknown Unity font patch action: {action!r}")
    return errors


def _reset_tmp_dynamic(tree: dict) -> None:
    """Clear pre-baked glyph/atlas tables on a TMP_FontAsset so Unity regenerates them cleanly at runtime."""
    tree["m_AtlasPopulationMode"] = 1
    tree["m_IsMultiAtlasTexturesEnabled"] = True
    tree["m_CharacterTable"] = []
    tree["m_GlyphTable"] = []
    if "m_glyphInfoList" in tree and isinstance(tree["m_glyphInfoList"], list):
        tree["m_glyphInfoList"] = []
    tree["m_UsedGlyphRects"] = []
    w = int(tree.get("m_AtlasWidth") or 512)
    h = int(tree.get("m_AtlasHeight") or 512)
    tree["m_FreeGlyphRects"] = [{"m_X": 0, "m_Y": 0, "m_Width": w, "m_Height": h}]
    ft = tree.get("m_FontFeatureTable")
    if isinstance(ft, dict):
        for k, v in list(ft.items()):
            if isinstance(v, list):
                ft[k] = []


_SCRIPT_NAMES: dict[tuple, tuple] = {}     # (game folder, script file, id) -> (assembly, full class, class)
_FONT_MAGIC = (b"\x00\x01\x00\x00", b"OTTO", b"true", b"ttcf")


def _assets_file_name(assets_file) -> str:
    name = getattr(assets_file, "name", "") or ""
    return name.replace("\\", "/").rsplit("/", 1)[-1].lower()


def _resolve_external_name(obj, file_id: int) -> str | None:
    """Basename (lowercased) of the file referenced by ``m_FileID`` on ``obj``, or ``None``."""
    try:
        af = getattr(obj, "assets_file", None)
        if af is None:
            return None
        if file_id == 0:
            name = _assets_file_name(af)
            return name or None
        if file_id < 0:
            return None
        externals = getattr(af, "externals", None) or []
        if file_id > len(externals):
            return None
        ext = externals[file_id - 1]
        raw = getattr(ext, "path", "") or getattr(ext, "name", "") or ""
        name = raw.replace("\\", "/").rsplit("/", 1)[-1].lower()
        return name or None
    except Exception:
        return None


def _external_names(assets_file) -> list[str]:
    """Lowercased basenames of ``assets_file.externals`` in 0-based order (1-based ``m_FileID``)."""
    out: list[str] = []
    for ext in getattr(assets_file, "externals", None) or []:
        if isinstance(ext, str):
            raw = ext
        else:
            raw = getattr(ext, "path", "") or getattr(ext, "name", "") or ""
        out.append(raw.replace("\\", "/").rsplit("/", 1)[-1].lower())
    return out


def resolve_inventory_file_id(
    src_externals: list[str] | None,
    src_file_idx: int,
    target_file_idx: int,
    target_file_name: str,
) -> int | None:
    """Resolve the ``m_FileID`` from ``src_file_idx`` to ``target_file_idx`` using ``src_externals``.

    Returns ``0`` when both share the same ``file_idx``, the 1-based index into ``src_externals`` when
    the lowercased target basename matches, or ``None`` when no external reference exists.
    """
    if int(src_file_idx) == int(target_file_idx):
        return 0
    target_name = (target_file_name or "").replace("\\", "/").rsplit("/", 1)[-1].lower()
    if not target_name or not src_externals:
        return None
    for idx, raw in enumerate(src_externals, start=1):
        ext_name = str(raw or "").replace("\\", "/").rsplit("/", 1)[-1].lower()
        if ext_name and ext_name == target_name:
            return idx
    return None


def _resolve_external_file_id(
    src_obj,
    src_file_idx: int,
    target_file_idx: int,
    file_names: dict[int, str],
) -> int | None:
    """Inverse of ``_resolve_external_name``: resolve ``m_FileID`` from ``src_obj`` to ``target_file_idx``."""
    if int(src_file_idx) == int(target_file_idx):
        return 0
    try:
        af = getattr(src_obj, "assets_file", None)
        if af is None:
            return None
        return resolve_inventory_file_id(
            _external_names(af),
            src_file_idx,
            target_file_idx,
            file_names.get(int(target_file_idx), ""),
        )
    except Exception:
        return None


def _obj_endian(obj) -> str:
    """Byte order ('<' or '>') of the SerializedFile owning ``obj``, defaulting to '<'."""
    header = getattr(getattr(obj, "assets_file", None), "header", None)
    if header is None:
        return "<"
    for attr in ("endian", "endianness"):
        val = getattr(header, attr, None)
        if val in ("<", ">"):
            return val
        if isinstance(val, (bool, int)):
            return ">" if val else "<"
    return "<"


def _sfnt_bounds(blob: bytes) -> tuple[int, int] | None:
    """Return ``(max_end, max_padded_end)`` across SFNT/TTC table entries, or ``None`` if malformed."""
    blen = len(blob)
    if blen < 16 or blob[:4] not in _FONT_MAGIC:
        return None
    if blob[:4] == b"ttcf":
        num_fonts = struct.unpack_from(">I", blob, 8)[0]
        if not (1 <= num_fonts <= 64) or 12 + 4 * num_fonts > blen:
            return None
        bases = struct.unpack_from(f">{num_fonts}I", blob, 12)
    else:
        bases = (0,)
    max_end = 0
    max_padded = 0
    for base in bases:
        if base + 12 > blen:
            return None
        num_tables = struct.unpack_from(">H", blob, base + 4)[0]
        dir_end = base + 12 + 16 * num_tables
        if not (4 <= num_tables <= 80) or dir_end > blen:
            return None
        for i in range(num_tables):
            _, _, off, length = struct.unpack_from(">4sIII", blob, base + 12 + 16 * i)
            end = off + length
            if end > blen or (length > 0 and off < dir_end and base == 0):
                return None
            if end > max_end:
                max_end = end
            padded = end + ((-length) & 3)
            if padded > max_padded:
                max_padded = padded
    return (max_end, max_padded) if max_end > 0 else None


def _is_valid_sfnt(blob: bytes) -> bool:
    bounds = _sfnt_bounds(blob)
    if bounds is None:
        return False
    max_end, max_padded = bounds
    if not (max_end <= len(blob) <= max_padded):
        return False
    from ..scan import fonts as fontscan
    return fontscan.coverage(blob, "greek") is not None


def _font_blob_span(raw: bytes, endian: str | None = None) -> tuple[str, bytes, int, int, str]:
    """``(name, font bytes, offset, size, endian)`` from a Unity Font object's raw bytes."""
    order = endian if endian in ("<", ">") else "<"
    name = ""
    if len(raw) >= 4:
        n = struct.unpack_from(order + "i", raw, 0)[0]
        if 0 < n <= 200 and 4 + n <= len(raw):
            name = raw[4:4 + n].decode("utf-8", "replace")
    best: tuple[int, int] | None = None
    for magic in _FONT_MAGIC:
        at = raw.find(magic, 8)
        while at != -1:
            if at % 4 == 0:
                size = struct.unpack_from(order + "I", raw, at - 4)[0]
                if 1000 < size <= len(raw) - at and _is_valid_sfnt(raw[at:at + size]):
                    cand = (size, at)
                    if best is None or cand[0] > best[0]:
                        best = cand
            at = raw.find(magic, at + 1)
    if best is None:
        return name, b"", -1, 0, order
    size, at = best
    return name, raw[at:at + size], at, size, order


def _font_blob(raw: bytes, endian: str | None = None) -> tuple[str, bytes]:
    """``(name, font file)`` from a Font object's bytes, without walking its fields: the embedded TTF/OTF is a
    byte array (length, then the file), found by the file's signature right after a matching length. Reading it
    field by field costs one call per byte. ``("", b"")`` when the font carries no file (a system font)."""
    name, data, _, _, _ = _font_blob_span(raw, endian=endian)
    return name, data


def patch_font_raw(raw: bytes, new_font_bytes: bytes, endian: str | None = None) -> bytes:
    """Replace the embedded TTF/OTF blob inside a Unity Font object's raw bytes, preserving 4-byte alignment."""
    if not _is_valid_sfnt(new_font_bytes):
        raise ArchiveError("Replacement font is not a valid SFNT (TTF/OTF/TTC) font")
    _, data, at, old_size, order = _font_blob_span(raw, endian=endian)
    if not data or at < 4:
        raise ArchiveError("Font object has no embedded TTF/OTF data")
    old_pad = (-old_size) & 3
    new_pad = (-len(new_font_bytes)) & 3
    return (
        raw[:at - 4]
        + struct.pack(order + "I", len(new_font_bytes))
        + new_font_bytes
        + (b"\x00" * new_pad)
        + raw[at + old_size + old_pad:]
    )


_CRC = re.compile(rb'"\x00m\x00_\x00C\x00r\x00c\x00"\x00:\x00((?:[0-9]\x00)+)')


def catalog_for(game_dir: Path, rel: str) -> Path | None:
    """The Addressables catalog that lists a bundle under ``StreamingAssets/aa/``, if there is one."""
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        raise ValueError(f"invalid catalog path: {rel!r}")
    cleaned = rel.replace("\\", "/")
    if cleaned.startswith("/"):
        raise ValueError(f"catalog path escapes game folder: {rel!r}")
    if len(cleaned) >= 2 and cleaned[0].isascii() and cleaned[0].isalpha() and cleaned[1] == ":":
        raise ValueError(f"catalog path escapes game folder: {rel!r}")
    if any(part == ".." for part in cleaned.split("/")):
        raise ValueError(f"catalog path escapes game folder: {rel!r}")
    low = cleaned.lower()
    i = low.find("/aa/")
    if i < 0:
        return None
    root = Path(game_dir).resolve()
    catalog = (root / cleaned[:i + 3] / "catalog.json").resolve()
    if catalog == root or not catalog.is_relative_to(root):
        raise ValueError(f"catalog path escapes game folder: {rel!r}")
    return catalog if catalog.is_file() else None


def patch_catalog_crc(data: bytes) -> tuple[bytes, int]:
    """Addressables checks a bundle against the CRC in ``catalog.json`` and refuses a changed one.
    Returns the catalog with every listed CRC set to 0 ("do not check") and how many were changed.
    The numbers sit in a base64 block of UTF-16 JSON; each is overwritten in place by ``0`` and spaces,
    so nothing else in the catalog moves."""
    import base64
    m = re.search(rb'"m_ExtraDataString"\s*:\s*"([A-Za-z0-9+/=]*)"', data)
    if not m:
        return data, 0
    extra = base64.b64decode(m.group(1))
    count = 0

    def blank(match: re.Match) -> bytes:
        nonlocal count
        digits = match.group(1)
        if digits.strip(b"\x00 ") in (b"0", b""):
            return match.group(0)
        count += 1
        return match.group(0)[:-len(digits)] + b"0\x00" + b" \x00" * (len(digits) // 2 - 1)

    patched = _CRC.sub(blank, extra)
    if not count:
        return data, 0
    return data[:m.start(1)] + base64.b64encode(patched) + data[m.end(1):], count


def _i2_code(lang: dict) -> str:
    code = (lang.get("Code") or "").lower()
    return language.from_token(code) or language.from_token((lang.get("Name") or "").lower()) or code or (lang.get("Name") or "").lower()
