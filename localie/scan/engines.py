"""Which engine a game folder was made with, from the names of its files (nothing is opened here).

Each rule returns evidence; the engine with the strongest evidence wins. ``HINTS`` explains, per
engine, where its text usually is — shown when Localie cannot read it (yet).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass
class EngineGuess:
    id: str
    name: str
    score: float
    evidence: list[str] = field(default_factory=list)


NAMES = {
    "bg3": "Baldur's Gate 3 (Larian)", "unity": "Unity", "unreal5": "Unreal Engine 5", "unreal4": "Unreal Engine 4",
    "unreal3": "Unreal Engine 3", "cryengine": "CryEngine", "paradox": "Paradox (Clausewitz/Jomini)",
    "bethesda": "Bethesda (Creation Engine)", "totalwar": "Total War (Warscape)", "renpy": "Ren'Py",
    "rpgmaker_mv": "RPG Maker MV", "rpgmaker_mz": "RPG Maker MZ", "rpgmaker_old": "RPG Maker XP/VX/VX Ace",
    "godot": "Godot", "gamemaker": "GameMaker", "source": "Source (Valve)", "mountblade": "Mount & Blade",
    "wolfrpg": "WOLF RPG Editor", "kirikiri": "KiriKiri", "tyrano": "TyranoBuilder", "html5": "HTML5 / Electron / NW.js",
    "stingray": "Stingray / Bitsquid", "unknown": "Unknown engine",
}

HINTS = {
    "unity": "Unity games keep text inside .assets files or asset bundles (Unity Localization tables, I2 Localization, "
             "script objects, TextAssets) or in loose files (StreamingAssets, CSV/JSON/XML next to the game).",
    "unreal5": "Unreal games keep their text in .locres files inside the .pak archives (Content/Localization/<Target>/<culture>/).",
    "unreal4": "Unreal games keep their text in .locres files inside the .pak archives (Content/Localization/<Target>/<culture>/).",
    "unreal3": "Unreal Engine 3 keeps its text in Localization/INT/*.int files (or *.int inside cooked packages).",
    "cryengine": "CryEngine keeps its text in Localization/<Language>_xml.pak (ZIP archives with XML tables).",
    "paradox": "Paradox games keep their text in localisation/<language>/*_l_<language>.yml.",
    "bethesda": "Bethesda games keep their text in Data/Strings/*_<Language>.STRINGS/.DLSTRINGS/.ILSTRINGS (loose or in .bsa/.ba2).",
    "totalwar": "Total War keeps its text in data/local_<language>.pack (text/db/*.loc).",
    "renpy": "Ren'Py keeps its text in game/*.rpy scripts (or game/*.rpa archives; compiled .rpyc files alone cannot be translated).",
    "rpgmaker_mv": "RPG Maker MV keeps its text in www/data/*.json.",
    "rpgmaker_mz": "RPG Maker MZ keeps its text in data/*.json.",
    "rpgmaker_old": "RPG Maker XP/VX/VX Ace data (.rxdata/.rvdata/.rvdata2, Ruby Marshal) is not supported yet.",
    "godot": "Godot games keep compiled translations (.translation) inside the .pck; CSV/PO sources are read when present.",
    "gamemaker": "GameMaker games keep their text inside data.win (not supported yet), sometimes in included CSV/JSON/INI files.",
    "source": "Source games keep their text in resource/*_english.txt.",
    "mountblade": "Mount & Blade keeps its text in languages/<lang>/*.csv and Modules/<module>/languages/.",
    "wolfrpg": "WOLF RPG Editor data (.wolf, .dat) is not supported yet.",
    "kirikiri": "KiriKiri scripts are inside .xp3 archives (not supported yet).",
    "tyrano": "TyranoBuilder scripts (.ks) are inside the game's data folder or app.asar (not supported yet).",
    "html5": "HTML5 games keep their text in JSON/JS files, sometimes inside resources/app.asar.",
    "stingray": "Stingray/Bitsquid games keep their text inside compressed bundles (not supported).",
}


def guess(paths: list[str]) -> list[EngineGuess]:
    """``paths``: relative, lowercase, '/'-separated file paths of the game folder."""
    s = set(paths)
    dirs = {p.rsplit("/", 1)[0] for p in paths if "/" in p}
    out: list[EngineGuess] = []

    def add(eid, score, *evidence):
        out.append(EngineGuess(eid, NAMES[eid], score, [e for e in evidence if e]))

    def has(pattern: str) -> str | None:
        rx = re.compile(pattern)
        return next((p for p in paths if rx.search(p)), None)

    if "data/gustav.pak" in s and has(r"^data/localization/[^/]+\.pak$"):
        add("bg3", 10, "Data/Gustav.pak", "Data/Localization/*.pak")
    unity = has(r"(^|/)unityplayer\.dll$") or has(r"_data/globalgamemanagers$") or has(r"_data/data\.unity3d$") \
        or has(r"_data/maindata$")     # Unity 4 and older: no UnityPlayer.dll, no globalgamemanagers
    if unity:
        add("unity", 6, unity, has(r"_data/resources\.assets$"))
    utoc = has(r"/content/paks/[^/]+\.utoc$")
    upak = has(r"/content/paks/[^/]+\.pak$")
    loose_locres = has(r"(^|/)content/localization/[^/]+/[^/]+/[^/]+\.locres$")
    if utoc:
        add("unreal5", 6, utoc, upak)
    elif upak or loose_locres:
        add("unreal4", 5.5, upak or loose_locres, has(r"^engine/"))
    ue3 = has(r"/localization/int/[^/]+\.int$") or has(r"/cookedpc(console)?/[^/]+\.(upk|u|xxx)$")
    if ue3:
        add("unreal3", 5, ue3)
    cry = has(r"(^|/)localization/[^/]+_xml\.pak$") or (has(r"^bin64/") and has(r"^engine/[^/]+\.pak$"))
    if cry:
        add("cryengine", 6, cry, has(r"^system\.cfg$"))
    pdx = has(r"(^|/)locali[sz]ation/(?:[^/]+/)*[^/]+_l_[a-z_]+\.yml$")
    if pdx:
        add("paradox", 7, pdx, has(r"^common/"))
    beth = has(r"^data/[^/]+\.(esm|esp|esl)$")
    if beth:
        add("bethesda", 6, beth, has(r"^data/strings/") or has(r"^data/[^/]+\.(bsa|ba2)$"))
    tw = has(r"^data/local_[a-z]{2}\.pack$") or has(r"^data/[^/]+\.pack$") and has(r"^launcher/")
    if tw:
        add("totalwar", 7, tw)
    rp = has(r"(^|/)game/[^/]+\.(rpy|rpyc|rpa)$")
    if rp and (has(r"^renpy/") or has(r"^lib/") or has(r"\.rpa$")):
        add("renpy", 8, rp)
    if "www/data/system.json" in s or ("www/js/rpg_core.js" in s):
        add("rpgmaker_mv", 9, "www/data/System.json")
    elif "data/system.json" in s and has(r"(^|/)js/rmmz_core\.js$"):
        add("rpgmaker_mz", 9, "data/System.json", "js/rmmz_core.js")
    old = has(r"^game\.(rgssad|rgss2a|rgss3a)$") or has(r"^data/[^/]+\.(rxdata|rvdata2?)$")
    if old:
        add("rpgmaker_old", 7, old)
    gd = has(r"\.pck$")
    if gd:
        add("godot", 4, gd)
    if "data.win" in s or has(r"(^|/)data\.win$"):
        add("gamemaker", 7, "data.win")
    src = has(r"(^|/)resource/[^/]+_english\.txt$")
    if src and has(r"(^|/)gameinfo\.txt$"):
        add("source", 7, src)
    if "module.ini" in s or has(r"^modules/[^/]+/module\.ini$"):
        add("mountblade", 6, has(r"module\.ini$"), has(r"^languages/"))
    if has(r"(^|/)(game|data)\.wolf$") or has(r"^data\.wolf$"):
        add("wolfrpg", 7, has(r"\.wolf$"))
    if has(r"(^|/)data\.xp3$"):
        add("kirikiri", 7, "data.xp3")
    if has(r"(^|/)data/scenario/[^/]+\.ks$"):
        add("tyrano", 7, has(r"\.ks$"))
    if has(r"(^|/)resources/app\.asar$") or ("package.json" in s and "index.html" in s):
        add("html5", 3, has(r"app\.asar$") or "package.json")
    if any(d.endswith("/bundle") or d == "bundle" for d in dirs) and has(r"^bundle/[0-9a-f]{16}"):
        add("stingray", 5, "bundle/<hashes>")
    out.sort(key=lambda g: g.score, reverse=True)
    return out
