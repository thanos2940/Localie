"""Well-known locations inside the Localie folder, plus the user's location settings (localie.json)."""
from __future__ import annotations

import base64
import binascii
import ctypes
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Literal

ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = ROOT / "localie.json"
DEFAULTS_DIR = Path(__file__).resolve().parent / "defaults"
STATIC_DIR = Path(__file__).resolve().parent / "server" / "static"
LSLIB_DIVINE = ROOT / "tools" / "lslib" / "Packed" / "Tools" / "Divine.exe"
AESDUMPSTER = ROOT / "tools" / "aesdumpster" / "AESDumpster-Win64.exe"
RETOC = ROOT / "tools" / "retoc" / "retoc.exe"
FONTS_DIR = ROOT / "tools" / "fonts"
VENV_PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"

DPAPI_PREFIX = "dpapi:"
SECRET_KEY_FIELDS = frozenset({
    "gemini_api_key",
    "google_api_key",
    "anthropic_api_key",
    "openai_api_key",
})

_CRYPTPROTECT_UI_FORBIDDEN = 0x01
_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_SDDL_REVISION_1 = 1
_SE_FILE_OBJECT = 1
_DACL_SECURITY_INFORMATION = 0x00000004
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000


class SecretDecryptError(ValueError):
    """Raised when a DPAPI-encrypted secret in localie.json cannot be decrypted."""


class ConfigCorruptError(ValueError):
    """Raised when localie.json exists on disk but cannot be parsed as a JSON object."""


@dataclass(frozen=True)
class ConfigStatus:
    """Structured result of inspecting localie.json without modifying it."""

    state: Literal["missing", "valid", "corrupt"]
    path: Path
    data: dict
    error: str | None = None


@dataclass(frozen=True)
class ConfigRepairResult:
    """Result of running quarantine-and-reset repair on localie.json."""

    repaired: bool
    state: Literal["missing", "valid", "corrupt"]
    config_path: Path
    backup_path: Path | None = None
    error: str | None = None


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Sid", ctypes.c_void_p),
        ("Attributes", ctypes.c_uint32),
    ]


def _dpapi_protect(data: bytes) -> bytes:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_wchar_p,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = ctypes.c_int

    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    blob_in = _DATA_BLOB(len(data), buf)
    blob_out = _DATA_BLOB()
    if not crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        "Localie API key",
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    ):
        err = ctypes.get_last_error()
        raise OSError(f"CryptProtectData failed (error {err})")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        if blob_out.pbData:
            kernel32.LocalFree(blob_out.pbData)


def _dpapi_unprotect(data: bytes) -> bytes:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = ctypes.c_int

    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    blob_in = _DATA_BLOB(len(data), buf)
    blob_out = _DATA_BLOB()
    descr_ptr = ctypes.c_void_p()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(blob_in),
        ctypes.byref(descr_ptr),
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    ):
        err = ctypes.get_last_error()
        raise SecretDecryptError(f"CryptUnprotectData failed (error {err})")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        if descr_ptr.value:
            kernel32.LocalFree(descr_ptr.value)
        if blob_out.pbData:
            kernel32.LocalFree(blob_out.pbData)


def _is_windows() -> bool:
    return os.name == "nt"


def protect_secret(value: str) -> str:
    """Encrypt a secret string with current-user Windows DPAPI; no-op on non-Windows."""
    if not _is_windows() or not value or value.startswith(DPAPI_PREFIX):
        return value
    ciphertext = _dpapi_protect(value.encode("utf-8"))
    return DPAPI_PREFIX + base64.b64encode(ciphertext).decode("ascii")


def unprotect_secret(value: str) -> str:
    """Decrypt a ``dpapi:`` secret on Windows, or pass legacy plaintext values through."""
    if not value or not value.startswith(DPAPI_PREFIX):
        return value
    payload = value[len(DPAPI_PREFIX):].strip()
    if not payload:
        raise SecretDecryptError("Encrypted API key payload is empty")
    try:
        raw = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SecretDecryptError("Encrypted API key has invalid base64 encoding") from exc
    if not _is_windows():
        raise SecretDecryptError("Windows DPAPI-encrypted API key cannot be decrypted on this platform")
    try:
        plaintext = _dpapi_unprotect(raw)
        return plaintext.decode("utf-8")
    except SecretDecryptError:
        raise
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise SecretDecryptError("Stored API key could not be decrypted") from exc


