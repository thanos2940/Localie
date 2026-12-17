"""AES-256 (ECB) decryption, key parsing, and automatic key discovery for Unreal Engine .pak files."""
from __future__ import annotations

import base64
import json
import os
import re
import struct
import subprocess
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
except ImportError:
    Cipher = algorithms = modes = None

from localie import paths

_CRYPTO_ERR = (
    "encrypted pak: install the AES library once with '.venv\\Scripts\\python.exe -m pip install cryptography'"
)


def parse_key(text: str) -> bytes:
    """Parse a 32-byte AES key from hex (0x prefix or plain, spaces allowed) or base64."""
    if not isinstance(text, str):
        raise ValueError("Key must be a string")
    s = text.strip()
    if s.lower().startswith("0x"):
        s = s[2:]
    cleaned = s.replace(" ", "").replace("\t", "").replace("\r", "").replace("\n", "")

    if len(cleaned) == 64:
        try:
            raw = bytes.fromhex(cleaned)
            if len(raw) == 32:
                return raw
        except ValueError:
            pass

    try:
        pad = "=" * ((4 - len(cleaned) % 4) % 4)
        raw = base64.b64decode(cleaned + pad)
        if len(raw) == 32:
            return raw
    except Exception:
        pass

    raise ValueError(f"Invalid AES key: {text!r}")


def decrypt(data: bytes, key: bytes) -> bytes:
    """Decrypt AES-256-ECB data in 16-byte blocks."""
    if Cipher is None:
        raise RuntimeError(_CRYPTO_ERR)
    if len(data) % 16 != 0:
        raise ValueError(f"Data length ({len(data)}) must be a multiple of 16")
    if not data:
        return b""
    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    return decryptor.update(data) + decryptor.finalize()


def encrypt(data: bytes, key: bytes) -> bytes:
    """Encrypt AES-256-ECB data in 16-byte blocks."""
    if Cipher is None:
        raise RuntimeError(_CRYPTO_ERR)
    if len(data) % 16 != 0:
        raise ValueError(f"Data length ({len(data)}) must be a multiple of 16")
    if not data:
        return b""
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(data) + encryptor.finalize()


def key_fits(key: bytes, first_block: bytes) -> bool:
    """Check if key decrypts the first 16 bytes of an encrypted index into a valid mount point."""
    if len(first_block) < 16:
        return False
    try:
        dec = decrypt(first_block[:16], key)
    except Exception:
        return False
    (n,) = struct.unpack_from("<i", dec, 0)
    rest = dec[4:]
    if 2 <= n <= 255:
        if rest.startswith(b"../../../") or rest.startswith(b"/"):
            return True
        return False
    if -255 <= n <= -2:
        if rest.startswith(b".\0.\0/\0") or rest.startswith(b"/\0"):
            return True
        return False
    return False


def candidate_keys(exe: bytes, over: Callable[[], bool] | None = None) -> Iterator[bytes]:
    """Scan executable bytes for runs of >= 8 consecutive mov [mem+disp], imm32 instructions."""
    seen: set[bytes] = set()
    pos = 0
    n = len(exe)
    checks = 0
    while pos + 7 <= n:
        if over is not None:
            checks += 1
            if (checks & 4095) == 0 and over():
                return
        pos = exe.find(b"\xc7", pos)
        if pos == -1:
            break
        curr = pos
        run_imms: list[bytes] = []
        prev_disp: int | None = None
        prev_base: tuple | None = None

        while curr + 6 <= n:
            if exe[curr] != 0xC7:
                break
            modrm = exe[curr + 1]
            reg = (modrm >> 3) & 7
            mod = (modrm >> 6) & 3
            rm = modrm & 7

            if reg != 0 or mod == 3:
                break
            if mod == 0 and rm == 5:
                break

            p = curr + 2
            sib_val = None
            if rm == 4:
                if p >= n:
                    break
                sib_val = exe[p]
                p += 1

            if mod == 0:
                disp = 0
            elif mod == 1:
                if p >= n:
                    break
                disp = struct.unpack_from("<b", exe, p)[0]
                p += 1
            else:
                if p + 4 > n:
                    break
                disp = struct.unpack_from("<i", exe, p)[0]
                p += 4

            if p + 4 > n:
                break
            imm = exe[p:p + 4]
            p += 4

            base = (rm, sib_val)
            if prev_disp is not None:
                if disp != prev_disp + 4 or base != prev_base:
                    break

            run_imms.append(imm)
            prev_disp = disp
            prev_base = base
            curr = p

        if len(run_imms) >= 8:
            for i in range(len(run_imms) - 8 + 1):
                key = b"".join(run_imms[i:i + 8])
                if len(set(key)) >= 12 and key not in seen:
                    seen.add(key)
                    yield key
            pos = curr
        else:
            pos += 1


def candidate_keys_file(
    path: Path | str,
    over: Callable[[], bool] | None = None,
    chunk_size: int = 4 * 1024 * 1024,
) -> Iterator[bytes]:
    """Stream candidate AES keys from an executable file in bounded chunks."""
    overlap = 512
    seen: set[bytes] = set()
    with open(path, "rb") as f:
        tail = b""
        while True:
            if over is not None and over():
                return
            chunk = f.read(chunk_size)
            if not chunk:
                break
            buf = tail + chunk
            for key in candidate_keys(buf, over=over):
                if key not in seen:
                    seen.add(key)
                    yield key
            if len(chunk) < chunk_size:
                break
            tail = buf[-overlap:] if len(buf) > overlap else buf


