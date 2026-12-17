"""ZIP archives: CryEngine / Kingdom Come ``.pak`` files, ``.pk3``/``.pk4``, ``.zip``.

Rebuilt with the same member order, names, dates and compression method (unchanged members are
streamed through and recompressed the same way).
"""
from __future__ import annotations

import shutil
import zipfile
from pathlib import Path

from .base import Archive, ArchiveError, Member, norm


class ZipArchive(Archive):
    kind = "zip"
    label = "ZIP"
    install = "archive"

    def __init__(self, path, *, _file=None):
        super().__init__(path)
        self._owned_file = _file
        try:
            if _file is not None:
                _file.seek(0)
                self.zf = zipfile.ZipFile(_file)
            else:
                self.zf = zipfile.ZipFile(self.path)
        except (zipfile.BadZipFile, OSError) as exc:
            if self._owned_file is not None:
                self._owned_file.close()
                self._owned_file = None
            raise ArchiveError(f"{self.path.name}: {exc}") from None
        self._by = {norm(i.filename): i for i in self.zf.infolist() if not i.is_dir()}

    def members(self) -> list[Member]:
        out = []
        for name, i in self._by.items():
            enc = bool(i.flag_bits & 0x1)
            ok = not enc and i.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA)
            out.append(Member(name, i.file_size, i.compress_size, ok,
                              "encrypted" if enc else "" if ok else f"compression method {i.compress_type}"))
        return out

    def read(self, name: str) -> bytes:
        info = self._by.get(norm(name))
        if info is None:
            raise ArchiveError(f"{name} is not in {self.path.name}")
        return self.zf.read(info)

    def rebuild(self, out_path, replace: dict[str, bytes]) -> dict:
        replace = {norm(k): v for k, v in replace.items()}
        missing = [k for k in replace if k not in self._by]
        if missing:
            raise ArchiveError(f"not in {self.path.name}: {', '.join(missing[:3])}")
        out_path = Path(out_path)
        with zipfile.ZipFile(out_path, "w", allowZip64=True) as out:
            for info in self.zf.infolist():
                name = norm(info.filename)
                if name in replace:
                    new = zipfile.ZipInfo(info.filename, date_time=info.date_time)
                    new.compress_type = info.compress_type if info.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) else zipfile.ZIP_DEFLATED
                    new.external_attr, new.create_system, new.comment = info.external_attr, info.create_system, info.comment
                    out.writestr(new, replace[name], compresslevel=9 if new.compress_type == zipfile.ZIP_DEFLATED else None)
                else:
                    self._copy_raw(info, out)
            out.comment = self.zf.comment
        return {"members": len(self._by), "replaced": len(replace)}

    def _copy_raw(self, info: zipfile.ZipInfo, out: zipfile.ZipFile) -> None:
        """Copy an unchanged member (same name, date and compression method)."""
        if info.flag_bits & 0x1 or info.is_dir():
            if info.is_dir():
                out.writestr(info, b"")
                return
            raise ArchiveError(f"{info.filename} is encrypted")
        with self.zf.open(info) as src:
            new = zipfile.ZipInfo(info.filename, date_time=info.date_time)
            new.compress_type = info.compress_type
            new.external_attr, new.create_system, new.comment = info.external_attr, info.create_system, info.comment
            with out.open(new, "w", force_zip64=info.file_size > 0xFFFFFFFF) as dst:
                shutil.copyfileobj(src, dst, 1 << 20)

    def close(self) -> None:
        self.zf.close()
        if self._owned_file is not None:
            self._owned_file.close()
            self._owned_file = None