def _restrict_windows_acl(path: Path) -> None:
    """Restrict ``path`` DACL on Windows to the current user only (best-effort)."""
    if not _is_windows():
        return
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    advapi32.OpenProcessToken.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.OpenProcessToken.restype = ctypes.c_int
    advapi32.GetTokenInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    advapi32.GetTokenInformation.restype = ctypes.c_int
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.ConvertSidToStringSidW.restype = ctypes.c_int
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_uint32),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = ctypes.c_int
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_int),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = ctypes.c_int
    advapi32.SetNamedSecurityInfoW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.SetNamedSecurityInfoW.restype = ctypes.c_uint32

    token = ctypes.c_void_p()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        raise OSError(f"OpenProcessToken failed (error {ctypes.get_last_error()})")
    try:
        needed = ctypes.c_uint32(0)
        advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(needed))
        if not needed.value:
            raise OSError(f"GetTokenInformation size query failed (error {ctypes.get_last_error()})")
        buf = (ctypes.c_ubyte * needed.value)()
        if not advapi32.GetTokenInformation(token, _TOKEN_USER, buf, needed.value, ctypes.byref(needed)):
            raise OSError(f"GetTokenInformation failed (error {ctypes.get_last_error()})")
        sid_ptr = _SID_AND_ATTRIBUTES.from_buffer(buf).Sid
        str_sid_ptr = ctypes.c_void_p()
        if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(str_sid_ptr)):
            raise OSError(f"ConvertSidToStringSidW failed (error {ctypes.get_last_error()})")
        try:
            sid_str = ctypes.wstring_at(str_sid_ptr.value)
        finally:
            kernel32.LocalFree(str_sid_ptr.value)
    finally:
        kernel32.CloseHandle(token)

    sddl = f"D:P(A;;FA;;;{sid_str})"
    psd = ctypes.c_void_p()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, _SDDL_REVISION_1, ctypes.byref(psd), None
    ):
        raise OSError(f"ConvertStringSecurityDescriptorToSecurityDescriptorW failed (error {ctypes.get_last_error()})")
    try:
        dacl_present = ctypes.c_int(0)
        pdacl = ctypes.c_void_p()
        dacl_defaulted = ctypes.c_int(0)
        if not advapi32.GetSecurityDescriptorDacl(
            psd, ctypes.byref(dacl_present), ctypes.byref(pdacl), ctypes.byref(dacl_defaulted)
        ) or not dacl_present.value:
            raise OSError("GetSecurityDescriptorDacl failed")
        rc = advapi32.SetNamedSecurityInfoW(
            str(path),
            _SE_FILE_OBJECT,
            _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION,
            None,
            None,
            pdacl,
            None,
        )
        if rc != 0:
            raise OSError(f"SetNamedSecurityInfoW failed (error {rc})")
    finally:
        kernel32.LocalFree(psd)


def _protect_config_keys(cfg: dict) -> dict:
    keys = cfg.get("keys")
    if not _is_windows() or not isinstance(keys, dict):
        return cfg
    protected = dict(keys)
    for k, v in keys.items():
        if str(k).lower() in SECRET_KEY_FIELDS and isinstance(v, str):
            cleaned = v.strip()
            if cleaned and not cleaned.startswith(DPAPI_PREFIX):
                protected[k] = protect_secret(cleaned)
    return {**cfg, "keys": protected}


def inspect_config(path: Path | None = None) -> ConfigStatus:
    """Inspect ``localie.json`` read-only and classify it as missing, valid, or corrupt."""
    target = CONFIG_FILE if path is None else Path(path)
    try:
        raw_text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ConfigStatus(state="missing", path=target, data={}, error=None)
    except UnicodeDecodeError as exc:
        return ConfigStatus(
            state="corrupt",
            path=target,
            data={},
            error=f"invalid UTF-8 in {target.name}: {exc}",
        )
    except OSError as exc:
        return ConfigStatus(
            state="corrupt",
            path=target,
            data={},
            error=f"could not read {target.name}: {exc}",
        )

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return ConfigStatus(
            state="corrupt",
            path=target,
            data={},
            error=f"invalid JSON in {target.name}: {exc}",
        )

    if not isinstance(parsed, dict):
        return ConfigStatus(
            state="corrupt",
            path=target,
            data={},
            error=f"invalid {target.name}: expected a JSON object, got {type(parsed).__name__}",
        )

    return ConfigStatus(state="valid", path=target, data=parsed, error=None)


def load_config() -> dict:
    """Load ``localie.json`` as a dict, returning ``{}`` when missing or corrupt without modifying disk."""
    return dict(inspect_config().data)


