"""Tests for Oodle decompression (pyooz package and DLL fallback)."""
from __future__ import annotations

import ctypes
import sys
import types
from pathlib import Path

import pytest

from localie.archives import oodle
from localie.archives import uepak
from localie.archives.base import ArchiveCorruptError, ArchiveError, ArchiveMissingCodecError
from localie.archives.uepak import PakEntry


@pytest.fixture(autouse=True)
def _clean_oodle_state(monkeypatch):
    """Ensure every test starts with fresh oodle cached state."""
    monkeypatch.setattr(oodle, "_ooz", None)
    monkeypatch.setattr(oodle, "_LIB", None)
    monkeypatch.setattr(oodle, "_TRIED", set())


def test_fake_pyooz_backend_and_decompress(monkeypatch):
    fake = types.ModuleType("ooz")
    fake.decompress = lambda data, uncompressed_size: b"decompressed_payload"

    monkeypatch.setitem(sys.modules, "ooz", fake)
    monkeypatch.setattr(oodle, "_ooz", None)

    assert oodle.backend() == "pyooz"
    assert oodle.available() is True
    res = oodle.decompress(b"compressed_data", len(b"decompressed_payload"))
    assert res == b"decompressed_payload"


def test_fake_pyooz_wrong_length_raises(monkeypatch):
    fake = types.ModuleType("ooz")
    fake.decompress = lambda data, uncompressed_size: b"short"

    monkeypatch.setitem(sys.modules, "ooz", fake)
    monkeypatch.setattr(oodle, "_ooz", None)
    monkeypatch.setattr(oodle, "find", lambda extra_dirs=None: None)
    monkeypatch.setattr(oodle, "_LIB", None)

    with pytest.raises(ArchiveCorruptError, match="could not decompress"):
        oodle.decompress(b"compressed_data", 50)


def test_fake_pyooz_exception_no_dll_raises(monkeypatch):
    fake = types.ModuleType("ooz")

    def failing_decompress(data, uncompressed_size):
        raise ValueError("corrupted stream")

    fake.decompress = failing_decompress

    monkeypatch.setitem(sys.modules, "ooz", fake)
    monkeypatch.setattr(oodle, "_ooz", None)
    monkeypatch.setattr(oodle, "find", lambda extra_dirs=None: None)
    monkeypatch.setattr(oodle, "_LIB", None)

    with pytest.raises(ArchiveCorruptError, match="could not decompress"):
        oodle.decompress(b"compressed_data", 50)


def test_no_backend_raises_install_hint(monkeypatch):
    monkeypatch.setitem(sys.modules, "ooz", None)
    monkeypatch.setattr(oodle, "_ooz", None)
    monkeypatch.setattr(oodle, "find", lambda extra_dirs=None: None)
    monkeypatch.setattr(oodle, "_LIB", None)

    assert oodle.backend() is None
    assert oodle.available() is False
    with pytest.raises(ArchiveMissingCodecError) as exc_info:
        oodle.decompress(b"compressed_data", 50)
    assert isinstance(exc_info.value, ArchiveError)
    assert "pyooz" in str(exc_info.value)
    assert "Oodle" in str(exc_info.value)
    assert str(exc_info.value) == oodle.INSTALL_HINT


def test_import_attempt_is_cached(monkeypatch):
    fake = types.ModuleType("ooz")
    fake.decompress = lambda data, uncompressed_size: b"cached"

    monkeypatch.setitem(sys.modules, "ooz", fake)
    monkeypatch.setattr(oodle, "_ooz", None)

    assert oodle.backend() == "pyooz"
    assert oodle._ooz is fake

    # Modifying sys.modules does not trigger a re-import
    monkeypatch.setitem(sys.modules, "ooz", None)
    assert oodle.backend() == "pyooz"

    # Failed import attempt is also cached
    monkeypatch.setattr(oodle, "_ooz", None)
    monkeypatch.setattr(oodle, "find", lambda extra_dirs=None: None)
    monkeypatch.setattr(oodle, "_LIB", None)

    assert oodle.backend() is None
    assert oodle._ooz is False

    # Modifying sys.modules afterwards does not bypass cached failure
    monkeypatch.setitem(sys.modules, "ooz", fake)
    assert oodle.backend() is None


