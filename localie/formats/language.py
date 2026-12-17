"""Which language a file, folder, column or text is in.

Games name their languages in many ways: `english`, `en`, `en-US`, `INT` (Unreal 3), `l_english`
(Paradox), `local_en` (Total War), `English_xml` (CryEngine), `schinese` (Steam), `ge` (Total War's
German). Codes here are lowercase BCP-47-ish: en, fr, de, es, es-419, it, pt, pt-br, ru, pl, cs, ...
"""
from __future__ import annotations

import re
from collections import Counter
from functools import lru_cache

NAMES = {
    "en": "English", "fr": "French", "de": "German", "es": "Spanish", "es-419": "Spanish (Latin America)",
    "it": "Italian", "pt": "Portuguese", "pt-br": "Portuguese (Brazil)", "ru": "Russian", "pl": "Polish",
    "cs": "Czech", "tr": "Turkish", "ja": "Japanese", "ko": "Korean", "zh-hans": "Chinese (Simplified)",
    "zh-hant": "Chinese (Traditional)", "uk": "Ukrainian", "hu": "Hungarian", "nl": "Dutch", "sv": "Swedish",
    "no": "Norwegian", "da": "Danish", "fi": "Finnish", "el": "Greek", "ar": "Arabic", "th": "Thai",
    "vi": "Vietnamese", "id": "Indonesian", "ro": "Romanian", "bg": "Bulgarian", "sk": "Slovak",
    "sr": "Serbian", "hr": "Croatian", "he": "Hebrew", "ca": "Catalan", "lt": "Lithuanian", "lv": "Latvian",
    "et": "Estonian", "sl": "Slovenian", "be": "Belarusian", "kk": "Kazakh", "hi": "Hindi", "ms": "Malay",
}

# Tokens that unambiguously name a language wherever they appear as a whole word.
_LONG = {
    "en": "english eng enu enus en-us en_us en-gb en_gb engb english(en) int usenglish american british",
    "fr": "french francais français fra fre frfr fr-fr fr_fr",
    "de": "german deutsch deu ger dede de-de de_de",
    "es": "spanish espanol español esp spa eses es-es es_es esn castilian",
    "es-419": "latam es-419 es_419 es-mx es_mx esmx mexican spanish_latam latinamerican esm",
    "it": "italian italiano ita itit it-it it_it",
    "pt": "portuguese portugues português por ptpt pt-pt pt_pt",
    "pt-br": "brazilian braz_por brazilianportuguese pt-br pt_br ptbr ptb",
    "ru": "russian russkiy rus ruru ru-ru ru_ru",
    "pl": "polish polski pol plpl pl-pl pl_pl",
    "cs": "czech cestina cze ces cscz cs-cz cs_cz",
    "tr": "turkish turkce türkçe tur trtr tr-tr tr_tr",
    "ja": "japanese nihongo jpn jajp ja-jp ja_jp",
    "ko": "korean koreana kor kokr ko-kr ko_kr",
    "zh-hans": "schinese simp_chinese chinese_simplified simplifiedchinese chineses chs zh-hans zh_hans zh-cn zh_cn zhcn cn chinese",
    "zh-hant": "tchinese trad_chinese chinese_traditional traditionalchinese chineset cht zh-hant zh_hant zh-tw zh_tw zhtw",
    "uk": "ukrainian ukr ukua uk-ua uk_ua",
    "hu": "hungarian magyar hun huhu hu-hu hu_hu",
    "nl": "dutch nederlands nld dut nlnl nl-nl nl_nl",
    "sv": "swedish svenska swe svse sv-se sv_se",
    "no": "norwegian norsk nor nb-no nb_no nbno",
    "da": "danish dansk dan dadk da-dk da_dk",
    "fi": "finnish suomi fin fifi fi-fi fi_fi",
    "el": "greek ellinika ell gre elgr el-gr el_gr",
    "ar": "arabic ara arsa ar-sa ar_sa",
    "th": "thai tha thth th-th th_th",
    "vi": "vietnamese vie vivn vi-vn vi_vn",
    "id": "indonesian ind idid id-id id_id",
    "ro": "romanian ron rum roro ro-ro ro_ro",
    "bg": "bulgarian bul bgbg bg-bg bg_bg",
}
# Two-letter codes (and Total War's quirks) are only trusted as a whole folder name or a file-name part.
_SHORT = {
    "en": "en", "fr": "fr", "de": "de ge", "es": "es sp", "it": "it", "pt": "pt", "pt-br": "br", "ru": "ru",
    "pl": "pl", "cs": "cs cz", "tr": "tr", "ja": "ja jp", "ko": "ko kr", "zh-hans": "zh", "uk": "uk ua",
    "hu": "hu", "nl": "nl", "sv": "sv se", "no": "no nb", "da": "da dk", "fi": "fi", "el": "el gr", "ar": "ar",
    "th": "th", "vi": "vi", "id": "id", "ro": "ro", "bg": "bg", "sk": "sk", "sr": "sr", "hr": "hr", "he": "he",
}
LONG_TOKENS = {t: code for code, toks in _LONG.items() for t in toks.split()}
_NOT_IN_NAMES = {"id", "it", "no", "is", "as", "be", "do", "go", "he", "me", "my", "on", "or", "so", "to", "up", "we"}
SHORT_TOKENS = {t: code for code, toks in _SHORT.items() for t in toks.split()}
_SPLIT = re.compile(r"[\\/_.\-\s()\[\]]+")


