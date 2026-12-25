"""Did each answer land on its own line?

A model that loses its place in a long batch keeps numbering its answers in sequence while the
content runs ahead (it skipped lines) or falls behind (it split one line in two): every answer
after that point sits on the wrong string, and most of them still pass the usual checks.

Each pairing of a translation with a source line gets a score from cheap signals — length ratio,
end punctuation, questions and exclamations, numbers, capitalised names, tags, narration asterisks
and, when the project has one, word overlap with the old reference translation of that line. The
weights are learned from the project's own translations (each line with its own source versus the
same line with its neighbours' sources), so they fit any language pair; built-in defaults cover a
project with too little data. A run of answers that fits lines a fixed distance away clearly better
than their own is a shifted run.
"""
from __future__ import annotations

import json
import math
import random
import re
import statistics
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from . import db, langs, markup, tm

MIN_TRAIN = 3000          # aligned lines needed before a project's own weights replace the defaults
TRAIN_SAMPLE = 60000      # lines used to learn them
RUN_SCORE = 14.0          # evidence (log-odds) a run of shifted answers must reach, with reference translations
RUN_SCORE_PLAIN = 20.0    # ... and without (the other signals are weaker)
RUN_LINES = 3             # ... with at least this many answers that clearly fit the other line
GAIN_CAP = 6.0            # no single answer adds more than this to a run
SINGLE_SCORE = 15.0       # one answer that clearly belongs to a neighbour (needs a reference translation)
WEAK = -3.0               # an answer that fits its own line this badly is worth a closer look
MAX_OFFSET = 60           # how far answers may have run ahead or fallen behind
REALIGN_EVIDENCE = 20.0   # a reply that came back short (or long) is only re-sorted on this much evidence
DROP_EVIDENCE = 8.0       # ... and with less (but this much), the answers that seem to have slipped are asked again
DEFAULT_FILE = Path(__file__).with_name("align_default.json")

_TRAIL = re.compile(r"[\s\"'*)\]»”’>」』】）》]+$")
_SPACE = re.compile(r"\s+")
_NOTES = re.compile(r"\[[^\[\]]*\]|\|")   # writers' notes and condition markers that translators may drop
_NUM = re.compile(r"\d+(?:[.,]\d+)?")
_TOKEN = re.compile(r"([^\W\d_]+(?:['’\-][^\W\d_]+)*)|([.!?…:;؟。！？：]+)")
_WORD = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)?")
_SPACELESS_PART = re.compile(f"({langs._SPACELESS_CHAR.pattern}+)")
_STOP_CAPS = {"i", "i'm", "i'll", "i've", "i'd", "o", "ok"}
_EMPHASIS = re.compile(r"</?(i|b|hl|I|B)>|<br>")


def _norm_num(s: str) -> str:
    """Normalize Unicode decimal digits (e.g. Arabic-Indic, fullwidth) to ASCII digits."""
    if s.isascii():
        return s
    out = []
    for c in s:
        d = unicodedata.digit(c, None)
        out.append(str(d) if d is not None else c)
    return "".join(out)


def _stems(folded: str) -> frozenset[str]:
    """Extract content-word stems for spaced scripts and overlapping character bigrams for spaceless runs."""
    if not langs._SPACELESS_CHAR.search(folded):
        return frozenset(w[:max(4, len(w) - 2)] for w in _WORD.findall(folded) if len(w) >= 4)
    out: set[str] = set()
    for w in _WORD.findall(folded):
        if not langs._SPACELESS_CHAR.search(w):
            if len(w) >= 4:
                out.add(w[:max(4, len(w) - 2)])
            continue
        for idx, seg in enumerate(_SPACELESS_PART.split(w)):
            if not seg:
                continue
            if idx % 2 == 1:
                if len(seg) >= 2:
                    out.update(seg[i:i + 2] for i in range(len(seg) - 1))
            elif len(seg) >= 4:
                out.add(seg[:max(4, len(seg) - 2)])
    return frozenset(out)


@dataclass(slots=True)
class Sig:
    """What the checks need from one string, computed once."""
    ln: float                  # log of the visible length
    end: str                   # final punctuation class
    digits: tuple
    caps: int                  # capitalised words that do not start a sentence (names, titles), up to 3
    sents: int                 # sentence breaks inside the string
    q: int                     # question marks, up to 2
    ex: int                    # exclamation marks, up to 2
    star: int                  # *narration*
    tags: int                  # placeholders / tags (not emphasis)
    stems: frozenset           # content-word stems (target-language strings only)


