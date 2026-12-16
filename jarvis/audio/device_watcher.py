"""Automatic Windows Core Audio default-device hot-swap watcher.

Monitors Windows default Capture (microphone) and Render (speaker) endpoints via
Core Audio (`pycaw` / `comtypes` `IMMNotificationClient.OnDefaultDeviceChanged`)
with a lightweight 1.5s default-endpoint ID poll fallback for Bluetooth HFP/A2DP
profile transitions that COM callbacks occasionally miss.

On non-Windows platforms, `AudioDeviceWatcher` degrades cleanly to a safe no-op
so macOS/Linux compatibility is preserved.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Core Audio constants (match MMDeviceAPI enums)
_E_RENDER = 0
_E_CAPTURE = 1
_E_CONSOLE = 0
_E_MULTIMEDIA = 1
_E_COMMUNICATIONS = 2

# PortAudio / Windows host-API disconnect error codes
PORTAUDIO_DISCONNECT_CODES = frozenset({
    -9999,  # paUnanticipatedHostError (common on Windows WASAPI/MME unplug)
    -9997,  # paInvalidSampleRate (Bluetooth HFP/A2DP sample-rate transition)
    -9996,  # paInvalidDevice
    -9992,  # paInsufficientMemory / device lost on Windows host API
    -9988,  # paStreamIsStopped
    -9986,  # paInternalError
})

_DISCONNECT_KEYWORDS = (
    "-9999",
    "-9988",
    "-9992",
    "-9996",
    "-9997",
    "-9986",
    "unanticipated host error",
    "stream is stopped",
    "invalid device",
    "device unavailable",
    "device disconnected",
    "no default input device",
    "no default output device",
    "audio endpoint",
    "portaudioerror",
    "paerror",
    "audclnt_e_device_invalidated",
    "0x88890004",
)


@dataclass(frozen=True)
class AudioDeviceSnapshot:
    capture_id: str = ""
    capture_name: str = ""
    render_id: str = ""
    render_name: str = ""

    def differs_from(self, other: Optional["AudioDeviceSnapshot"]) -> bool:
        if other is None:
            return True
        return (
            self.capture_id != other.capture_id
            or self.render_id != other.render_id
        )


@dataclass(frozen=True)
class AudioChangeEvent:
    reason: str
    source: str
    previous: AudioDeviceSnapshot
    current: AudioDeviceSnapshot
    error: Optional[str] = None
    timestamp: float = 0.0


@dataclass
class _StreamHandler:
    name: str
    stop_fn: Optional[Callable[[], Any]]
    reopen_fn: Optional[Callable[[], Any]]


def is_audio_disconnect_error(exc: Optional[BaseException]) -> bool:
    """Return True if `exc` looks like a PortAudio/OSError audio device disconnect."""
    if exc is None:
        return False

    errno = getattr(exc, "errno", None)
    if isinstance(errno, int) and errno in PORTAUDIO_DISCONNECT_CODES:
        return True

    for arg in getattr(exc, "args", ()) or ():
        if isinstance(arg, int) and arg in PORTAUDIO_DISCONNECT_CODES:
            return True
        if isinstance(arg, (tuple, list)):
            for sub in arg:
                if isinstance(sub, int) and sub in PORTAUDIO_DISCONNECT_CODES:
                    return True

    msg = str(exc).lower()
    if any(k in msg for k in _DISCONNECT_KEYWORDS):
        return True

    return isinstance(exc, OSError) and any(
        tok in msg for tok in ("audio", "stream", "device", "portaudio", "wasapi", "wdm", "mme")
    )


def reinitialize_sounddevice(
    sounddevice_mod: Any = None,
    *,
    audio_lock: Optional[threading.RLock] = None,
) -> bool:
    """Terminate and re-initialize sounddevice's PortAudio backend so device tables refresh."""
    sd = sounddevice_mod
    if sd is None:
        try:
            import sounddevice as sd  # type: ignore[no-redef]
        except Exception as exc:
            logger.debug("sounddevice unavailable during PortAudio re-init: %s", exc)
            return False

    lock = audio_lock or threading.RLock()
    with lock:
        try:
            term = getattr(sd, "_terminate", None)
            if callable(term):
                term()
        except Exception as exc:
            logger.debug("sounddevice._terminate() warning: %s", exc)
        try:
            init = getattr(sd, "_initialize", None)
            if callable(init):
                init()
                return True
        except Exception as exc:
            logger.warning("sounddevice._initialize() failed: %s", exc)
            return False
    return False


