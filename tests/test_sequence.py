"""Lines that belong together are found from their keys and translated together, in file order."""
from __future__ import annotations

import json

import pytest

from localie.adapters.generic import sequence
from localie.core import langs
from localie.formats.base import Entry


@pytest.mark.parametrize("key, scene", [
    ("Intro_Line_012", "Intro_Line"), ("scene3.12", "scene3"), ("lines[4].text", "lines[].text"),
    ("Dialogue/Tavern/Greeting", "Dialogue/Tavern"), ("row12", "row"), ("ITEM_SWORD", ""), ("17", ""),
    ("Chapter2/Note_03#2", "Chapter2/Note"), ("menu.options.volume", "menu.options"),
])
def test_scene_of(key, scene):
    assert sequence.scene_of(key)[0] == scene


@pytest.mark.parametrize("key", [
    "1042",
    "9981",
    "641234567890123456",
    "0x4a2f18",
    "0x4a2f99",
    "0XDEADBEEF",
    "str_a1b2c3d4",
    "str_a1b2c3d5",
    "550e8400-e29b-41d4-a716-446655440000",
    "loc_550e8400-e29b-41d4-a716-446655440000",
    "a1b2c3d4",
])
def test_scene_of_rejects_numeric_ids_hex_hashes_and_uuids(key):
    assert sequence.scene_of(key) == ("", None)


def test_the_counter_in_the_key_gives_the_order():
    assert sequence.scene_of("Intro_Line_012") == ("Intro_Line", 12)
    assert sequence.scene_of("Dialogue/Tavern/Greeting") == ("Dialogue/Tavern", None)
    entries = [Entry("Cut_Line_3", "Then we go together, you and I."), Entry("Cut_Line_1", "Are you ready to leave?"),
               Entry("Cut_Line_2", "Not yet. Give me a minute.")]           # a file sorted by something else
    assert sequence.assign(entries) == [("Cut_Line", 2), ("Cut_Line", 0), ("Cut_Line", 1)]


def test_a_whole_table_is_not_one_passage_but_its_runs_of_sentences_are():
    entries = [Entry(f"7:{i}", f"Label {i}") for i in range(1, 301)]                      # 300 labels
    entries += [Entry(f"7:{i}", f"This is sentence number {i} of the tutorial.") for i in range(301, 311)]
    entries += [Entry(f"7:{i}", "Options") for i in range(311, 321)]
    got = sequence.assign(entries)
    assert all(g == ("", None) for g in got[:300]) and all(g == ("", None) for g in got[310:])
    assert [g for g, _ in got[300:310]] == ["7: · part 1"] * 10 or [g for g, _ in got[300:310]] == ["7 · part 1"] * 10
    assert [o for _, o in got[300:310]] == list(range(10))


def test_prose_and_labels():
    assert sequence.is_prose is langs.is_prose
    assert sequence.is_prose("Where did you put the key?")
    assert sequence.is_prose("Not here.")
    assert not sequence.is_prose("New Game") and not sequence.is_prose("Options") and not sequence.is_prose("")
    assert not sequence.is_prose("Preset Accra") and not sequence.is_prose("Cloud Layer 0")


@pytest.mark.parametrize("text", [
    "上の階で何か音が聞こえなかった？",
    "屋根裏から聞こえたんだ。",
    "待って！",
    "「行くぞ」",
    "你在楼上听到声音了吗？",
    "这里什么都没有，只有灰尘。",
    "快走！",
    "คุณได้ยินเสียงนั้นไหม",
    "Wait!",
    "No.",
    "Run!",
    "Why?",
    "Stop…",
    "Wait...",
    "\"Wait!\"",
    "Don't!",
])
def test_is_prose_accepts_spaceless_scripts_and_short_spoken_lines(text):
    assert langs.is_prose(text)


@pytest.mark.parametrize("text", [
    "",
    "   ",
    "New Game",
    "Options",
    "Preset Accra",
    "Cloud Layer 0",
    "OK.",
    "ERROR!",
    "WARNING!",
    "ITEM_SWORD.",
    "foo_bar.",
    "camelCase.",
    "PascalCase!",
    "v1.2.",
    "A.",
    "1.",
    "新しいゲーム",
    "設定",
    "オプション",
    "新游戏",
    "音量：50",
])
def test_is_prose_rejects_labels_constants_and_identifiers(text):
    assert not langs.is_prose(text)


def test_assign_groups_japanese_dialogue_in_counter_order():
    entries = [
        Entry("Scene01_003", "ここにいて。私が見てくる。"),
        Entry("Scene01_001", "上の階で何か音が聞こえなかった？"),
        Entry("Scene01_004", "ランプを持っていって！"),
        Entry("Scene01_002", "屋根裏からだったよ。"),
    ]
    assert sequence.assign(entries) == [
        ("Scene01", 2),
        ("Scene01", 0),
        ("Scene01", 3),
        ("Scene01", 1),
    ]