def name(code: str) -> str:
    return NAMES.get(code, code)


@lru_cache(maxsize=65536)
def from_token(token: str, short_ok: bool = False) -> str | None:
    t = (token or "").strip().lower()
    if not t:
        return None
    if t in LONG_TOKENS:
        return LONG_TOKENS[t]
    if t.startswith("l_") and t[2:] in LONG_TOKENS:          # Paradox l_english, l_braz_por
        return LONG_TOKENS[t[2:]]
    if short_ok and t in SHORT_TOKENS:
        return SHORT_TOKENS[t]
    if short_ok and re.fullmatch(r"[a-z]{2}[-_][a-z]{2,4}", t):  # en-au, fr-ca, sr-latn
        return SHORT_TOKENS.get(t[:2]) or (t[:2] if t[:2] in NAMES else None)
    return None


def from_header(cell: str) -> str | None:
    """A column header of a language table: 'English', 'en', 'Text_EN', 'en-US', 'english (alternate)'."""
    c = (cell or "").strip().lower()
    hit = from_token(c, short_ok=True)
    if hit:
        return hit
    parts = [p for p in _SPLIT.split(c) if p]
    if not parts or len(parts) > 4:
        return None
    for p in parts:
        hit = from_token(p, short_ok=len(parts) <= 2)
        if hit:
            return hit
    return None


@lru_cache(maxsize=200000)
def from_path(path: str) -> str | None:
    """Language named by a path: a folder ('Localization/en/', 'english/'), or a file-name part
    ('text_en.json', 'English_xml.pak', 'local_ge.pack', 'Skyrim_English.STRINGS', 'l_english.yml')."""
    parts = [p for p in re.split(r"[\\/]", path) if p]
    if not parts:
        return None
    *folders, filename = parts
    stem = filename.split(".")[0] if "." in filename else filename
    tokens = [t for t in _SPLIT.split(stem) if t]
    # the file name first (most specific), then folders from the innermost out
    for t in reversed(tokens):
        hit = from_token(t, short_ok=t.lower() not in _NOT_IN_NAMES)
        if hit:
            return hit
    hit = from_token(stem, short_ok=True)
    if hit:
        return hit
    for folder in reversed(folders):
        hit = from_token(folder, short_ok=True)
        if hit:
            return hit
        for t in _SPLIT.split(folder):
            if len(t) > 2:
                hit = from_token(t)
                if hit:
                    return hit
    return None


