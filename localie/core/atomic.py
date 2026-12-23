"""Shared atomic file write, copy, and staging helpers.

All helpers create exclusive temporary sibling files in the destination's parent directory via
``tempfile.NamedTemporaryFile(..., delete=False)`` so ``os.replace`` stays atomic on the same
filesystem and pre-existing symlinks in the target directory are never followed.
"""
from __future__ import annotations

import os
import secrets
import shutil
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


def replace_file(tmp: Path, dst: Path) -> None:
    """``os.replace``, tried again for up to two seconds on Windows: it is refused there while another thread
    or a virus scanner reads ``dst``. Many short waits, as busy readers leave only short gaps."""
    for wait in (0.005, 0.01, 0.02) + (0.03,) * 20 + (0.1,) * 14:
        try:
            os.replace(tmp, dst)
            return
        except PermissionError:
            if os.name != "nt":
                raise
            time.sleep(wait)
    os.replace(tmp, dst)


def reject_symlink(path: str | Path) -> Path:
    """Return ``Path(path)`` or raise ``ValueError`` if ``path`` is a symlink."""
    p = Path(path)
    if p.is_symlink():
        raise ValueError(f"refusing to write through symlink: {p}")
    return p


def _fsync_file(fh) -> None:
    fh.flush()
    try:
        os.fsync(fh.fileno())
    except OSError:
        pass


def snapshot_file(src: Path) -> Path:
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


@contextmanager
def staged_file(
    dst: str | Path,
    *,
    prefix: str | None = None,
    suffix: str = ".tmp",
    replace: bool = False,
    on_permission_error: type[Exception] | None = None,
    locked_msg: str | None = None,
) -> Iterator[Path]:
    """Create an exclusive sibling temporary file in ``dst.parent`` for multi-step writes.

    Rejects symlink destinations, creates the staging file via ``tempfile.NamedTemporaryFile``
    with ``delete=False``, yields its ``Path``, and unlinks it on any exception. When
    ``replace=True``, atomically replaces ``dst`` on normal exit.
    """
    dst_path = reject_symlink(dst)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_prefix = prefix if prefix is not None else f".{dst_path.name}."
    with tempfile.NamedTemporaryFile(
        dir=dst_path.parent,
        prefix=tmp_prefix,
        suffix=suffix,
        delete=False,
    ) as tf:
        tmp_path = Path(tf.name)
    try:
        yield tmp_path
        if replace:
            reject_symlink(dst_path)
            try:
                replace_file(tmp_path, dst_path)
            except PermissionError:
                if on_permission_error is not None:
                    raise on_permission_error(
                        locked_msg or f"{dst_path.name} is in use — close the game first."
                    ) from None
                raise
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    else:
        if not replace:
            tmp_path.unlink(missing_ok=True)


def atomic_write_bytes(
    dst: str | Path,
    data: bytes,
    *,
    on_permission_error: type[Exception] | None = None,
    locked_msg: str | None = None,
) -> None:
    """Write ``data`` to an exclusive sibling temp file, flush/fsync, and atomically replace ``dst``."""
    dst_path = reject_symlink(dst)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=dst_path.parent,
            prefix=f".{dst_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(data)
            _fsync_file(tf)
        reject_symlink(dst_path)
        try:
            replace_file(tmp_path, dst_path)
        except PermissionError:
            if on_permission_error is not None:
                raise on_permission_error(
                    locked_msg or f"{dst_path.name} is in use — close the game first."
                ) from None
            raise
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_text(
    dst: str | Path,
    text: str,
    *,
    encoding: str = "utf-8",
    on_permission_error: type[Exception] | None = None,
    locked_msg: str | None = None,
) -> None:
    """Atomically write encoded text to ``dst`` via an exclusive sibling temp file."""
    atomic_write_bytes(
        dst,
        text.encode(encoding),
        on_permission_error=on_permission_error,
        locked_msg=locked_msg,
    )


def atomic_copy_file(
    src: str | Path,
    dst: str | Path,
    *,
    on_permission_error: type[Exception] | None = None,
    locked_msg: str | None = None,
) -> None:
    """Copy ``src`` to ``dst`` atomically via an exclusive sibling temp file and ``os.replace``."""
    src_path = Path(src)
    dst_path = reject_symlink(dst)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=dst_path.parent,
            prefix=f".{dst_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            with open(src_path, "rb") as sf:
                shutil.copyfileobj(sf, tf, 1 << 20)
            _fsync_file(tf)
        try:
            shutil.copystat(src_path, tmp_path)
        except OSError:
            pass
        reject_symlink(dst_path)
        try:
            replace_file(tmp_path, dst_path)
        except PermissionError:
            if on_permission_error is not None:
                raise on_permission_error(
                    locked_msg or f"{dst_path.name} is in use — close the game first."
                ) from None
            raise
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