def _query_default_sounddevice_names(sounddevice_mod: Any = None) -> Tuple[str, str]:
    """Best-effort lookup of current default input/output names via sounddevice."""
    sd = sounddevice_mod
    if sd is None:
        try:
            import sounddevice as sd  # type: ignore[no-redef]
        except Exception:
            return "", ""
    in_name = ""
    out_name = ""
    try:
        info_in = sd.query_devices(kind="input")
        if isinstance(info_in, dict):
            in_name = str(info_in.get("name") or "").strip()
    except Exception:
        pass
    try:
        info_out = sd.query_devices(kind="output")
        if isinstance(info_out, dict):
            out_name = str(info_out.get("name") or "").strip()
    except Exception:
        pass
    return in_name, out_name


def _query_core_audio_defaults_from_enumerator(enumerator: Any) -> AudioDeviceSnapshot:
    """Read default Capture & Render endpoint IDs and friendly names from IMMDeviceEnumerator."""
    from pycaw.utils import AudioUtilities

    def _get_endpoint(flow: int) -> Tuple[str, str]:
        dev = None
        for role in (_E_MULTIMEDIA, _E_CONSOLE, _E_COMMUNICATIONS):
            try:
                dev = enumerator.GetDefaultAudioEndpoint(flow, role)
                if dev is not None:
                    break
            except Exception:
                dev = None
        if dev is None:
            return "", ""
        dev_id = ""
        dev_name = ""
        try:
            dev_id = str(dev.GetId() or "").strip()
        except Exception:
            dev_id = ""
        try:
            wrapped = AudioUtilities.CreateDevice(dev)
            dev_name = str(getattr(wrapped, "FriendlyName", "") or "").strip()
        except Exception:
            dev_name = ""
        return dev_id, (dev_name or dev_id)

    cap_id, cap_name = _get_endpoint(_E_CAPTURE)
    ren_id, ren_name = _get_endpoint(_E_RENDER)
    return AudioDeviceSnapshot(
        capture_id=cap_id,
        capture_name=cap_name,
        render_id=ren_id,
        render_name=ren_name,
    )


def get_windows_default_audio_snapshot() -> AudioDeviceSnapshot:
    """Query current Windows default Capture & Render audio endpoints (safe fallback elsewhere)."""
    if sys.platform != "win32":
        in_name, out_name = _query_default_sounddevice_names()
        return AudioDeviceSnapshot(capture_name=in_name, render_name=out_name)

    comtypes = None
    try:
        import comtypes as _comtypes
        from pycaw.utils import AudioUtilities

        comtypes = _comtypes
        comtypes.CoInitialize()
        enumerator = AudioUtilities.GetDeviceEnumerator()
        return _query_core_audio_defaults_from_enumerator(enumerator)
    except Exception:
        in_name, out_name = _query_default_sounddevice_names()
        return AudioDeviceSnapshot(capture_name=in_name, render_name=out_name)
    finally:
        if comtypes is not None:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass


