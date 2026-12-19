"""Differential parity tests verifying optimized QA, glossary, markup, and langs match baseline semantics."""
from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter, defaultdict

import pytest

from localie.adapters import bg3
from localie.core import db, glossary, langs, markup, qa, risk
from localie.core.project import Project

from .fixtures import make_english_pak


# ---- Reference baseline implementations (pre-optimization) --------------------------------

def _ref_fold(text: str) -> str:
    nfd = unicodedata.normalize("NFD", text.lower())
    return "".join(c for c in nfd if unicodedata.category(c) != "Mn").replace("ς", "σ")


def _ref_stem(word: str, lang: langs.Language) -> str:
    w = _ref_fold(word)
    if len(w) <= 3:
        return w
    for suf in lang.suffixes:
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[:-len(suf)]
    return w


def _ref_plain(text: str) -> str:
    return re.sub(r"<[^>]+>|\[\d+\]|\[[A-Za-z0-9]+_[\w-]+\]|\[[0-9a-fA-F-]{36}\]", " ", text)


def _ref_singulars(word: str) -> list[str]:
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


class _RefMatcher:
    def __init__(self, rows, ordinary=None):
        self.index = defaultdict(list)
        self.max_n = 1
        self.ordinary = ordinary or set()
        self.ambiguous = {}
        for r in rows:
            toks = glossary._TOKEN.findall(r["term"])
            if not toks:
                continue
            self.index[glossary._key(toks)].append(r)
            self.ambiguous[r["id"]] = glossary.is_ambiguous(r, self.ordinary)
            self.max_n = max(self.max_n, min(len(toks), 8))

    def _as_term(self, word, start, plain, tagged):
        w = word.lower().replace("’", "'")
        if w not in self.ordinary and not any(s in self.ordinary for s in _ref_singulars(w)):
            return True
        if w in tagged:
            return True
        before = plain[:start].rstrip()
        return word[:1].isupper() and bool(before) and before[-1] not in ".!?:;…\"“”*-—–(|"

    def find(self, text: str) -> list[dict]:
        plain = _ref_plain(text)
        spans = [(m.group(0), m.start()) for m in glossary._TOKEN.finditer(plain)]
        toks = [t for t, _ in spans]
        tagged = ({w.lower() for seg in glossary._LSTAG.findall(text) for w in glossary._TOKEN.findall(seg[1])}
                  if "<LSTag" in text else set())
        found = {}
        i = 0
        while i < len(toks):
            matched = 0
            for n in range(min(self.max_n, len(toks) - i), 0, -1):
                span = toks[i:i + n]
                keys = [glossary._key(span)] + [glossary._key(span[:-1] + [s]) for s in _ref_singulars(span[-1])]
                if n > 1:
                    keys += [glossary._key([s] + span[1:]) for s in _ref_singulars(span[0])]
                for k in keys:
                    for row in self.index.get(k, ()):
                        if row.get("case_sensitive") and not glossary._case_ok(row["term"], span):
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


def _ref_check_terms(target: str, matches: list[dict], lang: langs.Language) -> list[dict]:
    out = []
    tgt_words = langs.words(target or "")
    tgt_stems = {_ref_stem(w, lang) for w in tgt_words}
    tgt_fold = _ref_fold(target or "")
    stop = {_ref_fold(w) for w in lang.stopwords}
    for m in matches:
        if m.get("ambiguous") and not m.get("in_tag"):
            continue
        if m.get("keep_original"):
            if m["term"].lower() not in (target or "").lower():
                out.append(markup.issue(markup.WARNING, "glossary", f"glossary: keep \"{m['term']}\" as is"))
            continue
        tr = (m.get("translation") or "").strip()
        if not tr:
            continue
        sig = [w for w in langs.words(tr) if len(_ref_fold(w)) >= 3 and _ref_fold(w) not in stop]
        if not sig:
            continue
        hits = 0
        for w in sig:
            s = _ref_stem(w, lang)
            probe = s[:max(3, len(s) - 1)]
            if any(ts.startswith(probe) or (len(ts) >= 4 and s.startswith(ts)) for ts in tgt_stems) or _ref_fold(w) in tgt_fold:
                hits += 1
        need = len(sig) if len(sig) <= 3 else round(len(sig) * 0.75)
        if hits < need:
            out.append(markup.issue(markup.WARNING, "glossary", f"glossary: \"{m['term']}\" should be \"{tr}\" (declined as needed)"))
    return out


