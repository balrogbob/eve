"""The ears: a microphone thread that turns sound into turns.

One thread reads 16 kHz mono frames from the native backend, hands them to the VAD, and when an
utterance closes it transcribes with the omni model and starts an agent turn. While Eve is speaking
the mic is normally ignored (there is no acoustic echo cancellation on this machine, so the speakers
would trigger themselves); with barge-in on, only loud speech close to the speakers interrupts.

A second optional reader listens to what the PC itself is playing (WASAPI loopback) and keeps a
short description of it in the perception buffer, never as a turn of its own.
"""

from __future__ import annotations

import threading
import time

from . import log, media as M
from .vad import FRAME_MS, Vad

LOG = log.get("ears")
CHUNK_FRAMES = int(FRAME_MS * 16.0)  # 30 ms at 16 kHz


class Ears:
    def __init__(self, eve, source: str = "mic", barge_in: bool | None = None,
                 loopback: bool | None = None, rate: int = 16000):
        self.eve = eve
        self.cfg = eve.cfg
        self.source = source
        self.rate = int(rate)
        self.barge_in = bool(self.cfg.get("barge_in")) if barge_in is None else barge_in
        self.loopback = bool(self.cfg.get("loopback_enabled")) if loopback is None else loopback
        self.vad = Vad(rate=self.rate, gain_db=float(self.cfg.get("vad_gain")),
                       max_utter_s=float(self.cfg.get("max_utter_s")),
                       barge_gain_db=float(self.cfg.get("barge_gain")))
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self.utterances = 0
        self.transcripts = 0
        self.last_text = ""
        self.last_error = ""

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> bool:
        io_module = self._io()
        if io_module is None:
            LOG.error("no audio backend: build native/eve_audio.dll or set EVE_AUDIO_BACKEND=ffmpeg")
            self.last_error = "no audio backend"
            return False
        self._threads = [threading.Thread(target=self._mic_loop, name="eve-mic", daemon=True)]
        if self.loopback:
            self._threads.append(threading.Thread(target=self._loopback_loop, name="eve-loopback",
                                                  daemon=True))
        for thread in self._threads:
            thread.start()
        LOG.info("ears open on %r (barge-in %s, loopback %s)", self.cfg.get("mic_device") or
                 "default", self.barge_in, self.loopback)
        return True

    def stop(self) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=2.0)
        self._threads = []

    def _io(self):
        try:
            from .audio import io as io_module
        except Exception as exc:
            LOG.debug("native audio import failed: %s", exc)
            return None
        ok, reason = io_module.available()
        if not ok:
            LOG.error("native audio unavailable: %s", reason)
            return None
        return io_module

    def _open(self, io_module, kind: str, name: str):
        from . import devices
        factory = io_module.Recorder if kind == "capture" else io_module.Loopback
        return factory(device=devices.resolve(io_module, name, kind), rate=self.rate)

    # ------------------------------------------------------------------ mic
    def _mic_loop(self) -> None:
        io_module = self._io()
        if io_module is None:
            return
        backoff = 1.0
        while not self._stop.is_set():
            stream = None
            try:
                stream = self._open(io_module, "capture", str(self.cfg.get("mic_device") or ""))
                backoff = 1.0
                self._pump(stream)
            except Exception as exc:
                self.last_error = str(exc)
                LOG.error("microphone loop stopped: %s (retrying in %.0fs)", exc, backoff)
                self._stop.wait(backoff)
                backoff = min(15.0, backoff * 2)
            finally:
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

    def _pump(self, stream) -> None:
        self.vad.reset()
        while not self._stop.is_set():
            speaking = self.eve.voice.speaking
            pcm = stream.read(CHUNK_FRAMES)
            if not pcm:
                continue
            events = self.vad.push(pcm, barge=speaking and self.barge_in)
            for event in events:
                if speaking and not self.barge_in:
                    continue
                self._handle(event, "mic")

    def _handle(self, event: dict, source: str) -> None:
        if self.vad.too_short(event):
            LOG.debug("utterance too short (%.0f ms), ignored", event.get("ms", 0))
            return
        self.utterances += 1
        pcm = event["pcm"]
        wav = M.pcm16_to_wav(pcm, self.rate)
        ref = self.eve.media.save(wav, source, "wav")
        interrupting = self.eve.voice.speaking and self.barge_in
        if interrupting:
            LOG.info("barge-in: stopping speech, %.0f ms of new audio heard", event["ms"])
            self.eve.agent.interrupt()
        self._stop.wait(0.08)  # let the tail of playback drain before the request
        try:
            answer = self.eve.omni.asr(wav)
        except Exception as exc:
            self.last_error = str(exc)
            LOG.error("ASR failed: %s", exc)
            self.eve.emit("note", {"kind": "error", "text": f"could not hear: {exc}"})
            return
        text = (answer.get("text") or "").strip()
        if not text:
            LOG.info("heard %d ms of audio with no words", event["ms"])
            return
        self.transcripts += 1
        self.last_text = text
        LOG.info("heard (%.0f ms, %.0f ms transcribe): %s", event["ms"], answer.get("ms", 0), text)
        self.eve.emit("chat_user", {"text": text, "source": source, "asr_ms": answer.get("ms")})
        heard = {"text": text, "media": ref, "utter_ms": event["ms"], "ms": answer.get("ms"),
                 "level_db": event.get("level_db"), "noise_db": event.get("noise_db"),
                 "continues": event.get("continues")}
        try:
            self.eve.agent.run_turn(source="voice", heard=heard)
        except Exception as exc:  # a bad turn must not close the ears
            self.last_error = str(exc)
            LOG.exception("voice turn failed")

    # ------------------------------------------------------------------ loopback
    def _loopback_loop(self) -> None:
        io_module = self._io()
        if io_module is None:
            return
        interval = 45.0
        while not self._stop.is_set():
            stream = None
            try:
                stream = self._open(io_module, "loopback",
                                    str(self.cfg.get("loopback_device") or ""))
                deadline = time.time() + 20.0
                pcm = b""
                while time.time() < deadline and not self._stop.is_set():
                    pcm += stream.read(CHUNK_FRAMES)
                    if self.eve.voice.speaking:
                        pcm = b""  # do not describe Eve's own voice back to her
                rms = M.pcm_rms(pcm)
                if rms < 200:
                    self.eve.note_ambience("")
                else:
                    wav = M.pcm16_to_wav(pcm, self.rate)
                    answer = self.eve.omni.listen_ambience(
                        wav, question="In one short sentence: what is this audio?")
                    self.eve.note_ambience(answer.get("text", ""))
                self._stop.wait(interval)
            except Exception as exc:
                self.last_error = str(exc)
                LOG.warning("loopback listener stopped: %s", exc)
                self._stop.wait(8.0)
            finally:
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

    def status(self) -> dict:
        return {"running": bool(self._threads), "source": self.source,
                "barge_in": self.barge_in, "loopback": self.loopback,
                "utterances": self.utterances, "transcripts": self.transcripts,
                "last_text": self.last_text, "error": self.last_error,
                "noise_db": round(self.vad.noise_db, 1)}
