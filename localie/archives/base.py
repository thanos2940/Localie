"""Shared pieces of the archive readers: a member list, reading one member, and (for archives that
can be rebuilt) writing a copy with some members replaced."""
from __future__ import annotations

import gzip
import io
import lzma
import struct
import zlib
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterator


class ArchiveError(Exception):
    """The archive is damaged, encrypted or in a variant this reader does not know."""


class ArchiveCorruptError(ArchiveError):
    """The archive header, index, or member payload is truncated, out of bounds, or corrupt."""


class ArchiveUnsupportedVersionError(ArchiveError):
    """The archive uses a format version or variant this reader does not support."""


class ArchiveMissingCompanionError(ArchiveError):
    """A companion file required by the archive (such as a .ucas container) is missing."""


class ArchiveMissingCodecError(ArchiveError):
    """An optional decompression library required by the archive is not installed."""


ZSTD_INSTALL_HINT = (
    "this archive uses Zstandard compression: install it with "
    "'.venv\\Scripts\\python.exe -m pip install zstandard'"
)
LZ4_INSTALL_HINT = (
    "this archive uses LZ4 compression: install it with "
    "'.venv\\Scripts\\python.exe -m pip install lz4'"
)

DEFAULT_MAX_DECOMPRESSED_BYTES = 256 * 1024 * 1024  # 256 MiB for archive members
DEFAULT_MAX_INDEX_BYTES = 64 * 1024 * 1024          # 64 MiB for archive indexes
_DECOMPRESS_CHUNK_SIZE = 65536


def _resolve_max_size(max_size: int | None, codec: str) -> int:
    limit = DEFAULT_MAX_DECOMPRESSED_BYTES if max_size is None else max_size
    if limit < 0:
        raise ArchiveCorruptError(f"invalid {codec} max output size ({limit})")
    return limit


def bounded_expected_size(
    declared: int,
    limit: int | None = None,
    what: str = "payload",
) -> int:
    """Validate that a declared uncompressed size is non-negative and within ``limit``."""
    cap = DEFAULT_MAX_DECOMPRESSED_BYTES if limit is None else limit
    if declared < 0 or declared > cap:
        raise ArchiveCorruptError(
            f"{what}: declared uncompressed size {declared} exceeds maximum allowed size ({cap} bytes)"
        )
    return declared