def find_key(
    game_dir: Path | str,
    first_block: bytes,
    budget=None,
    over: Callable[[], bool] | None = None,
) -> bytes | None:
    """Search Shipping executables under game_dir for a key where key_fits is true."""
    def _is_over() -> bool:
        if over is not None and over():
            return True
        if budget is not None and budget.over():
            return True
        return False

    if _is_over():
        return None

    game_dir = Path(game_dir)
    if not game_dir.is_dir():
        return None

    patterns = ["*/Binaries/Win64/*.exe", "Binaries/Win64/*.exe"]
    seen_paths = set()
    exes: list[Path] = []
    for pat in patterns:
        for p in game_dir.glob(pat):
            resolved = p.resolve()
            if resolved not in seen_paths and p.is_file():
                seen_paths.add(resolved)
                exes.append(p)

    shipping = [p for p in exes if p.name.lower().endswith("shipping.exe")]
    candidates = shipping if shipping else exes

    max_size = 600 * 1024 * 1024
    valid = []
    for p in candidates:
        try:
            sz = p.stat().st_size
            if sz <= max_size:
                valid.append((sz, p))
        except OSError:
            pass

    valid.sort(key=lambda item: item[0], reverse=True)
    targets = [p for _, p in valid[:3]]

    # a game has many paks and one program: its candidate keys are worked out once, not once per pak
    cache_key = str(game_dir.resolve()).lower()
    with _CACHE_LOCK:
        cached = _CANDIDATES.get(cache_key)
        if cached is None:
            if _is_over():
                return None
            found: list[bytes] = []
            completed = True
            for p in targets:
                if _is_over():
                    completed = False
                    break
                try:
                    for key in candidate_keys_file(p, over=_is_over):
                        found.append(key)
                except OSError:
                    continue
                if _is_over():
                    completed = False
                    break
            if completed:
                _CANDIDATES[cache_key] = found
            cached = found
        else:
            cached = list(cached)

    hit = next((key for key in cached if key_fits(key, first_block)), None)
    if hit is None and not _is_over():
        with _CACHE_LOCK:
            cur = _CANDIDATES.get(cache_key, cached)
            hit = next((key for key in cur if key_fits(key, first_block)), None)
            if hit is None and cache_key not in _DUMPSTER_TRIED and not _is_over():
                seen = set(cur)
                extra: list[bytes] = []
                completed = True
                for p in targets:
                    if _is_over():
                        completed = False
                        break
                    timeout = 60.0
                    if budget is not None:
                        rem = budget.left()
                        if rem <= 0:
                            completed = False
                            break
                        timeout = min(60.0, rem)
                    for key in aesdumpster_keys(p, timeout=timeout):
                        if key not in seen:
                            seen.add(key)
                            extra.append(key)
                if cache_key in _CANDIDATES:
                    _CANDIDATES[cache_key].extend(extra)
                    cur = _CANDIDATES[cache_key]
                else:
                    cur = list(cur) + extra
                if completed:
                    _DUMPSTER_TRIED.add(cache_key)
                hit = next((key for key in cur if key_fits(key, first_block)), None)
    return hit


_CACHE_LOCK = threading.Lock()
_CANDIDATES: dict[str, list[bytes]] = {}
_DUMPSTER_TRIED: set[str] = set()
_DUMPSTER_KEY = re.compile(r"Key:\s*(0x[0-9a-fA-F]{64})\b")


def aesdumpster_keys(exe_path: Path, tool_path: Path | None = None, timeout: float = 60) -> list[bytes]:
    """Run AESDumpster-Win64.exe on an executable and parse unique 256-bit keys in output order."""
    if timeout <= 0:
        return []
    if tool_path is not None:
        tool = Path(tool_path)
    else:
        found = paths.aesdumpster_exe()
        if not found:
            return []
        tool = Path(found)
    exe = Path(exe_path)
    if not tool.is_file() or not exe.is_file():
        return []
    try:
        proc = subprocess.run(
            [str(tool), str(exe)],
            input="\n",
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    out: list[bytes] = []
    seen: set[bytes] = set()
    for m in _DUMPSTER_KEY.finditer(proc.stdout or ""):
        try:
            key = parse_key(m.group(1))
        except ValueError:
            continue
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def known_key(game_dir: Path | str | None, pak_path: Path | str) -> bytes | None:
    """Look up a user-supplied AES key from env var, aes.key/aes.txt, or ue_keys.json."""
    pak_path = Path(pak_path)
    g_dir = Path(game_dir) if game_dir else None

    env_val = os.environ.get("LOCALIE_UE_AES")
    if env_val:
        try:
            return parse_key(env_val)
        except ValueError:
            pass

    file_candidates: list[Path] = [
        pak_path.parent / "aes.key",
        pak_path.parent / "aes.txt",
    ]
    if g_dir:
        file_candidates.extend([
            g_dir / "aes.key",
            g_dir / "aes.txt",
        ])

    for fpath in file_candidates:
        if fpath.is_file():
            try:
                content = fpath.read_text(encoding="utf-8", errors="replace")
                for line in content.splitlines():
                    line = line.strip()
                    if line:
                        try:
                            return parse_key(line)
                        except ValueError:
                            break
            except OSError:
                pass

    json_path = paths.ROOT / "tools" / "ue_keys.json"
    if json_path.is_file():
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                lower_map = {k.lower(): v for k, v in data.items() if isinstance(k, str)}
                names_to_check: list[str] = []
                if g_dir:
                    names_to_check.append(g_dir.name)
                for parent in pak_path.parents:
                    if parent.name and parent.name not in names_to_check:
                        names_to_check.append(parent.name)

                for name in names_to_check:
                    key_val = lower_map.get(name.lower())
                    if isinstance(key_val, str):
                        try:
                            return parse_key(key_val)
                        except ValueError:
                            pass
        except (OSError, json.JSONDecodeError):
            pass

    return None
