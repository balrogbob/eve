"""Native audio for Eve: microphone, loudspeaker, WASAPI loopback, and WAV glue.

Pure standard library plus the eve_audio.dll built by scripts/build_audio.ps1. `available()` tells
the rest of Eve whether that DLL is there, so everything degrades instead of exploding.
"""
from __future__ import annotations

from .io import (EA_CAPTURE, EA_DUPLEX, EA_FORMAT_F32, EA_FORMAT_S16, EA_LOOPBACK, EA_PLAYBACK,
                 Loopback, Recorder, Speaker, available, decode_audio, default_device,
                 find_device, list_devices, loopback_supported, pcm_frames, pcm_ms, pcm_to_wav,
                 version)
from .native import EveAudioError

__all__ = [
    "EA_CAPTURE", "EA_PLAYBACK", "EA_LOOPBACK", "EA_DUPLEX", "EA_FORMAT_F32", "EA_FORMAT_S16",
    "EveAudioError", "Loopback", "Recorder", "Speaker", "available", "decode_audio",
    "default_device", "find_device", "list_devices", "loopback_supported", "pcm_frames", "pcm_ms",
    "pcm_to_wav", "version",
]