class BoundedReader:
    """Bounds-checked binary reader over either a byte buffer or a seekable binary stream.

    Every seek, skip, slice, exact read, and struct unpack validates offsets and byte counts
    and raises ``ArchiveCorruptError`` instead of returning partial bytes or leaking raw
    ``struct.error``, ``IndexError``, ``ValueError``, or ``OSError``.
    """

    def __init__(self, source: bytes | bytearray | memoryview | BinaryIO, name: str = "archive"):
        self.name = name
        if isinstance(source, (bytes, bytearray, memoryview)):
            self._buf: memoryview | None = memoryview(source)
            self._stream: BinaryIO | None = None
            self.size = len(self._buf)
            self._pos = 0
        else:
            self._buf = None
            self._stream = source
            try:
                cur = source.tell()
                source.seek(0, io.SEEK_END)
                self.size = source.tell()
                source.seek(cur, io.SEEK_SET)
            except OSError as exc:
                raise ArchiveCorruptError(f"{self.name}: cannot read archive stream ({exc})") from None
            self._pos = cur

    @classmethod
    @contextmanager
    def open(cls, path: str | Path, name: str | None = None) -> Iterator[BoundedReader]:
        p = Path(path)
        label = name or p.name
        try:
            f = open(p, "rb")
        except OSError as exc:
            raise ArchiveCorruptError(f"{label}: cannot open archive ({exc})") from None
        with f:
            yield cls(f, name=label)

    def tell(self) -> int:
        return self._pos

    def remaining(self) -> int:
        return self.size - self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            target = offset
        elif whence == io.SEEK_CUR:
            target = self._pos + offset
        elif whence == io.SEEK_END:
            target = self.size + offset
        else:
            raise ArchiveCorruptError(f"{self.name}: invalid seek whence {whence}")
        if target < 0 or target > self.size:
            raise ArchiveCorruptError(
                f"{self.name}: offset {target} is out of bounds (size {self.size})"
            )
        if self._stream is not None:
            try:
                self._stream.seek(target, io.SEEK_SET)
            except OSError as exc:
                raise ArchiveCorruptError(f"{self.name}: seek failed ({exc})") from None
        self._pos = target
        return target

    def skip(self, n: int, what: str = "data") -> None:
        if n < 0 or self._pos + n > self.size:
            raise ArchiveCorruptError(
                f"{self.name}: truncated while skipping {what} ({n} bytes at {self._pos}, size {self.size})"
            )
        self.seek(self._pos + n, io.SEEK_SET)

    def read_exact(self, n: int, what: str = "data") -> bytes:
        if n < 0:
            raise ArchiveCorruptError(f"{self.name}: negative {what} length ({n})")
        if self._pos + n > self.size:
            raise ArchiveCorruptError(
                f"{self.name}: truncated {what} (need {n} bytes at {self._pos}, size {self.size})"
            )
        if n == 0:
            return b""
        if self._buf is not None:
            out = bytes(self._buf[self._pos:self._pos + n])
            self._pos += n
            return out
        assert self._stream is not None
        try:
            out = self._stream.read(n)
        except OSError as exc:
            raise ArchiveCorruptError(f"{self.name}: failed reading {what} ({exc})") from None
        if len(out) != n:
            raise ArchiveCorruptError(
                f"{self.name}: truncated {what} (expected {n} bytes, got {len(out)})"
            )
        self._pos += n
        return out

    def read_at(self, offset: int, n: int, what: str = "data") -> bytes:
        self.seek(offset, io.SEEK_SET)
        return self.read_exact(n, what)

    def read_rest(self, what: str = "data") -> bytes:
        return self.read_exact(self.remaining(), what)

    def unpack(self, fmt: str, what: str = "header") -> tuple:
        size = struct.calcsize(fmt)
        raw = self.read_exact(size, what)
        try:
            return struct.unpack(fmt, raw)
        except struct.error as exc:
            raise ArchiveCorruptError(f"{self.name}: malformed {what} ({exc})") from None

    def unpack_at(self, offset: int, fmt: str, what: str = "header") -> tuple:
        self.seek(offset, io.SEEK_SET)
        return self.unpack(fmt, what)

    def read_cstr(self, what: str = "string") -> bytes:
        if self._buf is not None:
            raw = self._buf[self._pos:].tobytes()
            idx = raw.find(b"\0")
            if idx < 0:
                raise ArchiveCorruptError(f"{self.name}: unterminated {what} at {self._pos}")
            self._pos += idx + 1
            return raw[:idx]
        data = bytearray()
        while self._pos < self.size:
            b = self.read_exact(1, what)
            if b == b"\0":
                return bytes(data)
            data += b
        raise ArchiveCorruptError(f"{self.name}: unterminated {what}")


@dataclass
class Member:
    name: str              # path inside the archive, with '/' separators
    size: int              # uncompressed size (0 if unknown)
    stored: int = 0        # size inside the archive
    readable: bool = True
    why: str = ""          # why it cannot be read (encrypted, compression not available)


class Archive:
    kind = ""
    label = ""
    install = None          # "archive" (rebuilt with replaced members) | "patch-pak" | "loose" | None

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def members(self) -> list[Member]:
        raise NotImplementedError

    def read(self, name: str) -> bytes:
        raise NotImplementedError

    def rebuild(self, out_path: str | Path, replace: dict[str, bytes]) -> dict:
        raise ArchiveError(f"{self.label} archives cannot be rewritten")

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def norm(name: str) -> str:
    if "\x00" in name:
        raise ArchiveError(f"invalid archive member path: {name!r}")
    cleaned = name.replace("\\", "/")
    parts: list[str] = []
    for part in cleaned.split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            raise ArchiveError(f"invalid archive member path: {name!r}")
        parts.append(part)
    if parts and len(parts[0]) >= 2 and parts[0][0].isascii() and parts[0][0].isalpha() and parts[0][1] == ":":
        raise ArchiveError(f"invalid archive member path: {name!r}")
    return "/".join(parts)


