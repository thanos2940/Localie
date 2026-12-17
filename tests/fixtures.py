"""A small synthetic English BG3 localization pak for tests (original sample text)."""
from __future__ import annotations

from pathlib import Path

from localie.adapters.bg3.loca import LocaEntry, write_loca
from localie.adapters.bg3.pak import write_pak

from .fake_agy import greekify as fake_greek  # noqa: F401  (letter-for-letter "translation" for tests)

STRINGS = [
    ("h0001", "Shadowheart, wait! We need to talk about the Absolute."),
    ("h0002", "*You feel the tadpole squirm behind your eyes.*"),
    ("h0003", "Everburn Blade"),
    ("h0004", 'Attackers have <LSTag Tooltip="Disadvantage">Disadvantage</LSTag> on <LSTag Tooltip="AttackRoll">Attack Rolls</LSTag> against this creature.'),
    ("h0005", "Deal [1] fire damage to all creatures in a [2] radius."),
    ("h0006", "<i>Leave.</i>"),
    ("h0007", "<i>Leave.</i>"),
    ("h0008", "<i>Leave.</i>"),
    ("h0009", "| MoveTo Combat <br>NarrativeArch_Start v5 |"),
    ("h0010", "Healing Potion"),
    ("h0011", "Drink to regain hit points. Shadowheart says it tastes of ash."),
    ("h0012", "The Emerald Grove is no longer safe. The tieflings must leave before nightfall."),
    ("h0013", "My dearest,<br><br>The Gauntlet of Shar waits below the ruins. Do not follow me.<br><br>Yours, always."),
    ("h0014", "Astarion grins. 'Darling, I would never.'"),
    ("h0015", "Line one\nLine two"),
    ("h0016", "100"),
    ("h0017", "Shadowheart"),
    ("h0018", "The Absolute demands obedience. Shadowheart refuses."),
    ("h0019", "Ask Shadowheart about the Gauntlet of Shar."),
    ("h0020", "You are <LSTag Type=\"Status\" Tooltip=\"BLINDED\">Blinded</LSTag> until the end of your turn."),
]


# spoken lines of every shape (questions, shouts, names, numbers, pauses) for alignment tests
DIALOGUE = [
    "Where were you when the bells rang?",
    "Keep your voice down. The guards are close.",
    "Three gold pieces, and not a copper more!",
    "I never asked for your pity, Karlach.",
    "Is that blood on your sleeve?",
    "Run!",
    "We leave at dawn. Pack light, and bring the map.",
    "Do you hear that... singing?",
    "Mind the stairs - the fourth one is rotten.",
    "Lae'zel would never forgive me.",
    "How many of them did you count? Twelve? Fifteen?",
    "Fine. Have it your way.",
    "The tower fell before I was born, or so my mother told me.",
    "Quiet!",
    "Wyll, step back from the edge.",
    "No more riddles. Tell me plainly what you want from us.",
    "Seven days, Gale. Seven days without a single word.",
    "Ha! You call that a sword?",
    "Perhaps the old priest knows something of it.",
    "Wait... did the door just move?",
    "I swore an oath, and I will keep it until my last breath.",
    "Astarion, put that down this instant!",
    "Two of us go in, the rest keep watch.",
    "What a dreadful little town.",
    "Never again. Never!",
    "She left a letter for you. It smells of lavender.",
    "Are we there yet?",
    "The river runs red tonight, and nobody seems to care.",
    "Hold the line!",
    "You owe me forty gold and an apology, in that order.",
    "Why would anyone build a bridge out of bones?",
    "Shadowheart says the temple is older than the city itself.",
]


def _node(uid, constructor, speaker, handle=None, children=(), note=""):
    v = lambda t, x: {"type": t, "value": x}  # noqa: E731
    n = {"UUID": v("FixedString", uid), "constructor": v("FixedString", constructor), "speaker": v("int32", speaker),
         "children": [{"child": [{"UUID": v("FixedString", c)} for c in children]}] if children else [{}],
         "editorData": [{"data": [{"key": v("FixedString", "CinematicNodeContext"), "val": v("LSString", note)}]}]}
    if handle:
        n["TaggedTexts"] = [{"TaggedText": [{"TagTexts": [{"TagText": [{"TagText": {"handle": handle, "type": "TranslatedString", "version": 1}}]}]}]}]
    return n


def dialog_json() -> bytes:
    """A conversation in the real BG3 .lsj layout: Shadowheart greets, the player answers, the narrator speaks."""
    import json
    v = lambda t, x: {"type": t, "value": x}  # noqa: E731
    nodes = [  # deliberately out of order: the reader must follow the tree
        _node("n3", "TagAnswer", -666, "h0002", note="The tadpole stirs."),
        _node("n1", "TagGreeting", 0, "h0001", children=["n2", "n4"]),
        _node("n2", "TagQuestion", 1, "h0006", children=["n3"]),
        _node("n4", "TagQuestion", 1, "h0019"),
    ]
    doc = {"save": {"header": {"version": "4.6.0.900"}, "regions": {
        "dialog": {"category": v("LSString", "Companion"), "UUID": v("FixedString", "d1"),
                   "speakerlist": [{"speaker": [
                       {"index": v("FixedString", "0"), "list": v("LSString", "char-shadowheart")},
                       {"index": v("FixedString", "1"), "list": v("LSString", "char-player")}]}],
                   "nodes": [{"RootNodes": [{"RootNodes": v("FixedString", "n1")}], "node": nodes}]},
        "editorData": {"synopsis": v("LSString", "Shadowheart wants to talk about the Absolute."),
                       "HowToTrigger": v("LSString", "Talk to Shadowheart at camp.")}}}}
    return json.dumps(doc).encode("utf-8")


def make_game(root: str | Path, english: Path | None = None) -> Path:
    """A minimal game install: Data/Localization/English.pak and Data/Gustav.pak with one conversation."""
    root = Path(root)
    loc = root / "Data" / "Localization"
    loc.mkdir(parents=True, exist_ok=True)
    make_english_pak(loc / "English.pak")
    write_pak(root / "Data" / "Gustav.pak", [
        ("Mods/GustavDev/Story/Dialogs/Camp/CAMP_Shadowheart_Talk.lsj", dialog_json()),
        ("Mods/GustavDev/Story/Dialogs/Camp/CAMP_Shadowheart_Talk.lsf", b"binary twin, ignored"),
    ])
    return root


def make_english_pak(path: str | Path, strings: list[tuple[str, str]] | None = None) -> Path:
    path = Path(path)
    entries = [LocaEntry(uid, 1, text) for uid, text in (strings or STRINGS)]
    empty = write_loca([])
    write_pak(path, [
        ("Localization/English/english.loca", write_loca(entries)),
        ("Localization/English/english_to_F.loca", empty),
        ("Localization/English/Gender/Female/english.loca", empty),
    ])
    return path
