"""Unreal Engine 5 containers (``.utoc`` + ``.ucas``), read and patch-pack."""
from __future__ import annotations

import json
import re
import shutil
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path

from .. import paths
from . import oodle, ueaes
from .base import Archive, ArchiveError, Member, norm

MAGIC = b"-==--==--==--==-"
PACKAGE = 1               # chunk kind: export bundle data (UE 5.0+)
_ENCRYPTED, _INDEXED = 2, 8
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
        d = self.path.read_bytes()
        if d[:16] != MAGIC or len(d) < 144:
            raise ArchiveError(f"{self.path.name}: not an Unreal container index")
        (self.version, header, count, blocks, block_entry, methods, method_len, self.block_size, dir_size,
         self.partitions) = struct.unpack_from("<B3xIIIIIIIII", d, 16)
        flags = d[80]
        seeds, self.partition_size, no_hash = struct.unpack_from("<IQI", d, 84)
        if self.version < 4:
            raise ArchiveError(f"{self.path.name}: Unreal Engine 4 containers are not supported")
        self.encrypted = bool(flags & _ENCRYPTED)
        if block_entry != 12 or not self.block_size:
            raise ArchiveError(f"{self.path.name}: unknown container layout")
        pos = header
        self.chunk_ids = [d[pos + 12 * i:pos + 12 * i + 12] for i in range(count)]
        self.kinds = [cid[11] for cid in self.chunk_ids]
        pos += 12 * count
        self.places = []
        for i in range(count):
            raw = d[pos + 10 * i:pos + 10 * i + 10]
            self.places.append((int.from_bytes(raw[:5], "big"), int.from_bytes(raw[5:], "big")))
        pos += 10 * count + 4 * seeds + 4 * no_hash
        self._blocks = d[pos:pos + 12 * blocks]
        pos += 12 * blocks
        self.methods = [d[pos + i * method_len:pos + (i + 1) * method_len].split(b"\0")[0].decode("ascii", "replace")
                        for i in range(methods)]
        pos += methods * method_len
        self.mount = ""
        self.names: dict[int, str] = {}
        self.paths: dict[int, str] = {}
        if self.encrypted:
            if flags & _INDEXED and dir_size >= 16:
                first_block = d[pos:pos + 16]
                if self.key is None and self.game_dir is not None:
                    self.key = ueaes.find_key(self.game_dir, first_block)
                if not self.key or not ueaes.key_fits(self.key, first_block):
                    raise ArchiveError(f"{self.path.name}: the container is encrypted")
                dir_pad = (dir_size + 15) & ~15
                dir_bytes = ueaes.decrypt(d[pos:pos + dir_pad], self.key)[:dir_size]
                self.mount, self.names, self.paths = self._directory_full(dir_bytes)
            else:
                if not self.key:
                    raise ArchiveError(f"{self.path.name}: the container is encrypted")
        else:
            if flags & _INDEXED and dir_size:
                self.mount, self.names, self.paths = self._directory_full(d[pos:pos + dir_size])
        self.path_to_chunk = {norm(p): chunk for chunk, p in self.paths.items()}
        self._lower_path_to_chunk = {k.lower(): v for k, v in self.path_to_chunk.items()}
        self._files: dict[int, object] = {}

    @staticmethod
    def _directory_full(d: bytes) -> tuple[str, dict[int, str], dict[int, str]]:
        """``(mount_point, chunk -> file name, chunk -> full relative path)`` from the directory index."""
        try:
            (n,) = struct.unpack_from("<i", d, 0)
            pos = 4
            if n > 0:
                mount = d[pos:pos + n - 1].decode("utf-8", "replace")
                pos += n
            elif n < 0:
                mount = d[pos:pos - 2 * n - 2].decode("utf-16-le", "replace")
                pos -= 2 * n
            else:
                mount = ""
            (num_dirs,) = struct.unpack_from("<I", d, pos)
            pos += 4
            dirs = [struct.unpack_from("<IIII", d, pos + 16 * i) for i in range(num_dirs)]
            pos += 16 * num_dirs
            (num_files,) = struct.unpack_from("<I", d, pos)
            pos += 4
            files = [struct.unpack_from("<III", d, pos + 12 * i) for i in range(num_files)]
            pos += 12 * num_files
            (count,) = struct.unpack_from("<I", d, pos)
            pos += 4
            strings = []
            for _ in range(count):
                (sn,) = struct.unpack_from("<i", d, pos)
                pos += 4
                if sn > 0:
                    strings.append(d[pos:pos + sn - 1].decode("utf-8", "replace"))
                    pos += sn
                elif sn < 0:
                    strings.append(d[pos:pos - 2 * sn - 2].decode("utf-16-le", "replace"))
                    pos -= 2 * sn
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
        except (struct.error, IndexError):
            return "", {}, {}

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
        return _TOC_VERSIONS.get(self.version, "PerfectHashWithOverflow")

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
            self._files[partition] = open(name, "rb")
        return self._files[partition]

    def _block(self, n: int) -> bytes:
        raw = self._blocks[12 * n:12 * n + 12]
        offset = int.from_bytes(raw[:5], "little")
        stored = int.from_bytes(raw[5:8], "little")
        size = int.from_bytes(raw[8:11], "little")
        method = raw[11]
        partition = offset // self.partition_size if self.partition_size else 0
        f = self._file(partition)
        f.seek(offset % self.partition_size if self.partition_size else offset)
        if self.encrypted:
            read_len = (stored + 15) & ~15
            data = ueaes.decrypt(f.read(read_len), self.key)[:stored]
        else:
            data = f.read(stored)
        if method == 0:
            return data[:size]
        name = self.methods[method - 1].lower() if method <= len(self.methods) else ""
        if name == "oodle":
            return oodle.decompress(data, size, [self.game_dir] if self.game_dir else None)
        if name == "zlib":
            return zlib.decompress(data)
        raise ArchiveError(f"{self.path.name}: {name or 'unknown'} compression is not supported")

    def read(self, chunk: int, limit: int | None = None) -> bytes:
        """A chunk's bytes; with ``limit`` only its beginning (whole blocks are read, so a little more comes back)."""
        offset, length = self.places[chunk]
        if limit is not None:
            length = min(length, limit)
        first, last = offset // self.block_size, (offset + max(length, 1) - 1) // self.block_size
        data = b"".join(self._block(n) for n in range(first, last + 1))
        start = offset % self.block_size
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

    def members(self) -> list[Member]:
        return [
            Member(path, self.io.places[chunk][1], self.io.places[chunk][1], True, "")
            for chunk, path in self.io.paths.items()
        ]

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

        out_utoc.parent.mkdir(parents=True, exist_ok=True)
        stage_utoc = out_utoc.with_name(out_utoc.name + ".localie-tmp")
        stage_ucas = out_ucas.with_name(out_ucas.name + ".localie-tmp")
        shutil.copy2(tmp_utoc, stage_utoc)
        shutil.copy2(tmp_ucas, stage_ucas)
        try:
            stage_ucas.replace(out_ucas)
            stage_utoc.replace(out_utoc)
        except PermissionError:
            stage_ucas.unlink(missing_ok=True)
            stage_utoc.unlink(missing_ok=True)
            raise
    return {"path": str(out_utoc), "chunks": len(chunks), "mount": manifest["mount_point"]}
