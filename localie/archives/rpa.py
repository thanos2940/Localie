"""Ren'Py archives (``game/*.rpa``, RPA-2.0 / 3.0 / 3.2), read-only: a loose ``game/<file>.rpy``
overrides the copy inside the archive, so translated scripts are installed as loose files.

The index is a zlib-compressed pickle. It is read with an unpickler that only builds plain
containers (dicts, lists, tuples, strings, numbers): an archive can never run code here.
"""
from __future__ import annotations

import io
import pickle

from .base import (Archive, ArchiveCorruptError, ArchiveError, ArchiveUnsupportedVersionError,
                   BoundedReader, Member, inflate, norm)


class _SafeUnpickler(pickle.Unpickler):
    def find_class(self, module, name):
        raise ArchiveError(f"refusing to load {module}.{name} from an archive index")


class RenpyArchive(Archive):
    kind = "rpa"
    label = "Ren'Py archive"
    install = "loose"

    def __init__(self, path, *, _file=None):
        super().__init__(path)
        def _read_index(f):
            try:
                f.seek(0)
                first = f.readline(200)
            except OSError as exc:
                raise ArchiveCorruptError(f"{self.path.name}: cannot read header ({exc})") from None
            parts = first.split()
            if not parts:
                raise ArchiveCorruptError(f"{self.path.name}: not a Ren'Py archive")
            version = parts[0]
            if version not in (b"RPA-2.0", b"RPA-3.0", b"RPA-3.2"):
                if version.startswith(b"RPA-"):
                    raise ArchiveUnsupportedVersionError(
                        f"{self.path.name}: unsupported Ren'Py archive version {version.decode('ascii', 'replace')}"
                    )
                raise ArchiveCorruptError(f"{self.path.name}: not a Ren'Py archive")
            required = {b"RPA-2.0": 2, b"RPA-3.0": 3, b"RPA-3.2": 4}[version]
            if len(parts) < required:
                raise ArchiveCorruptError(f"{self.path.name}: malformed RPA header")
            try:
                offset = int(parts[1], 16)
                key = 0
                if version == b"RPA-3.0":
                    key = int(parts[2], 16)
                elif version == b"RPA-3.2":
                    key = int(parts[3], 16)
            except ValueError:
                raise ArchiveCorruptError(f"{self.path.name}: malformed RPA header") from None
            r = BoundedReader(f, name=self.path.name)
            r.seek(offset)
            raw_index = r.read_rest("index")
            try:
                decompressed = inflate(raw_index)
                index = _SafeUnpickler(io.BytesIO(decompressed)).load()
            except ArchiveError:
                raise
            except Exception as exc:
                raise ArchiveCorruptError(f"{self.path.name}: unreadable index ({exc})") from None
            return index, key

        if _file is not None:
            index, key = _read_index(_file)
        else:
            try:
                f = open(self.path, "rb")
            except OSError as exc:
                raise ArchiveCorruptError(f"{self.path.name}: cannot open archive ({exc})") from None
            with f:
                index, key = _read_index(f)
        if not isinstance(index, dict):
            raise ArchiveCorruptError(f"{self.path.name}: malformed RPA index (expected dict)")
        self.index = {}
        for name, chunks in index.items():
            if not isinstance(name, (str, bytes)):
                raise ArchiveCorruptError(f"{self.path.name}: malformed RPA member name")
            if not isinstance(chunks, (list, tuple)):
                raise ArchiveCorruptError(f"{self.path.name}: malformed RPA chunk list for {name!r}")
            name_str = name.decode("utf-8", "replace") if isinstance(name, bytes) else name
            parsed = []
            for chunk in chunks:
                if not isinstance(chunk, (list, tuple)) or len(chunk) < 2:
                    raise ArchiveCorruptError(f"{self.path.name}: malformed RPA chunk entry")
                raw_off, raw_len = chunk[0], chunk[1]
                if not isinstance(raw_off, int) or isinstance(raw_off, bool) or \
                        not isinstance(raw_len, int) or isinstance(raw_len, bool):
                    raise ArchiveCorruptError(f"{self.path.name}: malformed RPA chunk offset/length")
                off, length = raw_off ^ key, raw_len ^ key
                if off < 0 or length < 0:
                    raise ArchiveCorruptError(f"{self.path.name}: negative RPA chunk offset or length")
                prefix = chunk[2] if len(chunk) > 2 else b""
                if isinstance(prefix, str):
                    prefix = prefix.encode("latin-1")
                elif not isinstance(prefix, bytes):
                    raise ArchiveCorruptError(f"{self.path.name}: malformed RPA chunk prefix")
                parsed.append((off, length, prefix))
            self.index[norm(name_str)] = parsed

    def members(self) -> list[Member]:
        return [Member(n, sum(ln + len(p) for _, ln, p in c), sum(ln for _, ln, _ in c)) for n, c in self.index.items()]

    def read(self, name: str) -> bytes:
        chunks = self.index.get(norm(name))
        if chunks is None:
            raise ArchiveError(f"{name} is not in {self.path.name}")
        out = bytearray()
        with BoundedReader.open(self.path) as r:
            for off, length, prefix in chunks:   # Ren'Py's SubFile: the prefix, then length bytes
                out += prefix + r.read_at(off, length, f"member {name}")
        return bytes(out)