def test_fallback_to_dll_when_pyooz_wrong_length(monkeypatch):
    fake_ooz = types.ModuleType("ooz")
    fake_ooz.decompress = lambda data, uncompressed_size: b"short"

    monkeypatch.setitem(sys.modules, "ooz", fake_ooz)
    monkeypatch.setattr(oodle, "_ooz", None)

    def fake_dll_fn(data, dlen, out, size, *args):
        ctypes.memmove(out, b"from_dll_ok!", 12)
        return 12

    monkeypatch.setattr(oodle, "_load", lambda extra_dirs=None: fake_dll_fn)

    res = oodle.decompress(b"compressed", 12)
    assert res == b"from_dll_ok!"


def test_fallback_to_dll_when_pyooz_raises(monkeypatch):
    fake_ooz = types.ModuleType("ooz")

    def failing_decompress(data, uncompressed_size):
        raise RuntimeError("decompression error in pyooz")

    fake_ooz.decompress = failing_decompress

    monkeypatch.setitem(sys.modules, "ooz", fake_ooz)
    monkeypatch.setattr(oodle, "_ooz", None)

    def fake_dll_fn(data, dlen, out, size, *args):
        ctypes.memmove(out, b"from_dll_ok!", 12)
        return 12

    monkeypatch.setattr(oodle, "_load", lambda extra_dirs=None: fake_dll_fn)

    res = oodle.decompress(b"compressed", 12)
    assert res == b"from_dll_ok!"


def test_dll_backend_when_no_pyooz(monkeypatch):
    monkeypatch.setitem(sys.modules, "ooz", None)
    monkeypatch.setattr(oodle, "_ooz", None)

    def fake_dll_fn(data, dlen, out, size, *args):
        ctypes.memmove(out, b"from_dll_only", 13)
        return 13

    monkeypatch.setattr(oodle, "_load", lambda extra_dirs=None: fake_dll_fn)

    assert oodle.backend() == "dll"
    assert oodle.available() is True
    assert oodle.decompress(b"compressed", 13) == b"from_dll_only"


def test_dll_decompression_failure_raises(monkeypatch):
    monkeypatch.setitem(sys.modules, "ooz", None)
    monkeypatch.setattr(oodle, "_ooz", None)

    def fake_dll_fn(data, dlen, out, size, *args):
        return 0  # wrong length

    monkeypatch.setattr(oodle, "_load", lambda extra_dirs=None: fake_dll_fn)

    with pytest.raises(ArchiveCorruptError, match="could not decompress"):
        oodle.decompress(b"compressed", 13)


def test_find_with_localie_oodle_env(tmp_path: Path, monkeypatch):
    dll_path = tmp_path / "oo2core_9_win64.dll"
    dll_path.write_bytes(b"MZfake")
    monkeypatch.setenv("LOCALIE_OODLE", str(dll_path))

    assert oodle.find() == dll_path


def test_uepak_why_returns_install_hint(monkeypatch):
    monkeypatch.setitem(sys.modules, "ooz", None)
    monkeypatch.setattr(oodle, "_ooz", None)
    monkeypatch.setattr(oodle, "find", lambda extra_dirs=None: None)
    monkeypatch.setattr(oodle, "_LIB", None)

    pak = object.__new__(uepak.UnrealPak)
    pak.game_dir = None
    entry = PakEntry(offset=0, size=10, usize=10, method="Oodle")

    assert pak._why(entry) == oodle.INSTALL_HINT

    # When available via pyooz:
    fake = types.ModuleType("ooz")
    fake.decompress = lambda data, uncompressed_size: b"x" * 10
    monkeypatch.setitem(sys.modules, "ooz", fake)
    monkeypatch.setattr(oodle, "_ooz", None)

    assert pak._why(entry) == ""