def _ref_inconsistent_counts(conn) -> tuple[int, dict[str, int]]:
    total = 0
    seen: dict[str, str | set[str]] = {}
    for r in conn.execute(
        f"SELECT source_hash, target FROM units "
        f"WHERE status IN {qa._TRANSLATED_SQL} AND target IS NOT NULL ORDER BY id"
    ):
        total += 1
        sh = r["source_hash"]
        folded = _ref_fold(r["target"].strip())
        prev = seen.get(sh)
        if prev is None:
            seen[sh] = folded
        elif isinstance(prev, str):
            if prev != folded:
                seen[sh] = {prev, folded}
        else:
            prev.add(folded)
    return total, {h: len(v) for h, v in seen.items() if isinstance(v, set)}


# ---- Tests --------------------------------------------------------------------------------

def test_langs_fold_parity_across_scripts_and_diacritics():
    samples = [
        "",
        "Hello, World! 123",
        "Αστάριον",
        "ΔΟΚΙΜΑΣΙΑ ΤΗΣ ΣΑΡ",
        "Υψωμένος Δρόμος",
        "Μαΐου",
        "προϋπόθεση",
        "πραϋντικός",
        "άέήίόύώ ΆΈΉΊΌΎΏ ϊϋΐΰ ΪΫ ς Σ ΟΣ ΟΣ.",
        "«Γεια σου… — είπε ο ήρωας!»",
        "α\u0301β\u0308γ",  # decomposed combining marks
        "Crèche Faerûn Épée Straße İSTANBUL",
        "Привет мир ёжик",  # Cyrillic fallback
        "مرحبا بالعالم",  # Arabic fallback
        "Tiếng Việt",  # Vietnamese fallback
        "Ἐν ἀρχῇ ἦν ὁ λόγος",  # Polytonic Greek fallback
        "a\u2000b\u2001c\u2002d",  # U+2000/U+2001 quad spaces
    ]
    for s in samples:
        assert langs.fold(s) == _ref_fold(s), repr(s)


def test_matcher_prefix_index_parity_with_baseline():
    rows = [
        {"id": 1, "term": "Gauntlet of Shar", "translation": "Δοκιμασία της Σαρ", "case_sensitive": 1},
        {"id": 2, "term": "Gauntlet", "translation": "Γάντι", "case_sensitive": 0},
        {"id": 3, "term": "Baldur's Gate", "translation": "Πύλη του Μπάλντουρ", "case_sensitive": 1},
        {"id": 4, "term": "Shadowheart", "translation": "Σάντοουχαρτ", "case_sensitive": 1},
        {"id": 5, "term": "Lady", "translation": "Λαίδη", "case_sensitive": 0},
        {"id": 6, "term": "Hold", "translation": "Ακινητοποίηση", "case_sensitive": 0, "sense": "the spell"},
        {"id": 7, "term": "Ability Check", "translation": "Έλεγχος Ικανότητας", "case_sensitive": 0},
        {"id": 8, "term": "City", "translation": "Πόλη", "case_sensitive": 0},
        {"id": 9, "term": "Boss", "translation": "Αρχηγός", "case_sensitive": 0},
        {"id": 10, "term": "HP", "translation": "", "keep_original": 1, "case_sensitive": 1},
        {"id": 11, "term": "Long Term With More Than Eight Words In Total Here", "translation": "Μακρύς", "case_sensitive": 0},
    ]
    ordinary = {"lady", "hold", "city", "boss", "gauntlet"}
    opt = glossary.Matcher(rows, ordinary)
    ref = _RefMatcher(rows, ordinary)

    texts = [
        "",
        "Nothing matches in this ordinary sentence.",
        "Ask about the Gauntlets of Shar and Baldur’s Gate.",
        "gauntlet of shar should not match case-sensitively, only Gauntlet.",
        "Shadowheart's Gauntlets and Shadowheart’s spear.",
        "You make two Ability Checks before entering the Cities.",
        "Defeat the Bosses and keep your HP high.",
        "Hold on! Cast <LSTag Tooltip=\"X\">Hold</LSTag> on Lady Shar.",
        "Meet Lady Jannath at [CAMP_Shadowheart_123] with <br> [1].",
        "Long Term With More Than Eight Words In Total Here.",
    ]
    for t in texts:
        assert opt.find(t) == ref.find(t), t

    # Also test empty matcher and matcher without ordinary vocab
    assert glossary.Matcher([]).find("Gauntlet of Shar") == []
    opt_no_ord = glossary.Matcher(rows)
    ref_no_ord = _RefMatcher(rows)
    for t in texts:
        assert opt_no_ord.find(t) == ref_no_ord.find(t), t


