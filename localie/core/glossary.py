"""Glossary: bootstrap candidates from the source text, match terms, check usage."""
from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from typing import Callable, Iterable

from . import db, langs, risk
from .markup import WARNING, issue

STALE_META_KEY = "glossary_stale"

TYPES = ["character", "location", "organization", "deity", "creature", "item", "spell",
         "mechanic", "title", "other"]
CASE_SENSITIVE_TYPES = {"character", "location", "organization", "deity"}
GENDERS = ["masculine", "feminine", "neuter", "plural"]
USABLE = ("approved", "proposed")

_TOKEN = re.compile(r"[A-Za-z0-9À-ÖØ-öø-ÿ]+(?:['’][A-Za-zÀ-ÖØ-öø-ÿ]+)*")  # "Crèche", "Faerûn" stay whole words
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


def _plain(text: str) -> str:
    """Text without tags, number slots and game variables ([1], [CAMP_Jergal_…], [<id>])."""
    return re.sub(r"<[^>]+>|\[\d+\]|\[[A-Za-z0-9]+_[\w-]+\]|\[[0-9a-fA-F-]{36}\]", " ", text)


def _singulars(word: str) -> list[str]:
    w = word.lower()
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
        for r in rows:
            toks = _TOKEN.findall(r["term"])
            if not toks:
                continue
            self.index[_key(toks)].append(r)
            self.ambiguous[r["id"]] = is_ambiguous(r, self.ordinary)
            self.max_n = max(self.max_n, min(len(toks), 8))

    def _as_term(self, word: str, start: int, plain: str, tagged: set[str]) -> bool:
        """Is this one-word hit used as a term rather than as an everyday word?"""
        w = word.lower().replace("’", "'")
        if w not in self.ordinary and not any(s in self.ordinary for s in _singulars(w)):
            return True
        if w in tagged:
            return True
        before = plain[:start].rstrip()
        return word[:1].isupper() and bool(before) and before[-1] not in ".!?:;…\"“”*-—–(|"

    def find(self, text: str) -> list[dict]:
        """The terms used in ``text``. Each hit also says whether the term is ``ambiguous`` and whether
        it stood inside a game tag (``in_tag``), where it is the game term for sure."""
        plain = _plain(text)
        spans = [(m.group(0), m.start()) for m in _TOKEN.finditer(plain)]
        toks = [t for t, _ in spans]
        tagged = ({w.lower() for seg in _LSTAG.findall(text) for w in _TOKEN.findall(seg[1])}
                  if "<LSTag" in text else set())
        found: dict[int, dict] = {}
        i = 0
        while i < len(toks):
            matched = 0
            for n in range(min(self.max_n, len(toks) - i), 0, -1):
                span = toks[i:i + n]
                keys = [_key(span)] + [_key(span[:-1] + [s]) for s in _singulars(span[-1])]
                if n > 1:  # "Gauntlets of Shar": the head noun comes first
                    keys += [_key([s] + span[1:]) for s in _singulars(span[0])]
                for k in keys:
                    for row in self.index.get(k, ()):
                        if row.get("case_sensitive") and not _case_ok(row["term"], span):
                            continue
                        if n == 1 and self.ordinary and not self._as_term(span[0], spans[i][1], plain, tagged):
                            continue
                        prev = found.get(row["id"])
                        in_tag = all(w.lower() in tagged for w in span) or bool(prev and prev["in_tag"])
                        found[row["id"]] = dict(row, in_tag=in_tag, ambiguous=self.ambiguous.get(row["id"], False))
                        matched = n
                if matched:
                    break
            i += matched or 1
        return list(found.values())


def _case_ok(term: str, span: list[str]) -> bool:
    t = _TOKEN.findall(term)
    return all(a[:1] == b[:1] for a, b in zip(t, span))


def usable_rows(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT id, term, translation, type, gender, note, sense, status, case_sensitive, keep_original FROM glossary "
        "WHERE status IN ('approved','proposed') AND (translation IS NOT NULL AND translation != '' OR keep_original=1)")]


