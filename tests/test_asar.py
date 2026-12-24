"""Tests for Electron .asar archives: reading, rebuilding, unpacked files, integrity, error cases."""
from __future__ import annotations

import hashlib
import json
import struct
from pathlib import Path

import pytest

from localie.archives.asar import AsarArchive, looks_like_asar, write_asar
from localie.archives.base import ArchiveError, norm


def _make_manual_asar(tree: dict, file_bytes: bytes) -> bytes:
    """Helper to build arbitrary asar binaries (e.g. with integrity, symlinks, unpacked files)."""
    json_bytes = json.dumps(tree, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    pad = (4 - (len(json_bytes) % 4)) % 4
    padded_json = json_bytes + b"\0" * pad
    payload_size = 4 + len(padded_json)
    header_size = payload_size + 4
    header = struct.pack("<4I", 4, header_size, payload_size, len(json_bytes)) + padded_json
    return header + file_bytes


def test_looks_like_asar(tmp_path: Path):
    path = tmp_path / "good.asar"
    write_asar(path, {"test.txt": b"hello"})
    with open(path, "rb") as f:
        head = f.read(16)
    size = path.stat().st_size
    assert looks_like_asar(head, size) is True

    # ZIP header
    zip_head = b"PK\x03\x04\x14\x00\x00\x00\x08\x00\x00\x00\x00\x00\x00\x00"
    assert looks_like_asar(zip_head, 100) is False

    # Random bytes
    assert looks_like_asar(b"random bytes data!", 100) is False

    # Too short
    assert looks_like_asar(b"\x04\x00\x00\x00\x10", 100) is False
    assert looks_like_asar(head, 15) is False

    # Inconsistent payload_size != header_size - 4
    bad_payload = struct.pack("<4I", 4, 20, 10, 5)
    assert looks_like_asar(bad_payload, 100) is False

    # Inconsistent json_length > payload_size
    bad_json_len = struct.pack("<4I", 4, 20, 16, 20)
    assert looks_like_asar(bad_json_len, 100) is False

    # File size smaller than 8 + header_size
    assert looks_like_asar(head, 20) is False


def test_roundtrip_simple(tmp_path: Path):
    asar_path = tmp_path / "app.asar"
    files = {
        "index.html": b"<h1>Hello World</h1>",
        "package.json": b'{"name": "test-app", "version": "1.0.0"}',
    }
    write_asar(asar_path, files)

    archive = AsarArchive(asar_path)
    assert archive.kind == "asar"
    assert archive.label == "Electron asar"
    assert archive.install == "archive"

    members = archive.members()
    assert len(members) == 2
    by_name = {m.name: m for m in members}
    assert set(by_name.keys()) == {"index.html", "package.json"}
    for name, data in files.items():
        m = by_name[name]
        assert m.size == len(data)
        assert m.stored == len(data)
        assert m.readable is True
        assert m.why == ""
        assert archive.read(name) == data

    # Normalized lookups
    assert archive.read("/index.html") == files["index.html"]
    assert archive.read("index.html") == files["index.html"]


def test_nested_folders(tmp_path: Path):
    asar_path = tmp_path / "nested.asar"
    files = {
        "root.txt": b"root content",
        "src/main.js": b"console.log('main');",
        "src/utils/math.js": b"export const add = (a, b) => a + b;",
        "assets/images/logo.png": b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR",
    }
    write_asar(asar_path, files)

    archive = AsarArchive(asar_path)
    members = archive.members()
    names = [m.name for m in members]
    assert names == [
        "root.txt",
        "src/main.js",
        "src/utils/math.js",
        "assets/images/logo.png",
    ]

    for name, data in files.items():
        assert archive.read(name) == data
    # Test path with backslashes
    assert archive.read("src\\utils\\math.js") == files["src/utils/math.js"]


def test_rebuild_longer_and_shorter(tmp_path: Path):
    orig_path = tmp_path / "original.asar"
    f1 = b"First file content: " + b"A" * 100
    f2 = b"Second file content: " + b"B" * 200
    f3 = b"Third file content: " + b"C" * 300
    write_asar(orig_path, {"f1.txt": f1, "f2.txt": f2, "f3.txt": f3})

    archive = AsarArchive(orig_path)

    # Replace f1 with longer data, f2 with shorter data, leave f3 untouched
    new_f1 = b"Expanded first file: " + b"X" * 400
    new_f2 = b"Short"
    out_path = tmp_path / "rebuilt.asar"

    res = archive.rebuild(out_path, {"f1.txt": new_f1, "f2.txt": new_f2})
    assert res == {"path": str(out_path), "replaced": 2, "files": 3}

    rebuilt = AsarArchive(out_path)
    assert rebuilt.read("f1.txt") == new_f1
    assert rebuilt.read("f2.txt") == new_f2
    assert rebuilt.read("f3.txt") == f3

    # Check that offsets in rebuilt archive match the byte lengths and ordering
    f1_off = int(rebuilt._files["f1.txt"]["offset"])
    f1_sz = int(rebuilt._files["f1.txt"]["size"])
    f2_off = int(rebuilt._files["f2.txt"]["offset"])
    f2_sz = int(rebuilt._files["f2.txt"]["size"])
    f3_off = int(rebuilt._files["f3.txt"]["offset"])
    f3_sz = int(rebuilt._files["f3.txt"]["size"])

    assert f1_off == 0
    assert f1_sz == len(new_f1)
    assert f2_off == len(new_f1)
    assert f2_sz == len(new_f2)
    assert f3_off == len(new_f1) + len(new_f2)
    assert f3_sz == len(f3)


def test_rebuild_in_place(tmp_path: Path):
    path = tmp_path / "inplace.asar"
    write_asar(path, {"item.txt": b"initial version"})

    archive = AsarArchive(path)
    res = archive.rebuild(path, {"item.txt": b"updated version"})
    assert res == {"path": str(path), "replaced": 1, "files": 1}

    reloaded = AsarArchive(path)
    assert reloaded.read("item.txt") == b"updated version"


def test_integrity_recomputed(tmp_path: Path):
    initial_data = b"0123456789abcdef"  # 16 bytes
    block_size = 8
    block1_hash = hashlib.sha256(initial_data[:8]).hexdigest()
    block2_hash = hashlib.sha256(initial_data[8:]).hexdigest()
    total_hash = hashlib.sha256(initial_data).hexdigest()

    tree = {
        "files": {
            "secure.dat": {
                "size": len(initial_data),
                "offset": "0",
                "executable": False,
                "integrity": {
                    "algorithm": "SHA256",
                    "hash": total_hash,
                    "blockSize": block_size,
                    "blocks": [block1_hash, block2_hash],
                },
            }
        }
    }
    raw_asar = _make_manual_asar(tree, initial_data)
    asar_path = tmp_path / "integrity.asar"
    asar_path.write_bytes(raw_asar)

    archive = AsarArchive(asar_path)
    assert archive.read("secure.dat") == initial_data

    # Rebuild with new data
    new_data = b"ABCDEFGHIJKLMNOPQRSTUVWXYZ"  # 26 bytes -> 4 blocks of size 8
    out_path = tmp_path / "integrity_rebuilt.asar"
    archive.rebuild(out_path, {"secure.dat": new_data})

    rebuilt = AsarArchive(out_path)
    assert rebuilt.read("secure.dat") == new_data

    entry = rebuilt._files["secure.dat"]
    integ = entry["integrity"]
    assert integ["algorithm"] == "SHA256"
    assert integ["blockSize"] == 8
    assert integ["hash"] == hashlib.sha256(new_data).hexdigest()

    expected_blocks = [
        hashlib.sha256(new_data[0:8]).hexdigest(),
        hashlib.sha256(new_data[8:16]).hexdigest(),
        hashlib.sha256(new_data[16:24]).hexdigest(),
        hashlib.sha256(new_data[24:26]).hexdigest(),
    ]
    assert integ["blocks"] == expected_blocks
    # Ensure other fields were kept
    assert entry.get("executable") is False


def test_unpacked_files(tmp_path: Path):
    asar_path = tmp_path / "packaged.asar"
    tree = {
        "files": {
            "packed.txt": {"size": 6, "offset": "0"},
            "native.node": {"size": 9, "unpacked": True},
        }
    }
    raw_asar = _make_manual_asar(tree, b"packed")
    asar_path.write_bytes(raw_asar)

    unpacked_dir = tmp_path / "packaged.asar.unpacked"
    unpacked_dir.mkdir()
    node_file = unpacked_dir / "native.node"
    node_file.write_bytes(b"node data")

    archive = AsarArchive(asar_path)
    members = archive.members()
    assert len(members) == 2
    node_member = [m for m in members if m.name == "native.node"][0]
    assert node_member.readable is True
    assert node_member.why == ""
    assert archive.read("native.node") == b"node data"

    # Remove unpacked file and re-inspect
    node_file.unlink()
    archive_missing = AsarArchive(asar_path)
    members2 = archive_missing.members()
    node_member2 = [m for m in members2 if m.name == "native.node"][0]
    assert node_member2.readable is False
    assert node_member2.why == "stored outside the archive (…asar.unpacked) and not found"

    with pytest.raises(ArchiveError, match="stored outside the archive"):
        archive_missing.read("native.node")

    # Attempting rebuild with unpacked file raises ArchiveError
    out_path = tmp_path / "unpacked_rebuild.asar"
    with pytest.raises(ArchiveError, match="cannot rewrite unpacked file native.node"):
        archive.rebuild(out_path, {"native.node": b"fail"})


def test_symlinks_ignored(tmp_path: Path):
    tree = {
        "files": {
            "real.txt": {"size": 4, "offset": "0"},
            "link.txt": {"link": "real.txt"},
        }
    }
    raw_asar = _make_manual_asar(tree, b"real")
    asar_path = tmp_path / "symlink.asar"
    asar_path.write_bytes(raw_asar)

    archive = AsarArchive(asar_path)
    members = archive.members()
    assert len(members) == 1
    assert members[0].name == "real.txt"

    with pytest.raises(ArchiveError, match="link.txt is not in symlink.asar"):
        archive.read("link.txt")


def test_unknown_name_raises(tmp_path: Path):
    asar_path = tmp_path / "test.asar"
    write_asar(asar_path, {"file.txt": b"content"})

    archive = AsarArchive(asar_path)
    with pytest.raises(ArchiveError, match="not in"):
        archive.read("missing.txt")

    out_path = tmp_path / "out.asar"
    with pytest.raises(ArchiveError, match="not in"):
        archive.rebuild(out_path, {"missing.txt": b"data"})


def test_truncated_and_invalid_archives(tmp_path: Path):
    # Too small (< 16 bytes)
    p_tiny = tmp_path / "tiny.asar"
    p_tiny.write_bytes(b"\x04\x00\x00\x00\x05")
    with pytest.raises(ArchiveError, match="file is too small"):
        AsarArchive(p_tiny)

    # First uint32 not 4
    p_bad_magic = tmp_path / "bad_magic.asar"
    p_bad_magic.write_bytes(struct.pack("<4I", 1, 10, 6, 2))
    with pytest.raises(ArchiveError, match="not an asar archive"):
        AsarArchive(p_bad_magic)

    # Header size exceeds file size
    p_overflow = tmp_path / "overflow.asar"
    p_overflow.write_bytes(struct.pack("<4I", 4, 1000, 996, 500) + b"\0" * 30)
    with pytest.raises(ArchiveError, match="not an asar archive or header sizes inconsistent"):
        AsarArchive(p_overflow)

    # Corrupted JSON
    p_bad_json = tmp_path / "bad_json.asar"
    bad_bytes = b"{not json}"
    pad = (4 - (len(bad_bytes) % 4)) % 4
    padded = bad_bytes + b"\0" * pad
    p_bad_json.write_bytes(struct.pack("<4I", 4, 8 + len(padded), 4 + len(padded), len(bad_bytes)) + padded)
    with pytest.raises(ArchiveError, match="corrupted asar header JSON"):
        AsarArchive(p_bad_json)

    # Truncated file data
    p_trunc = tmp_path / "trunc_data.asar"
    write_asar(p_trunc, {"file.txt": b"1234567890"})
    # Truncate 5 bytes from the end
    p_trunc.write_bytes(p_trunc.read_bytes()[:-5])
    with pytest.raises(ArchiveError, match="archive truncated"):
        AsarArchive(p_trunc)


def test_empty_archive(tmp_path: Path):
    asar_path = tmp_path / "empty.asar"
    write_asar(asar_path, {})
    archive = AsarArchive(asar_path)
    assert archive.members() == []


def test_nonexistent_file():
    with pytest.raises(ArchiveError):
        AsarArchive("nonexistent_file_path_12345.asar")


def test_context_manager(tmp_path: Path):
    asar_path = tmp_path / "cm.asar"
    write_asar(asar_path, {"cm.txt": b"context manager test"})
    with AsarArchive(asar_path) as archive:
        assert archive.read("cm.txt") == b"context manager test"


def test_norm_valid_and_invalid_paths():
    assert norm("index.html") == "index.html"
    assert norm("/index.html") == "index.html"
    assert norm("///a//b/./c.txt") == "a/b/c.txt"
    assert norm("src\\utils\\math.js") == "src/utils/math.js"
    assert norm("./nested/file..name.txt") == "nested/file..name.txt"
    assert norm(".hidden/file.txt") == ".hidden/file.txt"

    for bad in (
        "..",
        "../secret.txt",
        "a/../secret.txt",
        "a/b/..",
        "..\\secret.txt",
        "a\\..\\b.txt",
        "file\x00.txt",
        "C:/Windows/win.ini",
        "C:\\Windows\\win.ini",
        "c:relative.txt",
        "/C:/Windows/win.ini",
    ):
        with pytest.raises(ArchiveError):
            norm(bad)


def test_asar_rejects_traversal_in_header(tmp_path: Path):
    (tmp_path / "secret.txt").write_bytes(b"secret")

    nested_traversal = {
        "files": {
            "..": {
                "files": {
                    "secret.txt": {"size": 6, "unpacked": True},
                }
            }
        }
    }
    p1 = tmp_path / "nested_traversal.asar"
    p1.write_bytes(_make_manual_asar(nested_traversal, b""))
    with pytest.raises(ArchiveError):
        AsarArchive(p1)

    flat_traversal = {
        "files": {
            "../secret.txt": {"size": 6, "unpacked": True},
        }
    }
    p2 = tmp_path / "flat_traversal.asar"
    p2.write_bytes(_make_manual_asar(flat_traversal, b""))
    with pytest.raises(ArchiveError):
        AsarArchive(p2)


def test_unpacked_symlink_escape_blocked(tmp_path: Path):
    secret = tmp_path / "host_secret.txt"
    secret.write_bytes(b"top secret")

    asar_path = tmp_path / "packaged.asar"
    tree = {
        "files": {
            "ok.node": {"size": 2, "unpacked": True},
            "escape.node": {"size": 10, "unpacked": True},
        }
    }
    asar_path.write_bytes(_make_manual_asar(tree, b""))

    unpacked_dir = tmp_path / "packaged.asar.unpacked"
    unpacked_dir.mkdir()
    (unpacked_dir / "ok.node").write_bytes(b"ok")
    escape_link = unpacked_dir / "escape.node"
    try:
        escape_link.symlink_to(secret)
    except OSError as exc:
        pytest.skip(f"symlinks not supported: {exc}")

    archive = AsarArchive(asar_path)
    by_name = {m.name: m for m in archive.members()}
    assert by_name["ok.node"].readable is True
    assert by_name["escape.node"].readable is False
    assert "escapes" in by_name["escape.node"].why

    assert archive.read("ok.node") == b"ok"
    with pytest.raises(ArchiveError, match="escapes"):
        archive.read("escape.node")


def test_unpacked_containment_defense_in_depth(tmp_path: Path):
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"secret")

    asar_path = tmp_path / "app.asar"
    write_asar(asar_path, {"ok.txt": b"ok"})
    (tmp_path / "app.asar.unpacked").mkdir()

    archive = AsarArchive(asar_path)
    archive._files["../secret.txt"] = {"size": 6, "unpacked": True}
    by_name = {m.name: m for m in archive.members()}
    assert by_name["../secret.txt"].readable is False
    assert "escapes" in by_name["../secret.txt"].why
    with pytest.raises(ArchiveError, match="escapes"):
        archive._resolve_unpacked("../secret.txt")


