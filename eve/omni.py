"""The body: LFM3-Omni through llama.cpp's OpenAI-compatible server.

Eve never asks this model to think. It is used as hardware only: hear (ASR), see (image and video
with its soundtrack), and speak (24 kHz TTS). Request shapes follow
llama.cpp-b13368/tools/server/README.md: `input_audio` / `image_url` / `input_video` content parts
on /v1/chat/completions, and /v1/audio/speech for speech out.

ASR needs the system prompt. Without "Perform ASR in <lang>." the model describes the audio, which
is useful for ambience and useless for a transcript, so the two are separate helpers here.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from . import log, media as M

LOG = log.get("omni")
MAX_INLINE_MEDIA = 8 * 1024 * 1024  # above this, hand the server a file:// path instead


class OmniError(RuntimeError):
    pass


@dataclass
class Caps:
    model_id: str = ""
    image: bool = False
    audio_in: bool = False
    video: bool = False
    speech_out: bool = False
    voices: list = field(default_factory=list)
    build_info: str = ""
    media_marker: str = ""
    raw: dict = field(default_factory=dict)

    def summary(self) -> dict:
        return {"model": self.model_id, "image": self.image, "audio": self.audio_in,
                "video": self.video, "speech": self.speech_out, "voices": list(self.voices),
                "build": self.build_info}

    def missing(self) -> list[str]:
        want = {"vision (images)": self.image, "audio in": self.audio_in, "video": self.video,
                "speech out": self.speech_out}
        return [name for name, ok in want.items() if not ok]


class Omni:
    """Serialized client: one 2B omni model on one GPU, so requests queue instead of thrashing."""

    def __init__(self, cfg):
        self.cfg = cfg
        self._lock = threading.Lock()
        self._client: httpx.Client | None = None
        self._base = ""
        self._caps: Caps | None = None
        self._interrupt = threading.Event()
        self.last_rate = 24000  # sample rate of the last speech response, set from its headers

    # ------------------------------------------------------------------ plumbing
    def base_url(self) -> str:
        return str(self.cfg.get("omni_base_url") or "").rstrip("/")

    def root_url(self) -> str:
        base = self.base_url()
        return base[:-3] if base.endswith("/v1") else base

    def client(self) -> httpx.Client:
        base = self.base_url()
        if not base:
            raise OmniError("omni_base_url is empty")
        with self._lock:
            if self._client is None or base != self._base:
                self._client = httpx.Client(
                    base_url=base,
                    timeout=httpx.Timeout(10.0, read=float(self.cfg.get("omni_timeout_s")),
                                          write=120.0, pool=10.0),
                    headers={"Authorization": "Bearer none", "Accept": "application/json"},
                )
                self._base = base
                self._caps = None
            return self._client

    def close(self) -> None:
        with self._lock:
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:
                    pass
            self._client, self._base, self._caps = None, "", None

    def _post(self, path: str, payload: dict, stream=False, retry=True):
        client = self.client()
        try:
            with self._lock:
                if stream:
                    return client.stream("POST", path, json=payload)
                return client.post(path, json=payload)
        except httpx.TransportError as exc:
            if retry:
                LOG.warning("omni %s failed (%s), retrying once", path, exc)
                time.sleep(0.6)
                return self._post(path, payload, stream=stream, retry=False)
            raise OmniError(f"omni server unreachable at {self.base_url()}: {exc}") from exc

    def _error(self, response, what: str) -> OmniError:
        text = ""
        try:
            data = response.json()
            text = str(data.get("error", {}).get("message") or data.get("error") or data)
        except Exception:
            text = (response.text or "")[:400]
        return OmniError(f"{what}: HTTP {response.status_code}: {text}")

    # ------------------------------------------------------------------ status
    def health(self, timeout: float = 3.0) -> str:
        """`up`, `loading`, `down` or `error:<msg>`, from GET /health (served at the root)."""
        try:
            response = self.client().get(self.root_url() + "/health", timeout=timeout)
        except Exception as exc:
            return f"error:{type(exc).__name__}"
        if response.status_code == 200:
            return "up"
        if response.status_code == 503:
            return "loading"
        return "down"

    def wait_ready(self, timeout: float = 600.0, progress=None) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            state = self.health()
            if state == "up":
                return True
            if progress:
                progress(state)
            time.sleep(1.5 if state == "loading" else 0.8)
        return False

    def caps(self, refresh: bool = False) -> Caps:
        with self._lock:
            cached = self._caps
        if cached and not refresh:
            return cached
        caps = Caps()
        client = self.client()
        root = self.root_url()
        try:
            response = client.get(root + "/v1/models")
            if response.status_code == 200:
                data = (response.json().get("data") or [{}])[0]
                arch = data.get("architecture") or {}
                ins = [str(x).lower() for x in arch.get("input_modalities") or []]
                outs = [str(x).lower() for x in arch.get("output_modalities") or []]
                caps.model_id = str(data.get("id") or "")
                caps.image = "image" in ins
                caps.audio_in = "audio" in ins
                caps.video = "video" in ins
                caps.speech_out = "audio" in outs
                caps.raw["models"] = data
        except httpx.TransportError as exc:
            raise OmniError(f"omni server unreachable at {self.base_url()}: {exc}") from exc
        try:
            props = client.get(root + "/props")  # /props is at the root, not under /v1
            if props.status_code == 200:
                body = props.json()
                caps.voices = [str(v) for v in (body.get("voices") or [])]
                caps.build_info = str(body.get("build_info") or "")
                caps.media_marker = str(body.get("media_marker") or "")
                modalities = body.get("modalities") or {}
                if isinstance(modalities, dict):
                    caps.image = caps.image or bool(modalities.get("vision"))
                caps.raw["props"] = {k: body.get(k) for k in
                                     ("voices", "modalities", "model_path", "build_info",
                                      "is_sleeping", "total_slots") if k in body}
        except httpx.HTTPError:
            pass  # /props is optional
        with self._lock:
            self._caps = caps
        return caps

    # ------------------------------------------------------------------ chat core
    def chat(self, messages, max_tokens: int = 512, temperature: float = 0.0,
             extra: dict | None = None) -> dict:
        payload = {"model": self.cfg.get("omni_model"), "messages": messages,
                   "max_tokens": int(max_tokens), "temperature": float(temperature),
                   "stream": False}
        payload.update(extra or {})
        response = self._post("/chat/completions", payload)
        try:
            if response.status_code != 200:
                raise self._error(response, "omni chat")
            data = response.json()
        finally:
            try:
                response.close()
            except Exception:
                pass
        choice = (data.get("choices") or [{}])[0]
        text = ((choice.get("message") or {}).get("content") or choice.get("text") or "").strip()
        return {"text": text, "usage": data.get("usage") or {}, "timings": data.get("timings") or {},
                "id": data.get("id", "")}

    # ------------------------------------------------------------------ ears
    def asr(self, audio: bytes, rate: int = 16000, lang: str | None = None) -> dict:
        """Transcribe a wav (or s16 mono pcm, wrapped here) with `Perform ASR in <lang>`."""
        wav = audio if audio[:4] == b"RIFF" else M.pcm16_to_wav(audio, rate)
        started = time.time()
        out = self.chat([
            {"role": "system", "content": f"Perform ASR in {lang or self.cfg.get('asr_lang')}."},
            {"role": "user", "content": [{"type": "input_audio",
                                          "input_audio": {"data": M.b64(wav), "format": "wav"}}]},
        ], max_tokens=512)
        out["ms"] = round((time.time() - started) * 1000, 1)
        out["audio_bytes"] = len(wav)
        return out

    def listen_ambience(self, audio: bytes, rate: int = 16000,
                        question: str = "Describe what you hear: speech, sounds, music, mood.") -> dict:
        wav = audio if audio[:4] == b"RIFF" else M.pcm16_to_wav(audio, rate)
        return self.chat([
            {"role": "system", "content": "You are describing audio. Be concrete and brief."},
            {"role": "user", "content": [{"type": "input_audio",
                                          "input_audio": {"data": M.b64(wav), "format": "wav"}},
                                         {"type": "text", "text": question}]},
        ], max_tokens=256)

    # ------------------------------------------------------------------ eyes
    def describe(self, image: bytes, question: str = "Describe this image.",
                 mime: str = "image/jpeg", system: str | None = None) -> dict:
        started = time.time()
        out = self.chat([
            {"role": "system", "content": system or
             "Answer questions about the image. Base every answer only on what can be seen. "
             "If something is unclear, say so. Respond with text."},
            {"role": "user", "content": [{"type": "image_url",
                                          "image_url": {"url": M.data_url(image, mime)}},
                                         {"type": "text", "text": question}]},
        ], max_tokens=512)
        out["ms"] = round((time.time() - started) * 1000, 1)
        return out

    def watch_video(self, source: Path | str | bytes, question: str = "What happens here?",
                    media_dir: Path | None = None) -> dict:
        """Frames plus the soundtrack. llama.cpp samples 2 fps, 4 to 384 frames, whatever we ask."""
        if isinstance(source, (bytes, bytearray)):
            part = {"type": "input_video", "input_video": {"data": M.b64(bytes(source))}}
        else:
            path = Path(source)
            if not path.is_file():
                raise OmniError(f"no such video: {path}")
            if path.stat().st_size > MAX_INLINE_MEDIA and media_dir is not None:
                part = {"type": "input_video",
                        "input_video": {"url": path.resolve().as_uri()}}
            else:
                part = {"type": "input_video", "input_video": {"data": M.b64(path.read_bytes())}}
        started = time.time()
        out = self.chat([
            {"role": "system", "content": "Answer questions about the video using what you see and hear."},
            {"role": "user", "content": [part, {"type": "text", "text": question}]},
        ], max_tokens=512)
        out["ms"] = round((time.time() - started) * 1000, 1)
        return out

    # ------------------------------------------------------------------ mouth
    def interrupt(self) -> None:
        self._interrupt.set()

    def speak(self, text: str, voice: str | None = None, lang: str | None = None,
              on_chunk=None, chunk_ms: float = 120.0) -> dict:
        """Text to 24 kHz speech. Streams raw s16 mono so playback starts before TTS finishes.

        `on_chunk(pcm, seq)` is called as pieces arrive (web clients and the local speaker both
        consume it); the return value carries the whole wav for the transcript.
        """
        text = str(text or "").strip()
        if not text:
            return {"wav": b"", "chunks": 0, "ms": 0.0, "voice": "", "rate": 0, "empty": True}
        voice = voice or str(self.cfg.get("voice_name") or "female")
        payload = {"model": self.cfg.get("omni_model"), "input": text, "voice": voice,
                   "response_format": "pcm", "stream_format": "audio"}
        if lang or self.cfg.get("voice_lang"):
            payload["lang"] = lang or self.cfg.get("voice_lang")
        self._interrupt.clear()
        started = time.time()
        rate = 24000
        pieces: list[bytes] = []
        seq = 0
        first_ms = 0.0
        client = self.client()
        with self._lock:
            try:
                with client.stream("POST", "/audio/speech", json=payload) as response:
                    if response.status_code != 200:
                        response.read()
                        raise self._error(response, "omni speech")
                    rate = _rate_from_content_type(response.headers.get("content-type"), rate)
                    self.last_rate = rate
                    step = max(2, M.ms_to_frames(chunk_ms, rate) * M.CHUNK_ALIGN)
                    buffer = b""
                    for block in response.iter_bytes(step):
                        buffer += block
                        while len(buffer) >= step:
                            piece, buffer = buffer[:step], buffer[step:]
                            pieces.append(piece)
                            if not first_ms:
                                first_ms = (time.time() - started) * 1000.0
                            if on_chunk:
                                try:
                                    on_chunk(piece, seq)
                                except Exception as exc:  # a dead client must not kill speech
                                    LOG.debug("speech chunk %d dropped: %s", seq, exc)
                            seq += 1
                        if self._interrupt.is_set():
                            LOG.info("speech interrupted after %d chunks", seq)
                            break
                    if buffer and not self._interrupt.is_set():
                        pieces.append(buffer)
                        if on_chunk:
                            on_chunk(buffer, seq)
                        seq += 1
            except httpx.TransportError as exc:
                raise OmniError(f"omni speech failed: {exc}") from exc
        pcm = b"".join(pieces)
        out = {"wav": M.pcm16_to_wav(pcm, rate) if pcm else b"", "pcm": pcm, "chunks": seq,
               "rate": rate, "voice": voice, "ms": round((time.time() - started) * 1000, 1),
               "first_ms": round(first_ms, 1), "frames": len(pcm) // M.CHUNK_ALIGN, "text": text}
        out["duration_ms"] = M.frames_to_ms(out["frames"], rate)
        return out


def _rate_from_content_type(header: str | None, default: int) -> int:
    if not header:
        return default
    match = re.search(r"rate=(\d+)", header)
    return int(match.group(1)) if match else default


# --------------------------------------------------------------------------- the server process


def server_args(cfg) -> list[str]:
    """The exact llama-server command line: Vulkan, the mmproj pair, no reasoning, one slot."""
    binary = Path(cfg.get("omni_binary"))
    if not binary.is_file():
        raise OmniError(f"llama-server not found at {binary}")
    for key in ("omni_model_path", "omni_mmproj_path"):
        if not Path(cfg.get(key)).is_file():
            raise OmniError(f"{key} not found: {cfg.get(key)}")
    paths = cfg.paths()
    args = [str(binary),
            "-m", str(cfg.get("omni_model_path")),
            "-mm", str(cfg.get("omni_mmproj_path")),
            "-dev", str(cfg.get("omni_device") or "Vulkan0"),
            "-ngl", "99", "-fa", "on",
            "-c", str(int(cfg.get("omni_ctx"))), "-np", "1",
            "-a", str(cfg.get("omni_model")),
            "--host", "127.0.0.1", "--port", str(int(cfg.get("omni_port"))),
            "--alias", str(cfg.get("omni_model")),
            "--reasoning", "off",
            "--timeout", "600",
            "--media-path", str(paths["root"]),
            "--log-file", str(paths["logs"] / "omni.log")]
    if cfg.get("audio_backend") == "native":
        args.append("--no-webui")
    return args


class OmniProcess:
    """Start, watch and stop the local llama-server. Kept separate so `eve omni` and the GUI share it."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.proc: subprocess.Popen | None = None

    def pid_file(self) -> Path:
        return self.cfg.paths()["logs"] / "omni.pid"

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, wait: float = 600.0, on_progress=None) -> bool:
        if self.running():
            return True
        args = server_args(self.cfg)
        LOG.info("launching the body: %s", " ".join(args))
        self.proc = subprocess.Popen(args, cwd=str(self.cfg.paths()["root"]),
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        self.pid_file().write_text(str(self.proc.pid), encoding="utf-8")
        omni = Omni(self.cfg)
        ready = omni.wait_ready(timeout=wait, progress=on_progress)
        if not ready:
            LOG.error("omni server did not become healthy; see logs/omni.log")
        return ready

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=10)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    self.proc.kill()
                except OSError:
                    pass
        self.proc = None
        try:
            self.pid_file().unlink()
        except OSError:
            pass
