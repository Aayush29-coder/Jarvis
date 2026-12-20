"""Smoke tests for Windows DPAPI encrypted vault (secrets_manager.py)."""

from pathlib import Path
import pytest
import jarvis.security.secrets_manager as sm

pytestmark = pytest.mark.windows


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


def test_set_secret_fails_closed_and_preserves_corrupt_vault(
    isolated_data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    vault_path = isolated_data_dir / "vault.bin"
    tmp_path = vault_path.with_suffix(".bin.tmp")

    # 1) Missing vault initializes cleanly on first write
    assert not vault_path.exists()
    sm.set_secret("existing_key", "original_value")
    assert sm.get_secret("existing_key") == "original_value"

    # 2) Corrupted DPAPI ciphertext preserves original bytes untouched & raises
    raw = bytearray(vault_path.read_bytes())
    raw[-1] ^= 0xFF
    corrupted_bytes = bytes(raw)
    vault_path.write_bytes(corrupted_bytes)

    with caplog.at_level("ERROR"):
        with pytest.raises(OSError):
            sm.set_secret("new_key", "new_value")
    assert vault_path.read_bytes() == corrupted_bytes
    assert not tmp_path.exists()
    assert "Refusing to overwrite" in caplog.text

    with pytest.raises(OSError):
        sm.set_json_secret("oauth_key", {"client_id": "abc"})
    assert vault_path.read_bytes() == corrupted_bytes

    with pytest.raises(OSError):
        sm.delete_secret("existing_key")
    assert vault_path.read_bytes() == corrupted_bytes

    # 3) Valid DPAPI wrapper around invalid JSON or non-dict JSON also fails closed
    for bad_payload in (b"{not-valid-json", b'["list","not","dict"]'):
        bad_blob = sm._dpapi_protect(bad_payload)
        vault_path.write_bytes(bad_blob)
        with pytest.raises(ValueError):
            sm.set_secret("another_key", "another_val")
        assert vault_path.read_bytes() == bad_blob

    # 4) Truncated 0-byte existing vault also fails closed instead of resetting to {}
    vault_path.write_bytes(b"")
    with pytest.raises(ValueError):
        sm.set_secret("after_trunc", "val")
    assert vault_path.exists()
    assert vault_path.read_bytes() == b""