def signature(text: str | None, protected: re.Pattern, greek_q: bool = False, stems: bool = False,
              lang: langs.Language | None = None, *, adapter=None, uid: str | None = None) -> Sig | None:
    """``greek_q``: ';' is the question mark (Greek). ``stems``: collect word stems (target language).
    ``lang``: optional Language profile supplying question marks, sentence stops, and casing."""
    if text is None:
        return None
    if lang is not None:
        q_marks = set(lang.question_marks)
        stops = set(lang.sentence_stops)
        if greek_q:
            q_marks.add(";")
            stops.add(";")
        cased = lang.cased
    else:
        q_marks = {"?", ";"} if greek_q else {"?"}
        stops = {".", "!", "?", ";"} if greek_q else {".", "!", "?"}
        cased = True
    raw = text.strip()
    prot = (
        adapter.protected_for(uid)
        if adapter is not None and uid is not None and hasattr(adapter, "protected_for")
        else protected
    )
    tags = sum(1 for t in prot.findall(raw) if not _EMPHASIS.fullmatch(t))
    stripped = markup.strip_markup(raw, prot, adapter, uid=uid)
    plain = _SPACE.sub(" ", _NOTES.sub(" ", stripped)).strip()
    tail = _TRAIL.sub("", plain)
    last = tail[-1:]
    if tail.endswith(("...", "…")):
        end = "…"
    elif last in q_marks:
        end = "?"
    elif last in ("!", "！"):
        end = "!"
    elif last in (".", "。"):
        end = "."
    elif last in (":", "："):
        end = ":"
    elif last in (",", "、", "，", "،"):
        end = ","
    elif last in ("-", "—", "–"):
        end = "-"
    else:
        end = "w"
    q = sum(plain.count(m) for m in q_marks)
    ex = plain.count("!") + plain.count("！")
    caps = sents = 0
    start, brk, seen = True, False, False
    for word, punct in _TOKEN.findall(plain):
        if punct:
            if "…" in punct or ".." in punct:
                start = True  # a pause, not a new sentence (but a capital after it is no name)
                continue
            if seen and any(c in stops for c in punct):
                start = brk = True
            elif punct.startswith((":", "：")):
                start = True  # capitals after a colon are not names
            continue
        if brk:
            sents += 1
        elif cased and not start and word[0].isupper() and word.lower() not in _STOP_CAPS:
            caps += 1
        start = brk = False
        seen = True
    st = _stems(langs.fold(plain)) if stems else frozenset()
    digits = tuple(sorted(_norm_num(n) for n in _NUM.findall(plain)))
    return Sig(math.log(len(plain) + 8), end, digits, min(caps, 3), sents, min(q, 2),
               min(ex, 2), int(raw.startswith("*")), tags, st)


def _ref_bin(t: Sig, r: Sig | None) -> str:
    if r is None or not r.stems or not t.stems:
        return "na"
    d = 2 * len(t.stems & r.stems) / (len(t.stems) + len(r.stems))
    return "r0" if d == 0 else f"r{min(5, 1 + int(d / 0.2))}"


def _len_bin(t: Sig, s: Sig, c: float) -> int:
    return max(-12, min(15, round((t.ln - s.ln - c) / 0.15)))


def features(t: Sig, s: Sig, r: Sig | None, c: float = 0.0) -> tuple:
    """The categorical features of pairing translation ``t`` with source ``s`` (and its reference
    ``r``); ``c`` is the usual length ratio of the language pair (log), so lengths compare fairly."""
    dig = "none" if not t.digits and not s.digits else ("same" if t.digits == s.digits else "diff")
    tag = "none" if not t.tags and not s.tags else ("same" if t.tags == s.tags else "diff")
    return (("len", _len_bin(t, s, c)), ("end", s.end + t.end), ("dig", dig), ("caps", s.caps * 10 + t.caps),
            ("sent", max(-2, min(2, t.sents - s.sents))), ("q", s.q * 10 + t.q), ("ex", s.ex * 10 + t.ex),
            ("star", s.star * 10 + t.star), ("tag", tag), ("ref", _ref_bin(t, r)))


def center(pairs) -> float | None:
    """The batch's typical length ratio (log) from (translation, source) pairs, if there are enough."""
    xs = [t.ln - s.ln for t, s in pairs if t is not None and s is not None]
    return statistics.median(xs) if len(xs) >= 5 else None


