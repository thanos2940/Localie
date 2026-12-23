"""Tests for AES-256 (ECB) decryption, key discovery, and encrypted Unreal pak files."""
from __future__ import annotations

import base64
import json
import os
import struct
from pathlib import Path

import pytest

from localie.archives import ueaes
from localie.archives.base import ArchiveCorruptError, ArchiveError
from localie.archives.uepak import MAGIC, PakEntry, UnrealPak, write_patch_pak


# 32-byte key with high byte entropy (32 distinct bytes)
KEY_BYTES = bytes(range(0x10, 0x30))
KEY_HEX = KEY_BYTES.hex()
KEY_HEX_0X = "0x" + KEY_HEX
KEY_B64 = base64.b64encode(KEY_BYTES).decode("ascii")


# ---- parse_key ----------------------------------------------------------------------------------
def test_parse_key_formats():
    # 0x prefix lower and uppercase
    assert ueaes.parse_key(KEY_HEX_0X) == KEY_BYTES
    assert ueaes.parse_key("0X" + KEY_HEX.upper()) == KEY_BYTES

    # Plain hex without 0x
    assert ueaes.parse_key(KEY_HEX) == KEY_BYTES
    assert ueaes.parse_key(KEY_HEX.upper()) == KEY_BYTES

    # Hex with spaces
    spaced = " ".join(KEY_HEX[i:i + 2] for i in range(0, len(KEY_HEX), 2))
    assert ueaes.parse_key(spaced) == KEY_BYTES
    assert ueaes.parse_key("  0x " + spaced + "  ") == KEY_BYTES

    # Base64
    assert ueaes.parse_key(KEY_B64) == KEY_BYTES
    assert ueaes.parse_key("  " + KEY_B64 + "\n") == KEY_BYTES


def test_parse_key_errors():
    with pytest.raises(ValueError):
        ueaes.parse_key("")
    with pytest.raises(ValueError):
        ueaes.parse_key("0x1234")
    with pytest.raises(ValueError):
        ueaes.parse_key(KEY_HEX[:-1])  # 63 chars
    with pytest.raises(ValueError):
        ueaes.parse_key(KEY_HEX + "0")  # 65 chars
    with pytest.raises(ValueError):
        ueaes.parse_key("z" * 64)  # invalid hex
    with pytest.raises(ValueError):
        ueaes.parse_key(base64.b64encode(b"short").decode("ascii"))
    with pytest.raises(ValueError):
        ueaes.parse_key(123)  # type: ignore


# ---- encrypt / decrypt --------------------------------------------------------------------------
def test_encrypt_decrypt_roundtrip():
    data = b"Hello Unreal AES! 16-byte block."
    enc = ueaes.encrypt(data, KEY_BYTES)
    assert enc != data
    assert len(enc) == len(data)
    dec = ueaes.decrypt(enc, KEY_BYTES)
    assert dec == data


def test_encrypt_decrypt_empty():
    assert ueaes.encrypt(b"", KEY_BYTES) == b""
    assert ueaes.decrypt(b"", KEY_BYTES) == b""


def test_encrypt_decrypt_length_validation():
    with pytest.raises(ValueError):
        ueaes.encrypt(b"not 16 bytes", KEY_BYTES)
    with pytest.raises(ValueError):
        ueaes.decrypt(b"not 16 bytes", KEY_BYTES)


# ---- key_fits -----------------------------------------------------------------------------------
def test_key_fits_ascii_mount():
    # Mount point "../../../Game/Content/"
    mount = "../../../Game/Content/"
    raw = struct.pack("<i", len(mount) + 1) + mount.encode("ascii") + b"\0"
    padded = raw[:16].ljust(16, b"\0")
    enc = ueaes.encrypt(padded, KEY_BYTES)

    assert ueaes.key_fits(KEY_BYTES, enc) is True
    wrong_key = bytes(range(0x30, 0x50))
    assert ueaes.key_fits(wrong_key, enc) is False


