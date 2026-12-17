"""Ren'Py archives (``game/*.rpa``, RPA-2.0 / 3.0 / 3.2), read-only: a loose ``game/<file>.rpy``
overrides the copy inside the archive, so translated scripts are installed as loose files.

The index is a zlib-compressed pickle. It is read with an unpickler that only builds plain
containers (dicts, lists, tuples, strings, numbers): an archive can never run code here.
"""
from __future__ import annotations

import io
import pickle
import zlib

from .base import Archive, ArchiveError, Member, norm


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
            first = f.readline(200)
            parts = first.split()
            if not parts or parts[0] not in (b"RPA-2.0", b"RPA-3.0", b"RPA-3.2"):
                raise ArchiveError(f"{self.path.name}: not a Ren'Py archive")
            offset = int(parts[1], 16)
            key = 0
            if parts[0] == b"RPA-3.0":
                key = int(parts[2], 16)
            elif parts[0] == b"RPA-3.2":
                key = int(parts[3], 16)
            f.seek(offset)
            try:
                index = _SafeUnpickler(io.BytesIO(zlib.decompress(f.read()))).load()
            except ArchiveError:
                raise
            except Exception as exc:
                raise ArchiveError(f"{self.path.name}: unreadable index ({exc})") from None
            return index, key

        if _file is not None:
            _file.seek(0)
            index, key = _read_index(_file)
        else:
            with open(self.path, "rb") as f:
                index, key = _read_index(f)
        self.index = {}
        for name, chunks in index.items():
            name = name.decode("utf-8", "replace") if isinstance(name, bytes) else str(name)
            parsed = []
            for chunk in chunks:
                off, length = chunk[0] ^ key, chunk[1] ^ key
                prefix = chunk[2] if len(chunk) > 2 else b""
                if isinstance(prefix, str):
                    prefix = prefix.encode("latin-1")
                parsed.append((off, length, prefix))
            self.index[norm(name)] = parsed

    def members(self) -> list[Member]:
        return [Member(n, sum(ln + len(p) for _, ln, p in c), sum(ln for _, ln, _ in c)) for n, c in self.index.items()]

    def read(self, name: str) -> bytes:
        chunks = self.index.get(norm(name))
        if chunks is None:
            raise ArchiveError(f"{name} is not in {self.path.name}")
        out = bytearray()
        with open(self.path, "rb") as f:
            for off, length, prefix in chunks:   # Ren'Py's SubFile: the prefix, then length bytes
                f.seek(off)
                out += prefix + f.read(length)
        return bytes(out)
