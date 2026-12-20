"""
secrets_manager.py — Windows DPAPI-encrypted secret vault for Jarvis.

Stores all API keys, passwords, and OAuth JSON credentials inside an
OS-encrypted binary vault (DATA_DIR / "vault.bin") using stdlib ctypes
CryptProtectData / CryptUnprotectData with CRYPTPROTECT_UI_FORBIDDEN (0x01)
and pPromptStruct=None.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import hmac
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
from typing import Any, Dict, Optional

from jarvis.core.paths import DATA_DIR

CRYPTPROTECT_UI_FORBIDDEN = 0x01
CRYPTPROTECT_LOCAL_MACHINE = 0x04  # Explicitly NEVER set: vault is strictly current-user scope
_ENTROPY_BYTES = b"JarvisAssistant-DPAPI-Vault-v1"
_LOCK = threading.Lock()
_LOG = logging.getLogger(__name__)

_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_REDACT_PATTERNS = (
    re.compile(r"AIza[A-Za-z0-9_-]{20,}"),
    re.compile(r"AQ\.[A-Za-z0-9._-]{20,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"hf_[A-Za-z0-9]{20,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+=]{8,}"),
    re.compile(r"(?i)\bBasic\s+[A-Za-z0-9+/=]{8,}"),
)
_HEADER_REDACT_RE = re.compile(
    r"(?i)((?:X-Jarvis-Bridge-Token|X-Jarvis-Session-Token|Authorization)\s*[:=]\s*(?:(?:Bearer|Basic)\s+)?)([^\s,;\"']+)"
)
_URL_QUERY_TOKEN_RE = re.compile(
    r"(?i)([?&](?:token|api_key|apikey|access_token|refresh_token|client_secret|auth|secret)=)([^&\s\"'#]+)"
)
_JSON_TOKEN_RE = re.compile(
    r'(?i)("(?:gemini_api_key|google_api_key|api_key|secret_key|private_key|bridge_token|session_token|'
    r'hf_token|onshape_secret_key|client_secret|access_token|refresh_token|password|token)"\s*:\s*")([^"]+)(")'
)
_KV_TOKEN_RE = re.compile(
    r"(?i)(\b(?:client_secret|access_token|refresh_token|onshape_secret_key|gemini_api_key|google_api_key)\s*[:=]\s*['\"]?)([^\s,;\"'&]+)"
)


def redact_secrets(text: str) -> str:
    """Mask API keys, auth tokens, PEM blocks, query tokens, and credential headers before logging or display."""
    out = str(text or "")
    out = _PEM_PRIVATE_KEY_RE.sub("[REDACTED_PEM_PRIVATE_KEY]", out)
    for pat in _REDACT_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    out = _HEADER_REDACT_RE.sub(r"\1[REDACTED]", out)
    out = _URL_QUERY_TOKEN_RE.sub(r"\1[REDACTED]", out)
    out = _JSON_TOKEN_RE.sub(r"\1[REDACTED]\3", out)
    out = _KV_TOKEN_RE.sub(r"\1[REDACTED]", out)
    return out


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _get_vault_path() -> Path:
    override = os.environ.get("JARVIS_DATA_DIR", "").strip()
    base = Path(override) if override else DATA_DIR
    return base / "vault.bin"


def _make_blob(data: bytes) -> tuple[_DATA_BLOB, ctypes.Array]:
    if not data:
        buf = ctypes.create_string_buffer(1)
        return _DATA_BLOB(0, ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf
    buf = ctypes.create_string_buffer(data, len(data))
    return _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _dpapi_protect(plaintext: bytes) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("Windows DPAPI vault requires Windows.")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    in_blob, _in_buf = _make_blob(plaintext)
    ent_blob, _ent_buf = _make_blob(_ENTROPY_BYTES)
    out_blob = _DATA_BLOB()

    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "JarvisVault",
        ctypes.byref(ent_blob),
        None,
        None,  # pPromptStruct MUST be None
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError(f"CryptProtectData failed (winerror={ctypes.GetLastError()})")

    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(ciphertext: bytes) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("Windows DPAPI vault requires Windows.")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    in_blob, _in_buf = _make_blob(ciphertext)
    ent_blob, _ent_buf = _make_blob(_ENTROPY_BYTES)
    out_blob = _DATA_BLOB()

    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(ent_blob),
        None,
        None,  # pPromptStruct MUST be None
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError(f"CryptUnprotectData failed (winerror={ctypes.GetLastError()})")

    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _lock_file_acl(path: Path) -> None:
    """Restrict file permissions to the current user only (NTFS icacls on Windows, 0600 elsewhere)."""
    if sys.platform != "win32":
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
        return
    username = os.environ.get("USERNAME", "").strip()
    if not username:
        return
    try:
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{username}:(R,W)"],
            capture_output=True,
            timeout=3,
            creationflags=0x08000000,
        )
    except Exception:
        pass


def _lock_vault_acl(vault_path: Path) -> None:
    """Restrict NTFS permissions on vault.bin to current user only."""
    _lock_file_acl(vault_path)


def _get_session_token_path() -> Path:
    override = os.environ.get("JARVIS_DATA_DIR", "").strip()
    base = Path(override) if override else DATA_DIR
    return base / "session.token"


def write_session_token_file(token: str) -> Optional[Path]:
    """Atomically persist the active ephemeral HUD session token with owner-only permissions."""
    clean = str(token or "").strip()
    if not clean:
        return None
    token_path = _get_session_token_path()
    token_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = token_path.with_suffix(".token.tmp")
    tmp_path.write_text(clean, encoding="utf-8")
    _lock_file_acl(tmp_path)
    os.replace(tmp_path, token_path)
    _lock_file_acl(token_path)
    return token_path


def read_session_token_file() -> str:
    """Read the active backend's runtime session token from DATA_DIR/session.token, or ''."""
    token_path = _get_session_token_path()
    if not token_path.exists():
        return ""
    try:
        return token_path.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def remove_session_token_file(expected_token: Optional[str] = None) -> None:
    """Remove DATA_DIR/session.token (and temp file), guarding against deleting another instance's token."""
    token_path = _get_session_token_path()
    tmp_path = token_path.with_suffix(".token.tmp")
    if tmp_path.exists():
        try:
            tmp_path.unlink()
        except Exception:
            pass
    if not token_path.exists():
        return
    if expected_token is not None:
        exp = str(expected_token).strip()
        cur = read_session_token_file()
        if not exp or not cur or not hmac.compare_digest(cur.encode("utf-8"), exp.encode("utf-8")):
            return
    try:
        token_path.unlink()
    except Exception:
        pass