def _atomic_write_restricted(target: Path, payload: bytes) -> None:
    """Atomically write ``payload`` to ``target`` with owner-only permissions (0o600 / Windows DACL)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        if not _is_windows():
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        else:
            try:
                _restrict_windows_acl(tmp_path)
            except OSError:
                pass
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, target)
        if not _is_windows():
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
        else:
            try:
                _restrict_windows_acl(target)
            except OSError:
                pass
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def save_config(**changes) -> dict:
    status = inspect_config()
    if status.state == "corrupt":
        raise ConfigCorruptError(
            f"Refusing to overwrite corrupt {status.path.name}: {status.error}. "
            f"Run 'localie doctor --repair-config' to back it up and reset it."
        )
    cfg = _protect_config_keys({**status.data, **changes})
    payload = json.dumps(cfg, indent=2).encode("utf-8")
    _atomic_write_restricted(CONFIG_FILE, payload)
    return cfg


def repair_config(path: Path | None = None) -> ConfigRepairResult:
    """Quarantine a corrupt ``localie.json`` to a restricted backup and atomically reset it to ``{}``."""
    status = inspect_config(path)
    if status.state != "corrupt":
        return ConfigRepairResult(
            repaired=False,
            state=status.state,
            config_path=status.path,
            backup_path=None,
            error=None,
        )

    raw_bytes = status.path.read_bytes()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = status.path.parent / f"{status.path.name}.corrupt.{stamp}.bak"
    counter = 1
    while backup_path.exists():
        backup_path = status.path.parent / f"{status.path.name}.corrupt.{stamp}.{counter}.bak"
        counter += 1

    _atomic_write_restricted(backup_path, raw_bytes)
    _atomic_write_restricted(status.path, json.dumps({}, indent=2).encode("utf-8"))
    return ConfigRepairResult(
        repaired=True,
        state="corrupt",
        config_path=status.path,
        backup_path=backup_path,
        error=status.error,
    )


def _projects_dir() -> Path:
    """LOCALIE_PROJECTS, else localie.json's projects_dir (e.g. on a bigger disk), else ./projects."""
    env_dir = os.environ.get("LOCALIE_PROJECTS")
    if env_dir:
        return Path(env_dir)
    cfg = load_config()
    cfg_dir = cfg.get("projects_dir") if isinstance(cfg, dict) else None
    if isinstance(cfg_dir, str) and cfg_dir.strip():
        return Path(cfg_dir)
    return ROOT / "projects"


PROJECTS_DIR = _projects_dir()


def find_executable(name: str, extra: list[Path] | None = None) -> str | None:
    """Locate a CLI on PATH or in a few well-known install folders."""
    for candidate in extra or []:
        if candidate.is_file():
            return str(candidate)
    return shutil.which(name)


def claude_cli() -> str | None:
    home = Path.home()
    return find_executable("claude", [home / ".local" / "bin" / "claude.exe"])


def antigravity_cli() -> str | None:
    local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    return find_executable("agy", [local / "agy" / "bin" / "agy.exe"])


_NPM_ENTRYPOINT_RE = re.compile(
    r'["\']?(?:%dp0%|%~dp0)[\\/]([^"\'%*\r\n]+\.(?:m?js|cjs))["\']?',
    re.IGNORECASE,
)


def _find_node_for(cmd_path: Path) -> str | None:
    for name in ("node.exe", "node"):
        sibling = cmd_path.parent / name
        if sibling.is_file():
            return str(sibling)
    return shutil.which("node")


def _resolve_npm_cmd(found: str, package_rel: tuple[str, ...] = (), bin_name: str = "") -> list[str] | str:
    """Resolve an npm ``.cmd``/``.bat`` shim to ``[node_exe, script_path]`` so ``cmd.exe`` is bypassed."""
    p = Path(found)
    if p.suffix.lower() not in (".cmd", ".bat") or not p.is_file():
        return found
    node = _find_node_for(p)
    if not node:
        return found
    try:
        content = p.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        content = ""
    for match in _NPM_ENTRYPOINT_RE.finditer(content):
        rel = match.group(1).replace("\\", "/").lstrip("/")
        candidate = (p.parent / rel).resolve()
        if candidate.is_file():
            return [node, str(candidate)]
    if package_rel:
        pkg_dir = p.parent.joinpath(*package_rel)
        pkg_json = pkg_dir / "package.json"
        if pkg_json.is_file():
            try:
                data = json.loads(pkg_json.read_text(encoding="utf-8"))
                bin_field = data.get("bin")
                rel_bin = None
                if isinstance(bin_field, str):
                    rel_bin = bin_field
                elif isinstance(bin_field, dict):
                    rel_bin = bin_field.get(bin_name) or next(iter(bin_field.values()), None)
                if isinstance(rel_bin, str) and rel_bin.strip():
                    candidate = (pkg_dir / rel_bin.replace("\\", "/")).resolve()
                    if candidate.is_file():
                        return [node, str(candidate)]
            except (OSError, json.JSONDecodeError):
                pass
        for rel_fallback in ("dist/index.js", "bin/gemini.js"):
            candidate = (pkg_dir / rel_fallback).resolve()
            if candidate.is_file():
                return [node, str(candidate)]
    return found


def gemini_cli() -> str | list[str] | None:
    appdata = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    found = find_executable("gemini", [appdata / "npm" / "gemini.cmd"])
    if not found:
        return None
    return _resolve_npm_cmd(found, ("node_modules", "@google", "gemini-cli"), bin_name="gemini")


def aesdumpster_exe() -> str | None:
    env = os.environ.get("LOCALIE_AESDUMPSTER")
    if env:
        return str(Path(env)) if Path(env).is_file() else None
    return find_executable("AESDumpster-Win64", [ROOT / "tools" / "aesdumpster" / "AESDumpster-Win64.exe"])


def retoc_exe() -> str | None:
    env = os.environ.get("LOCALIE_RETOC")
    if env:
        return str(Path(env)) if Path(env).is_file() else None
    return find_executable("retoc", [ROOT / "tools" / "retoc" / "retoc.exe"])
