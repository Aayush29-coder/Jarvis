"""Audio device monitoring and PortAudio hot-swap helpers for Jarvis."""

from jarvis.audio.device_watcher import (
    AudioChangeEvent,
    AudioDeviceSnapshot,
    AudioDeviceWatcher,
    is_audio_disconnect_error,
    reinitialize_sounddevice,
)

__all__ = [
    "AudioChangeEvent",
    "AudioDeviceSnapshot",
    "AudioDeviceWatcher",
    "is_audio_disconnect_error",
    "reinitialize_sounddevice",
]
