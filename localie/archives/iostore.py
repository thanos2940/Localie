"""Unreal Engine 5 containers (``.utoc`` + ``.ucas``), read and patch-pack."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path

from .. import paths
from ..core.atomic import reject_symlink, staged_file
from . import base as _base
from . import oodle, ueaes
from .base import (LZ4_INSTALL_HINT, ZSTD_INSTALL_HINT, Archive, ArchiveCorruptError, ArchiveError,
                   ArchiveMissingCompanionError, ArchiveUnsupportedVersionError, BoundedReader, Member,
                   bounded_expected_size, has_lz4, has_zstd, inflate, norm)

MAGIC = b"-==--==--==--==-"
PACKAGE = 1               # chunk kind: export bundle data (UE 5.0+)
_ENCRYPTED, _SIGNED, _INDEXED = 2, 4, 8
_TOC_VERSIONS = {
    2: "DirectoryIndex",
    3: "PartitionSize",
    4: "PerfectHash",
    5: "PerfectHashWithOverflow",
    6: "OnDemandMetaData",
    7: "RemovedOnDemandMetaData",
    8: "ReplaceIoChunkHashWithIoHash",
}


class IoStore:
    def __init__(self, utoc: str | Path, game_dir: str | Path | None = None, key: bytes | None = None):
        self.path = Path(utoc)
        self.game_dir = Path(game_dir) if game_dir else None
        self.key = key or ueaes.known_key(self.game_dir, self.path)
        try:
            d = self.path.read_bytes()
        except OSError as exc:
            raise ArchiveCorruptError(f"{self.path.name}: cannot read container index ({exc})") from None
        if len(d) < 144 or d[:16] != MAGIC:
            raise ArchiveCorruptError(f"{self.path.name}: not an Unreal container index")
        r = BoundedReader(d, name=self.path.name)
        (self.version, header, count, blocks, block_entry, methods, method_len, self.block_size, dir_size,
         self.partitions) = r.unpack_at(16, "<B3xIIIIIIIII", "TOC header")
        flags = d[80]
        seeds, self.partition_size, no_hash = r.unpack_at(84, "<IQI", "TOC partition header")
        if self.version < 4:
            raise ArchiveUnsupportedVersionError(
                f"{self.path.name}: Unreal Engine 4 containers are not supported"
            )
        if self.version not in _TOC_VERSIONS:
            raise ArchiveUnsupportedVersionError(
                f"{self.path.name}: unsupported IoStore TOC version {self.version}"
            )
        self.encrypted = bool(flags & _ENCRYPTED)
        self.signed = bool(flags & _SIGNED)
        if block_entry != 12 or not self.block_size:
            raise ArchiveCorruptError(f"{self.path.name}: unknown container layout")
        r.seek(header)
        chunk_raw = r.read_exact(12 * count, "chunk IDs")
        self.chunk_ids = [chunk_raw[12 * i:12 * i + 12] for i in range(count)]
        self.kinds = [cid[11] for cid in self.chunk_ids]
        places_raw = r.read_exact(10 * count, "chunk offset/lengths")
        self.places = [
            (int.from_bytes(places_raw[10 * i:10 * i + 5], "big"),
             int.from_bytes(places_raw[10 * i + 5:10 * i + 10], "big"))
            for i in range(count)
        ]
        r.skip(4 * seeds + 4 * no_hash, "perfect hash tables")
        self._blocks = r.read_exact(12 * blocks, "compression blocks")
        self._num_blocks = blocks
        if methods > 0 and method_len == 0:
            raise ArchiveCorruptError(f"{self.path.name}: invalid compression method length")
        methods_raw = r.read_exact(methods * method_len, "compression methods")
        self.methods = [
            methods_raw[i * method_len:(i + 1) * method_len].split(b"\0")[0].decode("ascii", "replace")
            for i in range(methods)
        ]
        if self.signed:
            (hash_size,) = r.unpack("<i", "TOC signature hash size")
            if hash_size < 0:
                raise ArchiveCorruptError(f"{self.path.name}: negative TOC signature hash size ({hash_size})")
            r.skip(2 * hash_size + 20 * blocks, "TOC signatures")
        self.mount = ""
        self.names: dict[int, str] = {}
        self.paths: dict[int, str] = {}
        if self.encrypted:
            if flags & _INDEXED and dir_size:
                pos = r.tell()
                first_block = r.read_at(pos, 16, "encrypted directory header")
                if self.key is None and self.game_dir is not None:
                    self.key = ueaes.find_key(self.game_dir, first_block)
                if not self.key or not ueaes.key_fits(self.key, first_block):
                    raise ArchiveError(f"{self.path.name}: the container is encrypted")
                dir_pad = (dir_size + 15) & ~15
                enc_dir = r.read_at(pos, dir_pad, "encrypted directory index")
                dir_bytes = ueaes.decrypt(enc_dir, self.key)[:dir_size]
                self.mount, self.names, self.paths = self._directory_full(dir_bytes)
            else:
                if not self.key:
                    raise ArchiveError(f"{self.path.name}: the container is encrypted")
        else:
            if flags & _INDEXED and dir_size:
                dir_bytes = r.read_exact(dir_size, "directory index")
                self.mount, self.names, self.paths = self._directory_full(dir_bytes)
        for chunk in self.paths:
            if chunk < 0 or chunk >= len(self.places):
                raise ArchiveCorruptError(
                    f"{self.path.name}: directory references out-of-bounds chunk {chunk}"
                )
        self.path_to_chunk = {norm(p): chunk for chunk, p in self.paths.items()}
        self._lower_path_to_chunk = {k.lower(): v for k, v in self.path_to_chunk.items()}
        self._files: dict[int, object] = {}

    @staticmethod
    def _directory_full(d: bytes) -> tuple[str, dict[int, str], dict[int, str]]:
        """``(mount_point, chunk -> file name, chunk -> full relative path)`` from the directory index."""
        r = BoundedReader(d, name="IoStore directory index")
        (n,) = r.unpack("<i", "mount point length")
        if n > 0:
            mount = r.read_exact(n, "mount point")[:-1].decode("utf-8", "replace")
        elif n < 0:
            mount = r.read_exact(-2 * n, "mount point")[:-2].decode("utf-16-le", "replace")
        else:
            mount = ""
        (num_dirs,) = r.unpack("<I", "directory count")
        dirs_raw = r.read_exact(16 * num_dirs, "directory entries")
        dirs = [struct.unpack_from("<IIII", dirs_raw, 16 * i) for i in range(num_dirs)]
        (num_files,) = r.unpack("<I", "file count")
        files_raw = r.read_exact(12 * num_files, "file entries")
        files = [struct.unpack_from("<III", files_raw, 12 * i) for i in range(num_files)]
        (count,) = r.unpack("<I", "string count")
        strings = []
        for _ in range(count):
            (sn,) = r.unpack("<i", "string length")
            if sn > 0:
                strings.append(r.read_exact(sn, "string")[:-1].decode("utf-8", "replace"))
            elif sn < 0:
                strings.append(r.read_exact(-2 * sn, "string")[:-2].decode("utf-16-le", "replace"))
            else:
                strings.append("")
        names: dict[int, str] = {}
        paths: dict[int, str] = {}
        none = 0xFFFFFFFF
        seen_dirs: set[int] = set()

        def walk(dir_idx: int, prefix: str) -> None:
            while dir_idx != none and dir_idx < num_dirs and dir_idx not in seen_dirs:
                seen_dirs.add(dir_idx)
                name_idx, first_child, next_sib, first_file = dirs[dir_idx]
                dname = strings[name_idx].strip("/") if name_idx != none and name_idx < len(strings) else ""
                full_dir = f"{prefix}/{dname}" if prefix and dname else (dname or prefix)
                fidx = first_file
                seen_files: set[int] = set()
                while fidx != none and fidx < num_files and fidx not in seen_files:
                    seen_files.add(fidx)
                    fn_idx, next_file, chunk = files[fidx]
                    if fn_idx < len(strings):
                        fname = strings[fn_idx]
                        names[chunk] = fname
                        paths[chunk] = f"{full_dir}/{fname}" if full_dir else fname
                    fidx = next_file
                if first_child != none:
                    walk(first_child, full_dir)
                dir_idx = next_sib

        if num_dirs:
            walk(0, "")
        for fn_idx, _, chunk in files:
            if chunk not in names and fn_idx < len(strings):
                fname = strings[fn_idx]
                names[chunk] = fname
                paths[chunk] = fname
        return mount, names, paths

    @staticmethod
    def _directory(d: bytes) -> dict[int, str]:
        """Chunk number -> file name (without folders), from the container's directory index."""
        return IoStore._directory_full(d)[1]

    def chunk_id_hex(self, member_path: str) -> str:
        """24-character hex ChunkId for a member path inside this container."""
        key = norm(member_path)
        chunk = self.path_to_chunk.get(key)
        if chunk is None:
            chunk = self._lower_path_to_chunk.get(key.lower())
        if chunk is None:
            raise ArchiveError(f"{member_path} is not in {self.path.name}")
        return self.chunk_ids[chunk].hex()

    def toc_version_name(self) -> str:
        if self.version not in _TOC_VERSIONS:
            raise ArchiveUnsupportedVersionError(
                f"{self.path.name}: unsupported IoStore TOC version {self.version}"
            )
        return _TOC_VERSIONS[self.version]

    def close(self) -> None:
        for f in self._files.values():
            f.close()
        self._files.clear()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def packages(self) -> list[int]:
        """Chunk numbers of the package data, smallest first."""
        return sorted((i for i, k in enumerate(self.kinds) if k == PACKAGE), key=lambda i: self.places[i][1])

    def _file(self, partition: int):
        if partition not in self._files:
            name = self.path.with_suffix(".ucas") if partition == 0 else \
                self.path.with_name(f"{self.path.stem}_s{partition}.ucas")
            try:
                self._files[partition] = open(name, "rb")
            except FileNotFoundError:
                raise ArchiveMissingCompanionError(
                    f"{self.path.name}: missing companion file {name.name}"
                ) from None
            except OSError as exc:
                raise ArchiveCorruptError(
                    f"{self.path.name}: cannot open {name.name} ({exc})"
                ) from None
        return self._files[partition]

    def _block(self, n: int) -> bytes:
        if n < 0 or n >= self._num_blocks:
            raise ArchiveCorruptError(f"{self.path.name}: compression block {n} is out of bounds")
        raw = self._blocks[12 * n:12 * n + 12]
        offset = int.from_bytes(raw[:5], "little")
        stored = int.from_bytes(raw[5:8], "little")
        size = int.from_bytes(raw[8:11], "little")
        method = raw[11]
        partition = offset // self.partition_size if self.partition_size else 0
        f = self._file(partition)
        br = BoundedReader(f, name=f"{self.path.stem}.ucas")
        part_off = offset % self.partition_size if self.partition_size else offset
        if self.encrypted:
            read_len = (stored + 15) & ~15
            enc_data = br.read_at(part_off, read_len, f"encrypted block {n}")
            data = ueaes.decrypt(enc_data, self.key)[:stored]
        else:
            data = br.read_at(part_off, stored, f"block {n}")
        limit = _base.DEFAULT_MAX_DECOMPRESSED_BYTES
        bounded_expected_size(size, limit, f"{self.path.name}: block {n}")
        if method == 0:
            if len(data) < size:
                raise ArchiveCorruptError(f"{self.path.name}: truncated uncompressed block {n}")
            return data[:size]
        name = self.methods[method - 1].lower() if 0 < method <= len(self.methods) else ""
        if name == "oodle":
            return oodle.decompress(data, size)
        if name == "zlib":
            out = inflate(data, max_size=limit)
            if len(out) != size:
                raise ArchiveCorruptError(
                    f"{self.path.name}: zlib block {n} decompressed to {len(out)} bytes (expected {size})"
                )
            return out
        raise ArchiveError(f"{self.path.name}: {name or 'unknown'} compression is not supported")

    def read(self, chunk: int, limit: int | None = None) -> bytes:
        """A chunk's bytes; with ``limit`` only its beginning (whole blocks are read, so a little more comes back)."""
        if chunk < 0 or chunk >= len(self.places):
            raise ArchiveCorruptError(f"{self.path.name}: chunk index {chunk} is out of bounds")
        offset, length = self.places[chunk]
        if limit is not None:
            length = min(length, limit)
        if length == 0:
            return b""
        bounded_expected_size(length, _base.DEFAULT_MAX_DECOMPRESSED_BYTES, f"{self.path.name}: chunk {chunk}")
        first, last = offset // self.block_size, (offset + length - 1) // self.block_size
        data = b"".join(self._block(n) for n in range(first, last + 1))
        start = offset % self.block_size
        if start + length > len(data):
            raise ArchiveCorruptError(f"{self.path.name}: truncated chunk {chunk}")
        return data[start:start + length]


