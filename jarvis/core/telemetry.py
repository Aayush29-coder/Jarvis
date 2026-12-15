"""
telemetry.py — Zero-token live hardware and Jarvis diagnostics telemetry.

Collects CPU, RAM, battery (via psutil), NVIDIA GPU/VRAM/temperature (via
pynvml, degrading cleanly to None on non-NVIDIA systems), and live Jarvis
subsystem state without consuming any cloud API tokens.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Dict, Optional, Tuple

import psutil

from jarvis.core.paths import DATA_DIR, DB_PATH

try:
    import pynvml  # type: ignore
    _HAS_PYNVML = True
except Exception:
    pynvml = None
    _HAS_PYNVML = False

_NVML_READY = False
_NVML_FAILED = False
_OLLAMA_CACHE: Dict[str, Any] = {"ts": 0.0, "val": False}


def _init_nvml() -> bool:
    global _NVML_READY, _NVML_FAILED
    if _NVML_READY:
        return True
    if _NVML_FAILED or not _HAS_PYNVML or pynvml is None:
        return False
    try:
        pynvml.nvmlInit()
        _NVML_READY = True
        return True
    except Exception:
        _NVML_FAILED = True
        return False


def _get_gpu_metrics() -> Optional[Dict[str, Any]]:
    if not _init_nvml() or pynvml is None:
        return None
    try:
        handle = pynvml.nvmlDeviceGetHandleByIndex(0)
        name_raw = pynvml.nvmlDeviceGetName(handle)
        name = name_raw.decode("utf-8", errors="ignore") if isinstance(name_raw, bytes) else str(name_raw)
        util = pynvml.nvmlDeviceGetUtilizationRates(handle)
        mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
        temp = pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU)
        return {
            "gpu_name": name,
            "name": name,
            "utilization_pct": int(util.gpu),
            "vram_used_mb": round(mem.used / (1024 * 1024), 1),
            "vram_total_mb": round(mem.total / (1024 * 1024), 1),
            "vram_used_gb": round(mem.used / (1024 ** 3), 2),
            "vram_total_gb": round(mem.total / (1024 ** 3), 2),
            "temp_c": int(temp),
        }
    except Exception:
        return None


def _get_memory_turn_count() -> int:
    if not DB_PATH.exists():
        return 0
    try:
        conn = sqlite3.connect(str(DB_PATH), timeout=1.0)
        try:
            row = conn.execute("SELECT COUNT(*) FROM turns").fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except Exception:
        return 0


def _get_ollama_status(config: Optional[Dict[str, Any]] = None) -> bool:
    now = time.monotonic()
    if now - _OLLAMA_CACHE["ts"] < 3.0:
        return bool(_OLLAMA_CACHE["val"])
    try:
        from jarvis.core.local_llm import is_ollama_available
        avail = bool(is_ollama_available(timeout=0.5, config=config))
    except Exception:
        avail = False
    _OLLAMA_CACHE["ts"] = now
    _OLLAMA_CACHE["val"] = avail
    return avail


def _get_mcp_counts() -> Dict[str, int]:
    configured = 0
    connected = 0
    mcp_path = DATA_DIR / "mcp_servers.json"
    if mcp_path.exists():
        try:
            data = json.loads(mcp_path.read_text(encoding="utf-8"))
            servers = data.get("servers", {}) if isinstance(data, dict) else {}
            configured = sum(
                1 for v in servers.values() if isinstance(v, dict) and not v.get("disabled")
            )
        except Exception:
            pass
    try:
        import jarvis.core.mcp_client as mcp_client
        mgr = getattr(mcp_client, "_DEFAULT_MANAGER", None)
        if mgr is not None:
            connected = len(getattr(mgr, "_sessions", {}))
    except Exception:
        pass
    return {"configured": configured, "connected": connected}


def is_on_battery() -> bool:
    """Return True only when running unplugged on a laptop battery."""
    try:
        batt = psutil.sensors_battery()
        return bool(batt is not None and batt.power_plugged is False)
    except Exception:
        return False


def _resolve_vram_ctx_limits() -> Tuple[int, int, Optional[float]]:
    """Scale AC/battery Ollama num_ctx cleanly by detected GPU VRAM (or system RAM fallback)."""
    gpu = _get_gpu_metrics()
    if gpu is not None:
        vram_gb = float(gpu.get("vram_total_gb") or 0.0)
        if vram_gb >= 11.5:
            return 16384, 8192, vram_gb
        if vram_gb >= 5.5:
            return 8192, 6144, vram_gb
        return 4096, 4096, vram_gb

    try:
        ram_gb = psutil.virtual_memory().total / (1024 ** 3)
    except Exception:
        ram_gb = 8.0
    if ram_gb >= 12.0:
        return 8192, 6144, None
    return 4096, 4096, None


def get_local_power_profile() -> Dict[str, Any]:
    """Return live AC vs. battery and GPU VRAM-aware scaling parameters for local vision/LLM."""
    ac_ctx, bat_ctx, vram_gb = _resolve_vram_ctx_limits()
    if is_on_battery():
        return {
            "mode": "battery",
            "vision_max_px": 768,
            "vision_jpeg_quality": 75,
            "vision_num_predict": 120,
            "agent_num_predict": 180,
            "num_ctx": bat_ctx,
            "keep_alive": "2m",
            "vram_total_gb": vram_gb,
        }
    return {
        "mode": "ac",
        "vision_max_px": 1024,
        "vision_jpeg_quality": 82,
        "vision_num_predict": 220,
        "agent_num_predict": 320,
        "num_ctx": ac_ctx,
        "keep_alive": "5m",
        "vram_total_gb": vram_gb,
    }


def get_telemetry_snapshot(jarvis: Any = None) -> Dict[str, Any]:
    """Return a JSON-serializable hardware + Jarvis diagnostics snapshot (0 API tokens)."""
    cpu_pct = round(float(psutil.cpu_percent(interval=None)), 1)
    vm = psutil.virtual_memory()
    ram_used_gb = round(vm.used / (1024 ** 3), 2)
    ram_total_gb = round(vm.total / (1024 ** 3), 2)

    batt = None
    try:
        b = psutil.sensors_battery()
        if b is not None:
            batt = {
                "percent": round(float(b.percent), 1),
                "plugged": bool(b.power_plugged),
            }
    except Exception:
        batt = None

    gpu = _get_gpu_metrics()

    cfg = getattr(jarvis, "config", None) if jarvis is not None else None
    state = getattr(jarvis, "state", "ASLEEP") if jarvis is not None else "ASLEEP"
    muted = bool(getattr(jarvis, "muted", False)) if jarvis is not None else False
    offline_mode = bool(getattr(jarvis, "offline_mode", False)) if jarvis is not None else False
    api_ready = bool(getattr(jarvis, "api_key_ready", False)) if jarvis is not None else False
    ollama_ready = _get_ollama_status(cfg)

    local_model_name = "qwen3.5:4b"
    try:
        from jarvis.core.local_llm import _load_ollama_settings
        local_model_name = _load_ollama_settings(cfg)["model"]
    except Exception:
        pass

    if offline_mode or (not api_ready and ollama_ready):
        active_brain = "local"
        active_model = local_model_name
    else:
        active_brain = "cloud"
        try:
            from jarvis.core.model_router import select_cloud_model
            from jarvis.core.settings_store import load_settings
            st = getattr(jarvis, "settings", None)
            if not isinstance(st, dict):
                st = load_settings()
            cloud_mode = str(st.get("cloud_model_mode") or "auto")
            active_model = select_cloud_model("", cloud_mode)
        except Exception:
            active_model = "gemini-3.5-flash-lite"

    gc = getattr(jarvis, "gesture_controller", None) if jarvis is not None else None
    gestures_active = bool(gc and getattr(gc, "active", False))
    if gc is not None:
        raw_gm = str(getattr(gc, "mode", "desktop") or "desktop").strip().lower()
        gesture_mode = "desktop" if raw_gm in ("", "auto", "off") else raw_gm
    else:
        gesture_mode = "off"

    mcp_counts = _get_mcp_counts()
    turns_count = _get_memory_turn_count()

    has_onshape = False
    try:
        from jarvis.security.secrets_manager import get_secret
        has_onshape = bool(get_secret("onshape.access_key"))
    except Exception:
        pass

    profile_mode = get_local_power_profile()["mode"]

    return {
        "timestamp": time.time(),
        "power_profile": profile_mode,
        "hardware": {
            "cpu_pct": cpu_pct,
            "ram_used_gb": ram_used_gb,
            "ram_total_gb": ram_total_gb,
            "ram_pct": round(float(vm.percent), 1),
            "battery": batt,
            "gpu": gpu,
        },
        "jarvis": {
            "state": state,
            "muted": muted,
            "offline_mode": offline_mode,
            "power_profile": profile_mode,
            "active_brain": active_brain,
            "active_model": active_model,
            "ollama_loaded": ollama_ready,
            "memory_turns": turns_count,
            "mcp_connected": mcp_counts["connected"],
            "mcp_configured": mcp_counts["configured"],
            "gestures_active": gestures_active,
            "gesture_mode": gesture_mode,
            "wake_word_active": jarvis is not None,
            "onshape_configured": has_onshape,
        },
    }