def test_key_fits_slash_mount():
    mount = "/Engine/"
    raw = struct.pack("<i", len(mount) + 1) + mount.encode("ascii") + b"\0"
    padded = raw[:16].ljust(16, b"\0")
    enc = ueaes.encrypt(padded, KEY_BYTES)

    assert ueaes.key_fits(KEY_BYTES, enc) is True
    wrong_key = bytes(range(0x30, 0x50))
    assert ueaes.key_fits(wrong_key, enc) is False


def test_key_fits_utf16_mount():
    mount = "../../../Game/"
    raw_utf16 = mount.encode("utf-16-le") + b"\0\0"
    n = -(len(mount) + 1)
    raw = struct.pack("<i", n) + raw_utf16
    padded = raw[:16].ljust(16, b"\0")
    enc = ueaes.encrypt(padded, KEY_BYTES)

    assert ueaes.key_fits(KEY_BYTES, enc) is True
    wrong_key = bytes(range(0x30, 0x50))
    assert ueaes.key_fits(wrong_key, enc) is False


def test_key_fits_invalid():
    assert ueaes.key_fits(KEY_BYTES, b"short") is False
    # Random block that does not decrypt to a mount point
    rand_block = bytes(range(16))
    assert ueaes.key_fits(KEY_BYTES, rand_block) is False


# ---- candidate_keys -----------------------------------------------------------------------------
def _make_run(key: bytes, kind: str = "c7_45", start_disp: int = 0x10, step: int = 4) -> bytes:
    chunks = [key[i:i + 4] for i in range(0, len(key), 4)]
    out = bytearray()
    disp = start_disp
    for chunk in chunks:
        if kind == "c7_45":
            out += b"\xC7\x45" + struct.pack("<b", disp) + chunk
        elif kind == "c7_44_24":
            out += b"\xC7\x44\x24" + struct.pack("<b", disp) + chunk
        elif kind == "c7_85":
            out += b"\xC7\x85" + struct.pack("<i", disp) + chunk
        disp += step
    return bytes(out)


def test_candidate_keys_c7_45():
    noise_prefix = b"\x90\xCC\x48\x89\x5C\x24\x08" * 5
    run = _make_run(KEY_BYTES, kind="c7_45", start_disp=0x10, step=4)
    noise_suffix = b"\xC3\x90\xCC\x55\x48\x8B\xEC" * 5
    exe_data = noise_prefix + run + noise_suffix

    found = list(ueaes.candidate_keys(exe_data))
    assert found == [KEY_BYTES]


def test_candidate_keys_c7_44_24_sib():
    run = _make_run(KEY_BYTES, kind="c7_44_24", start_disp=0x20, step=4)
    exe_data = b"\x90" * 30 + run + b"\x90" * 30
    found = list(ueaes.candidate_keys(exe_data))
    assert found == [KEY_BYTES]


def test_candidate_keys_c7_85_disp32():
    run = _make_run(KEY_BYTES, kind="c7_85", start_disp=0x1000, step=4)
    exe_data = b"\x90" * 30 + run + b"\x90" * 30
    found = list(ueaes.candidate_keys(exe_data))
    assert found == [KEY_BYTES]


def test_candidate_keys_non_stepping_disp():
    # Displacements step by 8 instead of 4
    run = _make_run(KEY_BYTES, kind="c7_45", start_disp=0x10, step=8)
    exe_data = b"\x90" * 20 + run + b"\x90" * 20
    assert list(ueaes.candidate_keys(exe_data)) == []


def test_candidate_keys_low_entropy_skipped():
    # Key with only 2 distinct byte values (fewer than 12)
    low_key = b"\xAA\x55" * 16
    run = _make_run(low_key, kind="c7_45", start_disp=0x10, step=4)
    exe_data = b"\x90" * 20 + run + b"\x90" * 20
    assert list(ueaes.candidate_keys(exe_data)) == []


# ---- find_key -----------------------------------------------------------------------------------
def test_find_key(tmp_path: Path):
    game_dir = tmp_path / "TestGame"
    bin_dir = game_dir / "Binaries" / "Win64"
    bin_dir.mkdir(parents=True)
    exe_path = bin_dir / "TestGame-Win64-Shipping.exe"

    run = _make_run(KEY_BYTES, kind="c7_45", start_disp=0x10, step=4)
    exe_path.write_bytes(b"\x90" * 64 + run + b"\x90" * 64)

    # First block of index with mount point
    raw = struct.pack("<i", 10) + b"../../../\0" + b"\0" * 2
    enc_block = ueaes.encrypt(raw, KEY_BYTES)

    found = ueaes.find_key(game_dir, enc_block)
    assert found == KEY_BYTES

    # Non-existent game dir returns None
    assert ueaes.find_key(tmp_path / "NonExistent", enc_block) is None


