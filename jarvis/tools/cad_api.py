"""
cad_api.py — Direct Onshape REST API client and tools for Jarvis.

Queries CAD documents, lists parts, and exports binary millimeter .STL files
into DATA_DIR / "exports" without UI/screen-clicking.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests
from requests.auth import HTTPBasicAuth

from jarvis.core.paths import DATA_DIR
from jarvis.security.secrets_manager import get_secret

ONSHAPE_API_BASE = "https://cad.onshape.com/api"

_DOC_RE = re.compile(r"/documents/([a-fA-F0-9]{24})")
_WID_RE = re.compile(r"/w/([a-fA-F0-9]{24})")
_EID_RE = re.compile(r"/e/([a-fA-F0-9]{24})")


def _get_onshape_auth() -> Tuple[Optional[HTTPBasicAuth], Optional[str]]:
    """Load Onshape Basic Auth credentials from the DPAPI encrypted vault."""
    access_key = get_secret("onshape.access_key").strip()
    secret_key = get_secret("onshape.secret_key").strip()
    if not access_key or not secret_key:
        return None, (
            "Onshape API keys ('onshape.access_key' and 'onshape.secret_key') are not "
            "configured. Add them in HUD Settings -> API Keys."
        )
    return HTTPBasicAuth(access_key, secret_key), None


def parse_onshape_url(url: str) -> Tuple[str, str, str]:
    """Extract (did, wid, eid) 24-char IDs from an Onshape URL."""
    text = (url or "").strip()
    did_m = _DOC_RE.search(text)
    wid_m = _WID_RE.search(text)
    eid_m = _EID_RE.search(text)
    return (
        did_m.group(1) if did_m else "",
        wid_m.group(1) if wid_m else "",
        eid_m.group(1) if eid_m else "",
    )


def _resolve_ids(onshape_url_or_did: str, wid: str = "", eid: str = "") -> Tuple[str, str, str]:
    raw = (onshape_url_or_did or "").strip()
    if "/documents/" in raw or raw.startswith("http"):
        did, p_wid, p_eid = parse_onshape_url(raw)
        return did, (wid.strip() or p_wid), (eid.strip() or p_eid)
    return raw, wid.strip(), eid.strip()


def _onshape_get(
    path: str,
    params: Optional[Dict[str, Any]] = None,
    accept: str = "application/json",
    follow_redirects_with_auth: bool = False,
    timeout: float = 30.0,
) -> requests.Response:
    auth, err = _get_onshape_auth()
    if err or auth is None:
        raise RuntimeError(err or "Missing Onshape credentials.")

    url = f"{ONSHAPE_API_BASE}{path}"
    headers = {"Accept": accept}

    if not follow_redirects_with_auth:
        resp = requests.get(url, auth=auth, params=params, headers=headers, timeout=timeout)
        resp.raise_for_status()
        return resp

    resp = requests.get(
        url,
        auth=auth,
        params=params,
        headers=headers,
        allow_redirects=False,
        timeout=timeout,
    )
    hops = 0
    while resp.status_code in (301, 302, 303, 307, 308) and hops < 5:
        location = resp.headers.get("Location")
        if not location:
            break
        host = (urlparse(location).hostname or "").lower()
        hop_auth = auth if host.endswith("onshape.com") else None
        resp = requests.get(
            location,
            auth=hop_auth,
            headers=headers,
            allow_redirects=False,
            timeout=timeout,
        )
        hops += 1

    resp.raise_for_status()
    return resp


def list_onshape_documents(query: str = "", limit: int = 10) -> Dict[str, Any]:
    """List Onshape CAD documents matching `query`."""
    auth, err = _get_onshape_auth()
    if err or auth is None:
        return {"error": err}

    params: Dict[str, Any] = {"limit": max(1, min(50, int(limit)))}
    if query and query.strip():
        params["q"] = query.strip()

    try:
        resp = _onshape_get("/v10/documents", params=params)
        data = resp.json()
        items = data.get("items", []) if isinstance(data, dict) else []
        docs = [
            {
                "name": item.get("name", ""),
                "id": item.get("id", ""),
                "defaultWorkspaceId": (item.get("defaultWorkspace") or {}).get("id", ""),
            }
            for item in items
        ]
        return {"count": len(docs), "documents": docs}
    except Exception as exc:
        return {"error": f"Failed to list Onshape documents: {exc}"}


def list_onshape_parts(onshape_url_or_did: str, wid: str = "", eid: str = "") -> Dict[str, Any]:
    """List parts (name, partId, material) in an Onshape Part Studio."""
    auth, err = _get_onshape_auth()
    if err or auth is None:
        return {"error": err}

    did, res_wid, res_eid = _resolve_ids(onshape_url_or_did, wid, eid)
    if not (did and res_wid and res_eid):
        return {"error": "Document ID (did), workspace ID (wid), and element ID (eid) are required."}

    try:
        resp = _onshape_get(f"/v6/parts/d/{did}/w/{res_wid}/e/{res_eid}")
        raw_parts = resp.json()
        if not isinstance(raw_parts, list):
            raw_parts = []
        parts = []
        for p in raw_parts:
            mat = p.get("material")
            mat_name = mat.get("displayName", "") if isinstance(mat, dict) else (mat or "")
            parts.append(
                {
                    "name": p.get("name", ""),
                    "partId": p.get("partId", ""),
                    "material": mat_name,
                }
            )
        return {"count": len(parts), "parts": parts}
    except Exception as exc:
        return {"error": f"Failed to list Onshape parts: {exc}"}


def export_onshape_stl(
    onshape_url_or_did: str,
    wid: str = "",
    eid: str = "",
    part_id: str = "",
    filename: str = "",
) -> Dict[str, Any]:
    """Export an Onshape Part Studio or specific part as a binary millimeter .STL file."""
    auth, err = _get_onshape_auth()
    if err or auth is None:
        return {"error": err}

    did, res_wid, res_eid = _resolve_ids(onshape_url_or_did, wid, eid)
    if not (did and res_wid and res_eid):
        return {"error": "Document ID (did), workspace ID (wid), and element ID (eid) are required."}

    pid = (part_id or "").strip()
    if pid:
        endpoint = f"/v6/parts/d/{did}/w/{res_wid}/e/{res_eid}/partid/{pid}/stl"
    else:
        endpoint = f"/v6/partstudios/d/{did}/w/{res_wid}/e/{res_eid}/stl"

    exports_dir: Path = DATA_DIR / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)

    raw_name = (filename or "").strip() or f"{pid or res_eid}.stl"
    safe_name = re.sub(r'[<>:"/\\|?*]+', "_", raw_name)
    if not safe_name.lower().endswith(".stl"):
        safe_name = f"{safe_name}.stl"
    out_path = exports_dir / safe_name

    try:
        resp = _onshape_get(
            endpoint,
            params={"mode": "binary", "units": "millimeter"},
            accept="application/octet-stream",
            follow_redirects_with_auth=True,
            timeout=60.0,
        )
        out_path.write_bytes(resp.content)
        return {
            "ok": True,
            "path": str(out_path),
            "size_bytes": out_path.stat().st_size,
        }
    except Exception as exc:
        return {"error": f"Failed to export Onshape STL: {exc}"}


def register_tools(jarvis: Any) -> List[Any]:
    """Register Onshape CAD API tools on JarvisCore."""
    return [list_onshape_documents, list_onshape_parts, export_onshape_stl]
