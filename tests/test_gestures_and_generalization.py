"""Tests for rotation-invariant gestures, dynamic hardware enumeration, VRAM scaling, and generalization."""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import List

from fastapi.testclient import TestClient
import pytest

from jarvis.vision import gestures
from jarvis.core import local_llm
from main import JarvisCore
from jarvis.core.server import create_app
import jarvis.core.settings_store as ss
from jarvis.core import telemetry
from jarvis.voice import voice_offline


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
    from jarvis.tools import actions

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


def test_camera_cache_dshow_priority_timeout_and_ws_ping(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import jarvis.core.server as srv

    calls: list[int] = []

    def fake_enum(backend: int):
        calls.append(int(backend))
        if backend == gestures.cv2.CAP_DSHOW:
            return [SimpleNamespace(index=0, backend=backend, name="Fast DSHOW Cam", path="p0")]
        return [SimpleNamespace(index=1, backend=backend, name="Slow MSMF Cam", path="p1")]

    monkeypatch.setattr(gestures, "cv2_enumerate_cameras", SimpleNamespace(enumerate_cameras=fake_enum))

    # Clear cache first, then call twice within 15s (enumerates both MSMF and DSHOW and caches result)
    cams1 = gestures.list_available_cameras(force_refresh=True)
    cams2 = gestures.list_available_cameras(force_refresh=False)
    assert len(cams1) == 2
    assert {c["name"] for c in cams1} == {"Fast DSHOW Cam", "Slow MSMF Cam"}
    assert set(calls) == {int(gestures.cv2.CAP_MSMF), int(gestures.cv2.CAP_DSHOW)}
    assert len(calls) == 2
    assert cams2 == cams1

    # force_refresh=True queries both backends again
    gestures.list_available_cameras(force_refresh=True)
    assert len(calls) == 4

    # Unhandled outer failure logs to crash.log instead of crashing
    monkeypatch.setattr(gestures, "_CAMERA_CACHE", {"ts": 0.0, "cameras": None, "backend_obj_id": None})
    monkeypatch.setattr(gestures, "cv2_enumerate_cameras", SimpleNamespace(enumerate_cameras=lambda b: []))
    monkeypatch.setattr(gestures.cv2, "VideoCapture", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    # trigger outer block exception via broken _camera_dedupe_key
    monkeypatch.setattr(
        gestures,
        "cv2_enumerate_cameras",
        SimpleNamespace(enumerate_cameras=lambda b: [SimpleNamespace(index="bad", name="X", path="")]),
    )
    assert gestures.list_available_cameras(force_refresh=True) == []
    assert (isolated_data_dir / "crash.log").exists()

    # Non-blocking 4s timeout guard returns structured error without hanging event loop
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    app = srv.create_app(j)
    auth = TestClient(app, headers={"X-Jarvis-Session-Token": j.hud_session_token})

    async def fake_wait_for(awaitable, timeout=None):
        if hasattr(awaitable, "close"):
            awaitable.close()
        raise asyncio.TimeoutError()

    monkeypatch.setattr(srv.asyncio, "wait_for", fake_wait_for)
    r_to = auth.get("/api/hardware/cameras?refresh=1")
    assert r_to.status_code == 200
    assert r_to.json()["ok"] is False
    assert "timed out" in r_to.json()["error"].lower()
    monkeypatch.undo()

    # Verify /ws/telemetry handles ping -> pong cleanly
    with TestClient(app).websocket_connect("/ws/telemetry") as ws:
        ws.send_text(json.dumps({"type": "auth", "token": j.hud_session_token}))
        first = json.loads(ws.receive_text())
        assert first["type"] in {"logs_init", "telemetry"}
        ws.send_text(json.dumps({"type": "ping"}))
        seen_types = set()
        for _ in range(5):
            msg = json.loads(ws.receive_text())
            seen_types.add(msg["type"])
            if "pong" in seen_types:
                break
        assert "pong" in seen_types


def test_one_euro_filter_3d_metric_pinch_monotonic_ts_and_packaging(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) OneEuroFilter: damps high-frequency jitter AND tracks rapid step faster than flat low-pass
    f = gestures.OneEuroFilter(min_cutoff=1.0, beta=0.04, d_cutoff=1.0)
    stationary_out = []
    t = 0.0
    for idx in range(25):
        t += 1.0 / 30.0
        raw = 0.5 + (0.04 if idx % 2 == 0 else -0.04)
        stationary_out.append(f.filter(raw, t))
    jitter_amp = max(stationary_out[-8:]) - min(stationary_out[-8:])
    assert jitter_amp < 0.045  # Strictly damped well below 0.08 peak-to-peak input jitter

    # Rapid step change: compare OneEuroFilter response vs low-pass fixed alpha=0.16
    f_step = gestures.OneEuroFilter(min_cutoff=1.0, beta=0.04, d_cutoff=1.0)
    f_step.filter(0.0, 0.0)
    ema_val = 0.0
    one_euro_val = 0.0
    for step_i in range(1, 5):
        ts = step_i * (1.0 / 30.0)
        one_euro_val = f_step.filter(1.0, ts)
        ema_val = 0.16 * 1.0 + 0.84 * ema_val
    assert one_euro_val > ema_val

    f_step.reset()
    assert f_step.x_prev is None

    # 2) Metric 3D Pinch Detector: scale-invariant & hysteresis (engage < 0.28, release > 0.38)
    def _world_for_pinch(tip_dist_m: float, scale: float = 1.0) -> List[SimpleNamespace]:
        pts = [SimpleNamespace(x=0.0, y=0.0, z=0.0) for _ in range(21)]
        pts[0] = SimpleNamespace(x=0.0, y=0.0, z=0.0)
        pts[9] = SimpleNamespace(x=0.0, y=0.09 * scale, z=0.0)
        pts[4] = SimpleNamespace(x=0.0, y=0.05 * scale, z=0.01 * scale)
        pts[8] = SimpleNamespace(x=tip_dist_m * scale, y=0.05 * scale, z=0.01 * scale)
        return pts

    r_s1 = gestures.compute_metric_pinch_ratio(_world_for_pinch(0.022, scale=1.0))
    r_s2 = gestures.compute_metric_pinch_ratio(_world_for_pinch(0.022, scale=2.5))
    assert r_s1 is not None and r_s2 is not None
    assert abs(r_s1 - r_s2) < 1e-6  # Metric palm-normalized ratio is strictly scale-invariant

    det = gestures.MetricPinchDetector(engage_thresh=0.28, release_thresh=0.38)
    assert det.update(0.32) is False  # In deadband before engaging -> stays False
    assert det.update(0.24) is True   # Below 0.28 -> engages pinch
    assert det.update(0.32) is True   # In deadband [0.28, 0.38] -> holds pinched (no chatter)
    assert det.update(0.36) is True   # Still <= 0.38 -> stays engaged
    assert det.update(0.41) is False  # Above 0.38 -> releases cleanly

    # 3) Sliding-window preset hold lengths (Strict=7, Balanced=5, Fast=3) & 0.7s cooldown
    assert gestures.SENSITIVITY_PRESETS["strict"]["min_consecutive"] == 7
    assert gestures.SENSITIVITY_PRESETS["balanced"]["min_consecutive"] == 5
    assert gestures.SENSITIVITY_PRESETS["fast"]["min_consecutive"] == 3
    for preset_name, expected_hold in (("strict", 7), ("balanced", 5), ("fast", 3)):
        stab = gestures.GestureStabilizer(
            min_consecutive=gestures.SENSITIVITY_PRESETS[preset_name]["min_consecutive"],
            cooldown_sec=gestures.SENSITIVITY_PRESETS[preset_name]["cooldown_sec"],
        )
        for k in range(expected_hold - 1):
            assert stab.update("THUMB_UP", now=float(k) * 0.03) == "IDLE"
        assert stab.update("THUMB_UP", now=float(expected_hold) * 0.03) == "THUMB_UP"
        assert stab.can_trigger("thumb_up", now=5.0) is True
        assert stab.can_trigger("thumb_up", now=5.4) is False
        assert stab.can_trigger("thumb_up", now=5.75) is True

    # 4) Monotonic timestamp helper never returns <= prev_ts
    prev_ts = 1000
    assert gestures.next_monotonic_timestamp_ms(prev_ts, now_s=0.5) == 1001
    assert gestures.next_monotonic_timestamp_ms(prev_ts, now_s=1.0) == 1001
    assert gestures.next_monotonic_timestamp_ms(prev_ts, now_s=2.5) == 2500

    # 5) Wide active zone margin (0.07..0.93), 16:9 proportional downscale (1280x720 -> 640x360), missing model guard & spec packaging
    import numpy as np

    assert gestures.ACTIVE_ZONE_MARGIN == 0.07
    assert gestures.ACTIVE_ZONE_MIN == pytest.approx(0.07)
    assert gestures.ACTIVE_ZONE_MAX == pytest.approx(0.93)
    assert gestures.is_in_active_zone(SimpleNamespace(x=0.50, y=0.50)) is True
    assert gestures.is_in_active_zone(SimpleNamespace(x=0.10, y=0.50)) is True
    assert gestures.is_in_active_zone(SimpleNamespace(x=0.05, y=0.50)) is False
    assert gestures.is_in_active_zone(SimpleNamespace(x=0.50, y=0.95)) is False

    wide_frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    downscaled_rgb = gestures.prepare_mediapipe_frame(wide_frame, target_width=640)
    assert downscaled_rgb.shape == (360, 640, 3)

    # _open_gesture_camera requests 1280x720 MJPG @ 30fps and falls back cleanly if 720p is rejected
    class _FakeCap:
        def __init__(self, idx, backend=None):
            self.props = {gestures.cv2.CAP_PROP_FRAME_WIDTH: 640, gestures.cv2.CAP_PROP_FRAME_HEIGHT: 480}
            self.set_calls = []

        def isOpened(self):
            return True

        def set(self, prop, val):
            self.set_calls.append((prop, val))
            if prop == gestures.cv2.CAP_PROP_FRAME_WIDTH and int(val) == 1280:
                # Simulate camera rejecting 1280x720
                self.props[gestures.cv2.CAP_PROP_FRAME_WIDTH] = 640
            elif prop == gestures.cv2.CAP_PROP_FRAME_HEIGHT and int(val) == 720:
                self.props[gestures.cv2.CAP_PROP_FRAME_HEIGHT] = 480
            else:
                self.props[prop] = val
            return True

        def get(self, prop):
            return self.props.get(prop, 0)

    monkeypatch.setattr(gestures.cv2, "VideoCapture", _FakeCap)
    fake_cap = gestures._open_gesture_camera({"index": 0, "backend": gestures.cv2.CAP_DSHOW, "name": "FakeCam"})
    assert fake_cap is not None
    assert (gestures.cv2.CAP_PROP_FRAME_WIDTH, 1280) in fake_cap.set_calls
    assert (gestures.cv2.CAP_PROP_FRAME_WIDTH, 960) in fake_cap.set_calls
    assert fake_cap.get(gestures.cv2.CAP_PROP_FRAME_WIDTH) == 960
    assert fake_cap.get(gestures.cv2.CAP_PROP_FRAME_HEIGHT) == 540
    assert fake_cap.get(gestures.cv2.CAP_PROP_BUFFERSIZE) == 1
    assert fake_cap.get(gestures.cv2.CAP_PROP_FPS) == 30

    missing_path = isolated_data_dir / "nonexistent_gesture_recognizer.task"
    monkeypatch.setattr(gestures, "GESTURE_MODEL_PATH", missing_path)
    with pytest.raises(FileNotFoundError, match="gesture_recognizer.task"):
        gestures._get_gesture_model_bytes()

    spec_text = (Path(__file__).resolve().parent.parent / "apps" / "windows" / "packaging" / "jarvis.spec").read_text(encoding="utf-8")
    assert "models/gesture_recognizer.task" in spec_text
    assert '"mediapipe"' in spec_text


def test_gesture_click_cursor_stability_and_teleport_guard(monkeypatch, isolated_data_dir):
    """Click stabilization guarantees: no move flags on click, knuckle anchor, pre-pinch/post-click freeze, and 1-frame teleport rejection."""
    from jarvis.tools import actions
    from jarvis.vision import gestures

    # 1) _hw_mouse_button without coordinates emits strictly pure button flags (zero move/absolute flags, dx=dy=0)
    sent_mouse: list[tuple[int, int, int, int]] = []
    monkeypatch.setattr(
        actions,
        "_hw_send_mouse",
        lambda flags, px=0, py=0, mouse_data=0: sent_mouse.append((flags, px, py, mouse_data)),
    )
    for btn, down, expected_flag in (
        ("left", True, actions.MOUSEEVENTF_LEFTDOWN),
        ("left", False, actions.MOUSEEVENTF_LEFTUP),
        ("right", True, actions.MOUSEEVENTF_RIGHTDOWN),
        ("right", False, actions.MOUSEEVENTF_RIGHTUP),
    ):
        actions._hw_mouse_button(btn, down)
        flags, px, py, _ = sent_mouse[-1]
        assert flags == expected_flag
        assert (flags & (actions.MOUSEEVENTF_MOVE | actions.MOUSEEVENTF_ABSOLUTE)) == 0
        assert (px, py) == (0, 0)

    def _make_hand2d(
        idx_mcp=(0.50, 0.45),
        mid_mcp=(0.54, 0.45),
        idx_tip=(0.50, 0.25),
        mid_tip=(0.54, 0.25),
        wrist=(0.50, 0.58),
    ):
        pts = [SimpleNamespace(x=0.50, y=0.50, z=0.0) for _ in range(21)]
        pts[0] = SimpleNamespace(x=wrist[0], y=wrist[1], z=0.0)
        pts[4] = SimpleNamespace(x=0.44, y=0.45, z=0.0)
        pts[5] = SimpleNamespace(x=idx_mcp[0], y=idx_mcp[1], z=0.0)
        pts[6] = SimpleNamespace(x=idx_mcp[0], y=idx_mcp[1] - 0.06, z=0.0)
        pts[7] = SimpleNamespace(x=idx_mcp[0], y=idx_mcp[1] - 0.12, z=0.0)
        pts[8] = SimpleNamespace(x=idx_tip[0], y=idx_tip[1], z=0.0)
        pts[9] = SimpleNamespace(x=mid_mcp[0], y=mid_mcp[1], z=0.0)
        pts[10] = SimpleNamespace(x=mid_mcp[0], y=mid_mcp[1] - 0.06, z=0.0)
        pts[11] = SimpleNamespace(x=mid_mcp[0], y=mid_mcp[1] - 0.12, z=0.0)
        pts[12] = SimpleNamespace(x=mid_tip[0], y=mid_tip[1], z=0.0)
        return pts

    def _make_world(left_ratio: float, right_ratio: float):
        w = [SimpleNamespace(x=0.0, y=0.0, z=0.0) for _ in range(21)]
        w[9] = SimpleNamespace(x=0.0, y=0.10, z=0.0)
        w[8] = SimpleNamespace(x=0.10 * left_ratio, y=0.0, z=0.0)
        w[12] = SimpleNamespace(x=0.0, y=0.0, z=0.10 * right_ratio)
        return w

    ctrl = gestures.HandGestureController(SimpleNamespace(config={}))
    ctrl._apply_runtime_settings()
    ctrl.cursor_mode = "absolute"
    moves: list[tuple[int, int]] = []
    clicks: list[tuple[str, bool]] = []
    move_fn = lambda x, y: moves.append((x, y))
    btn_fn = lambda b, d: clicks.append((b, d))
    pointer_cls = [[SimpleNamespace(category_name="Pointing_Up", score=0.95)]]

    # Baseline frame settles pointer at stationary knuckle anchor (0.52, 0.45)
    t = 1.00
    ctrl._handle_tracked_hand(
        _make_hand2d(idx_tip=(0.50, 0.25), mid_tip=(0.54, 0.25)),
        _make_world(0.90, 0.90),
        gestures_cls=pointer_cls,
        eff_mode="desktop",
        now=t,
        mouse_move_fn=move_fn,
        mouse_btn_fn=btn_fn,
    )
    assert len(moves) == 1
    fx_prev_t_before = ctrl._fx.t_prev

    # 2) Curling index & middle fingertips while knuckles [5] & [9] remain fixed -> 0 px movement
    moves.clear()
    for step in range(1, 5):
        t = 1.00 + step * 0.03
        ctrl._handle_tracked_hand(
            _make_hand2d(idx_tip=(0.45, 0.42), mid_tip=(0.46, 0.43)),
            _make_world(0.90, 0.90),
            gestures_cls=pointer_cls,
            eff_mode="desktop",
            now=t,
            mouse_move_fn=move_fn,
            mouse_btn_fn=btn_fn,
        )
    assert moves == []

    # 3) Pre-pinch (< 0.45) freezes cursor before engage (< 0.28), during tap, and 150ms after release
    moves.clear()
    clicks.clear()
    # Approach pre-pinch while shifting knuckles -> cursor must stay completely frozen
    ctrl._handle_tracked_hand(
        _make_hand2d(idx_mcp=(0.55, 0.45), mid_mcp=(0.59, 0.45)),
        _make_world(0.40, 0.90),
        gestures_cls=pointer_cls,
        eff_mode="desktop",
        now=1.20,
        mouse_move_fn=move_fn,
        mouse_btn_fn=btn_fn,
    )
    assert moves == []
    assert clicks == []

    # Engage left pinch (< 0.28) across several frames until OneEuro smoothed ratio crosses 0.28
    for step in range(10):
        t = 1.23 + step * 0.02
        ctrl._handle_tracked_hand(
            _make_hand2d(idx_mcp=(0.56, 0.46), mid_mcp=(0.60, 0.46)),
            _make_world(0.18, 0.90),
            gestures_cls=pointer_cls,
            eff_mode="desktop",
            now=t,
            mouse_move_fn=move_fn,
            mouse_btn_fn=btn_fn,
        )
    assert ("left", True) in clicks
    assert moves == []  # Tap < 350ms stays frozen!

    # Holding left pinch past 350ms unlocks drag movement
    ctrl._handle_tracked_hand(
        _make_hand2d(idx_mcp=(0.60, 0.48), mid_mcp=(0.64, 0.48)),
        _make_world(0.18, 0.90),
        gestures_cls=pointer_cls,
        eff_mode="desktop",
        now=1.80,
        mouse_move_fn=move_fn,
        mouse_btn_fn=btn_fn,
    )
    assert len(moves) >= 1

    # Release left pinch (> 0.38) -> mouse up fires at current spot, cursor stays locked for 150ms
    moves.clear()
    release_t = None
    for step in range(10):
        t = 1.83 + step * 0.02
        ctrl._handle_tracked_hand(
            _make_hand2d(idx_mcp=(0.62, 0.49), mid_mcp=(0.66, 0.49)),
            _make_world(0.85, 0.90),
            gestures_cls=pointer_cls,
            eff_mode="desktop",
            now=t,
            mouse_move_fn=move_fn,
            mouse_btn_fn=btn_fn,
        )
        if ("left", False) in clicks:
            release_t = t
            break
    assert ("left", False) in clicks
    assert moves == []

    # Within 150ms of release -> still locked
    ctrl._handle_tracked_hand(
        _make_hand2d(idx_mcp=(0.63, 0.49), mid_mcp=(0.67, 0.49)),
        _make_world(0.85, 0.90),
        gestures_cls=pointer_cls,
        eff_mode="desktop",
        now=release_t + 0.08,
        mouse_move_fn=move_fn,
        mouse_btn_fn=btn_fn,
    )
    assert moves == []

    # After 150ms lock expires -> pointer resumes cleanly and OneEuro filter remained continuously warm
    resume_t = release_t + 0.30
    ctrl._handle_tracked_hand(
        _make_hand2d(idx_mcp=(0.63, 0.49), mid_mcp=(0.67, 0.49)),
        _make_world(0.85, 0.90),
        gestures_cls=pointer_cls,
        eff_mode="desktop",
        now=resume_t,
        mouse_move_fn=move_fn,
        mouse_btn_fn=btn_fn,
    )
    assert len(moves) == 1
    assert ctrl._fx.t_prev is not None and ctrl._fx.t_prev >= resume_t and fx_prev_t_before is not None

    # Right click (< 0.45 / < 0.28) also triggers strictly without cursor move calls
    moves.clear()
    clicks.clear()
    for step in range(12):
        t = resume_t + 0.80 + step * 0.02
        ctrl._handle_tracked_hand(
            _make_hand2d(idx_mcp=(0.45, 0.45), mid_mcp=(0.49, 0.45)),
            _make_world(0.90, 0.16),
            gestures_cls=pointer_cls,
            eff_mode="desktop",
            now=t,
            mouse_move_fn=move_fn,
            mouse_btn_fn=btn_fn,
        )
    assert ("right", True) in clicks and ("right", False) in clicks
    assert moves == []

    # 4) Release right pinch cleanly past post-click lock, settle at (0.50, 0.45), then test teleport guard
    settle_t = resume_t + 1.20
    for step in range(15):
        settle_t = resume_t + 1.20 + step * 0.03
        lbl, _ = ctrl._handle_tracked_hand(
            _make_hand2d(idx_mcp=(0.48, 0.45), mid_mcp=(0.52, 0.45)),
            _make_world(0.90, 0.90),
            gestures_cls=pointer_cls,
            eff_mode="desktop",
            now=settle_t,
            mouse_move_fn=move_fn,
            mouse_btn_fn=btn_fn,
        )
        if lbl == "POINTER" and len(moves) >= 1:
            break
    assert lbl == "POINTER"
    moves.clear()
    # Frame 1 of spike: +0.25 (> 0.20 * 0.70 = 0.14) within 20ms -> BLOCKED
    action_label, _ = ctrl._handle_tracked_hand(
        _make_hand2d(idx_mcp=(0.73, 0.45), mid_mcp=(0.77, 0.45)),
        _make_world(0.90, 0.90),
        gestures_cls=pointer_cls,
        eff_mode="desktop",
        now=settle_t + 0.02,
        mouse_move_fn=move_fn,
        mouse_btn_fn=btn_fn,
    )
    assert action_label == "POINTER (SPIKE BLOCKED)"
    assert moves == []
    # Frame 2 confirms real rapid hand relocation -> ACCEPTED
    ctrl._handle_tracked_hand(
        _make_hand2d(idx_mcp=(0.73, 0.45), mid_mcp=(0.77, 0.45)),
        _make_world(0.90, 0.90),
        gestures_cls=pointer_cls,
        eff_mode="desktop",
        now=settle_t + 0.04,
        mouse_move_fn=move_fn,
        mouse_btn_fn=btn_fn,
    )
    assert len(moves) == 1


def test_desktop_media_modes_victory_fist_voice_and_api(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Media zero-cursor, Closed_Fist dual hold, Victory axis lock & nav, ILoveYou voice/barge-in, and API/tool schema."""
    from fastapi.testclient import TestClient
    from ollama._utils import convert_function_to_tool
    from jarvis.tools import actions
    from jarvis.vision import gestures
    from jarvis.core.server import create_app

    # 1) Ollama tool conversion succeeds cleanly for extended control_camera_gestures(action, mode="")
    assert convert_function_to_tool(actions.control_camera_gestures) is not None

    def _hand(palm_xy=(0.50, 0.50), idx_mcp=(0.48, 0.45), mid_mcp=(0.52, 0.45)):
        pts = [SimpleNamespace(x=0.50, y=0.50, z=0.0) for _ in range(21)]
        pts[0] = SimpleNamespace(x=0.50, y=0.58, z=0.0)
        pts[5] = SimpleNamespace(x=idx_mcp[0], y=idx_mcp[1], z=0.0)
        pts[8] = SimpleNamespace(x=idx_mcp[0], y=idx_mcp[1] - 0.15, z=0.0)
        pts[9] = SimpleNamespace(x=palm_xy[0], y=palm_xy[1], z=0.0)
        pts[12] = SimpleNamespace(x=mid_mcp[0], y=mid_mcp[1] - 0.15, z=0.0)
        return pts

    def _pinch_world():
        w = [SimpleNamespace(x=0.0, y=0.0, z=0.0) for _ in range(21)]
        w[9] = SimpleNamespace(x=0.0, y=0.10, z=0.0)
        w[8] = SimpleNamespace(x=0.01, y=0.0, z=0.0)
        w[12] = SimpleNamespace(x=0.0, y=0.0, z=0.01)
        return w

    def _pose(name: str):
        return [[SimpleNamespace(category_name=name, score=0.95)]]

    # Wire real JarvisCore so ILoveYou voice/barge-in and mode_changed broadcasts work end-to-end
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    broadcasts: list[dict] = []
    monkeypatch.setattr(j, "_broadcast_async", lambda payload: broadcasts.append(payload))

    ctrl = gestures.HandGestureController(j)
    j.gesture_controller = ctrl
    ctrl.set_mode("media", persist=True, broadcast=False)

    moves: list[tuple[int, int]] = []
    clicks: list[tuple[str, bool]] = []
    vk_taps: list[int] = []
    wheels: list[float] = []
    move_fn = lambda x, y: moves.append((x, y))
    btn_fn = lambda b, d: clicks.append((b, d))
    vk_fn = lambda vk: vk_taps.append(vk)
    wheel_fn = lambda d: wheels.append(d)

    # 2) Media mode fires ZERO mouse-move or click calls even with Pointing_Up + tight pinches
    ctrl._handle_tracked_hand(
        _hand(palm_xy=(0.45, 0.45)),
        _pinch_world(),
        gestures_cls=_pose("Pointing_Up"),
        now=1.00,
        mouse_move_fn=move_fn,
        mouse_btn_fn=btn_fn,
        vk_tap_fn=vk_fn,
        wheel_fn=wheel_fn,
    )
    ctrl._handle_tracked_hand(
        _hand(palm_xy=(0.60, 0.55)),
        _pinch_world(),
        gestures_cls=_pose("Pointing_Up"),
        now=1.40,
        mouse_move_fn=move_fn,
        mouse_btn_fn=btn_fn,
        vk_tap_fn=vk_fn,
        wheel_fn=wheel_fn,
    )
    assert moves == []
    assert clicks == []
    assert actions.VK_LEFT in vk_taps

    # Check Open_Palm Play/Pause + Victory Seek Forward (arrows vs tracks)
    vk_taps.clear()
    ctrl._handle_tracked_hand(_hand(), gestures_cls=_pose("Open_Palm"), now=2.00, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn, vk_tap_fn=vk_fn)
    ctrl._handle_tracked_hand(_hand(), gestures_cls=_pose("Open_Palm"), now=2.40, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn, vk_tap_fn=vk_fn)
    assert vk_taps == [actions.VK_MEDIA_PLAY_PAUSE]

    vk_taps.clear()
    ctrl.media_seek_style = "tracks"
    ctrl._handle_tracked_hand(_hand(), gestures_cls=_pose("Victory"), now=3.00, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn, vk_tap_fn=vk_fn)
    ctrl._handle_tracked_hand(_hand(), gestures_cls=_pose("Victory"), now=3.40, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn, vk_tap_fn=vk_fn)
    assert vk_taps == [actions.VK_MEDIA_NEXT_TRACK]
    assert moves == [] and clicks == []

    # 3) Closed_Fist in Media mode:
    #    - Release at 0.40s -> triggers Mute once
    vk_taps.clear()
    ctrl._handle_tracked_hand(_hand(), gestures_cls=_pose("Closed_Fist"), now=5.00, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn, vk_tap_fn=vk_fn)
    ctrl._handle_tracked_hand(_hand(), gestures_cls=_pose("Open_Palm"), now=5.40, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn, vk_tap_fn=vk_fn)
    assert vk_taps == [actions.VK_VOLUME_MUTE]
    assert ctrl.mode == "media"

    #    - Hold to 0.90s -> switches to Desktop mode + does NOT mute on release
    vk_taps.clear()
    ctrl._handle_tracked_hand(_hand(), gestures_cls=_pose("Closed_Fist"), now=7.00, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn, vk_tap_fn=vk_fn)
    ctrl._handle_tracked_hand(_hand(), gestures_cls=_pose("Closed_Fist"), now=7.92, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn, vk_tap_fn=vk_fn)
    assert ctrl.mode == "desktop"
    assert any(ev.get("type") == "gesture_mode_changed" and ev.get("mode") == "desktop" for ev in broadcasts)
    ctrl._handle_tracked_hand(_hand(), gestures_cls=_pose("Open_Palm"), now=8.00, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn, vk_tap_fn=vk_fn)
    assert actions.VK_VOLUME_MUTE not in vk_taps

    # 4) Victory in Desktop mode: pauses cursor, locks vertical scroll (ignoring X sway), and flicks horizontal once without double-fire
    moves.clear()
    wheels.clear()
    vk_taps.clear()
    ctrl.set_mode("desktop", persist=False, broadcast=False)
    ctrl._handle_tracked_hand(_hand(palm_xy=(0.50, 0.50)), gestures_cls=_pose("Victory"), now=10.00, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn, vk_tap_fn=vk_fn, wheel_fn=wheel_fn)
    ctrl._handle_tracked_hand(_hand(palm_xy=(0.50, 0.50)), gestures_cls=_pose("Victory"), now=10.15, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn, vk_tap_fn=vk_fn, wheel_fn=wheel_fn)
    # Move vertically (-0.08 up in image -> EMA delta -0.032 > 0.025 deadzone -> vertical scroll lock)
    ctrl._handle_tracked_hand(_hand(palm_xy=(0.50, 0.42)), gestures_cls=_pose("Victory"), now=10.20, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn, vk_tap_fn=vk_fn, wheel_fn=wheel_fn)
    assert len(wheels) == 1 and wheels[0] > 0
    # Horizontal sway while vertically locked must NOT trigger browser navigation
    ctrl._handle_tracked_hand(_hand(palm_xy=(0.65, 0.42)), gestures_cls=_pose("Victory"), now=10.25, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn, vk_tap_fn=vk_fn, wheel_fn=wheel_fn)
    assert vk_taps == []
    assert moves == []

    # Exit Victory cleanly, re-enter and flick left -> single VK_BROWSER_BACK, returning hand must NOT double-fire
    for settle_i in range(4):
        ctrl._handle_tracked_hand(_hand(palm_xy=(0.50, 0.50)), gestures_cls=_pose("Open_Palm"), now=10.40 + settle_i * 0.03, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn, vk_tap_fn=vk_fn, wheel_fn=wheel_fn)
    ctrl._handle_tracked_hand(_hand(palm_xy=(0.50, 0.50)), gestures_cls=_pose("Victory"), now=11.00, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn, vk_tap_fn=vk_fn, wheel_fn=wheel_fn)
    ctrl._handle_tracked_hand(_hand(palm_xy=(0.50, 0.50)), gestures_cls=_pose("Victory"), now=11.15, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn, vk_tap_fn=vk_fn, wheel_fn=wheel_fn)
    # Flick left (dx = -0.10 -> EMA delta -0.04 > 0.025 deadzone -> Browser Back)
    ctrl._handle_tracked_hand(_hand(palm_xy=(0.40, 0.50)), gestures_cls=_pose("Victory"), now=11.20, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn, vk_tap_fn=vk_fn, wheel_fn=wheel_fn)
    # Return hand right past cooldown without leaving Victory -> zero second fire!
    ctrl._handle_tracked_hand(_hand(palm_xy=(0.58, 0.50)), gestures_cls=_pose("Victory"), now=12.30, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn, vk_tap_fn=vk_fn, wheel_fn=wheel_fn)
    assert vk_taps == [actions.VK_BROWSER_BACK]

    # 5) ILoveYou hold (>= 0.5s): triggers stop_speaking when SPEAKING, else queues MANUAL_WAKE
    stop_calls: list[bool] = []
    monkeypatch.setattr(j, "stop_speaking", lambda: stop_calls.append(True))
    j.state = "SPEAKING"
    ctrl._handle_tracked_hand(_hand(), gestures_cls=_pose("ILoveYou"), now=15.00, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn)
    lbl, _ = ctrl._handle_tracked_hand(_hand(), gestures_cls=_pose("ILoveYou"), now=15.55, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn)
    assert lbl == "BARGE-IN (STOPPED)"
    assert stop_calls == [True]

    # Exit ILoveYou then test when idle -> queues MANUAL_WAKE
    ctrl._handle_tracked_hand(_hand(), gestures_cls=_pose("Open_Palm"), now=16.00, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn)
    j.state = "ASLEEP"
    ctrl._handle_tracked_hand(_hand(), gestures_cls=_pose("ILoveYou"), now=18.00, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn)
    lbl2, _ = ctrl._handle_tracked_hand(_hand(), gestures_cls=_pose("ILoveYou"), now=18.55, mouse_move_fn=move_fn, mouse_btn_fn=btn_fn)
    assert lbl2 == "VOICE LISTENING"
    _, _, ev_type, _ = j.event_queue.get_nowait()
    assert ev_type == "MANUAL_WAKE"

    # 6) POST /api/gestures/mode & POST /api/settings mode persistence
    app = create_app(j)
    auth = TestClient(app, headers={"X-Jarvis-Session-Token": j.hud_session_token})
    r_bad = auth.post("/api/gestures/mode", json={"mode": "cad"})
    assert r_bad.status_code == 400
    r_ok = auth.post("/api/gestures/mode", json={"mode": "media"})
    assert r_ok.status_code == 200
    assert r_ok.json()["mode"] == "media"
    assert ctrl.mode == "media"
    assert ss.load_settings()["gesture_mode"] == "media"


def test_virtual_camera_msmf_priority_and_no_silent_fallback(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Virtual cameras (e.g. DroidCam Video) try MSMF first, never force MJPG, reopen native on read failure, and never fall back to laptop cam."""
    from fastapi.testclient import TestClient
    from jarvis.tools import actions
    from jarvis.vision import gestures
    from jarvis.core.server import create_app

    # Exact Windows cv2_enumerate_cameras layout where c.backend == 0 and index encodes backend
    def fake_enum(backend: int):
        if backend == gestures.cv2.CAP_MSMF:
            return [
                SimpleNamespace(index=1400, backend=0, name="FHD Camera", path="p_fhd_m"),
                SimpleNamespace(index=1401, backend=0, name="DroidCam Video", path="p_dc_m"),
            ]
        return [
            SimpleNamespace(index=700, backend=0, name="DroidCam Video", path="p_dc_d"),
            SimpleNamespace(index=701, backend=0, name="FHD Camera", path="p_fhd_d"),
        ]

    monkeypatch.setattr(gestures, "cv2_enumerate_cameras", SimpleNamespace(enumerate_cameras=fake_enum))
    cams = gestures.list_available_cameras(force_refresh=True)
    assert len(cams) == 2
    by_name = {c["name"]: c for c in cams}

    # Physical cam prioritizes DSHOW (701) before MSMF (1400); virtual cam prioritizes MSMF (1401) before DSHOW (700)
    fhd = by_name["FHD Camera"]
    assert fhd["candidates"][0]["index"] == 701
    assert fhd["candidates"][0]["backend"] == 0
    assert fhd["candidates"][0]["backend_name"] == "DSHOW"
    assert fhd["candidates"][1]["index"] == 1400

    dc = by_name["DroidCam Video"]
    assert dc["is_virtual"] is True
    assert dc["candidates"][0]["index"] == 1401
    assert dc["candidates"][0]["backend"] == 0
    assert dc["candidates"][0]["backend_name"] == "MSMF"
    assert dc["candidates"][1]["index"] == 700
    assert dc["candidates"][1]["backend_name"] == "DSHOW"

    # 1) Selecting DroidCam Video opens 1401 (MSMF) cleanly even when 700 (DSHOW) throws & 1280x720 breaks read()
    opened_calls: list[tuple[int, int, list]] = []

    class SmartFakeCap:
        def __init__(self, idx, backend=0):
            if int(idx) == 700:
                raise RuntimeError("DSHOW C++ exception on DroidCam")
            self.idx = int(idx)
            self.backend = int(backend)
            self.sets: list[tuple[int, object]] = []
            self.released = False
            opened_calls.append((self.idx, self.backend, self.sets))

        def isOpened(self):
            return True

        def set(self, prop, val):
            self.sets.append((prop, val))
            return True

        def get(self, prop):
            for p, v in reversed(self.sets):
                if p == prop:
                    return v
            return 640

        def read(self):
            # Simulate virtual cam rejecting 1280x720 via failed read(), succeeding on native reopen
            forced_720p = any(p == gestures.cv2.CAP_PROP_FRAME_WIDTH and int(v) == 1280 for p, v in self.sets)
            if self.idx == 1401 and forced_720p:
                return False, None
            return True, object()

        def release(self):
            self.released = True

    monkeypatch.setattr(gestures.cv2, "VideoCapture", SmartFakeCap)
    ss.save_settings({"gesture_camera_name": "DroidCam Video"})
    cap, chosen, err = gestures.open_gesture_camera_checked(settings=ss.load_settings())
    assert err is None
    assert cap is not None and chosen is not None
    assert chosen["index"] == 1401
    assert all(idx in (1401,) for idx, _, _ in opened_calls)
    # Virtual camera must NOT force MJPG fourcc
    assert not any(
        prop == gestures.cv2.CAP_PROP_FOURCC for _, _, sets in opened_calls for prop, _ in sets
    )

    # 2) If DroidCam Video fails on ALL backends (1401 and 700), NEVER silently open FHD Camera (1400 or 701)
    all_open_attempts: list[int] = []

    class DeadDroidCamCap:
        def __init__(self, idx, backend=0):
            all_open_attempts.append(int(idx))
            self.idx = int(idx)

        def isOpened(self):
            return int(self.idx) in (1400, 701)

        def read(self):
            return (True, object()) if int(self.idx) in (1400, 701) else (False, None)

        def set(self, prop, val):
            return True

        def get(self, prop):
            return 0

        def release(self):
            pass

    monkeypatch.setattr(gestures.cv2, "VideoCapture", DeadDroidCamCap)
    cap2, _, err2 = gestures.open_gesture_camera_checked(settings=ss.load_settings())
    assert cap2 is None
    assert err2 is not None and "Could not open 'DroidCam Video'" in err2
    assert 1400 not in all_open_attempts and 701 not in all_open_attempts

    j = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    ctrl = gestures.HandGestureController(j)
    j.gesture_controller = ctrl
    start_res = ctrl.start(camera_source="DroidCam Video")
    assert "error" in start_res and "Could not open 'DroidCam Video'" in start_res["error"]
    assert ctrl.active is False
    assert 1400 not in all_open_attempts and 701 not in all_open_attempts

    # 3) Saving Settings with a different camera while Gestures are active restarts worker on new camera
    events: list[str] = []

    class RestartTrackController:
        def __init__(self):
            self.active = True
            self.camera_source = "FHD Camera"
            self._active_camera_name = "FHD Camera"
            self._active_camera_index = 701

        def stop(self):
            events.append(f"stop:{self._active_camera_name}")
            self.active = False
            self._active_camera_name = ""
            return {"status": "stopped"}

        def start(self, mode=None, camera_source=None):
            events.append(f"start:{camera_source}")
            self.active = True
            self._active_camera_name = str(camera_source or "")
            return {"status": "started", "camera_source": self._active_camera_name}

        def _apply_runtime_settings(self):
            events.append("apply")

    j.gesture_controller = RestartTrackController()
    app = create_app(j)
    auth = TestClient(app, headers={"X-Jarvis-Session-Token": j.hud_session_token})
    r_save = auth.post(
        "/api/settings",
        json={
            "gestures_enabled": True,
            "gesture_camera_name": "DroidCam Video",
            "gesture_camera_index": 1401,
            "gesture_camera_backend": 0,
            "enabled_plugins": {"gestures": True},
        },
    )
    assert r_save.status_code == 200
    assert r_save.json()["ok"] is True
    assert events[:2] == ["stop:FHD Camera", "start:DroidCam Video"]


def test_relative_trackpad_accel_clutch_edge_clamp_and_dpi(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify default relative trackpad mode, velocity curve across 16:10 width, Open_Palm recenter, edge clamp, and zero-move clicks."""
    from jarvis.tools import actions
    from jarvis.vision import gestures

    # Default setting is relative
    assert ss.default_settings()["gesture_cursor_mode"] == "relative"
    assert gestures.ABS_ZONE_MARGIN == 0.16

    # Win32 _hw_mouse_move_rel passes hardware MOUSEEVENTF_MOVE (NOT ABSOLUTE), while clicks send zero move flags
    sent: list[tuple[int, int, int]] = []
    monkeypatch.setattr(
        actions,
        "_hw_send_mouse",
        lambda flags, px=0, py=0, mouse_data=0: sent.append((flags, px, py)),
    )
    actions._hw_mouse_move_rel(12, -5)
    assert sent[-1] == (actions.MOUSEEVENTF_MOVE, 12, -5)
    actions._hw_mouse_button("left", True)
    assert sent[-1] == (actions.MOUSEEVENTF_LEFTDOWN, 0, 0)

    def _hand(idx_mcp=(0.50, 0.50), wrist=(0.50, 0.65)):
        pts = [SimpleNamespace(x=idx_mcp[0], y=idx_mcp[1], z=0.0) for _ in range(21)]
        pts[0] = SimpleNamespace(x=wrist[0], y=wrist[1], z=0.0)
        pts[4] = SimpleNamespace(x=0.42, y=idx_mcp[1], z=0.0)
        pts[5] = SimpleNamespace(x=idx_mcp[0], y=idx_mcp[1], z=0.0)
        pts[6] = SimpleNamespace(x=idx_mcp[0], y=idx_mcp[1] - 0.05, z=0.0)
        pts[7] = SimpleNamespace(x=idx_mcp[0], y=idx_mcp[1] - 0.10, z=0.0)
        pts[8] = SimpleNamespace(x=idx_mcp[0], y=idx_mcp[1] - 0.15, z=0.0)
        pts[9] = SimpleNamespace(x=idx_mcp[0] + 0.04, y=idx_mcp[1], z=0.0)
        return pts

    def _world(left_ratio=0.90, right_ratio=0.90):
        w = [SimpleNamespace(x=0.0, y=0.0, z=0.0) for _ in range(21)]
        w[9] = SimpleNamespace(x=0.0, y=0.10, z=0.0)
        w[8] = SimpleNamespace(x=0.10 * left_ratio, y=0.0, z=0.0)
        w[12] = SimpleNamespace(x=0.0, y=0.0, z=0.10 * right_ratio)
        return w

    ctrl = gestures.HandGestureController(SimpleNamespace(config={}))
    ctrl._apply_runtime_settings()
    assert ctrl.cursor_mode == "relative"

    rel_moves: list[tuple[int, int]] = []
    abs_moves: list[tuple[int, int]] = []
    clicks: list[tuple[str, bool]] = []
    rel_fn = lambda dx, dy: rel_moves.append((dx, dy))
    abs_fn = lambda x, y: abs_moves.append((x, y))
    btn_fn = lambda b, d: clicks.append((b, d))
    ptr_cls = [[SimpleNamespace(category_name="Pointing_Up", score=0.95)]]
    palm_cls = [[SimpleNamespace(category_name="Open_Palm", score=0.95)]]

    # 1) Edge overhang & [0.0, 1.0] clamp: wrist outside frame edge does NOT freeze pointer
    ctrl._handle_tracked_hand(_hand(idx_mcp=(0.95, 0.50), wrist=(1.08, 0.99)), _world(), gestures_cls=ptr_cls, sw=1920, sh=1200, now=1.00, mouse_move_fn=abs_fn, mouse_move_rel_fn=rel_fn, mouse_btn_fn=btn_fn)
    lbl, _ = ctrl._handle_tracked_hand(_hand(idx_mcp=(1.05, 0.50), wrist=(1.10, 0.99)), _world(), gestures_cls=ptr_cls, sw=1920, sh=1200, now=1.03, mouse_move_fn=abs_fn, mouse_move_rel_fn=rel_fn, mouse_btn_fn=btn_fn)
    assert lbl == "POINTER"
    assert sum(dx for dx, _ in rel_moves) > 0

    # Micro-jitter (< 0.0015) emits 0 px movement (no creep)
    ctrl._reset_filters()
    rel_moves.clear()
    ctrl._handle_tracked_hand(_hand(idx_mcp=(0.5000, 0.50)), _world(), gestures_cls=ptr_cls, sw=1920, sh=1200, now=2.00, mouse_move_fn=abs_fn, mouse_move_rel_fn=rel_fn, mouse_btn_fn=btn_fn)
    rel_moves.clear()
    ctrl._handle_tracked_hand(_hand(idx_mcp=(0.5008, 0.50)), _world(), gestures_cls=ptr_cls, sw=1920, sh=1200, now=2.03, mouse_move_fn=abs_fn, mouse_move_rel_fn=rel_fn, mouse_btn_fn=btn_fn)
    assert rel_moves == []

    # 2) Tiny slow delta -> small low-gain precision step; fast sweep in x: 0.3..0.7 -> covers 100% of 1920x1200 screen width
    ctrl._reset_filters()
    rel_moves.clear()
    ctrl._handle_tracked_hand(_hand(idx_mcp=(0.30, 0.50)), _world(), gestures_cls=ptr_cls, sw=1920, sh=1200, now=3.00, mouse_move_fn=abs_fn, mouse_move_rel_fn=rel_fn, mouse_btn_fn=btn_fn)
    rel_moves.clear()
    # Tiny slow moves over 0.2s
    for i in range(1, 5):
        ctrl._handle_tracked_hand(_hand(idx_mcp=(0.30 + i * 0.003, 0.50)), _world(), gestures_cls=ptr_cls, sw=1920, sh=1200, now=3.00 + i * 0.04, mouse_move_fn=abs_fn, mouse_move_rel_fn=rel_fn, mouse_btn_fn=btn_fn)
    slow_px = sum(dx for dx, _ in rel_moves)
    assert 1 <= slow_px < 40  # Low gain keeps slow adjustments fine-grained (~1-8px/step)

    # Fast wrist sweep inside x: 0.30 -> 0.70 over ~0.36s covers >= 1920px full 16:10 width!
    ctrl.set_mode("desktop", persist=False, broadcast=False)
    rel_moves.clear()
    t = 4.00
    steps = 12
    for i in range(steps + 1):
        x = 0.30 + (0.40 * (i / steps))
        ctrl._handle_tracked_hand(_hand(idx_mcp=(x, 0.50)), _world(), gestures_cls=ptr_cls, sw=1920, sh=1200, now=t + i * 0.03, mouse_move_fn=abs_fn, mouse_move_rel_fn=rel_fn, mouse_btn_fn=btn_fn)
    # Settle 2 trailing filter frames at 0.70
    for j in range(1, 3):
        ctrl._handle_tracked_hand(_hand(idx_mcp=(0.70, 0.50)), _world(), gestures_cls=ptr_cls, sw=1920, sh=1200, now=t + (steps + j) * 0.03, mouse_move_fn=abs_fn, mouse_move_rel_fn=rel_fn, mouse_btn_fn=btn_fn)
    fast_sweep_px = sum(dx for dx, _ in rel_moves)
    assert fast_sweep_px >= 1920

    # 3) Holding Open_Palm pauses deltas while recentering 0.70 -> 0.30 and resuming causes ZERO jump
    rel_moves.clear()
    for i, x_rec in enumerate((0.70, 0.55, 0.40, 0.30)):
        lbl_c, _ = ctrl._handle_tracked_hand(_hand(idx_mcp=(x_rec, 0.50)), _world(), gestures_cls=palm_cls, sw=1920, sh=1200, now=5.00 + i * 0.03, mouse_move_fn=abs_fn, mouse_move_rel_fn=rel_fn, mouse_btn_fn=btn_fn)
    assert rel_moves == []
    # Resume Pointer cleanly at x=0.30 -> zero catch-up jump!
    ctrl._handle_tracked_hand(_hand(idx_mcp=(0.30, 0.50)), _world(), gestures_cls=ptr_cls, sw=1920, sh=1200, now=5.20, mouse_move_fn=abs_fn, mouse_move_rel_fn=rel_fn, mouse_btn_fn=btn_fn)
    assert rel_moves == []

    # 4) Click calls emit zero move calls in BOTH relative and absolute modes
    rel_moves.clear()
    abs_moves.clear()
    clicks.clear()
    for k in range(10):
        ctrl._handle_tracked_hand(_hand(idx_mcp=(0.35, 0.50)), _world(0.18, 0.90), gestures_cls=ptr_cls, sw=1920, sh=1200, now=6.00 + k * 0.02, mouse_move_fn=abs_fn, mouse_move_rel_fn=rel_fn, mouse_btn_fn=btn_fn)
    assert ("left", True) in clicks
    assert rel_moves == [] and abs_moves == []

    ctrl.set_mode("desktop", persist=False, broadcast=False)
    ctrl._reset_filters()
    ctrl.cursor_mode = "absolute"
    abs_moves.clear()
    rel_moves.clear()
    clicks.clear()
    # In absolute mode, index_mcp near right edge reaches full 1919 pixel width
    ctrl._handle_tracked_hand(_hand(idx_mcp=(0.86, 0.50), wrist=(0.95, 0.95)), _world(), gestures_cls=ptr_cls, sw=1920, sh=1200, now=7.00, mouse_move_fn=abs_fn, mouse_move_rel_fn=rel_fn, mouse_btn_fn=btn_fn)
    assert abs_moves[-1][0] == 1919
    abs_moves.clear()
    for k in range(10):
        ctrl._handle_tracked_hand(_hand(idx_mcp=(0.86, 0.50)), _world(0.90, 0.16), gestures_cls=ptr_cls, sw=1920, sh=1200, now=8.00 + k * 0.02, mouse_move_fn=abs_fn, mouse_move_rel_fn=rel_fn, mouse_btn_fn=btn_fn)
    assert ("right", True) in clicks and ("right", False) in clicks
    assert abs_moves == [] and rel_moves == []