def test_rebuild_in_place_reloads_same_handle(tmp_path: Path):
    path = tmp_path / "inplace_reload.asar"
    write_asar(path, {"a.txt": b"AAAA", "b.txt": b"BBBBBBBB"})

    archive = AsarArchive(path)
    new_a = b"A" * 20
    archive.rebuild(path, {"a.txt": new_a})

    assert archive.read("a.txt") == new_a
    assert archive.read("b.txt") == b"BBBBBBBB"
    by_name = {m.name: m for m in archive.members()}
    assert by_name["a.txt"].size == len(new_a)
    assert by_name["b.txt"].size == 8


def test_rebuild_in_place_consecutive_on_same_handle(tmp_path: Path):
    path = tmp_path / "inplace_twice.asar"
    write_asar(path, {"a.txt": b"AAAA", "b.txt": b"BBBBBBBB"})

    archive = AsarArchive(path)
    new_a = b"A" * 20
    new_b = b"C" * 12

    archive.rebuild(path, {"a.txt": new_a})
    archive.rebuild(path, {"b.txt": new_b})

    assert archive.read("a.txt") == new_a
    assert archive.read("b.txt") == new_b

    reopened = AsarArchive(path)
    assert reopened.read("a.txt") == new_a
    assert reopened.read("b.txt") == new_b