class Model:
    """Log-odds per feature value: aligned pairs versus neighbouring (misaligned) pairs."""

    def __init__(self, table: dict, trained_on: int = 0, center: float = 0.0):
        self.table = {f: {self._key(k): v for k, v in vals.items()} for f, vals in table.items()}
        self.trained_on = trained_on
        self.center = center
        self._t = tuple(self.table.get(f, {}) for f in ("len", "end", "dig", "caps", "sent", "q", "ex", "star", "tag", "ref"))

    @staticmethod
    def _key(k):
        try:
            return int(k)
        except (TypeError, ValueError):
            return k

    def score(self, t: Sig, s: Sig, r: Sig | None = None, c: float = 0.0) -> float:
        """Log-odds that ``t`` is the translation of ``s`` rather than of a neighbouring line."""
        ln, end, dig, caps, sent, q, ex, star, tag, ref = self._t
        v = ln.get(_len_bin(t, s, c), 0.0) + end.get(s.end + t.end, 0.0)
        v += dig.get(("same" if t.digits == s.digits else "diff") if t.digits or s.digits else "none", 0.0)
        v += tag.get(("same" if t.tags == s.tags else "diff") if t.tags or s.tags else "none", 0.0)
        v += (caps.get(s.caps * 10 + t.caps, 0.0) + sent.get(max(-2, min(2, t.sents - s.sents)), 0.0)
              + q.get(s.q * 10 + t.q, 0.0) + ex.get(s.ex * 10 + t.ex, 0.0) + star.get(s.star * 10 + t.star, 0.0))
        return v + ref.get(_ref_bin(t, r), 0.0)

    def to_json(self) -> dict:
        return {"table": {f: {str(k): round(v, 3) for k, v in vals.items()} for f, vals in self.table.items()},
                "trained_on": self.trained_on, "center": round(self.center, 4)}

    @classmethod
    def from_json(cls, data: dict) -> "Model":
        return cls(data["table"], data.get("trained_on", 0), data.get("center", 0.0))


def train(batches) -> Model:
    """``batches``: lists of (source Sig, target Sig or None, reference Sig or None) in batch order."""
    pos: dict = {}
    neg: dict = {}
    n_pos = n_neg = 0
    centers = []
    for rows in batches:
        c = center((t, s) for s, t, _ in rows)
        if c is None:
            c = statistics.median(centers) if centers else 0.0
        else:
            centers.append(c)
        for i, (s, t, r) in enumerate(rows):
            if t is None:
                continue
            n_pos += 1
            for f, v in features(t, s, r, c):
                pos.setdefault(f, {}).setdefault(v, 0)
                pos[f][v] += 1
            for j in (i - 2, i - 1, i + 1, i + 2):
                if 0 <= j < len(rows) and rows[j][0] != s:
                    n_neg += 1
                    for f, v in features(t, rows[j][0], rows[j][2], c):
                        neg.setdefault(f, {}).setdefault(v, 0)
                        neg[f][v] += 1
    table = {}
    for f in set(pos) | set(neg):
        vals = set(pos.get(f, {})) | set(neg.get(f, {}))
        k = len(vals) + 1
        table[f] = {v: math.log((pos.get(f, {}).get(v, 0) + 1) / (n_pos + k))
                    - math.log((neg.get(f, {}).get(v, 0) + 1) / (n_neg + k)) for v in vals}
    return Model(table, n_pos, statistics.median(centers) if centers else 0.0)


_default: Model | None = None
_default_adapted: dict[
    tuple[str, bool, bool, bool, float, str, bool, bool, bool, float],
    Model,
] = {}