def test_assign_groups_short_english_dialogue_in_counter_order():
    entries = [
        Entry("Chase_04", "Run!"),
        Entry("Chase_01", "Wait!"),
        Entry("Chase_05", "Now!"),
        Entry("Chase_02", "Why?"),
        Entry("Chase_03", "No."),
    ]
    assert sequence.assign(entries) == [
        ("Chase", 3),
        ("Chase", 0),
        ("Chase", 4),
        ("Chase", 1),
        ("Chase", 2),
    ]


def test_assign_does_not_merge_numeric_or_hex_hash_keys():
    entries = [
        Entry("1042", "Where did you put the key?"),
        Entry("9981", "It came from the attic."),
        Entry("641234567890123456", "Stay here and keep quiet."),
        Entry("0x4a2f18", "Did you hear that noise upstairs?"),
        Entry("0x4a2f99", "Take the lamp with you."),
        Entry("0x4a2f42", "The stairs are rotten, be careful."),
        Entry("str_a1b2c3d4", "You should not have come here."),
        Entry("str_a1b2c3d5", "I was looking for my father."),
        Entry("str_a1b2c3d6", "He left this house a long time ago."),
    ]
    assert sequence.assign(entries) == [("", None)] * len(entries)


def test_a_run_of_spoken_lines_becomes_one_group_in_file_order():
    entries = [Entry("menu.start", "New Game"), Entry("menu.load", "Load Game"), Entry("menu.quit", "Quit"),
               Entry("Intro_Line_001", "Did you hear that noise upstairs?"),
               Entry("Intro_Line_002", "It came from the attic."), Entry("hint", "Press E to open the door."),
               Entry("Intro_Line_003", "Stay here. I will go and look."),
               Entry("Cellar_Line_001", "Nothing down here."), Entry("Cellar_Line_002", "Only dust.")]
    got = sequence.assign(entries)
    assert got[:3] == [("", None)] * 3                       # a menu is not a passage
    assert [got[i] for i in (3, 4, 6)] == [("Intro_Line", 0), ("Intro_Line", 1), ("Intro_Line", 2)]
    assert got[5] == ("", None)
    assert got[7:] == [("", None)] * 2                       # two lines are too few


def test_groups_the_format_already_knows_are_kept_and_dev_text_is_left_out():
    entries = [Entry("a1", "First line of the scene, as the file says.", group="scene_one", order=7),
               Entry("x_1", "debug: spawn the first enemy wave now", kind="dev"),
               Entry("x_2", "The second wave is coming from the north."),
               Entry("x_3", "Hold the gate until they are gone.")]
    got = sequence.assign(entries)
    assert got[0] == ("scene_one", 7) and got[1] == ("", None)
    assert got[2] == ("", None)                              # only two real lines share the key


def test_a_json_file_of_dialogue_is_batched_as_one_section(tmp_path, monkeypatch):
    """End to end: import a loose JSON file, claim a batch, and see the section in the brief and the prompt."""
    from localie.core import prompts, tasks
    from localie.core.project import Project

    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    lines = {f"attic_{i:02}": t for i, t in enumerate([
        "Did you hear that noise upstairs?", "It came from the attic.", "Stay here. I will go and look.",
        "Take the lamp with you.", "The stairs are rotten, be careful."], 1)}
    data = {"menu_start": "New Game", "menu_quit": "Quit", **lines}
    src = tmp_path / "project_source"
    (src / "originals").mkdir(parents=True)
    (src / "originals" / "en.json").write_text(json.dumps(data), encoding="utf-8")
    manifest = {"title": "Attic", "resources": [{"id": "r1", "path": "text/en.json", "format": "json",
                                                 "original": "originals/en.json", "options": {}}]}
    (src / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    p = Project.create("Attic", "generic", "Greek", "el", source_path=str(src / "manifest.json"))
    try:
        p.import_source()
        rows = p.conn.execute("SELECT uid, grp, ord FROM units WHERE grp IS NOT NULL ORDER BY ord").fetchall()
        assert [r["uid"] for r in rows] == [f"r1:attic_{i:02}" for i in range(1, 6)]
        assert {r["grp"] for r in rows} == {"r1:attic"}
        info = tasks.claim(p, kind="translate", agent="test", commands=False)     # 2 menu names + 5 attic lines packed together
        assert info["unit_count"] == 7
        assert info["id"].endswith("-mixed")
        assert tasks.claim(p, kind="translate", agent="test", commands=False) is None
        folder = p.path("work", info["id"])
        work = (folder / tasks.WORK).read_text(encoding="utf-8")
        assert "# === Section: attic (en.json) ===" in work and "Conversation" not in work
        assert work.index("New Game") < work.index("Did you hear") < work.index("It came from") < work.index("The stairs are rotten")
        ctx = tasks.batch_context({"path": str(folder)})
        sources = json.loads((folder / tasks.MANIFEST).read_text(encoding="utf-8"))["sources"]
        prompt = prompts.translate_prompt(p, ctx, list(range(1, 8)), {int(k): v for k, v in sources.items()})
        assert "## Sections" in prompt and "# === Section: attic (en.json) ===" in prompt
    finally:
        p.close()