def test_check_terms_parity_and_empty_fast_paths():
    el = langs.get("el")
    rows = [
        {"id": 1, "term": "Gauntlet of Shar", "translation": "Δοκιμασία της Σαρ", "case_sensitive": 1},
        {"id": 2, "term": "Risen Road", "translation": "Υψωμένος Δρόμος", "case_sensitive": 1},
        {"id": 3, "term": "Lady", "translation": "Λαίδη", "case_sensitive": 0},
        {"id": 4, "term": "HP", "translation": "", "keep_original": 1, "case_sensitive": 1},
        {"id": 5, "term": "Sword of the Ancient Kings", "translation": "Σπαθί των Αρχαίων Βασιλέων", "case_sensitive": 0},
    ]
    ordinary = {"lady"}
    m = glossary.Matcher(rows, ordinary)
    cases = [
        ("No terms here.", "Κανένας όρος εδώ."),
        ("Talk to Lady Shar.", "Μίλα στην Κυρά Σαρ."),
        ("Restore 10 HP.", "Ανάκτησε 10 HP."),
        ("Restore 10 HP.", "Ανάκτησε 10 πόντους."),
        ("Walk the Risen Road to the Gauntlet of Shar.", "Περπάτα στον Υψωμένο Δρόμο προς τη Δοκιμασίας της Σαρ."),
        ("Walk the Risen Road to the Gauntlet of Shar.", "Περπάτα στον Παλιό Δρόμο προς το Γάντι της Σαρ."),
        ("Wield the Sword of the Ancient Kings.", "Κράτα το Σπαθί των Αρχαίων Βασιλέων."),
        ("Wield the Sword of the Ancient Kings.", "Κράτα το Σπαθί των Νέων Βασιλέων."),
        ('Cast <LSTag Tooltip="X">Lady</LSTag> now.', "Ρίξε Κυρά τώρα."),
        ('Cast <LSTag Tooltip="X">Lady</LSTag> now.', "Ρίξε Λαίδη τώρα."),
    ]
    for src, tgt in cases:
        hits = m.find(src)
        assert glossary.check_terms(tgt, hits, el) == _ref_check_terms(tgt, hits, el), (src, tgt)