def default_model(source_lang: langs.Language | None = None,
                  target_lang: langs.Language | None = None) -> Model:
    global _default
    if _default is None:
        _default = Model.from_json(json.loads(DEFAULT_FILE.read_text(encoding="utf-8")))
    if source_lang is None and target_lang is None:
        return _default
    src = source_lang or langs.get("en")
    tgt = target_lang or langs.get("el")
    src_exp = src.expansion if src.expansion > 0 else 1.0
    tgt_exp = tgt.expansion if tgt.expansion > 0 else 1.0
    if (src.code, tgt.code) == ("en", "el"):      # what the shipped model was trained on
        return _default
    key = (
        src.code, src.cased, src.uses_sentence_periods, src.capitalizes_nouns, src_exp,
        tgt.code, tgt.cased, tgt.uses_sentence_periods, tgt.capitalizes_nouns, tgt_exp,
    )
    m = _default_adapted.get(key)
    if m is None:
        table = {f: dict(vals) for f, vals in _default.table.items()}
        if not src.cased or not tgt.cased or src.capitalizes_nouns != tgt.capitalizes_nouns:
            table["caps"] = {k: 0.0 for k in table.get("caps", {})}
        if not src.uses_sentence_periods or not tgt.uses_sentence_periods:
            table["sent"] = {k: 0.0 for k in table.get("sent", {})}
            table["end"] = {
                k: (0.0 if "." in str(k) else v)
                for k, v in table.get("end", {}).items()
            }
        m = Model(table, _default.trained_on, math.log(tgt_exp / src_exp))
        _default_adapted[key] = m
    return m


# ---- detection -----------------------------------------------------------------------------
def _segments(gains: list[float | None], min_score: float) -> list[tuple[int, int, float]]:
    """Disjoint stretches whose gains add up to at least ``min_score`` (greedy, best first)."""
    out = []
    g = [x if x is not None else 0.0 for x in gains]
    blocked = [False] * len(g)
    while True:
        best, cur, start, span = 0.0, 0.0, 0, None
        for i, x in enumerate(g):
            if blocked[i]:
                cur, start = 0.0, i + 1
                continue
            if cur <= 0:
                cur, start = 0.0, i
            cur += x
            if cur > best:
                best, span = cur, (start, i)
        if span is None or best < min_score:
            return out
        out.append((span[0], span[1], best))
        for i in range(span[0], span[1] + 1):
            blocked[i] = True


def find_shifts(src: list[Sig], tgt: list[Sig | None], ref: list[Sig | None], model: Model,
                max_offset: int = MAX_OFFSET, run_score: float | None = None, single_score: float = SINGLE_SCORE,
                debug: list | None = None) -> dict[int, tuple[int, float]]:
    """Positions whose translation belongs to another line: {position: (offset, evidence)}.

    Lists are in batch order; ``tgt[i]`` is None for lines without a translation (they neither
    count for nor against a run). A run needs several answers that each fit the other line better
    (one striking line cannot carry it); a single answer is only judged with a reference
    translation, which is far more telling than the other signals."""
    size = len(src)
    c = center(zip(tgt, src))
    c = model.center if c is None else c
    if run_score is None:
        with_ref = sum(1 for r in ref if r is not None and r.stems)
        run_score = RUN_SCORE if with_ref >= 0.5 * size else RUN_SCORE_PLAIN
    own = [model.score(t, src[i], ref[i], c) if t is not None else None for i, t in enumerate(tgt)]
    # cheap trigger: only look further around answers that fit their own line poorly (about 1 in 200
    # of good answers; nearly every answer in a shifted run)
    weak = [i for i, o in enumerate(own) if o is not None and o < WEAK]
    if not weak:
        return {}
    zones: list[list[int]] = []
    for i in weak:
        if zones and i - zones[-1][1] <= 8:
            zones[-1][1] = i
        else:
            zones.append([i, i])
    found: dict[int, tuple[int, float]] = {}
    reach = min(max_offset, size - 1)
    for lo, hi in zones:
        lo, hi = max(0, lo - 4), min(size - 1, hi + 4)
        for d in range(-reach, reach + 1):
            if d == 0:
                continue
            gains: list[float | None] = []
            for i in range(lo, hi + 1):
                j = i + d
                if tgt[i] is None or not 0 <= j < size:
                    gains.append(None)
                    continue
                gains.append(model.score(tgt[i], src[j], ref[j], c) - own[i])
            capped = [None if g is None else min(g, GAIN_CAP) for g in gains]
            for a, b, total in _segments(capped, min(run_score, single_score)):
                hits = [lo + k for k in range(a, b + 1) if gains[k] is not None and gains[k] > 0]
                strong = [i for i in hits if gains[i - lo] >= 2]
                run = total >= run_score and len(strong) >= RUN_LINES
                single = (len(hits) == 1 and ref[hits[0] + d] is not None and bool(ref[hits[0] + d].stems)
                          and gains[hits[0] - lo] >= single_score and own[hits[0]] < WEAK)
                if debug is not None and (run or len(strong) >= 2):
                    debug.append((d, lo + a, lo + b, round(total, 1), len(strong), run or single))
                if not (run or single):
                    continue
                for i in hits:
                    if i not in found or found[i][1] < total:
                        found[i] = (d, total)
    return found