# ---- known_key ----------------------------------------------------------------------------------
def test_known_key_env_var(monkeypatch, tmp_path: Path):
    pak_path = tmp_path / "Content" / "Paks" / "test.pak"
    pak_path.parent.mkdir(parents=True)
    pak_path.touch()

    monkeypatch.setenv("LOCALIE_UE_AES", KEY_HEX_0X)
    assert ueaes.known_key(None, pak_path) == KEY_BYTES


def test_known_key_file_next_to_pak(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("LOCALIE_UE_AES", raising=False)
    pak_path = tmp_path / "Content" / "Paks" / "test.pak"
    pak_path.parent.mkdir(parents=True)
    pak_path.touch()

    key_file = pak_path.parent / "aes.key"
    key_file.write_text("\n  " + KEY_HEX + "\n", encoding="utf-8")

    assert ueaes.known_key(None, pak_path) == KEY_BYTES


def test_known_key_txt_in_game_dir(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("LOCALIE_UE_AES", raising=False)
    game_dir = tmp_path / "MyGame"
    pak_path = game_dir / "Content" / "Paks" / "test.pak"
    pak_path.parent.mkdir(parents=True)
    pak_path.touch()

    txt_file = game_dir / "aes.txt"
    txt_file.write_text(KEY_B64, encoding="utf-8")

    assert ueaes.known_key(game_dir, pak_path) == KEY_BYTES


def test_known_key_ue_keys_json(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("LOCALIE_UE_AES", raising=False)
    pak_path = tmp_path / "CoolGame" / "Content" / "Paks" / "test.pak"
    pak_path.parent.mkdir(parents=True)
    pak_path.touch()

    json_dir = tmp_path / "tools"
    json_dir.mkdir()
    json_path = json_dir / "ue_keys.json"
    json_path.write_text(json.dumps({"coolgame": KEY_HEX_0X}), encoding="utf-8")

    from localie import paths
    monkeypatch.setattr(paths, "ROOT", tmp_path)

    assert ueaes.known_key(None, pak_path) == KEY_BYTES


# ---- UnrealPak encrypted index & entries --------------------------------------------------------
def _build_encrypted_pak(pak_path: Path, files: dict[str, bytes], key: bytes) -> None:
    """Build a version 8 pak with an encrypted index."""
    write_patch_pak(pak_path, files, mount="../../../", version=8)
    raw = bytearray(pak_path.read_bytes())
    footer = raw[-221:]
    magic, ver, ioff, isize = struct.unpack_from("<IIqq", footer, 17)
    assert magic == MAGIC
    assert ver == 8

    body = raw[:ioff]
    index = raw[ioff:-221]
    assert len(index) == isize

    pad_len = (isize + 15) & ~15
    padded_index = bytes(index).ljust(pad_len, b"\0")
    enc_index = ueaes.encrypt(padded_index, key)

    new_footer = bytearray(footer)
    new_footer[16] = 1  # index encrypted flag

    pak_path.write_bytes(body + enc_index + bytes(new_footer))


def test_encrypted_pak_lifecycle(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("LOCALIE_UE_AES", raising=False)
    pak_path = tmp_path / "TestGame_P.pak"
    files = {
        "text/hello.txt": b"Hello from encrypted Unreal pak!",
        "data/config.bin": b"1234567890abcdef" * 4,
    }
    _build_encrypted_pak(pak_path, files, KEY_BYTES)

    # 1. Opening without a key raises ArchiveError with helpful hint
    with pytest.raises(ArchiveError, match="the pak index is encrypted \\(AES\\)"):
        UnrealPak(pak_path)

    # 2. Opening with explicit key= succeeds
    pak = UnrealPak(pak_path, key=KEY_BYTES)
    names = {m.name for m in pak.members()}
    assert "text/hello.txt" in names
    assert "data/config.bin" in names
    assert pak.read("text/hello.txt") == files["text/hello.txt"]
    assert pak.read("data/config.bin") == files["data/config.bin"]

    # 3. Opening with aes.key next to the pak succeeds
    key_file = pak_path.parent / "aes.key"
    key_file.write_text(KEY_HEX_0X, encoding="utf-8")
    pak_auto = UnrealPak(pak_path)
    assert pak_auto.read("text/hello.txt") == files["text/hello.txt"]
    key_file.unlink()

    # 4. Opening with fake Game-Win64-Shipping.exe and game_dir succeeds
    game_dir = tmp_path / "Game"
    bin_dir = game_dir / "Binaries" / "Win64"
    bin_dir.mkdir(parents=True)
    exe_file = bin_dir / "Game-Win64-Shipping.exe"
    run = _make_run(KEY_BYTES, kind="c7_45", start_disp=0x10, step=4)
    exe_file.write_bytes(b"\x90" * 32 + run + b"\x90" * 32)

    pak_discovered = UnrealPak(pak_path, game_dir=game_dir)
    assert pak_discovered.read("text/hello.txt") == files["text/hello.txt"]


def test_encrypted_entry_handling():
    # Test _why when entry is encrypted
    entry = PakEntry(offset=0, size=32, usize=32, method=None, encrypted=True)
    pak = UnrealPak.__new__(UnrealPak)
    pak.key = None
    assert pak._why(entry) == "encrypted (an AES key would be needed)"
    pak.key = KEY_BYTES
    assert pak._why(entry) == ""


def test_read_encrypted_entry(tmp_path: Path):
    # Construct a pak with an uncompressed encrypted entry
    raw_content = b"Super secret dialog lines that are encrypted in the pak."
    pad_len = (len(raw_content) + 15) & ~15
    enc_data = ueaes.encrypt(raw_content.ljust(pad_len, b"\0"), KEY_BYTES)

    # Serialized entry header preceding the data
    # _serialized_size for version 8, uint8_method False, 0 blocks, uncompressed = 53 bytes
    body = bytearray()
    # entry offset 0
    entry_bytes = struct.pack("<qqq", 0, len(raw_content), len(raw_content))
    entry_bytes += struct.pack("<I", 0)  # method 0
    entry_bytes += b"\0" * 20  # sha1
    entry_bytes += b"\x01"  # enc = 1 (encrypted)
    entry_bytes += struct.pack("<I", 0)  # block size 0

    header_size = len(entry_bytes)
    assert header_size == 53

    body += entry_bytes + enc_data
    index_offset = len(body)

    # Index with one entry
    mount = "../../../"
    idx = bytearray(struct.pack("<i", len(mount) + 1) + mount.encode("ascii") + b"\0")
    idx += struct.pack("<i", 1)  # 1 entry
    fname = "dialog.txt"
    idx += struct.pack("<i", len(fname) + 1) + fname.encode("ascii") + b"\0"
    idx += entry_bytes

    # Unencrypted index footer (version 8)
    footer = b"\0" * 16  # GUID
    footer += b"\0"      # index not encrypted
    footer += struct.pack("<IIqq", MAGIC, 8, index_offset, len(idx)) + b"\0" * 20
    footer += b"\0" * 160  # method names

    pak_file = tmp_path / "enc_entry.pak"
    pak_file.write_bytes(bytes(body) + bytes(idx) + footer)

    # Opening without key allows reading members, but reading entry raises ArchiveError
    pak_no_key = UnrealPak(pak_file)
    members = pak_no_key.members()
    assert len(members) == 1
    assert members[0].readable is False
    with pytest.raises(ArchiveError, match="encrypted \\(an AES key would be needed\\)"):
        pak_no_key.read("dialog.txt")

    # Opening with key succeeds in reading and decrypting the entry
    pak_with_key = UnrealPak(pak_file, key=KEY_BYTES)
    assert pak_with_key.members()[0].readable is True
    assert pak_with_key.read("dialog.txt") == raw_content


# ---- aesdumpster_keys & find_key fallback -------------------------------------------------------
def test_aesdumpster_keys_parsing_and_dedup(tmp_path: Path, monkeypatch):
    import subprocess
    from types import SimpleNamespace

    tool = tmp_path / "AESDumpster-Win64.exe"
    tool.write_bytes(b"MZ")
    exe = tmp_path / "Game-Win64-Shipping.exe"
    exe.write_bytes(b"MZ")

    other_key = bytes(range(0x40, 0x60))
    stdout = (
        "AESDumpster 1.2.5\n"
        f"Key: 0x{other_key.hex().upper()} | Key Entropy: 3.50\n"
        f"Key: {KEY_HEX_0X} | Key Entropy: 3.77\n"
        f"Key: 0x{other_key.hex().lower()} | Key Entropy: 3.50\n"
        "Done!\n"
    )
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("stdin_text")))
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(ueaes.subprocess_supervisor, "run_captured", fake_run)
    keys = ueaes.aesdumpster_keys(exe, tool_path=tool)
    assert keys == [other_key, KEY_BYTES]
    assert calls == [([str(tool), str(exe)], "\n")]

    # Missing tool or subprocess error returns []
    assert ueaes.aesdumpster_keys(exe, tool_path=tmp_path / "missing.exe") == []
    monkeypatch.setattr(
        ueaes.subprocess_supervisor,
        "run_captured",
        lambda *a, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired("x", 60)),
    )
    assert ueaes.aesdumpster_keys(exe, tool_path=tool) == []


def test_find_key_aesdumpster_fallback(tmp_path: Path, monkeypatch):
    import subprocess
    from types import SimpleNamespace

    game_dir = tmp_path / "DumpsterGame"
    bin_dir = game_dir / "Binaries" / "Win64"
    bin_dir.mkdir(parents=True)
    exe_path = bin_dir / "DumpsterGame-Win64-Shipping.exe"
    exe_path.write_bytes(b"\x90" * 128)  # no mov imm32 key schedule

    tool = tmp_path / "AESDumpster-Win64.exe"
    tool.write_bytes(b"MZ")
    monkeypatch.setenv("LOCALIE_AESDUMPSTER", str(tool))
    monkeypatch.setattr(ueaes, "_CANDIDATES", {})
    monkeypatch.setattr(ueaes, "_DUMPSTER_TRIED", set())

    raw = struct.pack("<i", 10) + b"../../../\0" + b"\0" * 2
    enc_block = ueaes.encrypt(raw, KEY_BYTES)
    wrong_block = ueaes.encrypt(raw, bytes(range(0x50, 0x70)))

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout=f"Key: {KEY_HEX_0X} | Key Entropy: 3.77\n", stderr="")

    monkeypatch.setattr(ueaes.subprocess_supervisor, "run_captured", fake_run)

    # First call triggers AESDumpster fallback and finds KEY_BYTES
    assert ueaes.find_key(game_dir, enc_block) == KEY_BYTES
    assert len(calls) == 1

    # Second call (even for a non-matching block) does not re-run AESDumpster for the same game_dir
    assert ueaes.find_key(game_dir, wrong_block) is None
    assert len(calls) == 1


