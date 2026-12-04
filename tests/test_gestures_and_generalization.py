"""Tests for rotation-invariant gestures, dynamic hardware enumeration, VRAM scaling, and generalization."""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import List

from fastapi.testclient import TestClient
import pytest

import gestures
import local_llm
from main import JarvisCore
from server import create_app
import settings_store as ss
import telemetry
import voice_offline


def _rot_pt(ox: float, oy: float, lx: float, ly: float, rad: float, lz: float = 0.0) -> SimpleNamespace:
    rx = lx * math.cos(rad) - ly * math.sin(rad)
    ry = lx * math.sin(rad) + ly * math.cos(rad)
    return SimpleNamespace(x=ox + rx, y=oy + ry, z=lz)


def _make_synthetic_hand(
    open_palm: bool = True,
    angle_deg: float = 0.0,
    scale: float = 1.0,
    origin: tuple[float, float] = (0.5, 0.5),
) -> List[SimpleNamespace]:
    """Construct 21 synthetic hand landmarks rotated by `angle_deg` and scaled by `scale`."""
    rad = math.radians(angle_deg)
    ox, oy = origin

    def p(lx: float, ly: float) -> SimpleNamespace:
        return _rot_pt(ox, oy, lx * scale, ly * scale, rad)

    lm: List[SimpleNamespace] = [p(0.0, 0.0)] * 21
    # 0: wrist
    lm[0] = p(0.0, 0.0)

    # Finger rays spreading slightly cleanly from wrist (collinear WRIST -> MCP -> PIP -> TIP when open)
    finger_specs = [
        (5, 6, 7, 8, -0.055),    # index
        (9, 10, 11, 12, -0.015), # middle
        (13, 14, 15, 16, 0.025), # ring
        (17, 18, 19, 20, 0.065), # pinky
    ]
    palm_dist = 0.16
    for mcp_i, pip_i, dip_i, tip_i, x_base in finger_specs:
        norm = math.hypot(x_base, palm_dist)
        ux, uy = x_base / norm, palm_dist / norm
        # Wrist -> MCP (positive direction along +y before rotation)
        mx, my = ux * palm_dist, -uy * palm_dist
        lm[mcp_i] = p(mx, my)
        # Continue outward along metacarpal vector (wrist->mcp)
        vx, vy = ux, -uy
        px_, py_ = mx + vx * 0.06, my + vy * 0.06
        lm[pip_i] = p(px_, py_)
        if open_palm:
            lm[dip_i] = p(mx + vx * 0.10, my + vy * 0.10)
            lm[tip_i] = p(mx + vx * 0.14, my + vy * 0.14)
        else:
            # Curl sharply back toward palm center (joint angle < 90 deg)
            lm[dip_i] = p(mx - vx * 0.03, my - vy * 0.04)
            lm[tip_i] = p(mx - vx * 0.05, my - vy * 0.07)

    # Thumb landmarks (1..4) well away from index tip on open palm
    lm[1] = p(-0.06, -0.04)
    lm[2] = p(-0.10, -0.09)
    lm[3] = p(-0.13, -0.14)
    lm[4] = p(-0.16, -0.18) if open_palm else p(-0.03, -0.13)
    return lm