class AudioDeviceWatcher:
    """Monitors Windows default Capture/Render devices and coordinates debounced hot-swaps.

    Features:
      - Windows Core Audio `IMMNotificationClient.OnDefaultDeviceChanged` listener
      - 1.5s default-endpoint ID poll fallback (catches Bluetooth HFP/A2DP switches)
      - 600ms event debounce so headsets finish profile transitions before re-opening
      - Thread-safe `audio_lock` orchestrating stream stop -> PortAudio re-init -> reopen
      - Disconnect exception trigger (`notify_disconnect`) for `-9999` / `-9988` / `-9992`
      - Safe no-op on non-Windows platforms (`sys.platform != "win32"`)
    """

    def __init__(
        self,
        *,
        on_change: Optional[Callable[[AudioChangeEvent], Any]] = None,
        debounce_sec: float = 0.60,
        poll_interval_sec: float = 1.50,
        audio_lock: Optional[threading.RLock] = None,
        log_fn: Optional[Callable[[str], Any]] = None,
        endpoint_provider: Optional[Callable[[], AudioDeviceSnapshot]] = None,
        reinit_sounddevice: bool = True,
        sounddevice_mod: Any = None,
        platform: Optional[str] = None,
    ) -> None:
        self._on_change = on_change
        self.debounce_sec = max(0.0, float(debounce_sec))
        self.poll_interval_sec = max(0.1, float(poll_interval_sec))
        self.audio_lock: threading.RLock = audio_lock or threading.RLock()
        self._log_fn = log_fn
        self._endpoint_provider = endpoint_provider
        self._reinit_sounddevice = bool(reinit_sounddevice)
        self._sounddevice_mod = sounddevice_mod
        self._platform = sys.platform if platform is None else str(platform)

        self._state_lock = threading.Lock()
        self._handlers_lock = threading.Lock()
        self._handlers: List[_StreamHandler] = []
        self._stop_event = threading.Event()
        self._debounce_timer: Optional[threading.Timer] = None
        self._pending_reason: Optional[str] = None
        self._pending_source: str = ""
        self._pending_error: Optional[str] = None
        self._swapping = False
        self._reswap_event: Optional[Tuple[str, str, Optional[str]]] = None
        self._started = False
        self._thread: Optional[threading.Thread] = None
        self._last_snapshot = AudioDeviceSnapshot()
        self._polled_snapshot = AudioDeviceSnapshot()
        self._last_swap_ts: float = 0.0
        self.swap_generation: int = 0
        self.is_swapping = threading.Event()

    def _log(self, msg: str) -> None:
        if callable(self._log_fn):
            try:
                self._log_fn(msg)
                return
            except Exception:
                pass
        logger.info("%s", msg)

    @property
    def is_supported(self) -> bool:
        return self._platform == "win32" or self._endpoint_provider is not None

    @property
    def last_snapshot(self) -> AudioDeviceSnapshot:
        with self._state_lock:
            return self._last_snapshot

    def register_stream_handler(
        self,
        name: str,
        *,
        stop_fn: Optional[Callable[[], Any]] = None,
        reopen_fn: Optional[Callable[[], Any]] = None,
    ) -> None:
        """Register an audio stream owner to be stopped before PortAudio re-init and reopened after."""
        with self._handlers_lock:
            self._handlers = [h for h in self._handlers if h.name != name]
            self._handlers.append(_StreamHandler(name=name, stop_fn=stop_fn, reopen_fn=reopen_fn))

    def unregister_stream_handler(self, name: str) -> None:
        with self._handlers_lock:
            self._handlers = [h for h in self._handlers if h.name != name]

    def get_current_snapshot(self) -> AudioDeviceSnapshot:
        if self._endpoint_provider is not None:
            try:
                snap = self._endpoint_provider()
                if isinstance(snap, AudioDeviceSnapshot):
                    return snap
            except Exception as exc:
                logger.debug("endpoint_provider error: %s", exc)
            return self._last_snapshot
        return get_windows_default_audio_snapshot()

    def start(self) -> bool:
        """Start monitoring default audio endpoints. Returns False as a safe no-op off Windows."""
        with self._state_lock:
            if self._started:
                return True
            if not self.is_supported:
                logger.debug("AudioDeviceWatcher disabled on non-Windows platform '%s'.", self._platform)
                return False
            self._stop_event.clear()
            self._started = True

        self._thread = threading.Thread(
            target=self._watcher_loop,
            daemon=True,
            name="audio-device-watcher",
        )
        self._thread.start()
        return True

    def stop(self) -> None:
        """Stop monitoring, cancel any pending debounce timer, and unregister COM callbacks."""
        with self._state_lock:
            timer = self._debounce_timer
            self._debounce_timer = None
            self._started = False
        if timer is not None:
            timer.cancel()
        self._stop_event.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def notify_device_change(
        self,
        *,
        reason: str = "default_device_changed",
        source: str = "com",
        error: Optional[str] = None,
    ) -> None:
        """Schedule a debounced audio hot-swap (600ms by default)."""
        if self._stop_event.is_set():
            return
        with self._state_lock:
            self._pending_reason = reason
            self._pending_source = source
            self._pending_error = error
            if self._debounce_timer is not None:
                self._debounce_timer.cancel()
            timer = threading.Timer(self.debounce_sec, self._on_debounce_elapsed)
            timer.daemon = True
            self._debounce_timer = timer
            timer.start()

    def notify_disconnect(
        self,
        exc: Optional[BaseException] = None,
        *,
        source: str = "stream",
    ) -> bool:
        """Trigger debounced hot-swap recovery if `exc` indicates a device disconnect."""
        if exc is not None and not is_audio_disconnect_error(exc):
            return False
        err_msg = str(exc) if exc is not None else "audio stream disconnected"
        self.notify_device_change(
            reason="stream_disconnect",
            source=source,
            error=err_msg,
        )
        return True

    def _on_debounce_elapsed(self) -> None:
        with self._state_lock:
            self._debounce_timer = None
            reason = self._pending_reason or "default_device_changed"
            source = self._pending_source or "unknown"
            error = self._pending_error
            self._pending_reason = None
            self._pending_source = ""
            self._pending_error = None
            if self._stop_event.is_set():
                return
            if self._swapping:
                self._reswap_event = (reason, source, error)
                return
            self._swapping = True

        self._run_hotswap_cycle(reason=reason, source=source, error=error)

    def _run_hotswap_cycle(
        self,
        *,
        reason: str,
        source: str,
        error: Optional[str] = None,
    ) -> None:
        try:
            cur_reason, cur_source, cur_error = reason, source, error
            while True:
                prev_snap = self.last_snapshot
                self.is_swapping.set()
                try:
                    with self.audio_lock:
                        with self._handlers_lock:
                            handlers = list(self._handlers)

                        # 1) Stop/close all active streams before terminating PortAudio
                        for h in handlers:
                            if callable(h.stop_fn):
                                try:
                                    h.stop_fn()
                                except Exception as exc:
                                    logger.debug("Audio stop handler '%s' warning: %s", h.name, exc)

                        # 2) Refresh sounddevice PortAudio backend (device indices + defaults)
                        if self._reinit_sounddevice:
                            reinitialize_sounddevice(
                                self._sounddevice_mod,
                                audio_lock=self.audio_lock,
                            )

                        # 3) Query newly active default Capture / Render endpoints
                        cur_snap = self.get_current_snapshot()
                        if not cur_snap.capture_name or not cur_snap.render_name:
                            sd_in, sd_out = _query_default_sounddevice_names(self._sounddevice_mod)
                            cur_snap = AudioDeviceSnapshot(
                                capture_id=cur_snap.capture_id,
                                capture_name=cur_snap.capture_name or sd_in,
                                render_id=cur_snap.render_id,
                                render_name=cur_snap.render_name or sd_out,
                            )

                        with self._state_lock:
                            self._last_snapshot = cur_snap
                            self._polled_snapshot = cur_snap
                            self.swap_generation += 1
                            self._last_swap_ts = time.monotonic()

                        # 4) Reopen registered streams using refreshed system defaults
                        for h in handlers:
                            if callable(h.reopen_fn):
                                try:
                                    h.reopen_fn()
                                except Exception as exc:
                                    logger.warning("Audio reopen handler '%s' warning: %s", h.name, exc)

                    err_suffix = f" error={cur_error}" if cur_error else ""
                    self._log(
                        "Switched audio devices -> "
                        f"Input: '{cur_snap.capture_name or 'System Default'}', "
                        f"Output: '{cur_snap.render_name or 'System Default'}' "
                        f"(reason={cur_reason}, source={cur_source}{err_suffix})"
                    )

                    event = AudioChangeEvent(
                        reason=cur_reason,
                        source=cur_source,
                        previous=prev_snap,
                        current=cur_snap,
                        error=cur_error,
                        timestamp=time.time(),
                    )
                    if callable(self._on_change):
                        try:
                            self._on_change(event)
                        except Exception as exc:
                            logger.warning("AudioDeviceWatcher on_change callback failed: %s", exc)
                finally:
                    self.is_swapping.clear()

                with self._state_lock:
                    if self._reswap_event is None or self._stop_event.is_set():
                        self._reswap_event = None
                        break
                    cur_reason, cur_source, cur_error = self._reswap_event
                    self._reswap_event = None
        finally:
            with self._state_lock:
                self._swapping = False
                self._reswap_event = None

    def _watcher_loop(self) -> None:
        # Test / custom-provider polling loop (no COM required)
        if self._endpoint_provider is not None or self._platform != "win32":
            initial = self.get_current_snapshot()
            with self._state_lock:
                self._last_snapshot = initial
                self._polled_snapshot = initial
            while not self._stop_event.wait(self.poll_interval_sec):
                snap = self.get_current_snapshot()
                with self._state_lock:
                    prev_polled = self._polled_snapshot
                if snap.differs_from(prev_polled):
                    with self._state_lock:
                        self._polled_snapshot = snap
                    self.notify_device_change(reason="default_device_changed", source="poll")
            return

        # Windows Core Audio COM IMMNotificationClient + 1.5s poll fallback
        comtypes = None
        enumerator = None
        callback = None
        try:
            import comtypes as _comtypes
            from pycaw.api.mmdeviceapi import IMMNotificationClient
            from pycaw.utils import AudioUtilities

            comtypes = _comtypes
            try:
                comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
            except Exception:
                comtypes.CoInitialize()

            enumerator = AudioUtilities.GetDeviceEnumerator()
            watcher_ref = self

            class _EndpointNotificationClient(comtypes.COMObject):
                _com_interfaces_ = [IMMNotificationClient]

                def OnDefaultDeviceChanged(self, flow, role, pwstrDefaultDeviceId):
                    try:
                        if flow in (_E_RENDER, _E_CAPTURE) and role in (_E_CONSOLE, _E_MULTIMEDIA, _E_COMMUNICATIONS):
                            flow_lbl = "capture" if flow == _E_CAPTURE else "render"
                            watcher_ref.notify_device_change(
                                reason=f"default_{flow_lbl}_changed",
                                source="com",
                            )
                    except Exception:
                        pass
                    return 0

                def OnDeviceAdded(self, pwstrDeviceId):
                    return 0

                def OnDeviceRemoved(self, pwstrDeviceId):
                    return 0

                def OnDeviceStateChanged(self, pwstrDeviceId, dwNewState):
                    return 0

                def OnPropertyValueChanged(self, pwstrDeviceId, key):
                    return 0

            callback = _EndpointNotificationClient()
            hr = enumerator.RegisterEndpointNotificationCallback(callback)
            if hr not in (0, None):
                logger.warning("RegisterEndpointNotificationCallback returned HRESULT %s; relying on poll fallback.", hr)

            initial = _query_core_audio_defaults_from_enumerator(enumerator)
            with self._state_lock:
                self._last_snapshot = initial
                self._polled_snapshot = initial

            logger.info(
                "AudioDeviceWatcher active (COM + %.1fs poll) -> Input: '%s', Output: '%s'",
                self.poll_interval_sec,
                initial.capture_name or "none",
                initial.render_name or "none",
            )

            while not self._stop_event.wait(self.poll_interval_sec):
                try:
                    snap = _query_core_audio_defaults_from_enumerator(enumerator)
                except Exception as exc:
                    logger.debug("Core Audio poll warning: %s", exc)
                    continue
                with self._state_lock:
                    prev_polled = self._polled_snapshot
                if snap.differs_from(prev_polled):
                    with self._state_lock:
                        prev_cap = prev_polled.capture_id
                        prev_ren = prev_polled.render_id
                        self._polled_snapshot = snap
                    if snap.capture_id != prev_cap and snap.render_id != prev_ren:
                        reason = "default_audio_changed"
                    elif snap.capture_id != prev_cap:
                        reason = "default_capture_changed"
                    else:
                        reason = "default_render_changed"
                    self.notify_device_change(reason=reason, source="poll")
        except Exception as exc:
            logger.warning("AudioDeviceWatcher COM setup failed (%s); falling back to safe poll.", exc)
            # Fall back to lightweight snapshot polling even if COM callback registration fails
            while not self._stop_event.wait(self.poll_interval_sec):
                try:
                    snap = get_windows_default_audio_snapshot()
                    with self._state_lock:
                        prev_polled = self._polled_snapshot
                    if snap.differs_from(prev_polled):
                        with self._state_lock:
                            self._polled_snapshot = snap
                        self.notify_device_change(reason="default_device_changed", source="poll")
                except Exception:
                    pass
        finally:
            if enumerator is not None and callback is not None:
                try:
                    enumerator.UnregisterEndpointNotificationCallback(callback)
                except Exception:
                    pass
            callback = None
            enumerator = None
            if comtypes is not None:
                try:
                    comtypes.CoUninitialize()
                except Exception:
                    pass