# ---- encrypted IoStore ---------------------------------------------------------------------------
def test_encrypted_iostore(tmp_path: Path, monkeypatch):
    from localie.archives import iostore

    monkeypatch.delenv("LOCALIE_UE_AES", raising=False)
    monkeypatch.setattr(ueaes, "_CANDIDATES", {})
    monkeypatch.setattr(ueaes, "_DUMPSTER_TRIED", set())

    first = bytes(range(256)) * 4
    second = b"second encrypted package " * 40
    block = 4096

    def _pack_fstring(s: str) -> bytes:
        raw = s.encode("ascii")
        return struct.pack("<i", len(raw) + 1) + raw + b"\0"

    # Build directory index: mount + 0 dirs + 2 files + 2 names
    dir_buf = bytearray(_pack_fstring("../../../"))
    dir_buf += struct.pack("<I", 0)  # 0 directory entries
    dir_buf += struct.pack("<I", 2)  # 2 file entries (name_idx, next_idx, chunk_idx)
    dir_buf += struct.pack("<III", 0, 0, 0)
    dir_buf += struct.pack("<III", 1, 0, 1)
    dir_buf += struct.pack("<I", 2)  # 2 string entries
    dir_buf += _pack_fstring("PkgA.uasset") + _pack_fstring("PkgB.uasset")
    dir_size = len(dir_buf)
    dir_pad = (dir_size + 15) & ~15
    enc_dir = ueaes.encrypt(bytes(dir_buf).ljust(dir_pad, b"\0"), KEY_BYTES)

    # Encrypt each chunk's block data padded to 16-byte AES boundary inside .ucas
    chunks = [(1, first), (1, second)]
    body = bytearray()
    places = []
    blocks = bytearray()
    for _, data in chunks:
        while len(body) % block:
            body += b"\0"
        places.append((len(body), len(data)))
        enc_chunk = ueaes.encrypt(data.ljust((len(data) + 15) & ~15, b"\0"), KEY_BYTES)
        body += enc_chunk
        blocks += (len(body) - len(enc_chunk)).to_bytes(5, "little") + len(data).to_bytes(3, "little") + len(data).to_bytes(3, "little") + b"\0"
        # Pad out to next block boundary for simplicity
        while len(body) % block:
            body += b"\0"

    # Header: flags byte at offset 80 = _ENCRYPTED | _INDEXED (2 | 8 = 10)
    head = bytearray(b"-==--==--==--==-" + struct.pack("<B3xIIIIIIIII", 5, 144, len(chunks), len(blocks) // 12, 12, 0, 32, block, dir_size, 1))
    head += b"\0" * 8 + b"\0" * 16 + b"\0" * 4 + struct.pack("<IQI", 0, 0, 0)
    head += b"\0" * (144 - len(head))
    head[80] = iostore._ENCRYPTED | iostore._INDEXED
    ids = b"".join(i.to_bytes(8, "little") + b"\0\0\0" + bytes([kind]) for i, (kind, _) in enumerate(chunks))
    where = b"".join(o.to_bytes(5, "big") + n.to_bytes(5, "big") for o, n in places)

    utoc_path = tmp_path / "Game" / "Content" / "Paks" / "Game-Windows.utoc"
    utoc_path.parent.mkdir(parents=True)
    utoc_path.write_bytes(bytes(head) + ids + where + bytes(blocks) + enc_dir)
    utoc_path.with_suffix(".ucas").write_bytes(bytes(body))

    # 1. Without a key, raises ArchiveError
    with pytest.raises(ArchiveError, match="the container is encrypted"):
        iostore.IoStore(utoc_path)

    # 2. With explicit key, reads names and decrypts chunk blocks
    with iostore.IoStore(utoc_path, key=KEY_BYTES) as io:
        assert io.names == {0: "PkgA.uasset", 1: "PkgB.uasset"}
        assert io.read(0) == first
        assert io.read(1) == second

    # 3. With game_dir executable containing key schedule, auto-discovers key
    game_dir = tmp_path / "Game"
    bin_dir = game_dir / "Binaries" / "Win64"
    bin_dir.mkdir(parents=True)
    run = _make_run(KEY_BYTES, kind="c7_45", start_disp=0x10, step=4)
    (bin_dir / "Game-Win64-Shipping.exe").write_bytes(b"\x90" * 32 + run + b"\x90" * 32)
    with iostore.IoStore(utoc_path, game_dir=game_dir) as io:
        assert io.names == {0: "PkgA.uasset", 1: "PkgB.uasset"}
        assert io.read(0) == first
        assert io.read(1) == second


def test_encrypted_signed_iostore(tmp_path: Path, monkeypatch):
    from localie.archives import iostore

    monkeypatch.delenv("LOCALIE_UE_AES", raising=False)
    monkeypatch.setattr(ueaes, "_CANDIDATES", {})
    monkeypatch.setattr(ueaes, "_DUMPSTER_TRIED", set())

    first = bytes(range(256)) * 4
    second = b"second signed encrypted package " * 40
    block = 4096

    def _pack_fstring(s: str) -> bytes:
        raw = s.encode("ascii")
        return struct.pack("<i", len(raw) + 1) + raw + b"\0"

    dir_buf = bytearray(_pack_fstring("../../../"))
    dir_buf += struct.pack("<I", 0)
    dir_buf += struct.pack("<I", 2)
    dir_buf += struct.pack("<III", 0, 0, 0)
    dir_buf += struct.pack("<III", 1, 0, 1)
    dir_buf += struct.pack("<I", 2)
    dir_buf += _pack_fstring("PkgA.uasset") + _pack_fstring("PkgB.uasset")
    dir_size = len(dir_buf)
    dir_pad = (dir_size + 15) & ~15
    enc_dir = ueaes.encrypt(bytes(dir_buf).ljust(dir_pad, b"\0"), KEY_BYTES)

    chunks = [(1, first), (1, second)]
    body = bytearray()
    places = []
    blocks = bytearray()
    for _, data in chunks:
        while len(body) % block:
            body += b"\0"
        places.append((len(body), len(data)))
        enc_chunk = ueaes.encrypt(data.ljust((len(data) + 15) & ~15, b"\0"), KEY_BYTES)
        body += enc_chunk
        blocks += (len(body) - len(enc_chunk)).to_bytes(5, "little") + len(data).to_bytes(3, "little") + len(data).to_bytes(3, "little") + b"\0"
        while len(body) % block:
            body += b"\0"

    num_blocks = len(blocks) // 12
    hash_size = 32
    sig_blob = (
        struct.pack("<i", hash_size)
        + b"\xaa" * hash_size
        + b"\xbb" * hash_size
        + b"\xcc" * (20 * num_blocks)
    )

    head = bytearray(b"-==--==--==--==-" + struct.pack("<B3xIIIIIIIII", 5, 144, len(chunks), num_blocks, 12, 0, 32, block, dir_size, 1))
    head += b"\0" * 8 + b"\0" * 16 + b"\0" * 4 + struct.pack("<IQI", 0, 0, 0)
    head += b"\0" * (144 - len(head))
    head[80] = iostore._ENCRYPTED | iostore._SIGNED | iostore._INDEXED
    ids = b"".join(i.to_bytes(8, "little") + b"\0\0\0" + bytes([kind]) for i, (kind, _) in enumerate(chunks))
    where = b"".join(o.to_bytes(5, "big") + n.to_bytes(5, "big") for o, n in places)

    utoc_path = tmp_path / "Game" / "Content" / "Paks" / "Game-Signed-Windows.utoc"
    utoc_path.parent.mkdir(parents=True)
    utoc_path.write_bytes(bytes(head) + ids + where + bytes(blocks) + sig_blob + enc_dir)
    utoc_path.with_suffix(".ucas").write_bytes(bytes(body))

    # 1. Without a key, raises ArchiveError
    with pytest.raises(ArchiveError, match="the container is encrypted"):
        iostore.IoStore(utoc_path)

    # 2. With explicit key, skips signatures, reads names, and decrypts chunks
    with iostore.IoStore(utoc_path, key=KEY_BYTES) as io:
        assert io.signed is True
        assert io.names == {0: "PkgA.uasset", 1: "PkgB.uasset"}
        assert io.read(0) == first
        assert io.read(1) == second

    # 3. With game_dir executable containing key schedule, auto-discovers key
    game_dir = tmp_path / "Game"
    bin_dir = game_dir / "Binaries" / "Win64"
    bin_dir.mkdir(parents=True)
    run = _make_run(KEY_BYTES, kind="c7_45", start_disp=0x10, step=4)
    (bin_dir / "Game-Win64-Shipping.exe").write_bytes(b"\x90" * 32 + run + b"\x90" * 32)
    with iostore.IoStore(utoc_path, game_dir=game_dir) as io:
        assert io.signed is True
        assert io.names == {0: "PkgA.uasset", 1: "PkgB.uasset"}
        assert io.read(0) == first
        assert io.read(1) == second


def test_encrypted_iostore_small_directory_validates_key_and_truncation(tmp_path: Path, monkeypatch):
    from localie.archives import iostore

    monkeypatch.delenv("LOCALIE_UE_AES", raising=False)
    monkeypatch.setattr(ueaes, "_CANDIDATES", {})
    monkeypatch.setattr(ueaes, "_DUMPSTER_TRIED", set())

    # Plaintext directory index with 0 < dir_size < 16: valid mount "/" (6 bytes) + 6 zero bytes = 12 bytes
    # Decrypting with KEY_BYTES passes ueaes.key_fits(), then _directory_full() rejects it as truncated.
    small_dir = struct.pack("<i", 2) + b"/\0" + b"\x00" * 6
    assert len(small_dir) == 12
    enc_block = ueaes.encrypt(small_dir.ljust(16, b"\0"), KEY_BYTES)

    head = bytearray(b"-==--==--==--==-" + struct.pack("<B3xIIIIIIIII", 5, 144, 0, 0, 12, 0, 32, 4096, len(small_dir), 1))
    head += b"\0" * (144 - len(head))
    head[80] = iostore._ENCRYPTED | iostore._INDEXED

    utoc_path = tmp_path / "SmallDir.utoc"
    utoc_path.write_bytes(bytes(head) + enc_block)

    # 1. Missing key must raise ArchiveError
    with pytest.raises(ArchiveError, match="the container is encrypted"):
        iostore.IoStore(utoc_path)

    # 2. Wrong key must raise ArchiveError instead of silently returning empty paths
    wrong_key = bytes(b ^ 0xFF for b in KEY_BYTES)
    with pytest.raises(ArchiveError, match="the container is encrypted"):
        iostore.IoStore(utoc_path, key=wrong_key)

    # 3. Valid key decrypts and validates directory structure (raising ArchiveCorruptError on truncated dir)
    with pytest.raises(ArchiveCorruptError):
        iostore.IoStore(utoc_path, key=KEY_BYTES)

    # 4. Truncated encrypted directory (< 16 bytes on disk) raises ArchiveCorruptError
    trunc_path = tmp_path / "SmallDirTrunc.utoc"
    trunc_path.write_bytes(bytes(head) + enc_block[:12])
    with pytest.raises(ArchiveCorruptError):
        iostore.IoStore(trunc_path, key=KEY_BYTES)


def test_missing_cryptography_raises_missing_codec_error(tmp_path: Path, monkeypatch):
    from localie.archives import iostore
    from localie.archives.base import ArchiveMissingCodecError

    pak_path = tmp_path / "Encrypted-Windows.pak"
    _build_encrypted_pak(pak_path, {"text/hello.txt": b"hello"}, KEY_BYTES)

    mount = "../../../Game/Content/"
    raw = struct.pack("<i", len(mount) + 1) + mount.encode("ascii") + b"\0"
    enc_block = ueaes.encrypt(raw[:16].ljust(16, b"\0"), KEY_BYTES)

    monkeypatch.setattr(ueaes, "Cipher", None)

    with pytest.raises(ArchiveMissingCodecError, match="pip install cryptography"):
        ueaes.decrypt(enc_block, KEY_BYTES)

    with pytest.raises(ArchiveMissingCodecError, match="pip install cryptography"):
        ueaes.encrypt(b"\0" * 16, KEY_BYTES)

    with pytest.raises(ArchiveMissingCodecError, match="pip install cryptography"):
        ueaes.key_fits(KEY_BYTES, enc_block)

    # UnrealPak with a valid key propagates ArchiveMissingCodecError instead of wrong-key ArchiveError
    with pytest.raises(ArchiveMissingCodecError, match="pip install cryptography"):
        UnrealPak(pak_path, key=KEY_BYTES)

    # IoStore with encrypted directory index and a valid key propagates ArchiveMissingCodecError
    utoc_path = tmp_path / "Game-Windows.utoc"
    head = bytearray(b"-==--==--==--==-" + struct.pack("<B3xIIIIIIIII", 5, 144, 0, 0, 12, 0, 32, 4096, 16, 1))
    head += b"\0" * (144 - len(head))
    head[80] = iostore._ENCRYPTED | iostore._INDEXED
    utoc_path.write_bytes(bytes(head) + enc_block)
    with pytest.raises(ArchiveMissingCodecError, match="pip install cryptography"):
        iostore.IoStore(utoc_path, key=KEY_BYTES)

