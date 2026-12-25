"""Glossary: bootstrap candidates from the source text, match terms, check usage."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections import Counter, OrderedDict, defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterable

from . import db, langs, plurals, risk
from .markup import WARNING, issue

_UNSET = object()

STALE_META_KEY = "glossary_stale"
PENDING_PROPAGATION_META_KEY = "glossary_pending_propagation"

TYPES = ["character", "location", "organization", "deity", "creature", "item", "spell",
         "mechanic", "title", "other"]
CASE_SENSITIVE_TYPES = {"character", "location", "organization", "deity"}
GENDERS = ["masculine", "feminine", "neuter", "plural"]
STATUSES = ("candidate", "proposed", "approved", "rejected")
USABLE = ("approved", "proposed")
PROPAGATE_FIELDS = ("term", "translation", "status", "keep_original", "case_sensitive", "sense")

_TOKEN = langs.source_token_pattern()
_UNSEGMENTED_CANDIDATE_LIMIT = 5000
_LSTAG = re.compile(r"<LSTag\b([^>]*)>(.*?)</LSTag>")
_ATTR = re.compile(r'(\w+)="([^"]*)"')
_STOP_CAPS = set("""I I'm I'll I've I'd A An The This That These Those It It's Its You You're Your We We're Our
They They're Their He He's His She She's Her My Me Us Them What Why How When Where Who Whom Which Yes No Not
Oh Ah Hm Hmm Well So But And Or If Then Now Here There Just Still Very Please Thank Thanks Let Let's Do Don't
Did Didn't Is Isn't Are Aren't Was Wasn't Were Can Can't Could Would Should Will Won't Shall May Might Must
Ha Hah Mm Ugh Huh Hey All Any Some Every Each One Two Three Ok Okay Good Bad Come Go Get Take Make Look See
Perhaps Maybe Indeed Only Even After Before Over Under With Without For From Into Onto Upon Our Yours Mine
By At To In On As No So Up Out Off Not Nor Yet Once Also Too Than Like More Most Much Many Such Same Other
Sir Madam Mister Lord Lady Master Mistress""".split()) - {"Lord", "Lady", "Master", "Mistress", "Sir", "Madam", "Mister"}
_CONNECTORS = {"of", "the", "de", "du", "la", "le", "von", "van"}


_PLAIN_RE = re.compile(r"<[^>]+>|\[\d+\]|\[[A-Za-z0-9]+_[\w-]+\]|\[[0-9a-fA-F-]{36}\]")


def _plain(text: str) -> str:
    """Text without tags, number slots and game variables ([1], [CAMP_Jergal_…], [<id>])."""
    if "<" not in text and "[" not in text:
        return text
    return _PLAIN_RE.sub(" ", text)


def _singulars(word: str) -> list[str]:
    w = word.lower()
    if not w.endswith("s"):
        return []
    out = []
    for poss in ("'s", "’s"):
        if w.endswith(poss):
            w = w[:-2]
            out.append(w)
    if w.endswith("ies") and len(w) > 4:
        out.append(w[:-3] + "y")
    elif w.endswith("es") and len(w) > 4:
        out += [w[:-2], w[:-1]]
    elif w.endswith("s") and not w.endswith("ss") and len(w) > 3:
        out.append(w[:-1])
    return out


def _singulars_norm(w: str) -> tuple[str, ...]:
    """Singular/non-possessive forms for an already-lowercased, apostrophe-normalized token."""
    if not w.endswith("s"):
        return ()
    out: list[str] = []
    if w.endswith("'s"):
        w = w[:-2]
        out.append(w)
    if w.endswith("ies") and len(w) > 4:
        out.append(w[:-3] + "y")
    elif w.endswith("es") and len(w) > 4:
        out.append(w[:-2])
        out.append(w[:-1])
    elif w.endswith("s") and not w.endswith("ss") and len(w) > 3:
        out.append(w[:-1])
    return tuple(out)


def _key(words: Iterable[str]) -> str:
    return " ".join(w.lower().replace("’", "'") for w in words)


# what an ambiguous term stands for when nobody has written its sense down
SENSE_BY_TYPE = {
    "character": "a character's name", "location": "a place name", "organization": "the group's name",
    "deity": "the deity's name", "creature": "the creature", "item": "the item", "spell": "the spell or ability",
    "mechanic": "the game-rules term", "title": "a title or form of address", "other": "the game term",
}


def is_ambiguous(row: dict, ordinary: set[str] | None = None) -> bool:
    """A term that is also an everyday word, or whose sense is written down ("Load": the menu command,
    not a burden): whether a line uses it as the game term is decided from the sentence, not by matching."""
    if row.get("keep_original"):
        return False
    if (row.get("sense") or "").strip():
        return True
    words = _TOKEN.findall(row["term"])
    return bool(ordinary) and len(words) == 1 and words[0].lower() in ordinary


_EMPTY_SET: frozenset[str] = frozenset()
_BOOTSTRAP_BATCH_SIZE = 2000


class Matcher:
    """Finds glossary terms inside source-language text (n-gram lookup, plural/possessive aware).

    ``ordinary``: everyday words of the source language (a project's vocabulary). A one-word term
    that is also an everyday word ("Hold", "Light", "Hope") only counts where it is used as a term:
    capitalised inside a sentence, or inside a game tag — not in "hold on" or "Hope is a slender branch"."""

    def __init__(self, rows: Iterable[dict], ordinary: set[str] | None = None):
        self.index: dict[str, list[dict]] = defaultdict(list)
        self.max_n = 1
        self.ordinary = ordinary or set()
        self.ambiguous: dict[int, bool] = {}
        self._compiled: dict[str, list[tuple[dict, tuple[str, ...] | None, bool]]] = defaultdict(list)
        self._unsegmented: list[tuple[dict, str, bool, bool]] = []
        prefix_lens: dict[str, set[int]] = defaultdict(set)
        for r in rows:
            term = (r.get("term") or "").strip()
            if not term:
                continue
            amb = is_ambiguous(r, self.ordinary)
            if langs.has_unsegmented_script(term):
                cs = bool(r.get("case_sensitive"))
                needle = term if cs else term.lower()
                self._unsegmented.append((r, needle, cs, amb))
                self.ambiguous[r["id"]] = amb
                continue
            toks = _TOKEN.findall(term)
            if not toks:
                continue
            norm = [w.lower().replace("’", "'") for w in toks]
            key = " ".join(norm)
            case_firsts = tuple(a[:1] for a in toks) if r.get("case_sensitive") else None
            self.index[key].append(r)
            self._compiled[key].append((r, case_firsts, amb))
            self.ambiguous[r["id"]] = amb
            n = len(norm)
            if n <= 8:
                prefix_lens[norm[0]].add(n)
                if n > self.max_n:
                    self.max_n = n
            else:
                self.max_n = 8
        self._prefix_lens: dict[str, tuple[int, ...]] = {
            tok: tuple(sorted(lens, reverse=True)) for tok, lens in prefix_lens.items()
        }

    def _as_term(self, word: str, start: int, plain: str, tagged: set[str]) -> bool:
        """Is this one-word hit used as a term rather than as an everyday word?"""
        w = word.lower().replace("’", "'")
        if w not in self.ordinary and not any(s in self.ordinary for s in _singulars_norm(w)):
            return True
        if w in tagged:
            return True
        before = plain[:start].rstrip()
        return word[:1].isupper() and bool(before) and before[-1] not in ".!?:;…\"“”*-—–(|"

    def find(self, text: str) -> list[dict]:
        """The terms used in ``text``. Each hit also says whether the term is ``ambiguous`` and whether
        it stood inside a game tag (``in_tag``), where it is the game term for sure."""
        if not self._compiled and not self._unsegmented:
            return []
        plain = _plain(text)
        if self._compiled:
            if self.ordinary:
                toks: list[str] = []
                starts: list[int] = []
                for m in _TOKEN.finditer(plain):
                    toks.append(m.group(0))
                    starts.append(m.start())
            else:
                toks = _TOKEN.findall(plain)
                starts = None
        else:
            toks = []
            starts = None
        return self.find_tokens(text, plain, toks, starts=starts)

    def find_tokens(
        self,
        text: str,
        plain: str,
        toks: list[str],
        norm_toks: list[str] | None = None,
        *,
        starts: list[int] | None = None,
        tagged: set[str] | frozenset[str] | None = None,
    ) -> list[dict]:
        """Match terms using pre-stripped ``plain`` text and pre-extracted ``toks`` (and optional ``norm_toks``)."""
        if not self._compiled and not self._unsegmented:
            return []
        found: dict[int, dict] = {}
        if self._compiled:
            ordinary = self.ordinary
            if ordinary and starts is None:
                toks = []
                starts = []
                for m in _TOKEN.finditer(plain):
                    toks.append(m.group(0))
                    starts.append(m.start())
                norm_toks = None
            num_toks = len(toks)
            if num_toks:
                if norm_toks is None:
                    norm_toks = (
                        [t.lower().replace("’", "'") for t in toks]
                        if "’" in plain
                        else [t.lower() for t in toks]
                    )
                if tagged is None:
                    tagged_words: set[str] | frozenset[str] = (
                        {w.lower() for seg in _LSTAG.findall(text) for w in _TOKEN.findall(seg[1])}
                        if "<LSTag" in text
                        else _EMPTY_SET
                    )
                else:
                    tagged_words = tagged
                prefix_lens = self._prefix_lens
                compiled = self._compiled
                i = 0
                while i < num_toks:
                    w0 = norm_toks[i]
                    w0_lens = prefix_lens.get(w0)
                    sings0 = _singulars_norm(w0) if w0.endswith("s") else ()
                    if not sings0:
                        if w0_lens is None:
                            i += 1
                            continue
                        cand_lens = w0_lens
                        sing_lens = ()
                    else:
                        sing_lens = tuple((s, prefix_lens.get(s)) for s in sings0)
                        if w0_lens is None and not any(sl for _, sl in sing_lens):
                            i += 1
                            continue
                        # Fast path when only one prefix contributes lengths
                        active = ([w0_lens] if w0_lens is not None else []) + [sl for _, sl in sing_lens if sl is not None]
                        if len(active) == 1:
                            cand_lens = active[0]
                        else:
                            merged: set[int] = set()
                            for al in active:
                                merged.update(al)
                            cand_lens = tuple(sorted(merged, reverse=True))

                    rem = num_toks - i
                    matched = 0
                    as_term_ok: bool | None = None
                    for n in cand_lens:
                        if n > rem:
                            continue
                        if n == 1:
                            keys: list[str] = []
                            if w0_lens is not None and 1 in w0_lens:
                                keys.append(w0)
                            for s, sl in sing_lens:
                                if sl is not None and 1 in sl:
                                    keys.append(s)
                        else:
                            keys = []
                            if w0_lens is not None and n in w0_lens:
                                if n == 2:
                                    keys.append(w0 + " " + norm_toks[i + 1])
                                    t_end = norm_toks[i + 1]
                                    if t_end.endswith("s"):
                                        for s in _singulars_norm(t_end):
                                            keys.append(w0 + " " + s)
                                else:
                                    head = " ".join(norm_toks[i:i + n - 1])
                                    t_end = norm_toks[i + n - 1]
                                    keys.append(head + " " + t_end)
                                    if t_end.endswith("s"):
                                        for s in _singulars_norm(t_end):
                                            keys.append(head + " " + s)
                            if sing_lens:
                                rest: str | None = None
                                for s, sl in sing_lens:
                                    if sl is not None and n in sl:
                                        if rest is None:
                                            rest = " " + " ".join(norm_toks[i + 1:i + n])
                                        keys.append(s + rest)
                        for k in keys:
                            entries = compiled.get(k)
                            if not entries:
                                continue
                            for row, case_firsts, amb in entries:
                                if case_firsts is not None and not all(a == toks[i + idx][:1] for idx, a in enumerate(case_firsts)):
                                    continue
                                if n == 1 and ordinary and not row.get("keep_original"):
                                    if as_term_ok is None:
                                        as_term_ok = self._as_term(toks[i], starts[i], plain, tagged_words)
                                    if not as_term_ok:
                                        continue
                                rid = row["id"]
                                prev = found.get(rid)
                                if tagged_words:
                                    in_tag = all(toks[j].lower() in tagged_words for j in range(i, i + n)) or bool(prev and prev["in_tag"])
                                else:
                                    in_tag = bool(prev and prev["in_tag"])
                                found[rid] = dict(row, in_tag=in_tag, ambiguous=amb)
                                matched = n
                        if matched:
                            break
                    i += matched or 1
        if self._unsegmented and langs.has_unsegmented_script(plain):
            plain_lower: str | None = None
            tagged_raw: str | None = None
            tagged_lower: str | None = None
            if tagged is None and "<LSTag" in text:
                tagged_raw = "\n".join(_plain(seg[1]) for seg in _LSTAG.findall(text))
            for row, needle, cs, amb in self._unsegmented:
                if cs:
                    haystack = plain
                else:
                    if plain_lower is None:
                        plain_lower = plain.lower()
                    haystack = plain_lower
                if needle not in haystack:
                    continue
                if tagged_raw:
                    if cs:
                        in_tag = needle in tagged_raw
                    else:
                        if tagged_lower is None:
                            tagged_lower = tagged_raw.lower()
                        in_tag = needle in tagged_lower
                else:
                    in_tag = False
                rid = row["id"]
                prev = found.get(rid)
                found[rid] = dict(row, in_tag=in_tag or bool(prev and prev["in_tag"]), ambiguous=amb)
        return list(found.values())


def _case_ok(term: str, span: list[str]) -> bool:
    t = _TOKEN.findall(term)
    return all(a[:1] == b[:1] for a, b in zip(t, span))


def usable_rows(conn: sqlite3.Connection, project=None) -> list[dict]:
    local_rows = [dict(r) for r in conn.execute(
        "SELECT id, term, translation, type, gender, note, sense, status, case_sensitive, keep_original, origin, freq FROM glossary "
        "WHERE status IN ('approved','proposed') AND (translation IS NOT NULL AND translation != '' OR keep_original=1)")]
    if project is None or not project.settings.get("use_workspace_glossary", True):
        return local_rows
    from . import workspace_glossary
    ws_rows = workspace_glossary.list_usable_for_project(project)
    if not ws_rows:
        return local_rows
    local_override_keys = {
        (r[0] or "").strip().lower()
        for r in conn.execute(
            "SELECT term FROM glossary "
            "WHERE status IN ('approved', 'rejected') "
            "OR (status = 'proposed' AND coalesce(origin, '') = 'local_override')"
        )
    }
    ws_keys = {
        (w.get("term") or "").strip().lower()
        for w in ws_rows
        if (w.get("term") or "").strip()
    }
    merged = [
        r for r in local_rows
        if not (
            r.get("status") == "proposed"
            and (r.get("origin") or "") != "local_override"
            and (r.get("term") or "").strip().lower() in ws_keys
        )
    ]
    for w in ws_rows:
        if (w.get("term") or "").strip().lower() not in local_override_keys:
            merged.append(w)
    return merged


_MATCHER_CACHE_MAX = 16
_MATCHER_CACHE: OrderedDict[str, tuple[tuple, tuple[Matcher, frozenset[str]]]] = OrderedDict()
_MATCHER_LOCK = threading.Lock()
_MATCHER_LOCKS: dict[str, threading.Lock] = {}


def clear_matcher_cache(folder: Path | str | None = None, *, drop_lock: bool = False) -> None:
    """Drop cached compiled glossary bundles (for one project folder, or all projects if None)."""
    with _MATCHER_LOCK:
        if folder is None:
            _MATCHER_CACHE.clear()
            if drop_lock:
                _MATCHER_LOCKS.clear()
            return
        key = str(Path(folder))
        _MATCHER_CACHE.pop(key, None)
        if drop_lock:
            _MATCHER_LOCKS.pop(key, None)


def _build_bundle(conn: sqlite3.Connection, ordinary: set[str] | None = None, project=None) -> tuple[Matcher, frozenset[str]]:
    rows = usable_rows(conn, project=project)
    keep = frozenset(r["term"] for r in rows if r.get("keep_original"))
    return Matcher(rows, ordinary), keep


def _matcher_cache_key(project, ordinary: set[str] | None) -> tuple | None:
    from . import project as project_mod, workspace_glossary

    folder = getattr(project, "folder", None)
    if folder is None:
        return None
    folder_path = Path(folder)
    proj_db_ver = project_mod._db_version(folder_path / "localie.db")
    if proj_db_ver is None:
        return None
    use_ws = bool(project.settings.get("use_workspace_glossary", True))
    ws_db_ver = project_mod._db_version(workspace_glossary.glossary_db_path(project)) if use_ws else None
    cfg = getattr(project, "config", None) or {}
    lang_pair = (cfg.get("source_lang", "English"), cfg.get("target_code", ""))
    if ordinary is None:
        vocab_ver: tuple = ("none",)
    elif ordinary is project_mod.cached_vocab(project):
        vocab_ver = ("vocab", cfg.get("imported_at"), id(ordinary))
    else:
        vocab_ver = ("custom", frozenset(ordinary))
    return (str(folder_path), use_ws, lang_pair, proj_db_ver, ws_db_ver, vocab_ver)


def matcher_bundle(
    conn: sqlite3.Connection,
    ordinary: set[str] | None = None,
    project=None,
) -> tuple[Matcher, frozenset[str]]:
    """Return ``(Matcher, keep_original_terms)`` for a project, cached by DB/setting/vocab versions.

    Bypasses the cache when ``project`` is omitted, ``conn`` is inside an uncommitted transaction,
    or the project database file cannot be fingerprinted.
    """
    if project is None or conn.in_transaction:
        return _build_bundle(conn, ordinary, project=project)
    cache_key = _matcher_cache_key(project, ordinary)
    if cache_key is None:
        return _build_bundle(conn, ordinary, project=project)
    folder_key = cache_key[0]

    with _MATCHER_LOCK:
        hit = _MATCHER_CACHE.get(folder_key)
        if hit is not None and hit[0] == cache_key:
            _MATCHER_CACHE.move_to_end(folder_key)
            return hit[1]
        proj_lock = _MATCHER_LOCKS.setdefault(folder_key, threading.Lock())

    with proj_lock:
        cache_key = _matcher_cache_key(project, ordinary)
        if cache_key is None:
            return _build_bundle(conn, ordinary, project=project)
        with _MATCHER_LOCK:
            hit = _MATCHER_CACHE.get(folder_key)
            if hit is not None and hit[0] == cache_key:
                _MATCHER_CACHE.move_to_end(folder_key)
                return hit[1]

        bundle = _build_bundle(conn, ordinary, project=project)
        with _MATCHER_LOCK:
            _MATCHER_CACHE[folder_key] = (cache_key, bundle)
            _MATCHER_CACHE.move_to_end(folder_key)
            while len(_MATCHER_CACHE) > max(1, int(_MATCHER_CACHE_MAX)):
                _MATCHER_CACHE.popitem(last=False)
        return bundle


def matcher(conn: sqlite3.Connection, ordinary: set[str] | None = None, project=None) -> Matcher:
    return matcher_bundle(conn, ordinary, project=project)[0]


@lru_cache(maxsize=8192)
def _term_probes(
    tr: str,
    suffixes: tuple[str, ...],
    stopwords: frozenset[str],
    definite_articles: tuple[str, ...] = (),
    char_map_items: tuple[tuple[str, str], ...] = (),
    construct_endings: tuple[tuple[str, str], ...] = (),
) -> tuple[tuple[tuple[str, str, str], ...], int]:
    """Precompute (stem, probe, folded_word) tuples and match threshold for a glossary translation."""
    stop = langs._folded_stopwords(stopwords)
    sufs = langs._normalized_suffixes(suffixes, char_map_items)
    articles = langs._folded_prefixes(definite_articles, char_map_items)
    probes: list[tuple[str, str, str]] = []
    for w in langs.words(tr):
        fw = langs.fold(w)
        if len(fw) >= 3 and fw not in stop:
            nw = langs._normalize_folded(fw, char_map_items, construct_endings)
            for art in articles:
                if nw.startswith(art) and len(nw) - len(art) >= 3:
                    nw = nw[len(art):]
                    break
            s = langs._stem_folded(nw, sufs)
            probes.append((s, s[:max(3, len(s) - 1)], fw))
    n = len(probes)
    need = n if n <= 3 else round(n * 0.75)
    return tuple(probes), need


def _precompute_probes(
    rows: Iterable[dict],
    lang: langs.Language,
) -> dict[str, tuple[tuple[tuple[str, str, str], ...], int]]:
    """Precompute significant folded words, stems, and thresholds once per glossary translation."""
    suffixes = lang.suffixes
    stopwords = lang.stopwords
    definite_articles = lang.definite_articles
    char_map_items = tuple(sorted(lang.char_map.items())) if lang.char_map else ()
    construct_endings = lang.construct_endings
    out: dict[str, tuple[tuple[tuple[str, str, str], ...], int]] = {}
    for r in rows:
        if r.get("keep_original"):
            continue
        tr = (r.get("translation") or "").strip()
        if tr and tr not in out:
            out[tr] = _term_probes(tr, suffixes, stopwords, definite_articles, char_map_items, construct_endings)
    return out


def _check_terms_detailed(
    target: str,
    matches: list[dict],
    lang: langs.Language,
    *,
    precomputed: dict[str, tuple[tuple[tuple[str, str, str], ...], int]] | None = None,
) -> tuple[list[dict], list[int]]:
    """Single-pass glossary check returning both warning dicts and failing term IDs."""
    if not matches:
        return [], []
    out: list[dict] = []
    failing_ids: list[int] = []
    tgt = target or ""
    tgt_lower: str | None = None
    tgt_stems: set[str] | None = None
    tgt_fold: str | None = None
    suffixes = lang.suffixes
    stopwords = lang.stopwords
    definite_articles = lang.definite_articles
    char_map_items = tuple(sorted(lang.char_map.items())) if lang.char_map else ()
    construct_endings = lang.construct_endings
    for m in matches:
        if m.get("ambiguous") and not m.get("in_tag"):
            continue
        if m.get("keep_original"):
            if tgt_lower is None:
                tgt_lower = tgt.lower()
            if m["term"].lower() not in tgt_lower:
                out.append(issue(WARNING, "glossary", f"glossary: keep \"{m['term']}\" as is"))
                if "id" in m:
                    failing_ids.append(m["id"])
            continue
        tr = (m.get("translation") or "").strip()
        if not tr:
            continue
        if precomputed is not None and tr in precomputed:
            probes, need = precomputed[tr]
        else:
            probes, need = _term_probes(tr, suffixes, stopwords, definite_articles, char_map_items, construct_endings)
        if not probes:
            continue
        if tgt_stems is None:
            tgt_stems = {s for w in langs.words(tgt) for s in langs.stem_variants(w, lang)}
            tgt_fold = langs.fold(tgt)
        hits = 0
        for s, probe, fw in probes:
            if fw in tgt_fold or any(ts.startswith(probe) or (len(ts) >= 4 and s.startswith(ts)) for ts in tgt_stems):
                hits += 1
        if hits < need:
            out.append(issue(WARNING, "glossary", f"glossary: \"{m['term']}\" should be \"{tr}\" (declined as needed)"))
            if "id" in m:
                failing_ids.append(m["id"])
    return out, failing_ids


def check_terms(target: str, matches: list[dict], lang: langs.Language) -> list[dict]:
    """Warnings for glossary terms whose agreed translation does not appear in ``target``.

    Greek nouns decline, so words are compared by stem (accent-folded). An ambiguous term (an everyday
    word, or one with a written-down sense) is only checked where a game tag marks it as the term:
    elsewhere the translator decides from the sentence whether the word is meant that way."""
    return _check_terms_detailed(target, matches, lang)[0]


def check_unit_terms(
    unit,
    matches: list[dict],
    lang: langs.Language,
    *,
    target: str | None = None,
    plural_forms: dict[str, str] | str | None | object = _UNSET,
    target_f: str | None | object = _UNSET,
) -> list[dict]:
    """Check glossary terms across all plural forms (if plural) and feminine variant (if present)."""
    if not matches:
        return []
    keys = unit.keys()
    src = unit["source"] if "source" in keys else ""
    src_pl = (unit["source_plural"] if "source_plural" in keys else None) or ""
    tgt = (unit["target"] if "target" in keys else None) if target is None else target
    raw_pf = (unit["plural_forms"] if "plural_forms" in keys else None) if plural_forms is _UNSET else plural_forms
    tgt_f = (unit["target_f"] if "target_f" in keys else None) if target_f is _UNSET else target_f

    out: list[dict] = []
    if src_pl:
        if isinstance(raw_pf, str):
            forms = plurals.parse(raw_pf)
        elif isinstance(raw_pf, dict):
            forms = {str(k): str(v) for k, v in raw_pf.items() if v}
        else:
            forms = {}
        if not forms and tgt and tgt.strip():
            forms = {lang.primary_plural_category: tgt}
        multi = len(forms) > 1 or len(lang.plural_categories) > 1
        for cat, text in forms.items():
            for i in check_terms(text, matches, lang):
                out.append(dict(i, msg=f"{cat}: {i['msg']}") if multi else i)
    else:
        out.extend(check_terms(tgt or "", matches, lang))

    if isinstance(tgt_f, str) and tgt_f.strip() and tgt_f.strip() != (src or "").strip():
        for i in check_terms(tgt_f, matches, lang):
            out.append(dict(i, msg=f"feminine: {i['msg']}"))
    return out


def clean_note(note: str | None) -> str:
    """The note without internal bootstrap tooltip metadata or other agents' suggestions (kept for people, not for prompts)."""
    parts = [x.strip() for x in re.split(r"\s*\|\s*", note or "")]
    return " | ".join(
        x for x in parts
        if x and "suggested:" not in x and not x.startswith("game keyword (tooltip ")
    )


def sense_of(m: dict) -> str:
    return (m.get("sense") or "").strip() or SENSE_BY_TYPE.get(m.get("type") or "", "the game term")


def brief_lines(matches: list[dict], include_status: bool = False) -> list[str]:
    lines = []
    for m in sorted(matches, key=lambda r: r["term"].lower()):
        meta = ", ".join(x for x in (m.get("type"), m.get("gender")) if x)
        tr = m["term"] if m.get("keep_original") else m.get("translation")
        tail = f"  ({meta})" if meta else ""
        if include_status and m.get("status") == "proposed":
            tail += "  [proposed]"
        note = clean_note(m.get("note"))
        if note:
            tail += f" — {note}"
        if m.get("ambiguous") or (m.get("sense") or "").strip():
            tail += f" — only as {sense_of(m)}"
        lines.append(f"- {m['term']} → {tr}{tail}")
    return lines


# ---- bootstrap -----------------------------------------------------------------
# A run of capitalised words, optionally joined by "of"/"the"/…: "Gauntlet of Shar", "Shadow-Cursed Lands".
_NAME_SPAN = re.compile(r"[A-Z][\w'’]*(?:-[\w'’]+)*(?:[ ]+(?:(?:of|the|de|du|la|le|von|van)[ ]+)*[A-Z][\w'’]*(?:-[\w'’]+)*)*")
_TERM_OK = re.compile(r"^[A-Za-z][A-Za-z'’\- ]*[A-Za-z]$")
_SENTENCE_END_CHARS = frozenset('.!?…:;"*([—–-')
_TAG_TYPES = {"Spell": "spell", "Status": "mechanic", "Passive": "mechanic"}


def _at_sentence_start(text: str, pos: int) -> bool:
    """O(1) backward scan equivalent to ``bool(_SENTENCE_END.search(text[:pos]))`` without slicing."""
    j = pos - 1
    while j >= 0 and text[j].isspace():
        j -= 1
    return j < 0 or text[j] in _SENTENCE_END_CHARS


def _dictionary_form(term: str) -> str:
    """'Attack Rolls' -> 'Attack Roll', 'Proficiencies' -> 'Proficiency' (last word only)."""
    if re.search(r"[a-z]{2}ies$", term):
        return term[:-3] + "y"
    if re.search(r"[a-z]{3}s$", term) and not term.endswith(("ss", "us", "is", "ys")):
        return term[:-1]
    return term


def _clean_term(term: str) -> str:
    term = term.strip(" '’-,.!?;:()[]\"*…")
    return re.sub(r"['’]s$", "", term)


def bootstrap(conn: sqlite3.Connection, progress: Callable[[str], None] = lambda m: None,
              min_freq: int = 3, limit: int = 4000, seeds: dict[str, str] | None = None) -> dict:
    """Collect glossary candidates from the source text.

    - the game's own keywords: every <LSTag Tooltip="X">words</LSTag>, grouped by X;
    - recurring proper names: runs of capitalised words, minus ordinary words that are only
      capitalised at the start of a sentence (judged by how often they appear in lowercase);
    - short name strings (items, places, spells) that are also mentioned elsewhere.
    """
    total = conn.execute(
        "SELECT COUNT(*) FROM units WHERE status != 'obsolete' AND kind NOT IN ('dev','empty')"
    ).fetchone()[0]
    progress(f"Scanning {total:,} strings for terms…")

    tok: Counter[str] = Counter()
    tags: dict[str, dict] = {}
    spans: Counter[str] = Counter()
    starts: Counter[str] = Counter()  # how often a phrase opens a sentence (interjections like "Heh" nearly always do)
    deferred_start_spans: Counter[str] = Counter()

    seed_list = list(seeds.items()) if seeds else []
    sm = (
        Matcher({"id": i, "term": t, "case_sensitive": False} for i, (t, _) in enumerate(seed_list))
        if seed_list
        else None
    )
    sm_has_compiled = bool(sm and sm._compiled)
    sfreq: Counter[int] = Counter()
    sex: dict[int, list[str]] = defaultdict(list)

    # Pass 1: keyset-streamed scan computing _plain/_TOKEN once per row, updating token counts,
    # extracting <LSTag> keywords, scoring adapter seeds, and collecting candidate spans.
    last_id = 0
    scanned = 0
    while True:
        batch = conn.execute(
            "SELECT id, source, kind FROM units "
            "WHERE id > ? AND status != 'obsolete' AND kind NOT IN ('dev','empty') "
            "ORDER BY id LIMIT ?",
            (last_id, _BOOTSTRAP_BATCH_SIZE),
        ).fetchall()
        if not batch:
            break
        for r in batch:
            src = r["source"]
            plain = _plain(src)
            toks = _TOKEN.findall(plain)
            tok.update(toks)

            # 1) tooltip keywords, grouped by tooltip id
            if "<LSTag" in src:
                for attrs, inner in _LSTAG.findall(src):
                    words = _clean_term(_plain(inner))
                    if not _TERM_OK.match(words or "-"):
                        continue
                    a = dict(_ATTR.findall(attrs))
                    tid = (a.get("Tooltip") or a.get("Tootip") or a.get("Type") or words).strip()
                    t = tags.setdefault(tid.lower(), {"id": tid, "forms": Counter(), "type": _TAG_TYPES.get(a.get("Type", ""), "mechanic"),
                                                      "examples": []})
                    t["forms"][_dictionary_form(words)] += 1
                    if len(t["examples"]) < 3 and words not in " ".join(t["examples"]):
                        t["examples"].append(_snippet(src, words, plain=plain))

            # adapter seeds scored against already-computed tokens
            if sm is not None:
                if sm_has_compiled and toks:
                    norm_toks = (
                        [w.lower().replace("’", "'") for w in toks]
                        if "’" in plain
                        else [w.lower() for w in toks]
                    )
                else:
                    norm_toks = []
                for hit in sm.find_tokens(src, plain, toks, norm_toks, tagged=_EMPTY_SET):
                    hid = hit["id"]
                    sfreq[hid] += 1
                    if len(sex[hid]) < 3:
                        sex[hid].append(_snippet(src, hit["term"], plain=plain))

            # 2) proper names and 3) name strings
            if r["kind"] == "name":
                words = _clean_term(plain.strip()).split()
                while words and (words[0] in _CONNECTORS or words[0] in _STOP_CAPS):
                    words.pop(0)
                while words and (words[-1] in _CONNECTORS or words[-1] in _STOP_CAPS):
                    words.pop()
                if 1 <= len(words) <= 5 and all(w[:1].isupper() or w in _CONNECTORS for w in words):
                    spans[_clean_term(" ".join(words))] += 1
                continue
            for m in _NAME_SPAN.finditer(plain):
                words = m.group(0).split()
                at_start = _at_sentence_start(plain, m.start())
                if at_start and words[0] not in _STOP_CAPS and words[0] not in _CONNECTORS:
                    while words and (words[-1] in _STOP_CAPS or words[-1] in _CONNECTORS):
                        words.pop()
                    if words:
                        deferred_start_spans[" ".join(words)] += 1
                    continue
                if at_start:
                    words.pop(0)
                while words and (words[0] in _STOP_CAPS or words[0] in _CONNECTORS):
                    words.pop(0)
                while words and (words[-1] in _STOP_CAPS or words[-1] in _CONNECTORS):
                    words.pop()
                if words:
                    spans[_clean_term(" ".join(words))] += 1

        last_id = batch[-1]["id"]
        scanned += len(batch)
        progress(f"Scanning strings ({scanned:,} / {total:,})…")

    def ordinary(word: str) -> bool:
        base = re.sub(r"['’]s$", "", word.split("-")[0])
        return base in _STOP_CAPS or base.isupper() or tok[base.lower()] >= 0.25 * max(1, tok[base])

    # Resolve deferred sentence-initial spans against the completed token counter
    for raw_span, count in deferred_start_spans.items():
        words = raw_span.split()
        at_start = True
        while words and (words[0] in _STOP_CAPS or words[0] in _CONNECTORS or (at_start and ordinary(words[0]))):
            words.pop(0)
            at_start = False
        while words and (words[-1] in _STOP_CAPS or words[-1] in _CONNECTORS):
            words.pop()
        if words:
            phrase = _clean_term(" ".join(words))
            spans[phrase] += count
            if at_start:
                starts[phrase] += count
    deferred_start_spans.clear()

    cand: dict[str, dict] = {}
    for phrase, n in spans.items():
        if n < 2 or not _TERM_OK.match(phrase) or phrase.isupper() or len(phrase) < 3 or len(phrase.split()) > 6:
            continue
        # single words: not an everyday word, really written this way, not a typo of a far more common
        # word ("Perhap" vs "Perhaps"), and not an interjection that only ever opens a sentence ("Heh")
        if len(phrase.split()) == 1:
            plural = phrase + "s"
            typo = plural in _STOP_CAPS or tok[plural] + tok[plural.lower()] >= 2 * tok[phrase]
            if ordinary(phrase) or tok[phrase] < 2 or typo or starts[phrase] >= 0.9 * n:
                continue
        cand.setdefault(_key(_TOKEN.findall(phrase)), {"term": phrase})

    names = list(cand.values())
    freq: Counter[int] = Counter()
    examples: dict[int, list[str]] = defaultdict(list)

    # Pass 2: keyset-streamed usage count over non-name rows (skipped when zero candidate names)
    if names:
        progress(f"Counting usage of {len(names):,} names…")
        m = Matcher({"id": i, "term": c["term"], "case_sensitive": True} for i, c in enumerate(names))
        m_has_compiled = bool(m._compiled)
        last_id = 0
        counted = 0
        while True:
            batch = conn.execute(
                "SELECT id, source FROM units "
                "WHERE id > ? AND status != 'obsolete' AND kind NOT IN ('dev','empty','name') "
                "ORDER BY id LIMIT ?",
                (last_id, _BOOTSTRAP_BATCH_SIZE),
            ).fetchall()
            if not batch:
                break
            for r in batch:
                src = r["source"]
                plain = _plain(src)
                if m_has_compiled:
                    toks = _TOKEN.findall(plain)
                    norm_toks = (
                        [w.lower().replace("’", "'") for w in toks]
                        if "’" in plain
                        else [w.lower() for w in toks]
                    ) if toks else []
                else:
                    toks = []
                    norm_toks = []
                for hit in m.find_tokens(src, plain, toks, norm_toks, tagged=_EMPTY_SET):
                    hid = hit["id"]
                    freq[hid] += 1
                    if len(examples[hid]) < 3:
                        examples[hid].append(_snippet(src, hit["term"], plain=plain))
            last_id = batch[-1]["id"]
            counted += len(batch)
            progress(f"Counting usage of {len(names):,} names ({counted:,} strings)…")

    scored = []  # (freq, term, type, note, case_sensitive, examples)
    for t in tags.values():
        forms = t["forms"]
        top = forms.most_common(1)[0][1]
        # prefer the most specific form that is common enough ("Ability Check" over "Check")
        term = max((f for f, n in forms.items() if n >= 0.3 * top), key=lambda f: (len(f.split()), forms[f]))
        others = [f for f in forms if f != term][:4]
        note = f"game keyword (tooltip {t['id']})" + (f"; also written: {', '.join(others)}" if others else "")
        scored.append((sum(forms.values()), term, t["type"], note, 0, t["examples"]))
    for i, c in enumerate(names):
        if freq[i] >= min_freq:
            scored.append((freq[i], c["term"], "", "", 1, examples[i]))
    if seed_list:  # domain words written in lowercase (races, classes, creatures…), counted case-insensitively
        for i, (term, ctype) in enumerate(seed_list):
            if sfreq[i] >= min_freq:
                scored.append((sfreq[i], term, ctype, "", 0, sex[i]))
    # one entry per term regardless of number ("Harpers" = "Harper"); a game keyword wins over a plain name
    best: dict[str, tuple] = {}
    for item in sorted(scored, key=lambda x: (x[3] == "", x[1].islower(), -x[0])):
        norm = _key(_TOKEN.findall(_dictionary_form(item[1])))
        if norm in best:
            kept = best[norm]
            best[norm] = (max(kept[0], item[0]), *kept[1:])
        else:
            best[norm] = item
    scored = sorted(best.values(), key=lambda x: (-x[0], x[1].lower()))[:limit]

    progress(f"Saving {len(scored):,} glossary candidates…")
    added = updated = 0
    stamp = db.now()
    with db.Tx(conn):
        # refresh untouched candidates from earlier runs; anything a person or agent worked on stays
        removed = conn.execute(
            "DELETE FROM glossary WHERE status='candidate' AND origin='bootstrap' AND id NOT IN ("
            " SELECT ti.ref_id FROM task_items ti JOIN tasks t ON t.id = ti.task_id"
            " WHERE t.kind='glossary' AND t.status='open')").rowcount
        existing: dict[str, list[tuple[int, str]]] = defaultdict(list)
        for r in conn.execute("SELECT id, term, status FROM glossary"):
            existing[r["term"].lower()].append((r["id"], r["status"]))
        to_update: list[tuple[int, str, int]] = []
        to_insert: list[tuple] = []
        for f, term, ctype, note, cs, ex in scored:
            ex_json = json.dumps(ex, ensure_ascii=False)
            key = term.lower()
            if key in existing:
                for gid, status in existing[key]:
                    if status == "candidate":
                        to_update.append((f, ex_json, gid))
                updated += 1
                continue
            to_insert.append((term, ctype, note, "candidate", cs, f, ex_json, "bootstrap", stamp))
            existing[key] = []
            added += 1
        if to_update:
            conn.executemany("UPDATE glossary SET freq=?, examples=? WHERE id=?", to_update)
        if to_insert:
            conn.executemany(
                "INSERT INTO glossary(term, type, note, status, case_sensitive, freq, examples, origin, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                to_insert,
            )
    return {"candidates": len(scored), "added": added, "updated": updated, "keywords": len(tags),
            "replaced_old": removed}


def _snippet(text: str, term: str, width: int = 70, *, plain: str | None = None) -> str:
    plain = re.sub(r"\s+", " ", _plain(text) if plain is None else plain).strip()
    pos = plain.lower().find(term.lower()[:max(3, len(term) - 2)])
    if pos < 0:
        return plain[: width * 2]
    a, b = max(0, pos - width), min(len(plain), pos + len(term) + width)
    return ("…" if a else "") + plain[a:b] + ("…" if b < len(plain) else "")


# ---- edits & propagation ---------------------------------------------------------
def _fts_query(term: str) -> str | None:
    """FTS5 prefix query narrowing units_fts to rows containing all significant words of ``term``."""
    if langs.has_unsegmented_script(term):
        return None
    pieces = [x for w in _TOKEN.findall(term) for x in re.findall(r"[^\W_]+", langs.fold(w)) if len(x) >= 2]
    if not pieces:
        return None
    # the matcher also accepts English plurals ("ladies" for "Lady"), so search by each ASCII word's beginning
    stems = []
    for x in pieces:
        if x.isascii() and len(x) > 3:
            s = re.sub(r"(ies|es|s|y)$", "", x)
            stems.append(s if len(s) >= 2 else x)
        else:
            stems.append(x)
    return "{source source_plural} : (" + " AND ".join(f'"{x}" *' for x in stems) + ")"


def _parse_flags(raw: str | None) -> list[dict]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return parsed if isinstance(parsed, list) else []


def get_stale_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Cached per-term stale translation counts stored in the existing ``meta`` table."""
    raw = db.get_meta(conn, STALE_META_KEY, {})
    if not isinstance(raw, dict):
        return {}
    return {str(k): int(v) for k, v in raw.items() if int(v or 0) > 0}


def set_stale_count(conn: sqlite3.Connection, gid: int, count: int) -> None:
    """Update one term's cached stale translation count inside ``meta``."""
    stale = get_stale_counts(conn)
    key = str(gid)
    if count > 0:
        stale[key] = int(count)
    else:
        stale.pop(key, None)
    db.set_meta(conn, STALE_META_KEY, stale)


def clear_stale_counts(conn: sqlite3.Connection, gids: Iterable[int]) -> None:
    """Remove deleted or inactive glossary IDs from the cached stale counts in ``meta``."""
    keys = {str(g) for g in gids}
    if not keys:
        return
    stale = get_stale_counts(conn)
    changed = False
    for k in keys:
        if k in stale:
            del stale[k]
            changed = True
    if changed:
        db.set_meta(conn, STALE_META_KEY, stale)


def _dedupe_terms(terms: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for t in terms:
        s = str(t or "").strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


def get_pending_propagation(conn: sqlite3.Connection) -> list[str]:
    """Pending glossary terms awaiting deferred propagation, persisted in ``meta``."""
    raw = db.get_meta(conn, PENDING_PROPAGATION_META_KEY, [])
    if not isinstance(raw, list):
        return []
    return _dedupe_terms(raw)


def add_pending_propagation(conn: sqlite3.Connection, terms: Iterable[str]) -> list[str]:
    """Persist ``terms`` into the pending glossary propagation list in ``meta``."""
    clean = _dedupe_terms(terms)
    if not clean:
        return get_pending_propagation(conn)
    existing = get_pending_propagation(conn)
    merged = _dedupe_terms([*existing, *clean])
    if merged != existing:
        db.set_meta(conn, PENDING_PROPAGATION_META_KEY, merged)
    return merged


def remove_pending_propagation(conn: sqlite3.Connection, terms: Iterable[str]) -> list[str]:
    """Remove completed ``terms`` from the pending glossary propagation list in ``meta``."""
    done = {str(t or "").strip().lower() for t in terms if str(t or "").strip()}
    if not done:
        return get_pending_propagation(conn)
    existing = get_pending_propagation(conn)
    remaining = [t for t in existing if t.lower() not in done]
    if remaining != existing:
        db.set_meta(conn, PENDING_PROPAGATION_META_KEY, remaining)
    return remaining


def term_usage(
    conn: sqlite3.Connection,
    row: dict,
    lang: langs.Language,
    ordinary: set[str] | None = None,
    chunk_size: int = 500,
):
    """Every non-obsolete string whose original has this term, with how its translation treats it:
    True (uses the rendering), False (does not), 'context' (an everyday word or kept unchanged),
    None (not translated yet)."""
    term = (row.get("term") or "").strip()
    query = _fts_query(term)
    m = Matcher([row], ordinary)
    precomputed = _precompute_probes([row], lang)
    if query:
        try:
            candidate_ids = [
                r[0] for r in conn.execute(
                    "SELECT u.id FROM units_fts f JOIN units u ON u.id=f.rowid "
                    "WHERE units_fts MATCH ? AND u.status != 'obsolete' ORDER BY u.id",
                    (query,),
                )
            ]
        except sqlite3.OperationalError:
            return
    elif langs.has_unsegmented_script(term):
        if row.get("case_sensitive"):
            candidate_ids = [
                r[0] for r in conn.execute(
                    "SELECT id FROM units "
                    "WHERE status != 'obsolete' AND (instr(source, ?) > 0 OR instr(coalesce(source_plural, ''), ?) > 0) "
                    "ORDER BY id LIMIT ?",
                    (term, term, _UNSEGMENTED_CANDIDATE_LIMIT),
                )
            ]
        else:
            candidate_ids = [
                r[0] for r in conn.execute(
                    "SELECT id FROM units "
                    "WHERE status != 'obsolete' "
                    "AND (instr(lower(source), ?) > 0 OR instr(lower(coalesce(source_plural, '')), ?) > 0) "
                    "ORDER BY id LIMIT ?",
                    (term.lower(), term.lower(), _UNSEGMENTED_CANDIDATE_LIMIT),
                )
            ]
    else:
        return

    step = min(max(1, int(chunk_size or 500)), 500)
    for i in range(0, len(candidate_ids), step):
        id_chunk = candidate_ids[i:i + step]
        placeholders = ",".join("?" * len(id_chunk))
        rows = conn.execute(
            f"SELECT id, uid, source, source_plural, target, target_f, plural_forms, status "
            f"FROM units WHERE id IN ({placeholders}) ORDER BY id",
            id_chunk,
        ).fetchall()
        for r in rows:
            hits = m.find(plurals.source_line(r))
            if not hits:
                continue
            used = None
            if r["target"]:
                is_kept = _unit_is_kept(r, lang)
                if is_kept and not row.get("keep_original"):
                    used = "context"
                elif hits[0]["ambiguous"] and not hits[0]["in_tag"]:
                    used = "context"
                else:
                    used = not check_unit_terms(r, hits, lang)
            yield r, used


def _unit_is_kept(u, lang: langs.Language) -> bool:
    source = u["source"] or ""
    target = u["target"] or ""
    src_pl = (u["source_plural"] if "source_plural" in u.keys() else None) or ""
    if not src_pl:
        return target.strip() == source.strip()
    forms = plurals.parse(u["plural_forms"]) if "plural_forms" in u.keys() else {}
    if not forms:
        return target.strip() == source.strip()
    src_forms = plurals.source_forms(u, lang)
    return all((forms.get(c) or "").strip() == (src_forms.get(c) or "").strip() for c in lang.plural_categories)


def propagate(
    conn: sqlite3.Connection,
    lang: langs.Language,
    ordinary: set[str] | None = None,
    terms: Iterable[str] | None = None,
    term_ids: Iterable[int] | None = None,
    progress: Callable[[str], None] = lambda m: None,
    chunk_size: int = 500,
    project=None,
) -> dict:
    """Re-evaluate ``glossary`` QA flags and ``units.risk`` for translated strings matching the given terms.

    Preserves all non-glossary QA flags, skips strings kept identical to their source text, respects
    ambiguous terms, keeps SQLite write transactions bounded, and refreshes cached stale counts in ``meta``.
    """
    term_texts: list[str] = []
    seen_terms: set[str] = set()
    for t in terms or ():
        s = str(t or "").strip()
        if s and s.lower() not in seen_terms:
            seen_terms.add(s.lower())
            term_texts.append(s)
    if term_ids:
        id_list = list(dict.fromkeys(int(i) for i in term_ids))
        for i in range(0, len(id_list), 500):
            chunk = id_list[i:i + 500]
            for (t,) in conn.execute(
                f"SELECT term FROM glossary WHERE id IN ({','.join('?' * len(chunk))})", chunk
            ):
                s = str(t or "").strip()
                if s and s.lower() not in seen_terms:
                    seen_terms.add(s.lower())
                    term_texts.append(s)

    if not term_texts:
        return {"terms": 0, "checked": 0, "updated": 0, "flagged": 0, "cleared": 0, "stale": {}}

    progress(f"Checking translations for {len(term_texts):,} glossary term(s)…")
    active_rows = usable_rows(conn, project=project)
    full_matcher = Matcher(active_rows, ordinary)
    precomputed = _precompute_probes(active_rows, lang)

    target_norms = {_key(_TOKEN.findall(t)) for t in term_texts if _TOKEN.findall(t)}
    active_target_ids = {
        r["id"] for r in active_rows
        if r["id"] != 0 and _TOKEN.findall(r["term"]) and _key(_TOKEN.findall(r["term"])) in target_norms
    }
    all_matching_ids = {
        r["id"] for r in conn.execute("SELECT id, term FROM glossary")
        if _TOKEN.findall(r["term"]) and _key(_TOKEN.findall(r["term"])) in target_norms
    }
    inactive_target_ids = all_matching_ids - active_target_ids

    candidate_id_set: set[int] = set()
    for t in term_texts:
        query = _fts_query(t)
        if query:
            try:
                cur = conn.execute(
                    "SELECT u.id "
                    "FROM units_fts f JOIN units u ON u.id = f.rowid "
                    "WHERE units_fts MATCH ? AND u.status IN ('translated','checked','reviewed') "
                    "AND u.target IS NOT NULL",
                    (query,),
                )
                for (uid,) in cur:
                    candidate_id_set.add(uid)
            except sqlite3.OperationalError:
                continue
        elif langs.has_unsegmented_script(t):
            cur = conn.execute(
                "SELECT id FROM units "
                "WHERE status IN ('translated','checked','reviewed') "
                "AND target IS NOT NULL "
                "AND (instr(lower(source), ?) > 0 OR instr(lower(coalesce(source_plural, '')), ?) > 0) "
                "ORDER BY id LIMIT ?",
                (t.lower(), t.lower(), _UNSEGMENTED_CANDIDATE_LIMIT),
            )
            for (uid,) in cur:
                candidate_id_set.add(uid)

    candidate_ids = sorted(candidate_id_set)
    del candidate_id_set

    def _apply_chunk(chunk: list[tuple[str | None, int]]) -> None:
        conn.executemany("UPDATE units SET flags=? WHERE id=?", chunk)
        risk.rescore(conn, ids=[uid for _, uid in chunk], expansion=lang.expansion)

    def _update_stale_meta() -> None:
        stale = get_stale_counts(conn)
        if stale:
            existing_local_ids = {
                str(r[0]) for r in conn.execute("SELECT id FROM glossary")
            }
            active_ws_ids = (
                {str(r["id"]) for r in active_rows if r["id"] < 0}
                if project is not None
                else None
            )
            for k in list(stale):
                if k.startswith("-"):
                    if active_ws_ids is not None and k not in active_ws_ids:
                        stale.pop(k, None)
                elif k not in existing_local_ids:
                    stale.pop(k, None)
        for gid in inactive_target_ids:
            stale.pop(str(gid), None)
        for gid in active_target_ids:
            c = stale_counts.get(gid, 0)
            if c > 0:
                stale[str(gid)] = c
            else:
                stale.pop(str(gid), None)
        db.set_meta(conn, STALE_META_KEY, stale)

    stale_counts: Counter = Counter()
    checked = 0
    updated = 0
    flagged = 0
    cleared = 0
    step = max(1, int(chunk_size or 500))
    total_candidates = len(candidate_ids)

    for i in range(0, total_candidates, step):
        if i:
            progress(f"Checking {i:,} / {total_candidates:,} translations…")
        id_chunk = candidate_ids[i:i + step]
        chunk_rows: list[sqlite3.Row] = []
        for j in range(0, len(id_chunk), 500):
            sub = id_chunk[j:j + 500]
            placeholders = ",".join("?" * len(sub))
            chunk_rows.extend(
                conn.execute(
                    f"SELECT id, source, source_plural, target, target_f, plural_forms, status, flags "
                    f"FROM units WHERE id IN ({placeholders}) ORDER BY id",
                    sub,
                ).fetchall()
            )
        if not chunk_rows:
            continue
        checked += len(chunk_rows)
        dismissed_by_unit = db.active_dismissed_codes_batch(
            conn, [(u["id"], u["target"], u["plural_forms"], u["target_f"]) for u in chunk_rows]
        )

        chunk_updates: list[tuple[str | None, int]] = []
        for u in chunk_rows:
            old_flags = _parse_flags(u["flags"])
            had_glossary = any(isinstance(f, dict) and f.get("code") == "glossary" for f in old_flags)
            other_flags = [f for f in old_flags if not (isinstance(f, dict) and f.get("code") == "glossary")]
            dismissed_codes = dismissed_by_unit.get(u["id"], set())

            if _unit_is_kept(u, lang) or "glossary" in dismissed_codes:
                new_glossary: list[dict] = []
            else:
                hits = full_matcher.find(plurals.source_line(u))
                has_multi = bool(u["source_plural"]) or bool((u["target_f"] or "").strip())
                if has_multi:
                    new_glossary = [
                        f for f in check_unit_terms(u, hits, lang)
                        if not (f.get("level") == WARNING and f.get("code") in dismissed_codes)
                    ]
                    for h in hits:
                        if h["id"] in active_target_ids and not (h.get("ambiguous") and not h.get("in_tag")):
                            if check_unit_terms(u, [h], lang):
                                stale_counts[h["id"]] += 1
                else:
                    warns, failing_ids = _check_terms_detailed(u["target"], hits, lang, precomputed=precomputed)
                    new_glossary = [
                        f for f in warns
                        if not (f.get("level") == WARNING and f.get("code") in dismissed_codes)
                    ]
                    for fid in failing_ids:
                        if fid in active_target_ids:
                            stale_counts[fid] += 1

            new_flags = other_flags + new_glossary
            if new_flags != old_flags:
                new_json = json.dumps(new_flags, ensure_ascii=False) if new_flags else None
                chunk_updates.append((new_json, u["id"]))
                updated += 1
                if new_glossary:
                    flagged += 1
                elif had_glossary:
                    cleared += 1

        if chunk_updates:
            if conn.in_transaction:
                _apply_chunk(chunk_updates)
            else:
                with db.Tx(conn):
                    _apply_chunk(chunk_updates)

    if conn.in_transaction:
        _update_stale_meta()
    else:
        with db.Tx(conn):
            _update_stale_meta()

    return {
        "terms": len(term_texts),
        "checked": checked,
        "updated": updated,
        "flagged": flagged,
        "cleared": cleared,
        "stale": {str(gid): stale_counts.get(gid, 0) for gid in active_target_ids},
    }


def ingest_new_terms(
    conn: sqlite3.Connection,
    items: list[dict],
    origin: str,
    ordinary: set[str] | None = None,
    lang: langs.Language | None = None,
    _changed_terms: list[str] | None = None,
) -> dict:
    """Terms reported by an agent (new_terms.json). New ones become 'proposed'; a different
    translation for an existing term is only applied when the item says "update": true.

    ``ordinary``: everyday words of the source language. A single everyday word is not taken as a
    new term unless the agent says in which sense it is one ("sense"); a rejected term stays rejected.
    When ``lang`` is provided (and ``_changed_terms`` is not used to defer propagation), affected
    translated strings are propagated immediately."""
    added = changed = conflicts = skipped = 0
    touched: list[str] = []
    stamp = db.now()
    parsed: list[tuple[str, str, str, str, str, str, bool]] = []
    for it in items:
        term = str(it.get("term", "")).strip()
        tr = str(it.get("translation", "")).strip()
        if not term or not tr:
            continue
        parsed.append((
            term,
            tr,
            str(it.get("type", "") or "").strip().lower(),
            str(it.get("gender", "") or "").strip().lower(),
            str(it.get("note", "") or "").strip(),
            str(it.get("sense", "") or "").strip(),
            bool(it.get("update")),
        ))
    if not parsed:
        return {"added": 0, "changed": 0, "conflicts": 0, "skipped": 0}

    keys = list(dict.fromkeys(term.lower() for term, *_ in parsed))
    existing: dict[str, dict] = {}
    for i in range(0, len(keys), 500):
        chunk = keys[i:i + 500]
        placeholders = ",".join("?" * len(chunk))
        for r in conn.execute(f"SELECT * FROM glossary WHERE lower(term) IN ({placeholders})", chunk):
            existing.setdefault(r["term"].lower(), dict(r))

    new_rows: list[dict] = []
    dirty_existing: dict[int, dict] = {}
    for term, tr, ctype, gender, note, sense, want_update in parsed:
        key = term.lower()
        row = existing.get(key)
        cs = int(ctype in CASE_SENSITIVE_TYPES)
        if row is None:
            words = _TOKEN.findall(term)
            if ordinary and len(words) == 1 and words[0].lower() in ordinary and not sense:
                skipped += 1  # "Hold", "Light", "petal": a rendering that fitted one scene, not a term
                continue
            row = {
                "id": None,
                "term": term,
                "translation": tr,
                "type": ctype,
                "gender": gender,
                "note": note,
                "sense": sense,
                "status": "proposed",
                "case_sensitive": cs,
                "origin": origin,
                "updated_at": stamp,
            }
            existing[key] = row
            new_rows.append(row)
            added += 1
            touched.append(term)
        elif row["status"] == "rejected":
            skipped += 1
        elif row["status"] == "candidate" or not row["translation"]:
            row["translation"] = tr
            if ctype:
                row["type"] = ctype
            if gender:
                row["gender"] = gender
            row["status"] = "proposed"
            row["origin"] = origin
            row["updated_at"] = stamp
            if row["id"] is not None:
                dirty_existing[row["id"]] = row
            changed += 1
            touched.append(row["term"])
        elif langs.fold(row["translation"]) != langs.fold(tr):
            if want_update and row["status"] != "approved":
                row["note"] = f"{row['note'] or ''} (was: {row['translation']})".strip()
                row["translation"] = tr
                row["origin"] = origin
                row["updated_at"] = stamp
                if row["id"] is not None:
                    dirty_existing[row["id"]] = row
                changed += 1
                touched.append(row["term"])
            else:
                suggestion = f"{origin} suggested: {tr}"
                if suggestion not in (row["note"] or ""):
                    row["note"] = f"{row['note'] or ''} | {suggestion}".strip()
                    if row["id"] is not None:
                        dirty_existing[row["id"]] = row
                conflicts += 1
    if new_rows:
        conn.executemany(
            "INSERT INTO glossary(term, translation, type, gender, note, sense, status, case_sensitive, origin, updated_at) "
            "VALUES (?,?,?,?,?,?,'proposed',?,?,?)",
            [(r["term"], r["translation"], r["type"], r["gender"], r["note"], r["sense"],
              r["case_sensitive"], r["origin"], r["updated_at"]) for r in new_rows],
        )
    if dirty_existing:
        conn.executemany(
            "UPDATE glossary SET translation=?, type=?, gender=?, note=?, status=?, origin=?, updated_at=? WHERE id=?",
            [(r["translation"], r["type"], r["gender"], r["note"], r["status"], r["origin"], r["updated_at"], r["id"])
             for r in dirty_existing.values()],
        )
    if touched:
        if _changed_terms is not None:
            _changed_terms.extend(touched)
        elif lang is not None:
            propagate(conn, lang, ordinary=ordinary, terms=touched)
    return {"added": added, "changed": changed, "conflicts": conflicts, "skipped": skipped}