# ---- optional codecs ---------------------------------------------------------------------------
def _verify_decompressed_size(out: bytes, expected_size: int | None, codec: str) -> bytes:
    if expected_size is not None and len(out) != expected_size:
        raise ArchiveCorruptError(
            f"{codec} decompression size mismatch: got {len(out)} bytes, expected {expected_size}"
        )
    return out


# ---- optional codecs ---------------------------------------------------------------------------
def _limits(expected_size: int | None, max_size: int | None, codec: str) -> int:
    """The most bytes a stream may unpack to: its declared size when that is known, never above ``max_size``."""
    limit = _resolve_max_size(max_size, codec)
    if expected_size is None:
        return limit
    if expected_size < 0:
        raise ArchiveCorruptError(f"invalid {codec} expected size ({expected_size})")
    if expected_size > limit:
        raise ArchiveCorruptError(
            f"{codec} declared size {expected_size} exceeds maximum output size ({limit} bytes)"
        )
    return expected_size


def _too_big(codec: str, limit: int) -> ArchiveCorruptError:
    return ArchiveCorruptError(f"{codec} decompression exceeded maximum output size ({limit} bytes)")


def _read_bounded(reader, limit: int, codec: str) -> bytes:
    out = bytearray()
    while chunk := reader.read(min(_DECOMPRESS_CHUNK_SIZE, limit + 1 - len(out))):
        out += chunk
        if len(out) > limit:
            raise _too_big(codec, limit)
    return bytes(out)


def zstd_decompress(
    data: bytes,
    size: int | None = None,
    expected_size: int | None = None,
    max_size: int | None = None,
) -> bytes:
    limit = _limits(expected_size, max_size, "Zstandard")
    if size is not None:
        if size < 0:
            raise ArchiveCorruptError(f"invalid Zstandard uncompressed size ({size})")
        if size > _resolve_max_size(max_size, "Zstandard"):
            raise ArchiveCorruptError(
                f"Zstandard declared size {size} exceeds maximum output size ({limit} bytes)"
            )
        if size > 0:
            limit = min(limit, size)
    try:
        from compression import zstd  # Python 3.14+
    except ImportError:
        zstd = None
    zstandard = None
    if zstd is None:
        try:
            import zstandard
        except ImportError:
            raise ArchiveMissingCodecError(ZSTD_INSTALL_HINT) from None
    if not data:
        raise ArchiveCorruptError("Zstandard decompression failed: empty input")
    try:
        if zstd is not None:
            d = zstd.ZstdDecompressor()
            buf, out = data, b""
            while True:
                out += d.decompress(buf, max_length=limit + 1 - len(out))
                if len(out) > limit:
                    raise _too_big("Zstandard", limit)
                buf = b""
                if d.eof:
                    break
                if getattr(d, "needs_input", True):
                    raise ArchiveCorruptError("Zstandard decompression failed: truncated stream")
        else:
            with zstandard.ZstdDecompressor().stream_reader(io.BytesIO(data)) as reader:
                out = _read_bounded(reader, limit, "Zstandard")
    except ArchiveCorruptError:
        raise
    except Exception as exc:
        raise ArchiveCorruptError(f"Zstandard decompression failed: {exc}") from None
    return _verify_decompressed_size(out, expected_size, "Zstandard")


def has_zstd() -> bool:
    try:
        from compression import zstd  # noqa: F401
        return True
    except ImportError:
        pass
    try:
        import zstandard  # noqa: F401
        return True
    except ImportError:
        return False


def has_lz4() -> bool:
    try:
        import lz4.block  # noqa: F401
        import lz4.frame  # noqa: F401
        return True
    except ImportError:
        return False


def lz4_frame_decompress(data: bytes, expected_size: int | None = None, max_size: int | None = None) -> bytes:
    limit = _limits(expected_size, max_size, "LZ4")
    try:
        import lz4.frame
    except ImportError:
        raise ArchiveMissingCodecError(LZ4_INSTALL_HINT) from None
    if not data:
        raise ArchiveCorruptError("LZ4 decompression failed: empty input")
    try:
        with lz4.frame.open(io.BytesIO(data), mode="rb") as reader:
            out = _read_bounded(reader, limit, "LZ4")
    except ArchiveCorruptError:
        raise
    except Exception as exc:
        raise ArchiveCorruptError(f"LZ4 decompression failed: {exc}") from None
    return _verify_decompressed_size(out, expected_size, "LZ4")