def _read_vault() -> Dict[str, Any]:
    vault_path = _get_vault_path()
    if not vault_path.exists():
        return {}
    raw = vault_path.read_bytes()
    if not raw:
        raise ValueError(f"Credential vault '{vault_path}' exists but is empty or corrupted.")
    plaintext = _dpapi_unprotect(raw)
    data = json.loads(plaintext.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Credential vault '{vault_path}' payload is not a JSON object.")
    return data


def _write_vault(data: Dict[str, Any]) -> None:
    vault_path = _get_vault_path()
    vault_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
    encrypted = _dpapi_protect(payload)
    tmp_path = vault_path.with_suffix(".bin.tmp")
    tmp_path.write_bytes(encrypted)
    os.replace(tmp_path, vault_path)
    _lock_vault_acl(vault_path)


def get_secret(key_name: str, default: str = "") -> str:
    """Fetch a string secret from the DPAPI vault, returning `default` if absent or invalid."""
    with _LOCK:
        try:
            vault = _read_vault()
            val = vault.get(key_name)
            return str(val) if val is not None else default
        except Exception as exc:
            _LOG.error(
                "Failed to read credential vault '%s': %s",
                _get_vault_path(),
                redact_secrets(str(exc)),
            )
            return default


def set_secret(key_name: str, value: str) -> None:
    """Encrypt and store a secret inside the DPAPI vault.

    Fails closed if an existing vault file cannot be read, decrypted, or parsed,
    preserving the existing file untouched instead of overwriting it with {}.
    """
    with _LOCK:
        vault_path = _get_vault_path()
        if vault_path.exists():
            try:
                vault = _read_vault()
            except Exception as exc:
                _LOG.error(
                    "Refusing to overwrite existing credential vault '%s' after read/decrypt failure: %s",
                    vault_path,
                    redact_secrets(str(exc)),
                )
                raise
        else:
            vault = {}
        vault[key_name] = value
        _write_vault(vault)


def delete_secret(key_name: str) -> None:
    """Remove a secret from the DPAPI vault (fails closed if existing vault is unreadable)."""
    with _LOCK:
        vault_path = _get_vault_path()
        if not vault_path.exists():
            return
        try:
            vault = _read_vault()
        except Exception as exc:
            _LOG.error(
                "Refusing to modify existing credential vault '%s' during delete after read/decrypt failure: %s",
                vault_path,
                redact_secrets(str(exc)),
            )
            raise
        if key_name in vault:
            vault.pop(key_name, None)
            if vault:
                _write_vault(vault)
            else:
                vp = _get_vault_path()
                if vp.exists():
                    vp.unlink()


def has_secret(key_name: str) -> bool:
    """Return True if `key_name` exists and is non-empty in the DPAPI vault."""
    return bool(get_secret(key_name).strip())


def set_json_secret(key_name: str, obj: Any) -> None:
    """Store a JSON-serializable credential object (e.g. Google OAuth JSON) in the DPAPI vault."""
    if isinstance(obj, str):
        parsed = json.loads(obj)
        set_secret(key_name, json.dumps(parsed, ensure_ascii=False))
    else:
        set_secret(key_name, json.dumps(obj, ensure_ascii=False))


def get_json_secret(key_name: str, default: Any = None) -> Any:
    """Read and parse a JSON credential object from the DPAPI vault."""
    raw = get_secret(key_name, "")
    if not raw.strip():
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def wipe_all_secrets() -> None:
    """Delete the DPAPI vault file and any temp files cleanly."""
    with _LOCK:
        vp = _get_vault_path()
        for p in (vp, vp.with_suffix(".bin.tmp")):
            if p.exists():
                try:
                    p.unlink()
                except Exception:
                    pass