def test_rebuild_non_inplace_cleans_up_temp_file_on_failure(tmp_path: Path):
    src_path = tmp_path / "src.asar"
    write_asar(src_path, {"a.txt": b"hello", "b.txt": b"world_payload"})

    out_path = tmp_path / "out.asar"
    out_path.write_bytes(b"existing output")

    archive = AsarArchive(src_path)
    # Truncate source mid-payload so streaming unchanged b.txt fails mid-write
    src_path.write_bytes(src_path.read_bytes()[:-4])

    with pytest.raises(ArchiveError, match="truncated while reading b.txt"):
        archive.rebuild(out_path, {"a.txt": b"updated"})

    assert out_path.read_bytes() == b"existing output"
    assert [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


def test_rebuild_non_inplace_new_target_cleans_up_temp_file_on_failure(tmp_path: Path):
    src_path = tmp_path / "src.asar"
    write_asar(src_path, {"a.txt": b"hello", "b.txt": b"world_payload"})
    out_path = tmp_path / "new_out.asar"

    archive = AsarArchive(src_path)
    src_path.write_bytes(src_path.read_bytes()[:-4])

    with pytest.raises(ArchiveError, match="truncated while reading b.txt"):
        archive.rebuild(out_path, {"a.txt": b"updated"})

    assert not out_path.exists()
    assert [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


@pytest.mark.parametrize("bad_size", ["not-an-int", "12", True, False, 1.5, -1, [1], {"v": 1}])
def test_unpacked_invalid_size_rejected_on_load(tmp_path: Path, bad_size):
    asar_path = tmp_path / "bad_unpacked_size.asar"
    tree = {
        "files": {
            "native.node": {"unpacked": True, "size": bad_size},
        }
    }
    asar_path.write_bytes(_make_manual_asar(tree, b""))

    with pytest.raises(ArchiveError, match="invalid size"):
        AsarArchive(asar_path)


@pytest.mark.parametrize("bad_size", ["not-an-int", "12", True, False, 1.5, -5, [1]])
def test_unpacked_invalid_size_rejected_in_members(tmp_path: Path, bad_size):
    asar_path = tmp_path / "members_bad_size.asar"
    write_asar(asar_path, {"ok.txt": b"ok"})

    archive = AsarArchive(asar_path)
    archive._files["native.node"] = {"unpacked": True, "size": bad_size}

    with pytest.raises(ArchiveError, match="invalid size"):
        archive.members()


@pytest.mark.parametrize("entry_fields", [{"unpacked": True}, {"unpacked": True, "size": None}])
def test_unpacked_omitted_or_none_size_fallback(tmp_path: Path, entry_fields):
    asar_path = tmp_path / "unpacked_optional_size.asar"
    tree = {"files": {"native.node": entry_fields}}
    asar_path.write_bytes(_make_manual_asar(tree, b""))

    archive = AsarArchive(asar_path)
    members_missing = archive.members()
    assert len(members_missing) == 1
    assert members_missing[0].size == 0
    assert members_missing[0].readable is False

    unpacked_dir = tmp_path / "unpacked_optional_size.asar.unpacked"
    unpacked_dir.mkdir()
    (unpacked_dir / "native.node").write_bytes(b"123456789")

    members_present = archive.members()
    assert len(members_present) == 1
    assert members_present[0].size == 9
    assert members_present[0].readable is True


def test_colliding_normalized_paths_repack_all_nodes_and_preserve_shadowed(tmp_path: Path):
    first_bytes = b'{"v":"canonical"}'
    second_bytes = b'{"v":"shadowed-dot-slash"}'
    third_bytes = b"tail-payload"
    tree = {
        "files": {
            "a.json": {"size": len(first_bytes), "offset": "0"},
            "./a.json": {"size": len(second_bytes), "offset": str(len(first_bytes))},
            "tail.txt": {"size": len(third_bytes), "offset": str(len(first_bytes) + len(second_bytes))},
        }
    }
    asar_path = tmp_path / "colliding.asar"
    asar_path.write_bytes(_make_manual_asar(tree, first_bytes + second_bytes + third_bytes))

    archive = AsarArchive(asar_path)
    assert archive.read("a.json") == first_bytes
    assert archive.read("./a.json") == second_bytes
    assert archive.read("tail.txt") == third_bytes

    # Rebuild with a shorter replacement for a.json; previously ./a.json or a.json was dropped
    # from packed_names while keeping its stale offset in new_tree, causing EOF corruption.
    out_path = tmp_path / "colliding_rebuilt.asar"
    new_first = b'{"v":"ok"}'
    res = archive.rebuild(out_path, {"a.json": new_first})
    assert res == {"path": str(out_path), "replaced": 1, "files": 2}

    rebuilt = AsarArchive(out_path)
    assert rebuilt.read("a.json") == new_first
    assert rebuilt.read("./a.json") == second_bytes
    assert rebuilt.read("tail.txt") == third_bytes

    # Verify every raw header node's offset + size fits inside rebuilt file size
    rebuilt_size = out_path.stat().st_size
    for raw_key in ("a.json", "./a.json", "tail.txt"):
        node = rebuilt._header_json["files"][raw_key]
        off = int(node["offset"])
        sz = int(node["size"])
        assert off >= 0 and sz >= 0
        assert rebuilt._base_offset + off + sz <= rebuilt_size

    # Also test nested "." directory colliding with root "a.json" in-place
    nested_tree = {
        "files": {
            "a.json": {"size": len(first_bytes), "offset": "0"},
            ".": {
                "files": {
                    "a.json": {"size": len(second_bytes), "offset": str(len(first_bytes))},
                }
            },
        }
    }
    nested_path = tmp_path / "nested_colliding.asar"
    nested_path.write_bytes(_make_manual_asar(nested_tree, first_bytes + second_bytes))
    nested = AsarArchive(nested_path)
    assert nested.read("a.json") == first_bytes
    assert nested.read("./a.json") == second_bytes

    nested.rebuild(nested_path, {"./a.json": b'{"v":"updated-shadow"}'})
    assert nested.read("a.json") == first_bytes
    assert nested.read("./a.json") == b'{"v":"updated-shadow"}'

    reopened_nested = AsarArchive(nested_path)
    assert reopened_nested.read("a.json") == first_bytes
    assert reopened_nested.read("./a.json") == b'{"v":"updated-shadow"}'


def test_zero_byte_packed_entry_without_offset_loads_reads_and_rebuilds(tmp_path: Path):
    asar_path = tmp_path / "zero_no_offset.asar"
    tree = {
        "files": {
            "empty.txt": {"size": 0},
            "data.txt": {"size": 5, "offset": "0"},
        }
    }
    asar_path.write_bytes(_make_manual_asar(tree, b"hello"))

    archive = AsarArchive(asar_path)
    assert archive.read("empty.txt") == b""
    assert archive.read("data.txt") == b"hello"

    # Rebuild replacing data.txt while leaving zero-byte entry untouched
    out1 = tmp_path / "rebuilt_keep_empty.asar"
    archive.rebuild(out1, {"data.txt": b"world!"})
    r1 = AsarArchive(out1)
    assert r1.read("empty.txt") == b""
    assert r1.read("data.txt") == b"world!"

    # Rebuild replacing the zero-byte entry with non-empty data
    out2 = tmp_path / "rebuilt_fill_empty.asar"
    archive.rebuild(out2, {"empty.txt": b"now filled"})
    r2 = AsarArchive(out2)
    assert r2.read("empty.txt") == b"now filled"
    assert r2.read("data.txt") == b"hello"

    # Non-zero packed entry without offset must still be rejected
    bad_path = tmp_path / "nonzero_no_offset.asar"
    bad_tree = {"files": {"broken.txt": {"size": 4}}}
    bad_path.write_bytes(_make_manual_asar(bad_tree, b"1234"))
    with pytest.raises(ArchiveError, match="invalid offset or size"):
        AsarArchive(bad_path)


@pytest.mark.parametrize(
    "bad_integrity",
    [
        {"algorithm": "UNKNOWN_HASH", "hash": "00", "blockSize": 8, "blocks": []},
        {"algorithm": "", "hash": "00", "blockSize": 8, "blocks": []},
        {"algorithm": 123, "hash": "00", "blockSize": 8, "blocks": []},
        {"algorithm": "shake_128", "hash": "00", "blockSize": 8, "blocks": []},
        {"algorithm": "SHA256", "hash": "00", "blockSize": 0, "blocks": []},
        {"algorithm": "SHA256", "hash": "00", "blockSize": -4, "blocks": []},
        {"algorithm": "SHA256", "hash": "00", "blockSize": False, "blocks": []},
        {"algorithm": "SHA256", "hash": "00", "blockSize": True, "blocks": []},
        {"algorithm": "SHA256", "hash": "00", "blockSize": "8", "blocks": []},
        {"algorithm": "SHA256", "hash": "00", "blockSize": 1.5, "blocks": []},
        {"algorithm": "SHA256", "hash": "00", "blockSize": None, "blocks": []},
    ],
)
def test_recompute_integrity_rejects_invalid_algorithm_or_block_size(tmp_path: Path, bad_integrity: dict):
    asar_path = tmp_path / "bad_integrity.asar"
    tree = {
        "files": {
            "secure.dat": {
                "size": 4,
                "offset": "0",
                "integrity": bad_integrity,
            }
        }
    }
    asar_path.write_bytes(_make_manual_asar(tree, b"data"))

    archive = AsarArchive(asar_path)
    out_path = tmp_path / "out.asar"
    with pytest.raises(ArchiveError):
        archive.rebuild(out_path, {"secure.dat": b"updated data"})
    assert not out_path.exists()