def lz4_block_decompress(
    data: bytes,
    uncompressed_size: int,
    expected_size: int | None = None,
    max_size: int | None = None,
) -> bytes:
    limit = _resolve_max_size(max_size, "LZ4")
    try:
        import lz4.block
    except ImportError:
        raise ArchiveMissingCodecError(LZ4_INSTALL_HINT) from None
    if uncompressed_size < 0:
        raise ArchiveCorruptError(f"invalid LZ4 uncompressed size ({uncompressed_size})")
    if expected_size is not None and expected_size < 0:
        raise ArchiveCorruptError(f"invalid LZ4 expected size ({expected_size})")
    if uncompressed_size > limit:
        raise ArchiveCorruptError(
            f"LZ4 block size {uncompressed_size} exceeds maximum output size ({limit} bytes)"
        )
    try:
        out = lz4.block.decompress(data, uncompressed_size=uncompressed_size)
    except Exception as exc:
        raise ArchiveCorruptError(f"LZ4 decompression failed: {exc}") from None
    return _verify_decompressed_size(out, expected_size, "LZ4")


def lzma1_decompress(
    data: bytes, size: int, expected_size: int | None = None, max_size: int | None = None
) -> bytes:
    """LZMA 'alone' data without its 8-byte size field (5 property bytes, then the stream)."""
    limit = _resolve_max_size(max_size, "LZMA")
    if size < 0 or len(data) < 5:
        raise ArchiveCorruptError("LZMA decompression failed: truncated stream header")
    if expected_size is not None and expected_size < 0:
        raise ArchiveCorruptError(f"invalid LZMA expected size ({expected_size})")
    if size > limit:
        raise ArchiveCorruptError(
            f"LZMA declared size {size} exceeds maximum output size ({limit} bytes)"
        )

    def run(stated: int) -> tuple[bytes, bool]:
        d = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE)
        return d.decompress(data[:5] + struct.pack("<Q", stated) + data[5:], max_length=size + 1), d.eof

    try:
        out, _ = run(size)
    except (lzma.LZMAError, ValueError, OSError) as exc:
        # Older liblzma (the one in Python for Windows) refuses an end marker when the size is stated:
        # read such a stream as one of unknown size, which must then end by its marker.
        try:
            out, ended = run(2**64 - 1)
        except (lzma.LZMAError, ValueError, OSError):
            ended, out = False, b""
        if len(out) < size or (len(out) == size and not ended):
            raise ArchiveCorruptError(f"LZMA decompression failed: {exc}") from None
    if len(out) > size:
        raise _too_big("LZMA", size)
    return _verify_decompressed_size(out, expected_size, "LZMA")


def inflate(
    data: bytes, raw: bool = False, expected_size: int | None = None, max_size: int | None = None
) -> bytes:
    limit = _limits(expected_size, max_size, "zlib")
    try:
        d = zlib.decompressobj(-15 if raw else zlib.MAX_WBITS)
        out = d.decompress(data, limit + 1)
        if len(out) <= limit:
            out += d.flush()
    except zlib.error as exc:
        raise ArchiveCorruptError(f"zlib decompression failed: {exc}") from None
    if len(out) > limit:
        raise _too_big("zlib", limit)
    if not d.eof:
        raise ArchiveCorruptError("zlib decompression failed: truncated stream")
    return _verify_decompressed_size(out, expected_size, "zlib")


def gzip_decompress(data: bytes, expected_size: int | None = None, max_size: int | None = None) -> bytes:
    limit = _limits(expected_size, max_size, "gzip")
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as reader:
            out = _read_bounded(reader, limit, "gzip")
    except ArchiveCorruptError:
        raise
    except (OSError, EOFError, zlib.error) as exc:
        raise ArchiveCorruptError(f"gzip decompression failed: {exc}") from None
    return _verify_decompressed_size(out, expected_size, "gzip")