def _norm_words(text: str) -> set[str]:
    folded = langs.fold(_NOTES.sub(" ", re.sub(r"<[^>]*>", " ", text or "")))
    if not langs._SPACELESS_CHAR.search(folded):
        return set(_WORD.findall(folded))
    out: set[str] = set()
    for w in _WORD.findall(folded):
        if not langs._SPACELESS_CHAR.search(w):
            out.add(w)
            continue
        for idx, seg in enumerate(_SPACELESS_PART.split(w)):
            if not seg:
                continue
            if idx % 2 == 1:
                if len(seg) >= 2:
                    out.update(seg[i:i + 2] for i in range(len(seg) - 1))
                else:
                    out.add(seg)
            else:
                out.add(seg)
    return out


def find_duplicates(sources: list[str], src: list[Sig], tgt: list[Sig | None], ref: list[Sig | None],
                    model: Model, window: int = 3) -> dict[int, int]:
    """Answers that repeat a nearby line's translation although the originals differ — the model
    wrote one line's translation twice, once on the wrong number: {position: position it belongs to}."""
    c = center(zip(tgt, src))
    c = model.center if c is None else c
    out: dict[int, int] = {}
    for i, t in enumerate(tgt):
        if t is None or len(t.stems) < 2:
            continue
        for j in range(max(0, i - window), min(len(tgt), i + window + 1)):
            if j == i or tgt[j] is None:
                continue
            a, b = t.stems, tgt[j].stems
            if 2 * len(a & b) / (len(a) + len(b)) < 0.85:
                continue
            ws, wo = _norm_words(sources[i]), _norm_words(sources[j])
            if ws and wo and len(ws & wo) / len(ws | wo) >= 0.5:
                continue  # similar originals: similar translations are expected
            here, there = model.score(t, src[i], ref[i], c), model.score(t, src[j], ref[j], c)
            if there - here >= 4 and here < 0:
                out[i] = j
    return out


def realign(order: list[int], answers: dict[int, Sig], src: dict[int, Sig], ref: dict[int, Sig | None],
            gap: int, model: Model, penalty: float = 6.0) -> dict:
    """A reply came back with ``gap`` lines missing at the end (gap > 0: the answers ran ahead of
    the numbering) or with ``-gap`` numbers too many (gap < 0: they fell behind). Find where the
    answers slipped: {"slipped": {n: line it belongs to}, "unsure": [n...], "evidence": float}."""
    size = len(order)
    pos = [p for p, n in enumerate(order) if n in answers]
    offs = list(range(0, gap + 1)) if gap > 0 else list(range(gap, 1))
    if not pos or len(offs) == 1:
        return {"slipped": {}, "unsure": [], "evidence": 0.0}
    c = center((answers[order[p]], src[order[p]]) for p in pos)
    c = model.center if c is None else c
    neg_inf = float("-inf")

    def emit(p: int, o: int) -> float:
        q = p + o
        if not 0 <= q < size:
            return neg_inf
        return model.score(answers[order[p]], src[order[q]], ref.get(order[q]), c)

    # offsets only grow: skipped lines push answers further ahead, split lines further behind
    rank = sorted(offs, key=abs)
    V = {o: (0.0 if o == 0 else -penalty) + emit(pos[0], o) for o in rank}
    back = []
    for p in pos[1:]:
        nv, bp, run_best, run_arg = {}, {}, neg_inf, None
        for o in rank:  # |o| ascending: the best earlier state with a smaller |offset| can move here
            if run_arg is not None and run_best - penalty > V[o]:
                nv[o], bp[o] = run_best - penalty, run_arg
            else:
                nv[o], bp[o] = V[o], o
            if V[o] > run_best:
                run_best, run_arg = V[o], o
            nv[o] += emit(p, o)
        back.append(bp)
        V = nv
    o = max(V, key=V.get)
    path = [o]
    for bp in reversed(back):
        o = bp[o]
        path.append(o)
    path.reverse()
    evidence = sum(emit(p, o) - emit(p, 0) for p, o in zip(pos, path) if o != 0)
    slipped = {order[p]: order[p + o] for p, o in zip(pos, path) if o != 0}
    # answers just before a slip are often already off: drop them unless they clearly fit
    unsure = []
    for k in range(1, len(path)):
        if path[k] != path[k - 1]:
            unsure += [order[pos[kk]] for kk in range(max(0, k - 2), k)
                       if path[kk] == path[k - 1] and emit(pos[kk], path[kk]) < 2.0]
    return {"slipped": slipped, "unsure": unsure, "evidence": round(evidence, 1)}


