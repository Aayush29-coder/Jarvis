"""Smoke tests for portable settings_store and /api/settings secret leak guard."""

from pathlib import Path
from fastapi.testclient import TestClient

import jarvis.security.secrets_manager as sm
import jarvis.core.settings_store as ss
from main import JarvisCore
from jarvis.core.server import create_app


def _make_test_client(isolated_data_dir: Path) -> tuple[JarvisCore, TestClient]:
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent_config.json")
    app = create_app(j)
    return j, TestClient(app, headers={"X-Jarvis-Session-Token": j.hud_session_token})


def test_fresh_install_defaults_and_first_run_gate(isolated_data_dir: Path) -> None:
    assert ss.needs_first_run_setup() is True
    cfg = ss.load_settings()
    assert cfg["doc_search_root"] == str(Path.home() / "Documents")
    assert not cfg["doc_search_root"].startswith("D:\\")

    j, _ = _make_test_client(isolated_data_dir)
    assert j.setup_required is True
    assert j.state == "SETUP_REQUIRED"


def test_settings_api_saves_to_vault_and_never_leaks(isolated_data_dir: Path) -> None:
    _, client = _make_test_client(isolated_data_dir)

    resp = client.post(
        "/api/settings",
        json={
            "user_name": "Tester",
            "default_mode": "cloud",
            "gemini_api_key": "DUMMY_SECRET_TOKEN_XYZ",
            "google_oauth_json": "plain_app_password_abc",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["needs_setup"] is False
    assert body["has_gemini_key"] is True
    assert body["has_google_api_key"] is True
    assert "DUMMY_SECRET_TOKEN_XYZ" not in resp.text
    assert "plain_app_password_abc" not in resp.text

    get_resp = client.get("/api/settings")
    assert get_resp.status_code == 200
    get_data = get_resp.json()
    assert get_data["has_gemini_key"] is True
    assert "DUMMY_SECRET_TOKEN_XYZ" not in get_resp.text
    assert "plain_app_password_abc" not in get_resp.text

    assert ss.needs_first_run_setup() is False
    assert sm.get_secret("gemini_api_key") == "DUMMY_SECRET_TOKEN_XYZ"
    assert sm.get_secret("google_api_key") == "plain_app_password_abc"


def test_settings_api_accepts_valid_json_oauth(isolated_data_dir: Path) -> None:
    _, client = _make_test_client(isolated_data_dir)
    resp = client.post(
        "/api/settings",
        json={
            "default_mode": "local",
            "google_oauth_json": '{"installed": {"client_id": "cid_999"}}',
        },
    )
    assert resp.status_code == 200
    assert resp.json()["has_google_oauth"] is True
    assert sm.get_json_secret("google_oauth_json")["installed"]["client_id"] == "cid_999"
