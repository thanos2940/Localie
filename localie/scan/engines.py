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


_RX_BG3_LOC = re.compile(r"^data/localization/[^/]+\.pak$")
_RX_UNITY_DLL = re.compile(r"(^|/)unityplayer\.dll$")
_RX_UNITY_GGM = re.compile(r"_data/globalgamemanagers$")
_RX_UNITY_U3D = re.compile(r"_data/data\.unity3d$")
_RX_UNITY_MAIN = re.compile(r"_data/maindata$")
_RX_UNITY_RES = re.compile(r"_data/resources\.assets$")
_RX_UTOC = re.compile(r"/content/paks/[^/]+\.utoc$")
_RX_UPAK = re.compile(r"/content/paks/[^/]+\.pak$")
_RX_LOOSE_LOCRES = re.compile(r"(^|/)content/localization/[^/]+/[^/]+/[^/]+\.locres$")
_RX_UE3_INT = re.compile(r"/localization/int/[^/]+\.int$")
_RX_UE3_COOKED = re.compile(r"/cookedpc(console)?/[^/]+\.(upk|u|xxx)$")
_RX_CRY_XML = re.compile(r"(^|/)localization/[^/]+_xml\.pak$")
_RX_CRY_ENG_PAK = re.compile(r"^engine/[^/]+\.pak$")
_RX_PDX = re.compile(r"(^|/)locali[sz]ation/(?:[^/]+/)*[^/]+_l_[a-z_]+\.yml$")
_RX_BETH_ESM = re.compile(r"^data/[^/]+\.(esm|esp|esl)$")
_RX_BETH_BSA = re.compile(r"^data/[^/]+\.(bsa|ba2)$")
_RX_TW_LOCAL = re.compile(r"^data/local_[a-z]{2}\.pack$")
_RX_TW_PACK = re.compile(r"^data/[^/]+\.pack$")
_RX_RENPY_GAME = re.compile(r"(^|/)game/[^/]+\.(rpy|rpyc|rpa)$")
_RX_RMMZ_CORE = re.compile(r"(^|/)js/rmmz_core\.js$")
_RX_RPGOLD_RGSS = re.compile(r"^game\.(rgssad|rgss2a|rgss3a)$")
_RX_RPGOLD_DATA = re.compile(r"^data/[^/]+\.(rxdata|rvdata2?)$")
_RX_GAMEMAKER = re.compile(r"(^|/)data\.win$")
_RX_SRC_RES = re.compile(r"(^|/)resource/[^/]+_english\.txt$")
_RX_SRC_INFO = re.compile(r"(^|/)gameinfo\.txt$")
_RX_MB_MOD = re.compile(r"^modules/[^/]+/module\.ini$")
_RX_WOLF_GD = re.compile(r"(^|/)(game|data)\.wolf$")
_RX_KIRIKIRI = re.compile(r"(^|/)data\.xp3$")
_RX_TYRANO = re.compile(r"(^|/)data/scenario/[^/]+\.ks$")
_RX_HTML5_ASAR = re.compile(r"(^|/)resources/app\.asar$")
_RX_STINGRAY = re.compile(r"^bundle/[0-9a-f]{16}")

_WATCH_EXTS = frozenset({
    ".pak", ".dll", ".unity3d", ".assets", ".utoc", ".locres", ".int",
    ".upk", ".u", ".xxx", ".yml", ".esm", ".esp", ".esl", ".bsa", ".ba2",
    ".pack", ".rpy", ".rpyc", ".rpa", ".js", ".rgssad", ".rgss2a", ".rgss3a",
    ".rxdata", ".rvdata", ".rvdata2", ".pck", ".win", ".txt", ".ini", ".wolf",
    ".xp3", ".ks", ".asar",
})
_WATCH_BASES = frozenset({"globalgamemanagers", "maindata"})


