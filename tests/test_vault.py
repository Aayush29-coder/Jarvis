"""Smoke tests for Windows DPAPI encrypted vault (secrets_manager.py)."""

from pathlib import Path
import pytest
import jarvis.security.secrets_manager as sm


def test_vault_roundtrip_and_no_plaintext(isolated_data_dir: Path) -> None:
    secret_val = "VAULT_SECRET_VALUE_998877"
    sm.set_secret("gemini_api_key", secret_val)
    assert sm.has_secret("gemini_api_key") is True
    assert sm.get_secret("gemini_api_key") == secret_val

    oauth_obj = {"installed": {"client_id": "oauth_cid_456", "project_id": "proj_789"}}
    sm.set_json_secret("google_oauth_json", oauth_obj)
    loaded = sm.get_json_secret("google_oauth_json")
    assert loaded == oauth_obj

    vault_path = isolated_data_dir / "vault.bin"
    assert vault_path.exists()
    raw = vault_path.read_bytes()
    assert b"VAULT_SECRET_VALUE_998877" not in raw
    assert b"oauth_cid_456" not in raw

    sm.delete_secret("gemini_api_key")
    assert sm.has_secret("gemini_api_key") is False
    assert sm.get_secret("gemini_api_key", "MISSING") == "MISSING"


def test_vault_tamper_and_wipe(isolated_data_dir: Path) -> None:
    sm.set_secret("test_key", "super_secret_abc")
    vault_path = isolated_data_dir / "vault.bin"
    raw = bytearray(vault_path.read_bytes())
    raw[-1] ^= 0xFF
    vault_path.write_bytes(bytes(raw))

    with pytest.raises(OSError):
        sm._dpapi_unprotect(bytes(raw))

    # Public getter must degrade safely without crashing
    assert sm.get_secret("test_key", "SAFE_DEFAULT") == "SAFE_DEFAULT"

    sm.wipe_all_secrets()
    assert not vault_path.exists()
