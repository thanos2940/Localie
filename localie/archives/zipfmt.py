"""ZIP archives: CryEngine / Kingdom Come ``.pak`` files, ``.pk3``/``.pk4``, ``.zip``.

Rebuilt with the same member order, names, dates and compression method (unchanged members are
streamed through and recompressed the same way).
"""
from __future__ import annotations

import lzma
import os
import shutil
import tempfile
import zipfile
import zlib
from pathlib import Path

from . import base as _base
from .base import Archive, ArchiveCorruptError, ArchiveError, Member, norm

_SUPPORTED_COMPRESS = (
    zipfile.ZIP_STORED,
    zipfile.ZIP_DEFLATED,
    zipfile.ZIP_BZIP2,
    zipfile.ZIP_LZMA,
)


def _clone_info(info: zipfile.ZipInfo, compress_type: int | None = None) -> zipfile.ZipInfo:
    new = zipfile.ZipInfo(info.filename, date_time=info.date_time)
    new.compress_type = info.compress_type if compress_type is None else compress_type
    new.extra = info.extra
    new.internal_attr = info.internal_attr
    new.external_attr = info.external_attr
    new.create_system = info.create_system
    new.create_version = info.create_version
    new.extract_version = info.extract_version
    new.comment = info.comment
    new.flag_bits = (info.flag_bits & ~(0x1 | 0x8)) | (new.flag_bits & 0x800)
    return new


class ZipArchive(Archive):
    kind = "zip"
    label = "ZIP"
    install = "archive"

    def __init__(self, path):
        super().__init__(path)
        try:
            self.zf = zipfile.ZipFile(self.path)
        except (zipfile.BadZipFile, OSError) as exc:
            raise ArchiveError(f"{self.path.name}: {exc}") from None
        self._index()

    def _index(self) -> None:
        files = [i for i in self.zf.infolist() if not i.is_dir()]
        self._by_exact: dict[str, zipfile.ZipInfo] = {i.filename: i for i in files}
        self._by: dict[str, zipfile.ZipInfo] = {}
        for i in files:
            n = norm(i.filename)
            if n not in self._by or i.filename == n or self._by[n].filename != n:
                self._by[n] = i

    def _resolve(self, name: str) -> zipfile.ZipInfo | None:
        n = norm(name)
        return self._by_exact.get(name) or self._by_exact.get(n) or self._by.get(n)

    def members(self) -> list[Member]:
        out = []
        for name, i in self._by.items():
            enc = bool(i.flag_bits & 0x1)
            ok = not enc and i.compress_type in _SUPPORTED_COMPRESS
            out.append(Member(name, i.file_size, i.compress_size, ok,
                              "encrypted" if enc else "" if ok else f"compression method {i.compress_type}"))
        return out

    def read(self, name: str, max_size: int | None = None) -> bytes:
        info = self._resolve(name)
        if info is None:
            raise ArchiveError(f"{name} is not in {self.path.name}")
        limit = _base.DEFAULT_MAX_DECOMPRESSED_BYTES if max_size is None else max_size
        if limit < 0:
            raise ArchiveCorruptError(f"{self.path.name}: {name}: invalid max output size ({limit})")
        try:
            out = bytearray()
            with self.zf.open(info) as fp:
                while True:
                    to_read = min(65536, limit + 1 - len(out))
                    chunk = fp.read(to_read)
                    if not chunk:
                        break
                    out += chunk
                    if len(out) > limit:
                        raise ArchiveCorruptError(
                            f"{self.path.name}: {name} exceeds maximum decompressed size ({limit} bytes)"
                        )
            return bytes(out)
        except ArchiveError:
            raise
        except (zipfile.BadZipFile, zlib.error, lzma.LZMAError, EOFError) as exc:
            raise ArchiveCorruptError(f"{self.path.name}: {name}: {exc}") from None
        except (NotImplementedError, RuntimeError, OSError) as exc:
            raise ArchiveError(f"{self.path.name}: {name}: {exc}") from None

    def rebuild(self, out_path, replace: dict[str, bytes]) -> dict:
        repl_by_id: dict[int, bytes] = {}
        missing: list[str] = []
        for k, v in replace.items():
            target = self._resolve(k)
            if target is None:
                missing.append(norm(k))
            else:
                repl_by_id[id(target)] = v
        if missing:
            raise ArchiveError(f"not in {self.path.name}: {', '.join(missing[:3])}")
        out_path = Path(out_path)
        same_file = False
        try:
            same_file = out_path.resolve() == self.path.resolve()
        except OSError:
            pass
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=out_path.parent, prefix=f".{out_path.name}.", suffix=".tmp", delete=False
        ) as tf:
            tmp_path = Path(tf.name)
        try:
            with zipfile.ZipFile(tmp_path, "w", allowZip64=True) as out:
                for info in self.zf.infolist():
                    if not info.is_dir() and id(info) in repl_by_id:
                        ctype = info.compress_type if info.compress_type in _SUPPORTED_COMPRESS else zipfile.ZIP_DEFLATED
                        new = _clone_info(info, compress_type=ctype)
                        compresslevel = 9 if new.compress_type == zipfile.ZIP_DEFLATED else None
                        out.writestr(new, repl_by_id[id(info)], compresslevel=compresslevel)
                    else:
                        self._copy_raw(info, out)
                out.comment = self.zf.comment
            if same_file:
                self.zf.close()
                os.replace(tmp_path, out_path)
                self.zf = zipfile.ZipFile(self.path)
                self._index()
            else:
                os.replace(tmp_path, out_path)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            if same_file and self.zf.fp is None:
                try:
                    self.zf = zipfile.ZipFile(self.path)
                    self._index()
                except (zipfile.BadZipFile, OSError):
                    pass
            raise
        return {"members": len(self._by), "replaced": len(repl_by_id)}

    def _copy_raw(self, info: zipfile.ZipInfo, out: zipfile.ZipFile) -> None:
        """Copy an unchanged member (same name, date and compression method)."""
        if info.flag_bits & 0x1 or info.is_dir():
            if info.is_dir():
                out.writestr(_clone_info(info), b"")
                return
            raise ArchiveError(f"{info.filename} is encrypted")
        try:
            with self.zf.open(info) as src:
                new = _clone_info(info)
                with out.open(new, "w", force_zip64=info.file_size > 0xFFFFFFFF) as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
        except (zipfile.BadZipFile, zlib.error, lzma.LZMAError, EOFError) as exc:
            raise ArchiveCorruptError(f"{self.path.name}: {info.filename}: {exc}") from None
        except (NotImplementedError, RuntimeError, OSError) as exc:
            raise ArchiveError(f"{self.path.name}: {info.filename}: {exc}") from None

    def close(self) -> None:
        self.zf.close()
