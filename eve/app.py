"""Composition root: build every part of Eve once and wire them together.

Both `eve gui` and `eve voice` (and the tests) go through this class, so there is exactly one place
where the body, the brain, the world, the voice and the transcript meet.
"""

from __future__ import annotations

import hashlib
import shutil
import threading
import time
import uuid
from pathlib import Path

from . import brain as brain_mod  # noqa
from . import hub as hub_mod
from . import log, media as M
from . import memory as memory_mod
from . import motion as motion_mod
from . import skills as skills_mod
from . import omni as omni_mod
from . import procibridge, tools as tools_mod
from . import transcript as transcript_mod
from . import world as world_mod
from .agent import Agent, Voice

LOG = log.get("app")


def _sha(data: bytes) -> str:
    """Short fingerprint of the system prompt, so a transcript says which Eve it was."""
    return hashlib.sha1(data or b"").hexdigest()[:12]


class Eve:
    def __init__(self, cfg=None, session: str | None = None, world_build: bool = True):
        from . import config as config_mod
        self.cfg = cfg or config_mod.load()
        self.paths = self.cfg.paths()
        log.setup(self.cfg.get("log_level"), self.paths["logs"])
        self.media = M.Media(self.paths["media"])
        self.hub = hub_mod.Hub()
        self.omni = omni_mod.Omni(self.cfg)
        self.omni_process = omni_mod.OmniProcess(self.cfg)
        self.brain = brain_mod.Brain(self.cfg)
        self.memory = memory_mod.Memory(self.paths["memory"])
        self.bridge = procibridge.Bridge(self.cfg)
        self.transcript = transcript_mod.Transcript(self.paths["sessions"], session, self.media)
        self.world = world_mod.World(self.cfg, self.media, self.bridge, emit=self.emit)
        self.motion = motion_mod.MotionPack(self.paths["web"],
                                uploads=self.paths["uploads"] / "avatar.vrm")
        self.skills = skills_mod.Skills(self.paths["skills"])
        self._approvals: dict[str, dict] = {}
        self._frames: dict[str, dict] = {}
        self.confirm = self._confirm_default
        self.tools = tools_mod.Tools(self.cfg, self.omni, self.world, self.memory, self.media,
                                     confirm=self._confirm, emit=self.emit, audio=self._audio_io(),
                                     motion=self.motion, skills=self.skills)
        self.voice = Voice(self.cfg, self.omni, self.media, emit=self.emit)
        self.agent = Agent(self.cfg, self.omni, self.brain, self.tools, self.world, self.memory,
                           self.transcript, voice=self.voice, emit=self.emit)
        self.tools.speaker = self.agent.speak
        self.world.register_frame_provider(self.render_from)
        self.world.start_physics()
        self.hub.on_event = self._mirror_event
        self.started = time.time()
        self.transcript.start(self.meta())
        if world_build:
            try:
                self.world.build()
            except Exception as exc:
                LOG.warning("world not built yet: %s", exc)
                self.emit("note", {"kind": "warn",
                                   "text": f"world not built: {type(exc).__name__}: {exc}"})

    # ------------------------------------------------------------------ wiring helpers
    def _audio_io(self):
        try:
            from .audio import io as audio_io
            return audio_io if audio_io.available()[0] else None
        except Exception:
            return None

    def emit(self, event: str, data=None) -> dict:
        # physics interpolation and audio blocks are marked ephemeral by the hub, so they reach the
        # tabs without taking a replay slot
        return self.hub.publish(event, data)

    def _mirror_event(self, event: str, data) -> None:
        """Persist what the agent did, so a transcript can be rebuilt from the event stream."""
        if event in ("world_patch", "expression", "gesture", "light"):
            actor = data.get("actor") if isinstance(data, dict) else None
            if event == "world_patch" and actor == "physics":
                return  # a settling object emits a patch per tick: noise, not something to train on
            self.transcript.event(event, data if isinstance(data, dict) else {"data": data})

    def meta(self) -> dict:
        caps = {}
        try:
            caps = self.omni.caps().summary()
        except Exception:
            pass
        return {"schema": transcript_mod.SCHEMA,
                "body": {"base_url": self.cfg.get("omni_base_url"), "model": self.cfg.get("omni_model"),
                         "quant": Path(str(self.cfg.get("omni_model_path"))).name,
                         "mmproj": Path(str(self.cfg.get("omni_mmproj_path"))).name,
                         "device": self.cfg.get("omni_device"), "caps": caps,
                         "motion": self.motion.summary(),
                         "body_model": str(self.cfg.get("avatar_body") or "")},
                "skills": self.skills.summary(),
                "brain": {"provider": self.cfg.get("brain_provider"),
                          "base_url": self.brain.base_url(), "model": self.cfg.get("brain_model")},
                "voice": {"name": self.cfg.get("voice_name"), "lang": self.cfg.get("voice_lang"),
                          "in_rate": 16000, "out_rate": 24000},
                "vad": {"gain_db": self.cfg.get("vad_gain"), "barge_db": self.cfg.get("barge_gain"),
                        "max_utter_s": self.cfg.get("max_utter_s")},
                "world": {"asset": self.cfg.get("world_asset"), "variant": self.cfg.get("world_variant"),
                          "seed": self.cfg.get("world_seed"), "props": self.cfg.get("world_props")},
                "tools": [t["function"]["name"] for t in self.tools.definitions()],
                "system_prompt_sha": _sha((self.agent.persona or "").encode("utf-8")),
                "asr_prompt": f"Perform ASR in {self.cfg.get('asr_lang')}.",
                "machine": {"gpu": "Intel Arc (Vulkan)", "ffmpeg": shutil.which("ffmpeg")}}

    # ------------------------------------------------------------------ status
    def audio_status(self) -> dict:
        io_module = self._audio_io()
        out = {"backend": self.cfg.get("audio_backend"), "built": bool(io_module),
               "mic": self.cfg.get("mic_device"), "output": self.cfg.get("output_device"),
               "loopback": self.cfg.get("loopback_device"), "native": bool(io_module)}
        if io_module:
            try:
                out["devices"] = {kind: io_module.list_devices(kind)
                                  for kind in ("capture", "playback", "loopback")}
                out["loopback_supported"] = io_module.loopback_supported()
            except Exception as exc:
                out["error"] = str(exc)
        else:
            out["ffmpeg"] = bool(shutil.which("ffmpeg"))
        return out

    def status(self) -> dict:
        body_state = self.omni.health()
        caps = {}
        if body_state == "up":
            try:
                caps = self.omni.caps().summary()
            except Exception as exc:
                body_state = f"error:{type(exc).__name__}"
        snapshot = self.world.snapshot()
        procibattle_ok, procibattle_note = procibridge.available(self.cfg.get("procibattle_dir"))
        return {"ok": body_state == "up", "ts": round(time.time(), 3),
                "uptime_s": round(time.time() - self.started, 1),
                "omni": {"state": body_state, "url": self.cfg.get("omni_base_url"), "caps": caps},
                "brain": {"provider": self.cfg.get("brain_provider"),
                          "base_url": self.brain.base_url(), "model": self.cfg.get("brain_model"),
                          "ok": bool(self.brain.base_url() and self.cfg.get("brain_api_key")),
                          "key_set": bool(self.cfg.get("brain_api_key"))},
                "audio": self.audio_status(),
                "skills": self.skills.summary(),
                "world": {"built": snapshot["built"], "asset": snapshot["level"].get("asset"),
                          "rev": snapshot["rev"], "objects": len(snapshot["objects"]),
                          "procibattle": procibattle_ok, "note": procibattle_note},
                "body": {"clients": self.hub.count(),
                         "motion": self.motion.summary(),
                         "avatar": bool((self.paths["uploads"] / "avatar.vrm").is_file()),
                         "speaking": self.voice.speaking},
                "agent": {"turns": self.agent.turns, "history": len(self.agent.history),
                          "error": self.agent.last_error},
                "memory": self.memory.stats()}

    # ------------------------------------------------------------------ control
    def _confirm(self, action: str, detail: str) -> bool:
        return bool(self.confirm(action, detail))

    def _confirm_default(self, action: str, detail: str) -> bool:
        """Ask a human: the console if there is one, otherwise the browser, otherwise no."""
        import sys
        if sys.stdin and sys.stdin.isatty():
            try:
                answer = input(f"\nEve wants to {action}: {detail}\napprove? [y/N] ").strip().lower()
                return answer in ("y", "yes")
            except (EOFError, KeyboardInterrupt):
                return False
        return self._ask_browser(action, detail)

    def _ask_browser(self, action: str, detail: str, timeout: float = 45.0) -> bool:
        approval_id = uuid.uuid4().hex[:10]
        slot = {"event": threading.Event(), "ok": False}
        self._approvals[approval_id] = slot
        self.emit("note", {"kind": "approval", "id": approval_id, "action": action,
                           "detail": detail})
        try:
            return bool(slot["event"].wait(timeout)) and slot["ok"]
        finally:
            self._approvals.pop(approval_id, None)

    def approve(self, approval_id: str, ok: bool = True) -> bool:
        slot = self._approvals.get(str(approval_id))
        if slot is None:
            return False
        slot["ok"] = bool(ok)
        slot["event"].set()
        return True

    def render_from(self, camera: dict, width: int = 1024, height: int = 576,
                    timeout: float = 8.0) -> bytes | None:
        """Ask a connected renderer for one frame from `camera` and wait for it."""
        client = self.hub.best_client()
        if client is None:
            return None
        render_id = uuid.uuid4().hex[:10]
        slot = {"event": threading.Event(), "png": None, "client": client}
        self._frames[render_id] = slot
        self.hub.request_render(client, {"render_id": render_id, "camera": camera,
                                         "width": int(width), "height": int(height),
                                         "deadline": round(time.time() + timeout, 3)})
        try:
            if not slot["event"].wait(max(0.5, float(timeout))):
                LOG.info("no frame from %s within %.1fs", client[:8], timeout)
                return None
            return slot["png"]
        finally:
            self._frames.pop(render_id, None)

    def render_done(self, render_id: str, image_b64: str) -> bool:
        slot = self._frames.get(str(render_id))
        if slot is None:
            return False
        try:
            slot["png"] = M.unb64(image_b64)
        except Exception as exc:
            LOG.warning("bad frame payload: %s", exc)
            slot["png"] = None
        slot["event"].set()
        return True

    def poll_brain(self) -> dict:
        """Ask the endpoint what models and what context window it offers. Worth doing at boot: the
        description of the room that goes into every prompt is sized from the answer, so until this
        runs the agent stays on the cautious budget and a 128k model is told less than it could hold.
        """
        try:
            models = self.brain.list_models(refresh=True)
        except (brain_mod.BrainError, OSError, ValueError) as exc:
            LOG.info("model discovery at boot failed: %s", exc)
            return {"ok": False, "error": str(exc)}
        chosen = str(self.cfg.get("brain_model") or "")
        match = next((m for m in models if str(m.get("id")) == chosen), None)
        advertised = match or (models[0] if models else None)
        name = str((advertised or {}).get("id") or "")
        context = int((advertised or {}).get("context") or 0)
        # the configured name and the advertised one differ on local servers all the time, and that
        # difference is the first thing worth knowing when the room description looks short
        called = "" if not name or name == chosen else f" (it advertises itself as {name})"
        LOG.info("brain offers %d model(s); %s%s has a %s token window, room description budget "
                 "%d chars", len(models), chosen or name, called,
                 context if context else "unknown", self.world.context_budget())
        return {"ok": True, "models": len(models), "context": context}

    def build_world(self, **fields) -> dict:
        snapshot = self.world.build(**fields)
        self.emit("note", {"kind": "hint", "text": f"world rebuilt: {snapshot['level']['asset']}"})
        return snapshot

    def restart_omni(self) -> dict:
        self.omni.close()
        self.omni_process.stop()
        ok = self.omni_process.start()
        return self.status() | {"started": ok}

    def shutdown(self) -> None:
        try:
            self.world.stop_physics()
            self.voice.close()
            self.omni.close()
        except Exception:
            pass