def matcher(conn: sqlite3.Connection, ordinary: set[str] | None = None) -> Matcher:
    return Matcher(usable_rows(conn), ordinary)


def check_terms(target: str, matches: list[dict], lang: langs.Language) -> list[dict]:
    """Warnings for glossary terms whose agreed translation does not appear in ``target``.

    Greek nouns decline, so words are compared by stem (accent-folded). An ambiguous term (an everyday
    word, or one with a written-down sense) is only checked where a game tag marks it as the term:
    elsewhere the translator decides from the sentence whether the word is meant that way."""
    out = []
    tgt_words = langs.words(target or "")
    tgt_stems = {langs.stem(w, lang) for w in tgt_words}
    tgt_fold = langs.fold(target or "")
    stop = {langs.fold(w) for w in lang.stopwords}
    for m in matches:
        if m.get("ambiguous") and not m.get("in_tag"):
            continue
        if m.get("keep_original"):
            if m["term"].lower() not in (target or "").lower():
                out.append(issue(WARNING, "glossary", f"glossary: keep \"{m['term']}\" as is"))
            continue
        tr = (m.get("translation") or "").strip()
        if not tr:
            continue
        sig = [w for w in langs.words(tr) if len(langs.fold(w)) >= 3 and langs.fold(w) not in stop]
        if not sig:
            continue
        hits = 0
        for w in sig:
            s = langs.stem(w, lang)
            probe = s[:max(3, len(s) - 1)]
            if any(ts.startswith(probe) or (len(ts) >= 4 and s.startswith(ts)) for ts in tgt_stems) or langs.fold(w) in tgt_fold:
                hits += 1
        need = len(sig) if len(sig) <= 3 else round(len(sig) * 0.75)
        if hits < need:
            out.append(issue(WARNING, "glossary", f"glossary: \"{m['term']}\" should be \"{tr}\" (declined as needed)"))
    return out


def clean_note(note: str | None) -> str:
    """The note without the other renderings agents suggested later (kept for people, not for prompts)."""
    parts = [x.strip() for x in re.split(r"\s*\|\s*", note or "")]
    return " | ".join(x for x in parts if x and "suggested:" not in x)


def sense_of(m: dict) -> str:
    return (m.get("sense") or "").strip() or SENSE_BY_TYPE.get(m.get("type") or "", "the game term")


