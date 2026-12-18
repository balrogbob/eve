"""Speech detection on the 16 kHz mono stream, so the agent hears utterances and not a stream.

Deliberately dependency-free: an adaptive noise floor and an RMS gate in pure Python. A model VAD
would be better, but it would also mean torch or onnxruntime on Python 3.14, and this part has to
behave predictably when the microphone is a headset that comes and goes.
"""

from __future__ import annotations

import struct
import time
from collections import deque

from . import log, media as M

LOG = log.get("vad")
FRAME_MS = 30.0
PREROLL_MS = 450.0
HANGOVER_MS = 750.0
HANGOVER_KEEP_MS = 150.0  # how much of the trailing silence survives, so words are not clipped
MIN_SPEECH_MS = 260.0
PREVIEW_FRAMES = 6  # how many quiet frames shape the noise floor


class Vad:
    def __init__(self, rate: int = 16000, gain_db: float = 8.0, max_utter_s: float = 30.0,
                 barge_gain_db: float = 18.0):
        self.rate = int(rate)
        self.gain_db = float(gain_db)
        self.barge_gain_db = float(barge_gain_db)
        self.max_frames = max(10, int(float(max_utter_s) * 1000.0 / FRAME_MS))
        self.preroll = deque(maxlen=max(1, int(PREROLL_MS / FRAME_MS)))
        self.frame_bytes = max(2, int(M.ms_to_frames(FRAME_MS, self.rate)) * M.CHUNK_ALIGN)
        self.reset()

    def reset(self) -> None:
        self.frames: list[bytes] = []
        self.speaking = False
        self.silence = 0
        self.speech_frames = 0
        self.noise_db = -60.0
        self.preview: list[float] = []
        self.started = 0.0
        self.parts: list[dict] = []

    def threshold(self, barge: bool = False) -> float:
        gate = self.barge_gain_db if barge else self.gain_db
        return self.noise_db + max(3.0, float(gate))

    def level(self, frame: bytes) -> float:
        return M.level_db(frame)

    def push(self, pcm: bytes, barge: bool = False) -> list[dict]:
        """Feed bytes (any length); returns finished utterances as {pcm, ms, continues}."""
        out: list[dict] = []
        offset = 0
        while offset + self.frame_bytes <= len(pcm):
            frame = pcm[offset:offset + self.frame_bytes]
            offset += self.frame_bytes
            event = self._push_frame(frame, barge)
            if event:
                out.append(event)
        if offset:  # keep the remainder for the next call
            self._carry = getattr(self, "_carry", b"") + pcm[offset:]
            if len(self._carry) >= self.frame_bytes:
                rest, self._carry = self._carry[:self.frame_bytes], self._carry[self.frame_bytes:]
                event = self._push_frame(rest, barge)
                if event:
                    out.append(event)
        return out

    def _push_frame(self, frame: bytes, barge: bool) -> dict | None:
        db = self.level(frame)
        if not self.speaking and len(self.preview) < PREVIEW_FRAMES:
            self.preview.append(db)
            self.noise_db = sorted(self.preview)[len(self.preview) // 2]
            self.preroll.append(frame)
            return None
        # the floor keeps tracking while quiet, but never chases loud speech upward
        if not self.speaking:
            self.noise_db = 0.95 * self.noise_db + 0.05 * min(db, self.noise_db + 3.0)
        hot = db >= self.threshold(barge)
        if hot:
            if not self.speaking:
                self.speaking = True
                self.started = time.time()
                self.frames = list(self.preroll)
                self.speech_frames = 0
            self.frames.append(frame)
            self.speech_frames += 1
            self.silence = 0
            if len(self.frames) >= self.max_frames:
                return self.finish(split=True)
            return None
        if self.speaking:
            self.frames.append(frame)
            self.silence += 1
            if self.silence * FRAME_MS >= HANGOVER_MS:
                return self.finish(split=False)
        else:
            self.preroll.append(frame)
        return None

    def finish(self, split: bool) -> dict:
        """Close an utterance. The preroll stays (it holds the onset); the dead tail is trimmed."""
        drop = 0 if split else max(0, self.silence - int(HANGOVER_KEEP_MS / FRAME_MS))
        kept = self.frames[: len(self.frames) - drop] if drop else list(self.frames)
        pcm = b"".join(kept)
        frames = len(pcm) // M.CHUNK_ALIGN
        event = {"pcm": pcm, "ms": M.frames_to_ms(frames, self.rate),
                 "speech_ms": round(self.speech_frames * FRAME_MS, 1),
                 "preroll_ms": round(min(len(self.preroll), int(PREROLL_MS / FRAME_MS)) * FRAME_MS,
                                     1),
                 "continues": bool(split),
                 "level_db": round(max((self.level(f) for f in kept[::3]), default=-120.0), 1),
                 "noise_db": round(self.noise_db, 1), "started": self.started}
        LOG.debug("utterance %.0f ms of speech, %.0f ms kept (split=%s, %.1f dB over %.1f dB)",
                  event["speech_ms"], event["ms"], split, event["level_db"], self.noise_db)
        self.frames = []
        self.speaking = False
        self.silence = 0
        self.speech_frames = 0
        if not split:
            self.preroll.clear()
        return event

    def too_short(self, event: dict) -> bool:
        """Reject clicks and breath: judged on the speech itself, not the padding around it."""
        return float(event.get("speech_ms") or event.get("ms", 0)) < MIN_SPEECH_MS


def pcm_frames(pcm: bytes, frame_bytes: int) -> list[bytes]:
    return [pcm[i:i + frame_bytes] for i in range(0, len(pcm), frame_bytes)]


def split_long(event: dict, max_ms: float, rate: int = 16000) -> list[dict]:
    """Cut an over-long utterance into chunks ASR can still handle in one prompt."""
    if event["ms"] <= max_ms:
        return [event]
    step = M.ms_to_frames(max_ms, rate) * M.CHUNK_ALIGN
    return [{"pcm": event["pcm"][i:i + step], "ms": M.frames_to_ms(len(event["pcm"][i:i + step])
                                                                   // M.CHUNK_ALIGN, rate),
             "continues": i + step < len(event["pcm"]), "level_db": event.get("level_db", 0),
             "noise_db": event.get("noise_db", 0), "started": event.get("started", 0)}
            for i in range(0, len(event["pcm"]), step)]