# ---- a project's model and checks ----------------------------------------------------------
_models: dict[tuple[str, str, str], Model] = {}
_lock = threading.Lock()


def _greek_q(project) -> bool:
    return ";" in project.lang.question_marks or project.lang.code == "el"


def _source_lang(project) -> langs.Language:
    """Resolve the project's source Language profile from config['source_lang'], falling back to English."""
    raw = (getattr(project, "config", None) or {}).get("source_lang")
    if not raw or not isinstance(raw, str) or not raw.strip():
        return langs.get("en")
    profiles = langs.all_profiles()
    raw_s = raw.strip()
    prof = langs.get(raw_s)
    if prof.code in profiles:
        return prof
    code = tm.normalize_source_lang(raw_s)
    prof = langs.get(code)
    if prof.code in profiles:
        return prof
    raw_low = raw_s.lower()
    for p in profiles.values():
        if p.name.lower() == raw_low:
            return p
    return langs.get("en")


def _model_key(project, src_lang: langs.Language | None = None) -> tuple[str, str, str]:
    src = src_lang or _source_lang(project)
    return (str(project.folder), src.code, project.lang.code)


def model_for(project) -> Model:
    """The project's learned weights (after a quality check has trained them), else the defaults."""
    src_lang = _source_lang(project)
    key = _model_key(project, src_lang)
    with _lock:
        m = _models.get(key)
        if m is None:
            data = db.get_meta(project.conn, "align_model")
            m = (Model.from_json(data) if data and data.get("trained_on", 0) >= MIN_TRAIN
                 else default_model(src_lang, project.lang))
            _models[key] = m
        return m


def batch_rows(project, task_id: str) -> list:
    return project.conn.execute(
        "SELECT ti.n, u.id, u.uid, u.source, u.source_hash, u.target, u.ref, u.status, u.origin, u.kind FROM task_items ti "
        "JOIN units u ON u.id = ti.ref_id WHERE ti.task_id=? ORDER BY ti.n", (task_id,)).fetchall()


def usable(r) -> bool:
    return bool(r["target"]) and r["status"] in ("translated", "checked", "reviewed") and r["target"] != r["source"]


def retrain(project, progress=lambda m: None) -> Model:
    """Learn the project's own weights from a sample of its saved batches."""
    adapter = project.adapter
    protected, gq, lang, src_lang = adapter.PROTECTED, _greek_q(project), project.lang, _source_lang(project)
    ids = [r[0] for r in project.conn.execute(
        "SELECT id FROM tasks WHERE kind='translate' AND status='submitted' ORDER BY created_at")]
    random.Random(1).shuffle(ids)
    batches, lines = [], 0
    for tid in ids:
        if lines >= TRAIN_SAMPLE:
            break
        rows = batch_rows(project, tid)
        batch = [(signature(r["source"], protected, lang=src_lang, adapter=adapter, uid=r["uid"]),
                  signature(r["target"], protected, gq, True, lang=lang, adapter=adapter, uid=r["uid"]) if usable(r) else None,
                  signature(r["ref"], protected, gq, True, lang=lang, adapter=adapter, uid=r["uid"]) if r["ref"] else None) for r in rows]
        lines += sum(1 for b in batch if b[1] is not None)
        batches.append(batch)
    if lines < MIN_TRAIN:
        return model_for(project)
    progress(f"Learning this project's alignment signals from {lines:,} lines…")
    m = train(batches)
    db.set_meta(project.conn, "align_model", m.to_json())
    with _lock:
        _models[_model_key(project, src_lang)] = m
    return m


def _snippet(text: str, width: int = 70) -> str:
    t = _SPACE.sub(" ", re.sub(r"<[^>]*>", "", text or "")).strip()
    return t if len(t) <= width else t[:width - 1].rstrip() + "…"