@lru_cache(maxsize=200000)
def tag(path: str) -> str:
    """The path with its language words replaced by '{lang}', so the same file in several languages
    groups together ('Localization/English_xml.pak' and '.../German_xml.pak' -> '.../{lang}_xml.pak')."""
    parts = re.split(r"([\\/])", path)
    last = len(parts) - 1
    out = []
    for i, part in enumerate(parts):
        if part in ("/", "\\", ""):
            out.append(part)
            continue
        ext = ""
        if i == last and re.search(r"\.[A-Za-z0-9]{1,6}$", part):
            part, ext = part[:part.rfind(".")], part[part.rfind("."):]
        whole = from_token(part, short_ok=True)   # a whole name: 'it.json', folder 'en'
        if whole:
            out.append("{lang}" + ext)
            continue
        pieces = []
        for piece in re.split(r"([_.\s()\[\]]+)", part):
            if not piece or re.fullmatch(r"[_.\s()\[\]]+", piece):
                pieces.append(piece)
            elif from_token(piece, short_ok=piece.lower() not in _NOT_IN_NAMES):
                pieces.append("{lang}")       # en-us, zh-hans, pt-br stay whole
            else:
                sub = re.split(r"(-)", piece)
                pieces.append("".join("{lang}" if s not in ("-", "") and from_token(s, short_ok=s.lower() not in _NOT_IN_NAMES)
                                      else s for s in sub))
        out.append("".join(pieces) + ext)
    return "".join(out).lower()


# ---- from the text itself --------------------------------------------------------------------
_SCRIPTS = [
    ("el", re.compile(r"[Ͱ-Ͽἀ-῿]")),
    ("ru", re.compile(r"[Ѐ-ӿ]")),
    ("ja", re.compile(r"[぀-ヿ]")),
    ("ko", re.compile(r"[가-힯]")),
    ("zh-hans", re.compile(r"[一-鿿]")),
    ("ar", re.compile(r"[؀-ۿ]")),
    ("th", re.compile(r"[฀-๿]")),
    ("he", re.compile(r"[֐-׿]")),
]
_STOP = {
    "en": "the and you of to is that it for with this are have not your on be what was can will all we they",
    "fr": "le la les et des est une pour que vous pas dans qui sur avec il ce sont elle nous",
    "de": "der die und das ist nicht ich sie du ein eine zu mit den auf für dem sich auch",
    "es": "el la los las que y de es en un una por con para no se su al lo",
    "it": "il la di che e non un una per sono con mi ti gli le del della questo",
    "pt": "o a os as que de não um uma para com é do da em você seu",
    "pl": "nie i w na się jest to z że do jak czy tak ale",
    "cs": "a se je na že to ne v s jsem jak ale do pro",
    "tr": "bir ve bu da için ne ile değil ben sen çok gibi",
    "nl": "de het een en van is niet je ik dat op te met",
}
_STOPWORDS = {lang: set(w.split()) for lang, w in _STOP.items()}


def detect(texts: list[str]) -> str | None:
    """The language of a sample of strings (script first, then common words)."""
    sample = [t for t in texts if t and t.strip()][:400]
    if not sample:
        return None
    joined = " ".join(sample)
    letters = sum(1 for c in joined if c.isalpha())
    if not letters:
        return None
    for code, pattern in _SCRIPTS:
        n = len(pattern.findall(joined))
        if n > 0.3 * letters:
            if code == "ru":
                if "ї" in joined or "є" in joined or "і" in joined:
                    return "uk"
                if joined.count("ъ") > 0.01 * n and "ы" not in joined:
                    return "bg"
            if code == "zh-hans" and len(_SCRIPTS[2][1].findall(joined)) > 0.05 * n:
                return "ja"
            return code
    words = Counter(w.lower() for w in re.findall(r"[^\W\d_]+", joined))
    scores = {lang: sum(words[w] for w in stop) for lang, stop in _STOPWORDS.items()}
    best = max(scores, key=scores.get)
    total = sum(words.values())
    return best if scores[best] >= max(3, 0.04 * total) else None