class IoStoreArchive(Archive):
    kind = "ue_iostore"
    label = "Unreal IoStore (.utoc)"
    install = "patch-iostore"

    def __init__(self, path: str | Path, game_dir: str | Path | None = None, key: bytes | None = None):
        super().__init__(path)
        self.io = IoStore(path, game_dir=game_dir, key=key)

    @property
    def mount(self) -> str:
        return self.io.mount

    @property
    def toc_version(self) -> str:
        return self.io.toc_version_name()

    def chunk_id_hex(self, member: str) -> str:
        return self.io.chunk_id_hex(member)

    def _method_why_table(self) -> list[str]:
        oodle_ok = oodle.available()
        lz4_ok = has_lz4()
        zstd_ok = has_zstd()
        table = [""]
        for raw_name in self.io.methods:
            name = raw_name.lower()
            if name == "zlib":
                table.append("")
            elif name == "oodle":
                table.append("" if oodle_ok else oodle.INSTALL_HINT)
            elif name == "lz4":
                table.append(LZ4_INSTALL_HINT if not lz4_ok else "lz4 compression is not supported")
            elif name in ("zstd", "zstandard"):
                table.append(ZSTD_INSTALL_HINT if not zstd_ok else f"{name} compression is not supported")
            else:
                table.append(f"{name or 'unknown'} compression is not supported")
        return table

    def _chunk_why(self, chunk: int, method_why: list[str]) -> str:
        offset, length = self.io.places[chunk]
        if length == 0:
            return ""
        first = offset // self.io.block_size
        last = (offset + length - 1) // self.io.block_size
        if last >= self.io._num_blocks:
            return "corrupt container block table"
        blocks = self.io._blocks
        for n in range(first, last + 1):
            m = blocks[12 * n + 11]
            if m == 0:
                continue
            if m >= len(method_why):
                return "unknown compression is not supported"
            if method_why[m]:
                return method_why[m]
        return ""

    def members(self) -> list[Member]:
        method_why = self._method_why_table()
        out = []
        for chunk, path in self.io.paths.items():
            length = self.io.places[chunk][1]
            why = self._chunk_why(chunk, method_why)
            out.append(Member(path, length, length, not why, why))
        return out

    def read(self, name: str) -> bytes:
        key = norm(name)
        chunk = self.io.path_to_chunk.get(key)
        if chunk is None:
            chunk = self.io._lower_path_to_chunk.get(key.lower())
        if chunk is None:
            raise ArchiveError(f"{name} is not in {self.path.name}")
        return self.io.read(chunk)

    def close(self) -> None:
        self.io.close()