def test_gesture_rotation_invariant_classification_confidence_and_stabilizer() -> None:
    # 1) Tilted and rotated open palms and closed fists classify identically regardless of rotation
    for angle in (0.0, 42.0, 90.0, 145.0, -75.0):
        open_res = gestures.classify_hand_landmarks(_make_synthetic_hand(open_palm=True, angle_deg=angle))
        assert open_res["valid"] is True
        assert open_res["is_open_palm"] is True
        assert open_res["label"] == "OPEN_PALM"

        fist_res = gestures.classify_hand_landmarks(_make_synthetic_hand(open_palm=False, angle_deg=angle))
        assert fist_res["valid"] is True
        assert fist_res["is_fist"] is True
        assert fist_res["label"] == "CLOSED_FIST"

    # 2) Confidence gate & minimum palm_size gate reject noisy frames
    low_conf = gestures.classify_hand_landmarks(_make_synthetic_hand(open_palm=True), confidence=0.60)
    assert low_conf["valid"] is False
    assert low_conf["label"] == "LOW_CONFIDENCE"

    tiny_palm = gestures.classify_hand_landmarks(_make_synthetic_hand(open_palm=True, scale=0.15), confidence=0.95)
    assert tiny_palm["valid"] is False
    assert tiny_palm["label"] == "LOW_CONFIDENCE"

    # 3) LandmarkSmoother EMA reduces frame-to-frame jitter smoothly
    smoother = gestures.LandmarkSmoother(alpha=0.40)
    base_hand = _make_synthetic_hand(open_palm=True)
    smoother.smooth(base_hand)
    spiked = _make_synthetic_hand(open_palm=True)
    spiked[8] = SimpleNamespace(x=base_hand[8].x + 0.10, y=base_hand[8].y, z=0.0)
    smoothed = smoother.smooth(spiked)
    assert abs(smoothed[8].x - (base_hand[8].x + 0.04)) < 1e-6

    # 4) GestureStabilizer blocks 1-2 frame glitch, requires 5 consecutive frames, and enforces cooldown
    stab = gestures.GestureStabilizer(min_consecutive=5, cooldown_sec=0.70)
    for t in range(5):
        assert stab.update("OPEN_PALM", now=float(t) * 0.03) in ("IDLE", "OPEN_PALM")
    assert stab.stable_label == "OPEN_PALM"

    # 2-frame glitch of CLOSED_FIST must NOT overwrite stable OPEN_PALM
    assert stab.update("CLOSED_FIST", now=1.00) == "OPEN_PALM"
    assert stab.update("CLOSED_FIST", now=1.03) == "OPEN_PALM"
    assert stab.update("OPEN_PALM", now=1.06) == "OPEN_PALM"

    # 5 steady frames DO switch state & allow trigger once
    for i in range(4):
        assert stab.update("CLOSED_FIST", now=2.00 + i * 0.03) == "OPEN_PALM"
    assert stab.update("CLOSED_FIST", now=2.12) == "CLOSED_FIST"

    assert stab.can_trigger("click", now=2.12) is True
    assert stab.can_trigger("click", now=2.35) is False  # Blocked within 0.70s cooldown
    assert stab.can_trigger("click", now=2.90) is True