def check_lines(project, lines: list[tuple[str, str | None, str | None]], model: Model | None = None,
                *, uids: list[str | None] | None = None) -> dict[int, dict]:
    """``lines``: (source, translation or None, reference or None) in batch order. Returns
    {position: issue} for translations that sit on the wrong line."""
    if len(lines) < 2:
        return {}
    model = model or model_for(project)
    adapter = project.adapter
    protected, gq, lang, src_lang = adapter.PROTECTED, _greek_q(project), project.lang, _source_lang(project)
    line_uids = uids if uids is not None else [None] * len(lines)
    src = [signature(s, protected, lang=src_lang, adapter=adapter, uid=u) for (s, _, _), u in zip(lines, line_uids)]
    tgt = [signature(t, protected, gq, True, lang=lang, adapter=adapter, uid=u) if t else None for (_, t, _), u in zip(lines, line_uids)]
    ref = [signature(r, protected, gq, True, lang=lang, adapter=adapter, uid=u) if r else None for (_, _, r), u in zip(lines, line_uids)]
    out: dict[int, dict] = {}
    for i, (d, _) in find_shifts(src, tgt, ref, model).items():
        out[i] = markup.issue(markup.ERROR, "shifted", "this is the translation of another line (“"
                              + _snippet(lines[i + d][0]) + "”), not of this one — the answers slipped")
    for i, j in find_duplicates([s for s, _, _ in lines], src, tgt, ref, model).items():
        out.setdefault(i, markup.issue(markup.ERROR, "shifted", "same translation as a nearby line (“"
                                       + _snippet(lines[j][0]) + "”) — it belongs there, not here"))
    return out


def repair_reply(project, order: list[int], updates: dict[int, dict], extra: int, sources: dict[int, str],
                 unit_ids: dict[int, int]) -> tuple[dict[int, dict], dict | None]:
    """A reply whose answers ran ahead (lines missing at the end) or fell behind (numbers left
    over): put the answers back on their own lines. Returns the corrected updates and a summary,
    or the updates unchanged and None when nothing slipped."""
    pos = {n: p for p, n in enumerate(order)}
    answered = [n for n in order if "text" in updates.get(n, {}) and updates[n]["text"].strip() != "="]
    if len(answered) < 3:
        return updates, None
    last = max(pos[n] for n in updates if n in pos)
    gap = len(order) - 1 - last
    if gap == 0 and extra:
        gap = -min(extra, 10)
    if gap == 0:
        return updates, None
    gap = max(-MAX_OFFSET, min(MAX_OFFSET, gap))
    adapter = project.adapter
    protected, gq, lang, src_lang = adapter.PROTECTED, _greek_q(project), project.lang, _source_lang(project)
    ids = [unit_ids[n] for n in order if n in unit_ids]
    refs: dict[int, str | None] = {}
    uids_by_id: dict[int, str] = {}
    if ids:
        for row_id, row_uid, row_ref in project.conn.execute(
            f"SELECT id, uid, ref FROM units WHERE id IN ({','.join('?' * len(ids))})", ids
        ):
            uids_by_id[row_id] = row_uid
            refs[row_id] = row_ref
    src = {n: signature(sources[n], protected, lang=src_lang, adapter=adapter, uid=uids_by_id.get(unit_ids.get(n))) for n in order}
    ref = {n: signature(refs.get(unit_ids.get(n)), protected, gq, True, lang=lang, adapter=adapter, uid=uids_by_id.get(unit_ids.get(n)))
           if refs.get(unit_ids.get(n)) else None
           for n in order}
    answers = {n: signature(updates[n]["text"], protected, gq, True, lang=lang, adapter=adapter, uid=uids_by_id.get(unit_ids.get(n))) for n in answered}
    res = realign(order, answers, src, ref, gap, model_for(project))
    if not res["slipped"] or res["evidence"] < DROP_EVIDENCE:
        return updates, None
    out = {n: u for n, u in updates.items() if n not in res["slipped"] and n not in res["unsure"]}
    first = min(res["slipped"], key=lambda n: pos[n])
    summary = {"from": first, "gap": gap, "moved": 0, "dropped": len(res["slipped"]) + len(res["unsure"]),
               "evidence": res["evidence"]}
    if res["evidence"] < REALIGN_EVIDENCE:  # probably slipped, too little to go on: ask for those lines again
        return out, summary
    moved, clash = {}, set()
    for n, real in res["slipped"].items():
        if real in moved or real in out:
            clash.add(real)
        else:
            moved[real] = updates[n]
    for real in clash:
        moved.pop(real, None)
        out.pop(real, None)
    out.update(moved)
    return out, dict(summary, moved=len(moved), dropped=len(res["unsure"]) + len(clash))