def brief_lines(matches: list[dict]) -> list[str]:
    lines = []
    for m in sorted(matches, key=lambda r: r["term"].lower()):
        meta = ", ".join(x for x in (m.get("type"), m.get("gender")) if x)
        tr = m["term"] if m.get("keep_original") else m.get("translation")
        tail = f"  ({meta})" if meta else ""
        if m.get("status") == "proposed":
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
_SENTENCE_END = re.compile(r"(^|[.!?…:;\"*(\[—–-])\s*$")
_TAG_TYPES = {"Spell": "spell", "Status": "mechanic", "Passive": "mechanic"}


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
    rows = conn.execute("SELECT source, kind FROM units WHERE status != 'obsolete' AND kind NOT IN ('dev','empty')").fetchall()
    progress(f"Scanning {len(rows):,} strings for terms…")
    plains = [_plain(r["source"]) for r in rows]
    tok = Counter()
    for p in plains:
        tok.update(_TOKEN.findall(p))

    def ordinary(word: str) -> bool:
        base = re.sub(r"['’]s$", "", word.split("-")[0])
        return base in _STOP_CAPS or base.isupper() or tok[base.lower()] >= 0.25 * max(1, tok[base])

    # 1) tooltip keywords, grouped by tooltip id
    tags: dict[str, dict] = {}
    for r in rows:
        for attrs, inner in _LSTAG.findall(r["source"]):
            words = _clean_term(_plain(inner))
            if not _TERM_OK.match(words or "-"):
                continue
            a = dict(_ATTR.findall(attrs))
            tid = (a.get("Tooltip") or a.get("Tootip") or a.get("Type") or words).strip()
            t = tags.setdefault(tid.lower(), {"id": tid, "forms": Counter(), "type": _TAG_TYPES.get(a.get("Type", ""), "mechanic"),
                                              "examples": []})
            t["forms"][_dictionary_form(words)] += 1
            if len(t["examples"]) < 3 and words not in " ".join(t["examples"]):
                t["examples"].append(_snippet(r["source"], words))

    # 2) proper names and 3) name strings
    spans = Counter()
    starts = Counter()  # how often a phrase opens a sentence (interjections like "Heh" nearly always do)
    for r, p in zip(rows, plains):
        if r["kind"] == "name":
            words = _clean_term(p.strip()).split()
            while words and (words[0] in _CONNECTORS or words[0] in _STOP_CAPS):
                words.pop(0)
            while words and (words[-1] in _CONNECTORS or words[-1] in _STOP_CAPS):
                words.pop()
            if 1 <= len(words) <= 5 and all(w[:1].isupper() or w in _CONNECTORS for w in words):
                spans[_clean_term(" ".join(words))] += 1
            continue
        for m in _NAME_SPAN.finditer(p):
            words = m.group(0).split()
            at_start = bool(_SENTENCE_END.search(p[:m.start()]))
            while words and (words[0] in _STOP_CAPS or words[0] in _CONNECTORS or (at_start and ordinary(words[0]))):
                words.pop(0)
                at_start = False
            while words and (words[-1] in _STOP_CAPS or words[-1] in _CONNECTORS):
                words.pop()
            if words:
                phrase = _clean_term(" ".join(words))
                spans[phrase] += 1
                if at_start:
                    starts[phrase] += 1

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

    progress(f"Counting usage of {len(cand):,} names…")
    names = list(cand.values())
    m = Matcher({"id": i, "term": c["term"], "case_sensitive": True} for i, c in enumerate(names))
    freq = Counter()
    examples: dict[int, list[str]] = defaultdict(list)
    for r in rows:
        if r["kind"] == "name":
            continue
        for hit in m.find(r["source"]):
            freq[hit["id"]] += 1
            if len(examples[hit["id"]]) < 3:
                examples[hit["id"]].append(_snippet(r["source"], hit["term"]))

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
    if seeds:  # domain words written in lowercase (races, classes, creatures…), counted case-insensitively
        seed_list = list(seeds.items())
        sm = Matcher({"id": i, "term": t, "case_sensitive": False} for i, (t, _) in enumerate(seed_list))
        sfreq = Counter()
        sex: dict[int, list[str]] = defaultdict(list)
        for r in rows:
            for hit in sm.find(r["source"]):
                sfreq[hit["id"]] += 1
                if len(sex[hit["id"]]) < 3:
                    sex[hit["id"]].append(_snippet(r["source"], hit["term"]))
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


def _snippet(text: str, term: str, width: int = 70) -> str:
    plain = re.sub(r"\s+", " ", _plain(text)).strip()
    pos = plain.lower().find(term.lower()[:max(3, len(term) - 2)])
    if pos < 0:
        return plain[: width * 2]
    a, b = max(0, pos - width), min(len(plain), pos + len(term) + width)
    return ("…" if a else "") + plain[a:b] + ("…" if b < len(plain) else "")


# ---- edits & propagation ---------------------------------------------------------
def _fts_query(term: str) -> str | None:
    """FTS5 prefix query narrowing units_fts to rows containing all significant words of ``term``."""
    pieces = [x for w in _TOKEN.findall(term) for x in re.findall(r"\w+", w) if len(x) >= 2]
    if not pieces:
        return None
    # the matcher also accepts plurals ("ladies" for "Lady"), so search by each word's beginning
    stems = []
    for x in pieces:
        s = re.sub(r"(ies|es|s|y)$", "", x.lower()) if len(x) > 3 else x.lower()
        stems.append(s if len(s) >= 2 else x.lower())
    return "source : (" + " AND ".join(f'"{x}" *' for x in stems) + ")"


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