def guess(paths: list[str]) -> list[EngineGuess]:
    """``paths``: relative, lowercase, '/'-separated file paths of the game folder."""
    s = set(paths)
    has_bundle_dir = False

    # First-match slots collected in a single pass over paths
    first_top: dict[str, str] = {}
    data_strings: str | None = None
    bg3_loc: str | None = None
    unity_dll: str | None = None
    unity_ggm: str | None = None
    unity_u3d: str | None = None
    unity_main: str | None = None
    unity_res: str | None = None
    utoc: str | None = None
    upak: str | None = None
    loose_locres: str | None = None
    ue3_int: str | None = None
    ue3_cooked: str | None = None
    cry_xml: str | None = None
    cry_eng_pak: str | None = None
    pdx: str | None = None
    beth_esm: str | None = None
    beth_bsa: str | None = None
    tw_local: str | None = None
    tw_pack: str | None = None
    renpy_game: str | None = None
    any_rpa: str | None = None
    rmmz_core: str | None = None
    rpgold_rgss: str | None = None
    rpgold_data: str | None = None
    gd_pck: str | None = None
    gm_win: str | None = None
    src_res: str | None = None
    src_info: str | None = None
    mb_mod: str | None = None
    any_mod_ini: str | None = None
    wolf_gd: str | None = None
    any_wolf: str | None = None
    kirikiri: str | None = None
    tyrano: str | None = None
    any_ks: str | None = None
    html5_asar: str | None = None
    any_asar: str | None = None
    stingray: str | None = None

    for p in paths:
        slash = p.find("/")
        if slash != -1:
            top = p[:slash]
            if top not in first_top:
                first_top[top] = p
            if data_strings is None and top == "data" and p.startswith("data/strings/"):
                data_strings = p
            rslash = p.rfind("/")
            d = p[:rslash]
            if not has_bundle_dir and (d == "bundle" or d.endswith("/bundle")):
                has_bundle_dir = True
            if stingray is None and top == "bundle" and _RX_STINGRAY.search(p):
                stingray = p
            base = p[rslash + 1:]
        else:
            top = ""
            base = p

        dot = base.rfind(".")
        ext = base[dot:] if dot != -1 else ""
        if ext not in _WATCH_EXTS and base not in _WATCH_BASES:
            continue

        if ext == ".pak":
            if bg3_loc is None and top == "data" and _RX_BG3_LOC.search(p):
                bg3_loc = p
            if upak is None and _RX_UPAK.search(p):
                upak = p
            if cry_xml is None and _RX_CRY_XML.search(p):
                cry_xml = p
            if cry_eng_pak is None and top == "engine" and _RX_CRY_ENG_PAK.search(p):
                cry_eng_pak = p
        elif ext == ".dll":
            if unity_dll is None and base == "unityplayer.dll" and _RX_UNITY_DLL.search(p):
                unity_dll = p
        elif base == "globalgamemanagers":
            if unity_ggm is None and _RX_UNITY_GGM.search(p):
                unity_ggm = p
        elif ext == ".unity3d":
            if unity_u3d is None and base == "data.unity3d" and _RX_UNITY_U3D.search(p):
                unity_u3d = p
        elif base == "maindata":
            if unity_main is None and _RX_UNITY_MAIN.search(p):
                unity_main = p
        elif ext == ".assets":
            if unity_res is None and base == "resources.assets" and _RX_UNITY_RES.search(p):
                unity_res = p
        elif ext == ".utoc":
            if utoc is None and _RX_UTOC.search(p):
                utoc = p
        elif ext == ".locres":
            if loose_locres is None and _RX_LOOSE_LOCRES.search(p):
                loose_locres = p
        elif ext == ".int":
            if ue3_int is None and _RX_UE3_INT.search(p):
                ue3_int = p
        elif ext in (".upk", ".u", ".xxx"):
            if ue3_cooked is None and _RX_UE3_COOKED.search(p):
                ue3_cooked = p
        elif ext == ".yml":
            if pdx is None and _RX_PDX.search(p):
                pdx = p
        elif ext in (".esm", ".esp", ".esl"):
            if beth_esm is None and top == "data" and _RX_BETH_ESM.search(p):
                beth_esm = p
        elif ext in (".bsa", ".ba2"):
            if beth_bsa is None and top == "data" and _RX_BETH_BSA.search(p):
                beth_bsa = p
        elif ext == ".pack":
            if top == "data":
                if tw_local is None and _RX_TW_LOCAL.search(p):
                    tw_local = p
                if tw_pack is None and _RX_TW_PACK.search(p):
                    tw_pack = p
        elif ext in (".rpy", ".rpyc", ".rpa"):
            if renpy_game is None and _RX_RENPY_GAME.search(p):
                renpy_game = p
            if any_rpa is None and ext == ".rpa":
                any_rpa = p
        elif ext == ".js":
            if rmmz_core is None and base == "rmmz_core.js" and _RX_RMMZ_CORE.search(p):
                rmmz_core = p
        elif ext in (".rgssad", ".rgss2a", ".rgss3a"):
            if rpgold_rgss is None and _RX_RPGOLD_RGSS.search(p):
                rpgold_rgss = p
        elif ext in (".rxdata", ".rvdata", ".rvdata2"):
            if rpgold_data is None and top == "data" and _RX_RPGOLD_DATA.search(p):
                rpgold_data = p
        elif ext == ".pck":
            if gd_pck is None:
                gd_pck = p
        elif ext == ".win":
            if gm_win is None and base == "data.win" and _RX_GAMEMAKER.search(p):
                gm_win = p
        elif ext == ".txt":
            if src_res is None and _RX_SRC_RES.search(p):
                src_res = p
            if src_info is None and base == "gameinfo.txt" and _RX_SRC_INFO.search(p):
                src_info = p
        elif ext == ".ini":
            if any_mod_ini is None and p.endswith("module.ini"):
                any_mod_ini = p
            if mb_mod is None and top == "modules" and base == "module.ini" and _RX_MB_MOD.search(p):
                mb_mod = p
        elif ext == ".wolf":
            if any_wolf is None:
                any_wolf = p
            if wolf_gd is None and _RX_WOLF_GD.search(p):
                wolf_gd = p
        elif ext == ".xp3":
            if kirikiri is None and base == "data.xp3" and _RX_KIRIKIRI.search(p):
                kirikiri = p
        elif ext == ".ks":
            if any_ks is None:
                any_ks = p
            if tyrano is None and _RX_TYRANO.search(p):
                tyrano = p
        elif ext == ".asar":
            if any_asar is None and p.endswith("app.asar"):
                any_asar = p
            if html5_asar is None and base == "app.asar" and _RX_HTML5_ASAR.search(p):
                html5_asar = p

    out: list[EngineGuess] = []

    def add(eid, score, *evidence):
        out.append(EngineGuess(eid, NAMES[eid], score, [e for e in evidence if e]))

    if "data/gustav.pak" in s and bg3_loc:
        add("bg3", 10, "Data/Gustav.pak", "Data/Localization/*.pak")
    unity = unity_dll or unity_ggm or unity_u3d or unity_main
    if unity:
        add("unity", 6, unity, unity_res)
    if utoc:
        add("unreal5", 6, utoc, upak)
    elif upak or loose_locres:
        add("unreal4", 5.5, upak or loose_locres, first_top.get("engine"))
    ue3 = ue3_int or ue3_cooked
    if ue3:
        add("unreal3", 5, ue3)
    cry = cry_xml or (first_top.get("bin64") and cry_eng_pak)
    if cry:
        add("cryengine", 6, cry, "system.cfg" if "system.cfg" in s else None)
    if pdx:
        add("paradox", 7, pdx, first_top.get("common"))
    if beth_esm:
        add("bethesda", 6, beth_esm, data_strings or beth_bsa)
    tw = tw_local or (tw_pack and first_top.get("launcher"))
    if tw:
        add("totalwar", 7, tw)
    if renpy_game and (first_top.get("renpy") or first_top.get("lib") or any_rpa):
        add("renpy", 8, renpy_game)
    if "www/data/system.json" in s or ("www/js/rpg_core.js" in s):
        add("rpgmaker_mv", 9, "www/data/System.json")
    elif "data/system.json" in s and rmmz_core:
        add("rpgmaker_mz", 9, "data/System.json", "js/rmmz_core.js")
    old = rpgold_rgss or rpgold_data
    if old:
        add("rpgmaker_old", 7, old)
    if gd_pck:
        add("godot", 4, gd_pck)
    if "data.win" in s or gm_win:
        add("gamemaker", 7, "data.win")
    if src_res and src_info:
        add("source", 7, src_res)
    if "module.ini" in s or mb_mod:
        add("mountblade", 6, any_mod_ini, first_top.get("languages"))
    if wolf_gd or "data.wolf" in s:
        add("wolfrpg", 7, any_wolf)
    if kirikiri:
        add("kirikiri", 7, "data.xp3")
    if tyrano:
        add("tyrano", 7, any_ks)
    if html5_asar or ("package.json" in s and "index.html" in s):
        add("html5", 3, any_asar or "package.json")
    if has_bundle_dir and stingray:
        add("stingray", 5, "bundle/<hashes>")
    out.sort(key=lambda g: g.score, reverse=True)
    return out