def _run_retoc(retoc: str, args: list[str]) -> str:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run([retoc, *args], capture_output=True, text=True, creationflags=flags)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
        raise ArchiveError(f"retoc {args[0]} failed: {detail[:300]}")
    return proc.stdout


class IoStoreRollbackError(RuntimeError):
    """Rolling back a partially replaced IoStore ``.ucas`` failed; the previous snapshot is preserved."""

    def __init__(
        self,
        message: str,
        *,
        original_error: OSError,
        rollback_error: OSError,
        prev_path: Path | None = None,
    ):
        super().__init__(message)
        self.original_error = original_error
        self.rollback_error = rollback_error
        self.prev_path = prev_path


def _snapshot_exclusive(src: Path) -> Path:
    """Create an exclusive sibling snapshot of ``src`` via hard link with exclusive copy fallback."""
    for _ in range(32):
        candidate = src.with_name(f".{src.name}.{secrets.token_hex(6)}.prev")
        try:
            os.link(src, candidate)
            return candidate
        except FileExistsError:
            continue
        except OSError:
            break
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=src.parent,
            prefix=f".{src.name}.",
            suffix=".prev",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            with open(src, "rb") as sf:
                shutil.copyfileobj(sf, tf, 1 << 20)
            tf.flush()
            try:
                os.fsync(tf.fileno())
            except OSError:
                pass
        try:
            shutil.copystat(src, tmp_path)
        except OSError:
            pass
        return tmp_path
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def replace_iostore_pair(
    stage_ucas: str | Path,
    stage_utoc: str | Path,
    out_ucas: str | Path,
    out_utoc: str | Path,
) -> None:
    """Replace an IoStore ``.ucas``/``.utoc`` pair transactionally with rollback on ``.utoc`` failure.

    Snapshots any existing ``out_ucas`` to an exclusive sibling ``.prev`` file (hard link with
    exclusive copy fallback) before replacing ``out_ucas`` and then ``out_utoc``. If replacing
    ``out_utoc`` raises ``PermissionError`` or another ``OSError``, restores ``out_ucas`` from the
    snapshot (or unlinks ``out_ucas`` if no prior file existed), removes temporary files, and raises
    ``GameLocked`` (or ``IoStoreRollbackError`` if rollback itself fails, preserving the snapshot).
    """
    from ..core.gamefiles import GameLocked
    stage_ucas = Path(stage_ucas)
    stage_utoc = Path(stage_utoc)
    out_ucas = reject_symlink(out_ucas)
    out_utoc = reject_symlink(out_utoc)
    out_ucas.parent.mkdir(parents=True, exist_ok=True)
    out_utoc.parent.mkdir(parents=True, exist_ok=True)
    prev_ucas: Path | None = None

    def _cleanup_temps(*, keep_prev: bool = False) -> None:
        if not keep_prev and prev_ucas is not None:
            prev_ucas.unlink(missing_ok=True)
        stage_ucas.unlink(missing_ok=True)
        stage_utoc.unlink(missing_ok=True)

    had_prev = False
    if out_ucas.is_file():
        try:
            prev_ucas = _snapshot_exclusive(out_ucas)
            had_prev = True
        except PermissionError:
            _cleanup_temps()
            raise GameLocked(f"{out_ucas.name} is in use — is the game running?") from None
        except BaseException:
            _cleanup_temps()
            raise

    try:
        os.replace(stage_ucas, out_ucas)
    except PermissionError:
        _cleanup_temps()
        raise GameLocked(f"{out_ucas.name} is in use — is the game running?") from None
    except BaseException:
        _cleanup_temps()
        raise

    def _rollback_ucas() -> OSError | None:
        rb_err: OSError | None = None
        try:
            if had_prev and prev_ucas is not None and prev_ucas.is_file():
                try:
                    os.replace(prev_ucas, out_ucas)
                except PermissionError:
                    raise
                except OSError:
                    reject_symlink(out_ucas)
                    shutil.copy2(prev_ucas, out_ucas)
                    prev_ucas.unlink(missing_ok=True)
            else:
                out_ucas.unlink(missing_ok=True)
        except OSError as rb_exc:
            rb_err = rb_exc
        finally:
            _cleanup_temps(keep_prev=rb_err is not None and had_prev)
        return rb_err

    try:
        os.replace(stage_utoc, out_utoc)
    except OSError as exc:
        rb_err = _rollback_ucas()
        if rb_err is not None:
            if had_prev and prev_ucas is not None:
                msg = (
                    f"failed to replace {out_utoc.name} ({exc}) and failed to roll back {out_ucas.name} "
                    f"({rb_err}); previous snapshot preserved at {prev_ucas.name}"
                )
            else:
                msg = (
                    f"failed to replace {out_utoc.name} ({exc}) and failed to remove partial {out_ucas.name} "
                    f"({rb_err})"
                )
            raise IoStoreRollbackError(
                msg,
                original_error=exc,
                rollback_error=rb_err,
                prev_path=prev_ucas if had_prev else None,
            ) from exc
        if isinstance(exc, PermissionError):
            msg = f"{out_utoc.name} is in use — is the game running?"
        else:
            msg = f"{out_utoc.name} could not be replaced ({exc}) — is the game running?"
        raise GameLocked(msg) from None
    except BaseException:
        _rollback_ucas()
        raise

    if prev_ucas is not None:
        prev_ucas.unlink(missing_ok=True)