def term_usage(
    conn: sqlite3.Connection,
    row: dict,
    lang: langs.Language,
    ordinary: set[str] | None = None,
):
    """Every non-obsolete string whose original has this term, with how its translation treats it:
    True (uses the rendering), False (does not), 'context' (an everyday word or kept unchanged),
    None (not translated yet)."""
    query = _fts_query(row["term"])
    if not query:
        return
    m = Matcher([row], ordinary)
    try:
        candidates = conn.execute(
            "SELECT u.id, u.uid, u.source, u.target, u.status FROM units_fts f JOIN units u ON u.id=f.rowid "
            "WHERE units_fts MATCH ? AND u.status != 'obsolete' ORDER BY u.id", (query,)).fetchall()
    except sqlite3.OperationalError:
        return
    for r in candidates:
        hits = m.find(r["source"])
        if not hits:
            continue
        used = None
        if r["target"]:
            if r["target"].strip() == r["source"].strip() and not row.get("keep_original"):
                used = "context"
            elif hits[0]["ambiguous"] and not hits[0]["in_tag"]:
                used = "context"
            else:
                used = not check_terms(r["target"], hits, lang)
        yield r, used


def propagate(
    conn: sqlite3.Connection,
    lang: langs.Language,
    ordinary: set[str] | None = None,
    terms: Iterable[str] | None = None,
    term_ids: Iterable[int] | None = None,
    progress: Callable[[str], None] = lambda m: None,
    chunk_size: int = 500,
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
    active_rows = usable_rows(conn)
    full_matcher = Matcher(active_rows, ordinary)

    target_norms = {_key(_TOKEN.findall(t)) for t in term_texts if _TOKEN.findall(t)}
    active_target_ids = {
        r["id"] for r in active_rows
        if _TOKEN.findall(r["term"]) and _key(_TOKEN.findall(r["term"])) in target_norms
    }
    all_matching_ids = {
        r["id"] for r in conn.execute("SELECT id, term FROM glossary")
        if _TOKEN.findall(r["term"]) and _key(_TOKEN.findall(r["term"])) in target_norms
    }
    inactive_target_ids = all_matching_ids - active_target_ids

    candidates: dict[int, sqlite3.Row] = {}
    for t in term_texts:
        query = _fts_query(t)
        if not query:
            continue
        try:
            rows = conn.execute(
                "SELECT u.id, u.source, u.target, u.status, u.flags "
                "FROM units_fts f JOIN units u ON u.id = f.rowid "
                "WHERE units_fts MATCH ? AND u.status IN ('translated','checked','reviewed') "
                "AND u.target IS NOT NULL",
                (query,),
            ).fetchall()
        except sqlite3.OperationalError:
            continue
        for r in rows:
            candidates[r["id"]] = r

    flag_updates: list[tuple[str | None, int]] = []
    stale_counts: Counter = Counter()
    flagged = 0
    cleared = 0

    for u in candidates.values():
        source = u["source"]
        target = u["target"]
        old_flags = _parse_flags(u["flags"])
        had_glossary = any(isinstance(f, dict) and f.get("code") == "glossary" for f in old_flags)
        other_flags = [f for f in old_flags if not (isinstance(f, dict) and f.get("code") == "glossary")]

        if (target or "").strip() == (source or "").strip():
            new_glossary: list[dict] = []
        else:
            hits = full_matcher.find(source)
            new_glossary = check_terms(target, hits, lang)
            for h in hits:
                if h["id"] in active_target_ids and not (h.get("ambiguous") and not h.get("in_tag")):
                    if check_terms(target, [h], lang):
                        stale_counts[h["id"]] += 1

        new_flags = other_flags + new_glossary
        if new_flags != old_flags:
            new_json = json.dumps(new_flags, ensure_ascii=False) if new_flags else None
            flag_updates.append((new_json, u["id"]))
            if new_glossary:
                flagged += 1
            elif had_glossary:
                cleared += 1

    def _apply_chunk(chunk: list[tuple[str | None, int]]) -> None:
        conn.executemany("UPDATE units SET flags=? WHERE id=?", chunk)
        risk.rescore(conn, ids=[uid for _, uid in chunk], lang=lang)

    def _update_stale_meta() -> None:
        stale = get_stale_counts(conn)
        if stale:
            existing_ids = {
                str(r[0]) for r in conn.execute("SELECT id FROM glossary")
            }
            for k in list(stale):
                if k not in existing_ids:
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

    if conn.in_transaction:
        if flag_updates:
            _apply_chunk(flag_updates)
        _update_stale_meta()
    else:
        for i in range(0, len(flag_updates), chunk_size):
            chunk = flag_updates[i:i + chunk_size]
            if i:
                progress(f"Updating {i:,} / {len(flag_updates):,} translations…")
            with db.Tx(conn):
                _apply_chunk(chunk)
        with db.Tx(conn):
            _update_stale_meta()

    return {
        "terms": len(term_texts),
        "checked": len(candidates),
        "updated": len(flag_updates),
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


def _term_flag_matches(flag: dict, term_names: set[str]) -> bool:
    if not isinstance(flag, dict) or flag.get("code") != "glossary":
        return False
    msg = flag.get("msg") or ""
    return any(f'"{t}"' in msg for t in term_names if t)


def flag_stale_units(
    conn: sqlite3.Connection,
    term_row: dict,
    lang: langs.Language,
    ordinary: set[str] | None = None,
    old_term: str | None = None,
) -> list[int]:
    """Flag translated units that do not use an approved glossary term's rendering and rescore them.

    Runs inside the caller's transaction (like ``risk.rescore``) and returns the list of updated unit ids.
    """
    from . import risk

    if term_row.get("status") != "approved":
        return []
    if not (term_row.get("translation") or "").strip() and not term_row.get("keep_original"):
        return []
    term = (term_row.get("term") or "").strip()
    if not term:
        return []
    pieces = [x for w in _TOKEN.findall(term) for x in re.findall(r"\w+", w) if len(x) >= 2]
    if not pieces:
        return []
    stems = [re.sub(r"(ies|es|s|y)$", "", x.lower()) if len(x) > 3 else x for x in pieces]
    stems = [s for s in stems if len(s) >= 2]
    if not stems:
        return []
    query = "source : (" + " AND ".join(f'"{x}" *' for x in stems) + ")"
    try:
        candidates = conn.execute(
            "SELECT u.id, u.source, u.target, u.flags FROM units_fts f JOIN units u ON u.id = f.rowid "
            "WHERE units_fts MATCH ? AND u.status IN ('translated','checked','reviewed') AND u.target IS NOT NULL",
            (query,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []

    m = Matcher([term_row], ordinary)
    term_names = {term} | ({old_term.strip()} if old_term and old_term.strip() else set())
    updates: list[tuple[str | None, int]] = []
    changed_ids: list[int] = []
    for r in candidates:
        if r["target"].strip() == r["source"].strip():
            continue
        hits = m.find(r["source"])
        if not hits:
            continue
        new_issues = check_terms(r["target"], hits, lang)
        try:
            cur_flags = json.loads(r["flags"] or "[]")
            if not isinstance(cur_flags, list):
                cur_flags = []
        except (ValueError, TypeError):
            cur_flags = []
        kept_flags = [f for f in cur_flags if not _term_flag_matches(f, term_names)]
        next_flags = kept_flags + new_issues
        if next_flags != cur_flags:
            updates.append((json.dumps(next_flags, ensure_ascii=False) if next_flags else None, r["id"]))
            changed_ids.append(r["id"])
    if updates:
        conn.executemany("UPDATE units SET flags=? WHERE id=?", updates)
        risk.rescore(conn, ids=changed_ids, lang=lang)
    return changed_ids