def test_camera_and_microphone_enumeration_graceful_on_missing_or_duplicated_hardware(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Empty / no cameras on system -> never raises, gestures remain disabled cleanly
    monkeypatch.setattr(gestures, "cv2_enumerate_cameras", None)

    class ClosedCap:
        def isOpened(self) -> bool:
            return False

        def release(self) -> None:
            pass

    monkeypatch.setattr(gestures.cv2, "VideoCapture", lambda *a, **kw: ClosedCap())
    assert gestures.list_available_cameras() == []
    assert gestures.resolve_gesture_camera() is None

    j = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    ctrl = gestures.HandGestureController(j)
    res = ctrl.start()
    assert res["status"] == "disabled"
    assert ctrl.active is False

    # 2) Deduplication across DirectShow + Media Foundation backends
    fake_cec = SimpleNamespace(
        enumerate_cameras=lambda backend: (
            [SimpleNamespace(index=0, backend=backend, name="Integrated Webcam", path="\\\\?\\usb#cam1#{guid1}")]
            if backend == gestures.cv2.CAP_DSHOW
            else [SimpleNamespace(index=1, backend=backend, name="Integrated Webcam", path="\\\\?\\usb#cam1#{guid2}")]
        )
    )
    monkeypatch.setattr(gestures, "cv2_enumerate_cameras", fake_cec)
    cams = gestures.list_available_cameras()
    assert len(cams) == 1
    assert cams[0]["name"] == "Integrated Webcam"
    assert cams[0]["backend"] == int(gestures.cv2.CAP_DSHOW)

    # 3) Microphone deduplication + graceful empty/unplugged fallback
    import sounddevice as sd

    monkeypatch.setattr(
        sd,
        "query_hostapis",
        lambda: [{"name": "MME"}, {"name": "Windows DirectSound"}, {"name": "Windows WASAPI"}],
    )
    monkeypatch.setattr(
        sd,
        "query_devices",
        lambda: [
            {"index": 0, "hostapi": 0, "name": "Microsoft Sound Mapper - Input", "max_input_channels": 2},
            {"index": 1, "hostapi": 0, "name": "Microphone Array (USB Audio De", "max_input_channels": 2},
            {"index": 5, "hostapi": 2, "name": "Microphone Array (USB Audio Device)", "max_input_channels": 2, "default_samplerate": 48000},
            {"index": 6, "hostapi": 1, "name": "Microphone Array (USB Audio Device)", "max_input_channels": 2, "default_samplerate": 44100},
            {"index": 7, "hostapi": 2, "name": "Speakers (Out)", "max_input_channels": 0, "max_output_channels": 2},
        ],
    )
    mics = voice_offline.list_input_microphones()
    assert len(mics) == 1
    assert mics[0]["index"] == 5
    assert mics[0]["hostapi"] == "Windows WASAPI"
    assert voice_offline.resolve_input_microphone("Microphone Array (USB Audio Device)") == 5
    assert voice_offline.resolve_input_microphone("Unplugged Headset") is None

    # Broken audio backend must never raise
    monkeypatch.setattr(sd, "query_devices", lambda: (_ for _ in ()).throw(RuntimeError("PortAudio offline")))
    assert voice_offline.list_input_microphones() == []
    assert voice_offline.resolve_input_microphone("Anything") is None


def test_enable_onshape_gates_tools_and_fresh_defaults_are_portable(isolated_data_dir: Path) -> None:
    defaults = ss.default_settings()
    assert defaults["gestures_enabled"] is False
    assert defaults["enabled_plugins"]["gestures"] is False
    assert defaults["enable_onshape"] is False
    assert defaults["enabled_plugins"]["cad_api"] is False
    assert defaults["doc_search_folders"] == []
    assert "D:\\" not in json.dumps(defaults)

    # Fresh JarvisCore with enable_onshape=False omits Onshape tools everywhere
    j_off = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    j_off.load_modules()
    off_map = j_off.get_offline_tool_map()
    for tool_name in ("list_onshape_documents", "list_onshape_parts", "export_onshape_stl"):
        assert tool_name not in off_map
        assert tool_name not in j_off.tool_registry

    # Opt-in enable_onshape=True registers Onshape tools cleanly
    ss.save_settings({"enable_onshape": True})
    j_on = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    j_on.load_modules()
    on_map = j_on.get_offline_tool_map()
    for tool_name in ("list_onshape_documents", "list_onshape_parts", "export_onshape_stl"):
        assert tool_name in on_map
        assert tool_name in j_on.tool_registry


def test_hardware_and_ollama_endpoints_plus_vram_generalization(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import requests

    # 1) CPU / iGPU fallback (no NVIDIA GPU) never crashes and scales num_ctx cleanly by RAM
    monkeypatch.setattr(telemetry, "_get_gpu_metrics", lambda: None)
    monkeypatch.setattr(telemetry.psutil, "sensors_battery", lambda: None)
    monkeypatch.setattr(telemetry.psutil, "virtual_memory", lambda: SimpleNamespace(total=16 * (1024 ** 3)))
    assert telemetry.get_local_power_profile()["num_ctx"] == 8192

    # High-VRAM 16 GB GPU scales num_ctx up to 16384 on AC
    monkeypatch.setattr(telemetry, "_get_gpu_metrics", lambda: {"vram_total_gb": 16.0})
    assert telemetry.get_local_power_profile()["num_ctx"] == 16384

    # Low-VRAM 4 GB GPU stays conservative
    monkeypatch.setattr(telemetry, "_get_gpu_metrics", lambda: {"vram_total_gb": 4.0})
    assert telemetry.get_local_power_profile()["num_ctx"] == 4096

    # 2) list_ollama_models degrades cleanly when Ollama offline
    monkeypatch.setattr(requests, "get", lambda *a, **kw: (_ for _ in ()).throw(ConnectionError("offline")))
    down = local_llm.list_ollama_models()
    assert down["installed"] is False
    assert down["models"] == []

    # 3) New HTTP endpoints require session token and return expected schemas
    monkeypatch.setattr(gestures, "list_available_cameras", lambda: [])
    monkeypatch.setattr(voice_offline, "list_input_microphones", lambda: [])

    j = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    app = create_app(j)
    unauth = TestClient(app)
    assert unauth.get("/api/hardware/cameras").status_code == 401
    assert unauth.get("/api/hardware/microphones").status_code == 401
    assert unauth.get("/api/ollama/models").status_code == 401

    auth = TestClient(app, headers={"X-Jarvis-Session-Token": j.hud_session_token})
    r_cam = auth.get("/api/hardware/cameras")
    assert r_cam.status_code == 200
    assert r_cam.json()["cameras"] == []

    r_mic = auth.get("/api/hardware/microphones")
    assert r_mic.status_code == 200
    assert r_mic.json()["microphones"] == []

    r_ol = auth.get("/api/ollama/models")
    assert r_ol.status_code == 200
    assert r_ol.json()["installed"] is False


def test_control_camera_gestures_cloud_local_and_lifecycle(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ollama._utils import convert_function_to_tool
    import actions

    # 1) Primitive signature converts cleanly for Ollama & Gemini
    schema = convert_function_to_tool(actions.control_camera_gestures)
    assert schema is not None

    # 2) Registered in BOTH Cloud Gemini tool_declarations AND Local get_offline_tool_map()
    #    even when gestures_enabled=False on fresh install
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    j.load_modules()

    off_map = j.get_offline_tool_map()
    assert "control_camera_gestures" in off_map
    assert convert_function_to_tool(off_map["control_camera_gestures"]) is not None

    cloud_decl_names = [
        decl.name
        for tool in j.tool_declarations
        for decl in (tool.function_declarations or [])
    ]
    assert "control_camera_gestures" in cloud_decl_names

    tool_fn = off_map["control_camera_gestures"]

    # 3) Missing camera returns calm message and keeps gestures disabled
    monkeypatch.setattr(gestures, "list_available_cameras", lambda: [])
    no_cam_msg = tool_fn(action="start")
    assert "No camera detected" in no_cam_msg
    assert ss.load_settings()["gestures_enabled"] is False

    # 4) Auto-picks first camera when none saved, starts worker, saves settings, and broadcasts telemetry
    fake_cam = {"index": 1, "backend": 700, "name": "Test USB Webcam", "path": ""}
    monkeypatch.setattr(gestures, "list_available_cameras", lambda: [fake_cam])

    events: list[dict] = []
    monkeypatch.setattr(j, "_broadcast_async", lambda payload: events.append(payload))

    started_calls: list[dict] = []

    class FakeController:
        def __init__(self) -> None:
            self.active = False
            self.mode = "auto"

        def start(self, **kwargs):
            started_calls.append(kwargs)
            self.active = True
            return {"status": "started", "camera_source": fake_cam["name"], "camera": fake_cam}

        def stop(self):
            self.active = False
            return {"status": "stopped"}

    j.gesture_controller = FakeController()

    start_msg = tool_fn(action="start")
    assert "started" in start_msg.lower()
    assert fake_cam["name"] in start_msg
    assert started_calls and started_calls[-1]["camera_source"] == fake_cam["name"]

    saved_after_start = ss.load_settings()
    assert saved_after_start["gestures_enabled"] is True
    assert saved_after_start["gesture_camera_name"] == fake_cam["name"]
    assert saved_after_start["gesture_camera_index"] == 1
    assert any(
        ev.get("type") == "telemetry" and ev["data"]["jarvis"]["gestures_active"] is True
        for ev in events
    )

    # 5) Status and Stop clean up cleanly
    assert "ACTIVE" in tool_fn(action="status")

    stop_msg = tool_fn(action="stop")
    assert "stopped" in stop_msg.lower()
    assert j.gesture_controller.active is False
    assert ss.load_settings()["gestures_enabled"] is False
    assert events[-1]["type"] == "telemetry"
    assert events[-1]["data"]["jarvis"]["gestures_active"] is False

    # 6) OpenCV/MediaPipe startup error returns readable message instead of silent failure
    class BrokenController(FakeController):
        def start(self, **kwargs):
            return {"error": "Failed to open camera (in use by another app)."}

    j.gesture_controller = BrokenController()
    err_msg = tool_fn(action="start")
    assert "Failed to start camera gestures:" in err_msg
    assert "in use by another app" in err_msg
    assert ss.load_settings()["gestures_enabled"] is False