def write_patch_iostore(
    out_utoc: str | Path,
    chunks: dict[str, tuple[str, bytes]],
    mount: str = "../../../",
    toc_version: str = "PerfectHashWithOverflow",
    game_dir: str | Path | None = None,
) -> dict:
    """Build a UE5 IoStore patch container (``.utoc`` + ``.ucas``) using ``retoc.exe``.

    ``chunks`` maps 24-hex-char ChunkId -> ``(member_path, raw_package_bytes)``.
    """
    retoc = paths.retoc_exe()
    if not retoc:
        raise ArchiveError("retoc.exe is not installed")
    if not chunks:
        raise ArchiveError("no chunks to pack into IoStore container")
    out_utoc = Path(out_utoc)
    out_ucas = out_utoc.with_suffix(".ucas")
    prefix = (mount.rstrip("/") + "/") if mount else ""
    manifest = {
        "chunk_paths": {cid.lower(): f"{prefix}{norm(member)}" for cid, (member, _) in chunks.items()},
        "version": toc_version or "PerfectHashWithOverflow",
        "mount_point": mount or "../../../",
    }
    with tempfile.TemporaryDirectory(prefix="localie-iostore-") as td:
        td_path = Path(td)
        staging = td_path / "staging"
        chunks_dir = staging / "chunks"
        out_dir = td_path / "out"
        chunks_dir.mkdir(parents=True)
        out_dir.mkdir(parents=True)
        (staging / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        for cid, (_, data) in chunks.items():
            (chunks_dir / cid.lower()).write_bytes(data)

        tmp_utoc = out_dir / out_utoc.name
        tmp_ucas = tmp_utoc.with_suffix(".ucas")
        # Pass 1: discover exact FIoContainerId derived from output container stem.
        _run_retoc(retoc, ["pack-raw", str(staging), str(tmp_utoc)])
        info_out = _run_retoc(retoc, ["info", str(tmp_utoc)])
        match = re.search(r"FIoContainerId\(([0-9a-fA-F]{16})\)", info_out)
        if not match:
            raise ArchiveError(f"retoc info did not report FIoContainerId: {info_out[:200]}")
        cid_int = int(match.group(1), 16)

        # Build UE5 ContainerHeader chunk (version 3 = NoExportInfo) so the game registers these packages.
        pkg_ids = [struct.unpack_from("<Q", bytes.fromhex(cid), 0)[0] for cid in chunks]
        hdr = (
            struct.pack("<IIQI", 0x496F436E, 3, cid_int, len(pkg_ids))
            + b"".join(struct.pack("<Q", pid) for pid in pkg_ids)
            + struct.pack("<I", 16 * len(pkg_ids))
            + b"\x00" * (16 * len(pkg_ids) + 20)
        )
        hdr_name = struct.pack("<Q", cid_int).hex() + "00000006"
        (chunks_dir / hdr_name).write_bytes(hdr)

        # Pass 2: pack container with ContainerHeader and verify integrity.
        _run_retoc(retoc, ["pack-raw", str(staging), str(tmp_utoc)])
        _run_retoc(retoc, ["verify", str(tmp_utoc)])
        with IoStoreArchive(tmp_utoc, game_dir=game_dir) as check:
            for _, (member, expected_data) in chunks.items():
                if check.read(member) != expected_data:
                    raise ArchiveError("the IoStore patch container did not verify")

        with staged_file(out_utoc) as stage_utoc, staged_file(out_ucas) as stage_ucas:
            with open(tmp_utoc, "rb") as sf, open(stage_utoc, "wb") as df:
                shutil.copyfileobj(sf, df, 1 << 20)
                df.flush()
                try:
                    os.fsync(df.fileno())
                except OSError:
                    pass
            with open(tmp_ucas, "rb") as sf, open(stage_ucas, "wb") as df:
                shutil.copyfileobj(sf, df, 1 << 20)
                df.flush()
                try:
                    os.fsync(df.fileno())
                except OSError:
                    pass
            replace_iostore_pair(stage_ucas, stage_utoc, out_ucas, out_utoc)
    return {"path": str(out_utoc), "chunks": len(chunks), "mount": manifest["mount_point"]}