def test_qa_run_differential_parity_against_baseline(tmp_path, monkeypatch):
    """Run baseline vs optimized QA over a representative dataset covering all QA rules."""
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    pak = make_english_pak(tmp_path / "English.pak", [("init0", "Hello world.")])
    p = Project.create("Parity", "bg3", "Greek", "el", source_path=str(pak))
    try:
        conn = p.conn
        with db.Tx(conn):
            conn.execute("DELETE FROM units")
            conn.executemany(
                "INSERT INTO glossary(term, translation, type, status, case_sensitive, keep_original, sense) "
                "VALUES (?,?,?,?,?,?,?)",
                [
                    ("Gauntlet of Shar", "Δοκιμασία της Σαρ", "location", "approved", 1, 0, ""),
                    ("Risen Road", "Υψωμένος Δρόμος", "location", "approved", 1, 0, ""),
                    ("HP", "", "mechanic", "approved", 1, 1, ""),
                    ("Hold", "Ακινητοποίηση", "mechanic", "approved", 0, 0, "the spell"),
                ],
            )
            units = [
                # Plain clean Greek (no markup, no glossary hit, no leftovers)
                ("u01", "Open the door.", "h01", "dialogue", "Άνοιξε την πόρτα.", "translated"),
                # Identical markup preserved
                ("u02", 'Gain <LSTag Tooltip="X">Advantage</LSTag> now.', "h02", "rules",
                 'Κέρδισε <LSTag Tooltip="X">Πλεονέκτημα</LSTag> τώρα.', "translated"),
                # Empty style tag dropped by translator (allowed)
                ("u03", "<i> </i>Open the gate.", "h03", "dialogue", "Άνοιξε την πύλη.", "translated"),
                # Dropped emphasis (error)
                ("u04", "<i>Run!</i>", "h04", "dialogue", "Τρέχα!", "translated"),
                # Mismatched tags (error)
                ("u05", "Deal [1] damage.", "h05", "rules", "Προκαλεί ζημιά.", "translated"),
                # Glossary hit satisfied with Greek declension + tonos
                ("u06", "Enter the Gauntlet of Shar.", "h06", "dialogue", "Μπες στη Δοκιμασίας της Σαρ.", "translated"),
                # Glossary hit missed
                ("u07", "Walk on the Risen Road.", "h07", "dialogue", "Περπάτα στον Παλιό Δρόμο.", "translated"),
                # keep_original satisfied & missed
                ("u08", "Restore 5 HP.", "h08", "rules", "Ανάκτησε 5 HP.", "translated"),
                ("u09", "Restore 5 HP.", "h09", "rules", "Ανάκτησε 5 πόντους.", "translated"),
                # Ambiguous outside tag (not flagged) vs inside tag (flagged)
                ("u10", "Use Hold carefully.", "h10", "dialogue", "Χρησιμοποίησε Κράτημα προσεκτικά.", "translated"),
                ("u11", 'Cast <LSTag Tooltip="X">Hold</LSTag> now.', "h11", "rules",
                 'Ρίξε <LSTag Tooltip="X">Κράτημα</LSTag> τώρα.', "translated"),
                # Italic Latin incantation allowed vs untranslated English word
                ("u12", "She whispers <i>Nordiland worgata</i> softly.", "h12", "dialogue",
                 "Ψιθυρίζει <i>Nordiland worgata</i> σιγά.", "translated"),
                ("u13", "Talk to the guard.", "h13", "dialogue", "Μίλα στον guard.", "translated"),
                # Kept unchanged (non-English code vs English prose)
                ("u14", "Ctrl", "h14", "rules", "Ctrl", "translated"),
                ("u15", "Go away", "h15", "dialogue", "Go away", "translated"),
                # Duplicate source_hash with identical raw targets (consistent)
                ("u16", "Yes.", "h_same", "dialogue", "Ναι.", "translated"),
                ("u17", "Yes.", "h_same", "dialogue", "Ναι.", "translated"),
                # Duplicate source_hash with different case/tonos/whitespace that fold identically (consistent)
                ("u18", "No.", "h_fold_same", "dialogue", "Όχι.", "translated"),
                ("u19", "No.", "h_fold_same", "dialogue", " οχι. ", "checked"),
                # Duplicate source_hash with genuinely different folded targets (inconsistent: 2)
                ("u20", "Farewell.", "h_inc", "dialogue", "Αντίο.", "translated"),
                ("u21", "Farewell.", "h_inc", "dialogue", "Στο καλό.", "reviewed"),
                ("u22", "Farewell.", "h_inc", "dialogue", "Αντίο.", "translated"),
                # Non-translated and NULL-target rows (excluded from inconsistent & total)
                ("u23", "Farewell.", "h_inc", "dialogue", "Άλλο.", "new"),
                ("u24", "Empty target.", "h_null", "dialogue", None, "translated"),
            ]
            conn.executemany(
                "INSERT INTO units(uid, source, source_hash, kind, target, status, origin, risk) "
                "VALUES (?,?,?,?,?,?,'agent:test',0)",
                units,
            )

        # Verify _inconsistent_counts parity directly
        assert qa._inconsistent_counts(conn) == _ref_inconsistent_counts(conn)
        total, inc = qa._inconsistent_counts(conn)
        assert total == 22
        assert inc == {"h_inc": 2}

        # Run optimized qa.run()
        opt_summary = qa.run(p)
        opt_rows = {
            r["uid"]: (r["flags"], r["risk"])
            for r in conn.execute("SELECT uid, flags, risk FROM units ORDER BY id")
        }

        # Compute reference baseline flags & risk per row
        ref_total, ref_inc = _ref_inconsistent_counts(conn)
        assert ref_total == total and ref_inc == inc
        vocab = p.vocab()
        ref_matcher = _RefMatcher(glossary.usable_rows(conn), vocab)
        keep = {r["term"] for r in glossary.usable_rows(conn) if r["keep_original"]}
        for r in conn.execute(
            f"SELECT id, uid, source, source_hash, target, kind, status, origin, attempts, flags, risk "
            f"FROM units WHERE status IN {qa._TRANSLATED_SQL} AND target IS NOT NULL ORDER BY id"
        ):
            src, tgt = r["source"], r["target"]
            issues = markup.validate(src, tgt, p.adapter, p.lang, r["kind"], allow_latin=keep, vocab=vocab)
            if tgt.strip() == src.strip() and any(i["code"] == "untranslated" for i in issues):
                issues = [i for i in issues if i["code"] not in ("untranslated", "kept")]
                issues.append(markup.issue(markup.WARNING, "kept", "left unchanged — check that it should stay in the original language"))
            if tgt.strip() != src.strip():
                issues += _ref_check_terms(tgt, ref_matcher.find(src), p.lang)
            if ref_inc.get(r["source_hash"]):
                issues.append(markup.issue(markup.WARNING, "inconsistent",
                                           f"this text has {ref_inc[r['source_hash']]} different translations"))
            expected_flags = json.dumps(issues, ensure_ascii=False) if issues else None
            expected_risk = risk.score(
                issues, src, tgt,
                origin=r["origin"], status=r["status"], attempts=r["attempts"], history=0,
            )
            assert opt_rows[r["uid"]] == (expected_flags, expected_risk), r["uid"]

        assert opt_summary["checked"] == 22
        assert opt_summary["by_code"].get("inconsistent") == 3
    finally:
        p.close()
        db.close_all_pools()
