"""The agent's tools: the senses, the world, and a careful pair of hands.

Every tool returns a plain dict `{"ok": bool, ...}` so the loop can log it, show it in the UI and
hand the text back to the brain. Long media never goes into the brain's context: the brain gets the
omni model's *description*, plus a `media` reference the UI and the transcript can open.

Action policy: run_command and write_file ask first (`ask`), run silently (`auto`), or are refused
(`off`). A refusal is returned as a tool result, so the brain knows to answer differently.
"""

from __future__ import annotations

import json
import math
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote_plus, urljoin, urlparse

import httpx

from . import capture, log, media as M
from . import skills as skills_mod

LOG = log.get("tools")


def fn(name: str, description: str, props: dict, required: list | None = None) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": props, "required": required or []},
    }}


S = lambda **kw: dict({"type": "string"}, **kw)  # noqa: E731 - terse property helper
N = lambda **kw: dict({"type": "number"}, **kw)  # noqa: E731
I = lambda **kw: dict({"type": "integer"}, **kw)  # noqa: E731
B = lambda **kw: dict({"type": "boolean"}, **kw)  # noqa: E731

TOOL_SPECS: list[dict] = [
    # ---- senses (LFM3-Omni)
    fn("see_screen", "Look at the computer screen right now and answer a question about it.",
       {"question": S(description="what to look for; empty for a general description")}),
    fn("look_at_image", "Look at an image file on disk and answer a question about it.",
       {"path": S(description="file path or /api/media name"),
        "question": S()}, ["path"]),
    fn("watch_video", "Watch a video file: its frames and its soundtrack. Ask what happens.",
       {"path": S(), "question": S()}, ["path"]),
    fn("listen", "Record the microphone (or the PC's own audio) and transcribe what was said.",
       {"seconds": N(default=6, minimum=1, maximum=30),
        "source": S(enum=["mic", "loopback"], default="mic")}),
    fn("say", "Say a sentence out loud with the local voice. Use for short spoken lines only.",
       {"text": S(), "voice": S(enum=["female", "male"])}, ["text"]),
    # ---- the body's world
    fn("world_state", "Read the current world: room, your position, what you hold, every object "
       "with its position and what surface it rests on, and the lights.", {}),
    fn("look_around", "Turn your own head and look with your own eyes. Returns what you see from "
       "that direction in the 3D world.",
       {"yaw": N(description="absolute yaw in radians; your current yaw is in world_state"),
        "pitch": N(default=-0.1, minimum=-1.2, maximum=1.2),
        "question": S(description="what you want to know about that view")}),
    fn("move_object", "Move an object to a position, or onto a named surface.",
       {"id": S(), "pos": {"type": "array", "items": N(), "description": "[x, y, z] in metres"},
        "to": S(description="surface id, e.g. long_table_1")}, ["id"]),
    fn("lift_object", "Pick an object up and hold it in your hand.", {"id": S()}, ["id"]),
    fn("drop_object", "Let go of what you are holding; it falls.", {}),
    fn("place_object", "Put a held or nearby object on a surface.",
       {"id": S(), "surface": S(), "offset": {"type": "array", "items": N()}}, ["id", "surface"]),
    fn("push_object", "Push or shove an object in a direction (north, south, east, west, up, down).",
       {"id": S(), "dir": S(enum=["north", "south", "east", "west", "up", "down"]),
        "dist": N(default=0.3, minimum=0.05, maximum=3)}, ["id"]),
    fn("rotate_object", "Turn an object about its vertical axis.",
       {"id": S(), "yaw": N()}, ["id"]),
    fn("spawn_object", "Make a new object appear. kind is a Procibattle asset such as "
       "items/treasure (variant coin, gem, goblet, key) or items/tool (lantern, hammer).",
       {"asset": S(), "variant": S(), "pos": {"type": "array", "items": N()}, "seed": I()},
       ["asset", "variant"]),
    fn("delete_object", "Remove an object from the world.", {"id": S()}, ["id"]),
    fn("open_object", "Open or close a door, lid or chest that the level can move.",
       {"id": S(), "open": B(default=True)}, ["id"]),
    fn("set_light", "Turn a light on or off, or change its colour and strength.",
       {"id": S(), "on": B(), "intensity": N(minimum=0, maximum=6),
        "color": S(description="hex like #ffd9a0")}, ["id"]),
    fn("walk_to", "Walk your body to a thing and face it: an object, a piece of furniture from your "
                  "world list, or a position.",
       {"id": S(description="object id (bottle_1), surface id (stool_4, bar_counter_1), or [x, z]")},
       ["id"]),
    fn("face", "Turn your body toward an object or a position.",
       {"target": S(description="object id or [x, y, z]")}, ["target"]),
    fn("set_expression", "Show a feeling on your face. Call it with the reply, not after it.",
       {"name": S(enum=["neutral", "happy", "sad", "angry", "surprised", "relaxed"]),
        "weight": N(default=1.0, minimum=0, maximum=1), "ms": I(default=2500)}),
    fn("set_gesture", "Move your body: wave, point, nod, shrug, bow, think or dance.",
       {"name": S(enum=["wave", "point", "nod", "shake", "shrug", "bow", "think", "dance", "idle"]),
        "ms": I(default=1600)}, ["name"]),
    fn("list_skills", "List the skill folders the user has installed: name, description and what "
                      "other files each one holds.", {}, []),
    fn("use_skill", "Load a skill's instructions. Read it before working on something it covers - "
       "the body says how to do the job, the extras are guides you can read after.",
       {"name": S()}, ["name"]),
    fn("skill_file", "Read one of a skill's other files (a guide, an example, a script).",
       {"name": S(), "path": S(description="path inside the skill folder")}, ["name", "path"]),
    fn("compact_now", "Write a handoff document for this conversation into the system temp folder "
       "and drop the older part from your context. Use it when you have said a lot and the session "
       "is about to be cut off.",
       {"focus": S(description="what the next part of the session will be about")}, []),
    fn("set_view", "Change the viewer's camera: orbit, third person, first person, or a front "
       "portrait of your face.", {"mode": S(enum=["orbit", "third", "first", "front"])}, ["mode"]),
    fn("rebuild_world", "Generate a new room or building from a seed. This replaces everything.",
       {"asset": S(), "variant": S(), "seed": I(), "prop_count": I()}),
    # ---- hands
    fn("run_command", "Run a shell command in the agent workspace and get its output.",
       {"command": S(), "cwd": S(), "timeout": N(default=90, maximum=600)}, ["command"]),
    fn("read_file", "Read a text file from the agent workspace.", {"path": S()}, ["path"]),
    fn("write_file", "Write or append a text file in the agent workspace.",
       {"path": S(), "text": S(), "append": B(default=False)}, ["path", "text"]),
    fn("list_dir", "List a directory in the agent workspace.", {"path": S()}),
    # ---- web
    fn("web_search", "Search the web and get titles, snippets and urls.",
       {"query": S(), "k": I(default=5, minimum=1, maximum=10)}, ["query"]),
    fn("web_fetch", "Fetch a web page as readable text.",
       {"url": S(), "max_chars": I(default=6000)}, ["url"]),
    # ---- memory
    fn("memory_write", "Remember something worth keeping between sessions.",
       {"text": S(), "tags": S(description="comma separated")}, ["text"]),
    fn("memory_recall", "Search what you have remembered before.",
       {"query": S(), "k": I(default=8)}, ["query"]),
]

READONLY = {"see_screen", "look_at_image", "watch_video", "listen", "say", "world_state",
            "look_around", "set_expression", "set_gesture", "set_view", "memory_recall",
            "web_search", "web_fetch", "read_file", "list_dir"}


class Tools:
    def __init__(self, cfg, omni, world, memory, media, speaker=None, confirm=None, emit=None,
                 audio=None, motion=None, skills=None):
        self.cfg = cfg
        self.omni = omni
        self.world = world
        self.memory = memory
        self.media = media
        self.speaker = speaker or (lambda text, voice=None, lang=None: {"ok": False,
                                                                        "error": "no voice"})
        self.confirm = confirm or (lambda action, detail: True)
        self._emit = emit or (lambda event, data: None)
        self.audio = audio  # eve.audio.io, when the native backend is available
        self._motion = motion  # eve.motion.MotionPack, built on first use when not supplied
        self.skills = skills    # eve.skills.Skills, when the user has installed any
        self.compact = None     # bound to Agent.compact by Eve, so a tool can shorten its own history

    @property
    def motion(self):
        """The clip pack. An absent pack is normal: the tools then work exactly as they did before,
        and `set_gesture` simply offers fewer names."""
        if self._motion is None:
            from . import motion as motion_mod
            paths = self.cfg.paths()
            self._motion = motion_mod.MotionPack(
                paths["web"], uploads=paths["uploads"] / "avatar.vrm")
        return self._motion

    # ------------------------------------------------------------------ definitions
    def definitions(self) -> list[dict]:
        world_ready = bool(self.world.snapshot().get("built"))
        search = bool(str(self.cfg.get("search_url") or "").strip())
        out = []
        for spec in TOOL_SPECS:
            name = spec["function"]["name"]
            if name in ("world_state", "look_around", "move_object", "lift_object", "drop_object",
                        "place_object", "push_object", "rotate_object", "spawn_object",
                        "delete_object", "open_object", "set_light", "walk_to", "face",
                        "set_expression", "set_gesture", "set_view", "rebuild_world") and not world_ready:
                continue
            if name == "web_search" and not search:
                continue
            if name == "listen" and self.audio is None and not capture.have_ffmpeg():
                continue
            if name in ("list_skills", "use_skill", "skill_file") and not self._have_skills():
                continue
            if name == "compact_now" and not self.cfg.get("context_compact"):
                continue
            out.append(spec)
        choices = self.motion.gesture_choices()
        if choices:
            # a small model cannot invent a clip name it has never seen, so the enum is the pack
            # itself: fewer clips, fewer choices, no dead names. Copy the spec, because TOOL_SPECS is
            # shared and must not be rewritten by whichever machine happens to have the pack.
            for position, spec in enumerate(out):
                if spec.get("function", {}).get("name") == "set_gesture":
                    spec = json.loads(json.dumps(spec))
                    spec["function"]["parameters"]["properties"]["name"]["enum"] = choices
                    out[position] = spec
                    break
        return out

    def call(self, name: str, args: dict | None = None, ident: dict | None = None) -> dict:
        # ident = {"turn_id", "id", "name"} from the agent, so a client can close the row it opened
        args = dict(args or {})
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            return {"ok": False, "error": f"no such tool {name!r}"}
        started = time.time()
        try:
            result = handler(args)
        except capture.CaptureError as exc:
            result = {"ok": False, "error": f"capture: {exc}"}
        except FileNotFoundError as exc:
            result = {"ok": False, "error": f"not found: {exc}"}
        except ValueError as exc:
            result = {"ok": False, "error": str(exc)}
        except httpx.HTTPError as exc:
            result = {"ok": False, "error": f"http: {exc}"}
        except Exception as exc:
            LOG.exception("tool %s crashed", name)
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if not isinstance(result, dict):
            result = {"ok": True, "text": str(result)}
        result.setdefault("ok", True)
        result["ms"] = round((time.time() - started) * 1000, 1)
        payload = {"name": name, "ok": result.get("ok"), "summary": _digest(result)[:300],
                   "ms": result["ms"]}
        payload.update({k: v for k, v in (ident or {}).items() if k in ("turn_id", "id")})
        self._emit("tool_result", payload)
        if result.get("ok") and self.cfg.get("avatar_motion"):
            # the body moves because the hand did something, not because the model remembered to ask
            clip = self.motion.for_tool(name, args)
            if clip is not None:
                self._emit("motion", self.motion.event(clip, f"tool:{name}"))
        return result

    # ------------------------------------------------------------------ senses
    def _tool_see_screen(self, args) -> dict:
        data, mime, _, _ = capture.grab_screen(int(self.cfg.get("vision_max_w")))
        ref = self.media.save(data, "screen", "jpg" if mime.endswith("jpeg") else "png")
        answer = self.omni.describe(data, args.get("question") or "Describe what is on this screen.",
                                    mime)
        return {"text": answer["text"], "media": ref, "ms": answer.get("ms"),
                "question": args.get("question") or "", "usage": answer.get("usage")}

    def _tool_look_at_image(self, args) -> dict:
        path = self._media_path(args["path"])
        data = path.read_bytes()
        data, mime = M.downscale_image(data, int(self.cfg.get("vision_max_w")))
        answer = self.omni.describe(data, args.get("question") or "Describe this image.", mime)
        return {"text": answer["text"], "source": str(path), "ms": answer.get("ms")}

    def _tool_watch_video(self, args) -> dict:
        path = Path(args["path"])
        if not path.is_absolute():
            path = Path(self.cfg.get("workspace")) / path
        trimmed = capture.trim_video(path, float(self.cfg.get("video_max_s")),
                                     Path(self.cfg.get("data_dir")) / "media")
        answer = self.omni.watch_video(trimmed, args.get("question") or "What happens in this "
                                       "video, and what can be heard?",
                                       media_dir=Path(self.cfg.get("data_dir")) / "media")
        return {"text": answer["text"], "source": str(trimmed), "trimmed": str(trimmed) != str(path),
                "ms": answer.get("ms")}

    def _tool_listen(self, args) -> dict:
        seconds = float(args.get("seconds", 6))
        source = str(args.get("source") or "mic")
        pcm = self._record(seconds, source)
        wav = M.pcm16_to_wav(pcm, 16000)
        ref = self.media.save(wav, source, "wav")
        if source == "loopback" and M.pcm_rms(pcm) < 200:
            return {"text": "(the PC is playing nothing)", "media": ref, "silent": True}
        answer = self.omni.asr(wav)
        return {"text": answer["text"], "media": ref, "seconds": seconds, "source": source,
                "ms": answer.get("ms")}

    def _record(self, seconds: float, source: str) -> bytes:
        if self.audio is not None:
            device = (self.cfg.get("mic_device") if source == "mic"
                      else self.cfg.get("loopback_device")) or None
            stream = (self.audio.Recorder if source == "mic" else self.audio.Loopback)(
                device=device, rate=16000)
            try:
                return stream.read(int(seconds * 16000))
            finally:
                stream.close()
        return capture.ffmpeg_record(seconds, self.cfg.get("mic_device") if source == "mic" else "")

    def _tool_say(self, args) -> dict:
        text = str(args.get("text") or "").strip()
        if not text:
            return {"ok": False, "error": "say needs text"}
        return self.speaker(text, voice=args.get("voice"))

    # ------------------------------------------------------------------ world
    def _tool_world_state(self, args) -> dict:
        return {"text": self.world.summary_text(), "rev": self.world.snapshot()["rev"]}

    def _tool_look_around(self, args) -> dict:
        avatar = self.world.snapshot()["avatar"]
        yaw = float(args.get("yaw", avatar["yaw"]))
        pitch = float(args.get("pitch", -0.1))
        height = 1.55 * float(avatar.get("scale", 1.0))
        distance = 0.25
        camera = {
            "pos": [_r(avatar["x"] + math.sin(yaw) * distance), _r(height + math.sin(pitch) * 0.6),
                    _r(avatar["z"] + math.cos(yaw) * distance)],
            "look": [_r(avatar["x"] + math.sin(yaw) * 6.0), _r(height + math.sin(pitch) * 6.0),
                     _r(avatar["z"] + math.cos(yaw) * 6.0)],
            "fov": int(args.get("fov", 60)), "yaw": _r(yaw), "pitch": _r(pitch)}
        png, note = self.world.request_frame(camera, 1024, 576, 8.0)
        fallback = False
        if png is None:
            png, mime, _, _ = capture.grab_screen(int(self.cfg.get("vision_max_w")))
            note = f"{note}; used the desktop screen instead"
            fallback = True
        ref = self.media.save(png, "eyes", "jpg")
        question = args.get("question") or (
            "Describe what is in front of you, and name anything on tables or shelves you can see.")
        answer = self.omni.describe(png, question, "image/jpeg")
        report = _eye_report(camera, avatar, answer["text"], fallback)
        return {"text": report, "media": ref, "camera": camera, "how": note,
                "fallback": fallback, "ms": answer.get("ms")}

    def _tool_move_object(self, args) -> dict:
        ops = [{"op": "move", "id": args["id"]}]
        if args.get("to"):
            ops[0]["to"] = args["to"]
        else:
            ops[0]["pos"] = _vec(args.get("pos"))
        applied = self.world.apply_ops(ops, actor="agent")
        return _op_result(applied, f"moved {args['id']}")

    def _tool_lift_object(self, args) -> dict:
        applied = self.world.apply_ops([{"op": "lift", "id": args["id"]}], actor="agent")
        return _op_result(applied, f"holding {args['id']}")

    def _tool_drop_object(self, args) -> dict:
        held = next((o for o in self.world.objects() if o.get("attached_to")), None)
        if held is None:
            return {"ok": False, "error": "hands are empty"}
        applied = self.world.apply_ops([{"op": "drop", "id": held["id"]}], actor="agent")
        return _op_result(applied, f"dropped {held['id']}")

    def _tool_place_object(self, args) -> dict:
        ops = [{"op": "place", "id": args["id"], "surface": args["surface"]}]
        if args.get("offset"):
            ops[0]["offset"] = _vec(args["offset"])
        applied = self.world.apply_ops(ops, actor="agent")
        return _op_result(applied, f"placed {args['id']} on {args['surface']}")

    def _tool_push_object(self, args) -> dict:
        applied = self.world.apply_ops([{"op": "nudge", "id": args["id"], "dir": args["dir"],
                                         "dist": float(args.get("dist", 0.3))}], actor="agent")
        return _op_result(applied, f"pushed {args['id']} {args['dir']}")

    def _tool_rotate_object(self, args) -> dict:
        applied = self.world.apply_ops([{"op": "rotate", "id": args["id"],
                                         "yaw": float(args["yaw"])}], actor="agent")
        return _op_result(applied, f"turned {args['id']}")

    def _tool_spawn_object(self, args) -> dict:
        built = self.world.bridge.build_prop(args["asset"], args["variant"],
                                             int(args.get("seed") or time.time() % 9973), self.media)
        pos = _vec(args.get("pos"))
        if pos is None:
            hand = self.world._hand_position()
            pos = [hand[0], hand[1] - 0.4, hand[2]]
        ops = [{"op": "spawn", "object": {
            "id": f"{args['variant']}_new", "label": built["label"], "asset": args["asset"],
            "variant": args["variant"], "seed": built["seed"], "glb_url": built["glb"]["url"],
            "atlas_url": built.get("atlas_url"), "pos": pos, "size": built["size"],
            "half": built["half"], "mass": built["mass"], "kind": "prop", "state": {}}}]
        applied = self.world.apply_ops(ops, actor="agent")
        return _op_result(applied, f"made a new {built['label']}")

    def _tool_delete_object(self, args) -> dict:
        applied = self.world.apply_ops([{"op": "delete", "id": args["id"]}], actor="agent")
        return _op_result(applied, f"removed {args['id']}")

    def _tool_open_object(self, args) -> dict:
        applied = self.world.apply_ops([{"op": "open" if args.get("open", True) else "close",
                                         "id": args["id"]}], actor="agent")
        return _op_result(applied, f"{args['id']} is now "
                                   f"{'open' if args.get('open', True) else 'closed'}")

    def _tool_set_light(self, args) -> dict:
        op = {"op": "light", "id": args["id"]}
        for key in ("on", "intensity", "color"):
            if key in args and args[key] is not None:
                op[key] = args[key]
        applied = self.world.apply_ops([op], actor="agent")
        return _op_result(applied, f"light {args['id']} changed")

    def _have_skills(self) -> bool:
        return bool(self.skills is not None and self.cfg.get("skills_enabled")
                    and self.skills.listing())

    def _tool_list_skills(self, args) -> dict:
        entries = self.skills.listing()
        lines = [f"- {e['name']}: {e.get('description') or 'no description'}"
                 + (f" [also: {', '.join(e['extras'][:4])}]" if e.get("extras") else "")
                 for e in entries]
        return {"ok": True, "text": "\n".join(lines) or "no skills installed",
                "count": len(entries)}

    def _tool_use_skill(self, args) -> dict:
        try:
            name, body = self.skills.read(args["name"])
        except skills_mod.SkillError as exc:
            return {"ok": False, "error": str(exc)}
        # a skill is instructions the user installed, not a description of the world
        return {"ok": True, "text": f"skill {name}:\n{body[:6000]}", "skill": name,
                "truncated": len(body) > 6000}

    def _tool_skill_file(self, args) -> dict:
        try:
            rel, body = self.skills.read_file(args["name"], args["path"])
        except skills_mod.SkillError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "text": body[:6000], "path": rel, "truncated": len(body) > 6000}

    def _tool_compact_now(self, args) -> dict:
        if self.compact is None:
            return {"ok": False, "error": "compaction is not wired in this process"}
        result = self.compact(focus=str(args.get("focus") or ""))
        if not result.get("ok"):
            return {"ok": False, "error": result.get("error") or "compaction failed"}
        return {"ok": True, "text": f"handoff written to {result['path']}; "
                                    f"context went from {result['tokens_before']} to "
                                    f"{result['tokens_after']} tokens", **result}

    def _tool_walk_to(self, args) -> dict:
        info = self.world.walk_to(args["id"])
        return {"ok": True, "text": json.dumps(info), **info}

    def _tool_face(self, args) -> dict:
        target = args["target"]
        try:
            value = json.loads(target) if isinstance(target, str) else target
        except ValueError:
            value = target
        if isinstance(value, list):
            self.world.face_position(_vec(value))
            return {"ok": True, "text": f"facing {value}"}
        obj = self.world.find(value)
        if obj is None:
            return {"ok": False, "error": f"no object {value!r}"}
        self.world.face_position(obj["pos"])
        return {"ok": True, "text": f"facing {obj['id']} ({obj['label']})"}

    def _tool_set_expression(self, args) -> dict:
        self.world.apply_ops([{"op": "expression", "name": args["name"],
                               "weight": float(args.get("weight", 1.0)),
                               "ms": int(args.get("ms", 2500))}], actor="agent")
        self._emit("expression", {"name": args["name"], "weight": float(args.get("weight", 1.0)),
                                  "hold_ms": int(args.get("ms", 2500))})
        return {"ok": True, "text": f"expression {args['name']}"}

    def _tool_set_gesture(self, args) -> dict:
        self.world.apply_ops([{"op": "gesture", "name": args["name"],
                               "ms": int(args.get("ms", 1600))}], actor="agent")
        self._emit("gesture", {"name": args["name"], "ms": int(args.get("ms", 1600)),
                               "loop": False})
        return {"ok": True, "text": f"gesture {args['name']}"}

    def _tool_set_view(self, args) -> dict:
        self.world.apply_ops([{"op": "camera", "mode": args["mode"]}], actor="agent")
        return {"ok": True, "text": f"camera {args['mode']}"}

    def _tool_rebuild_world(self, args) -> dict:
        if not self.confirm("rebuild world",
                            f"{args.get('asset', self.cfg.get('world_asset'))} "
                            f"seed {args.get('seed', self.cfg.get('world_seed'))}"):
            return {"ok": False, "error": "action policy: rebuild not allowed"}
        snapshot = self.world.build(args.get("asset"), args.get("variant"), args.get("seed"),
                                    prop_count=args.get("prop_count"))
        return {"ok": True, "text": f"new world: {snapshot['level']['asset']}",
                "objects": len(snapshot["objects"])}

    # ------------------------------------------------------------------ hands
    def _tool_run_command(self, args) -> dict:
        policy = str(self.cfg.get("action_policy"))
        if policy == "off":
            return {"ok": False, "error": "action policy: commands are off"}
        command = str(args["command"]).strip()
        if policy == "ask" and not self.confirm("run command", command):
            return {"ok": False, "error": "the user declined that command"}
        cwd = Path(args.get("cwd") or self.cfg.get("workspace"))
        out = capture.run_shell(command, cwd, float(args.get("timeout", 90)))
        return {"ok": out["ok"], "text": out["output"], "code": out["code"], "cwd": str(cwd)}

    def _tool_read_file(self, args) -> dict:
        path = self._inside(args["path"])
        text = path.read_text(encoding="utf-8", errors="replace")
        if len(text) > 8000:
            text = text[:8000] + f"\n(… {len(text) - 8000} more chars)"
        return {"ok": True, "text": text, "path": str(path)}

    def _tool_write_file(self, args) -> dict:
        path = self._inside(args["path"])
        policy = str(self.cfg.get("action_policy"))
        if policy == "off":
            return {"ok": False, "error": "action policy: file writes are off"}
        if policy == "ask" and not self.confirm("write file", f"{args['path']} "
                                       f"({len(str(args['text']))} chars)"):
            return {"ok": False, "error": "the user declined that write"}
        path.parent.mkdir(parents=True, exist_ok=True)
        mode = "a" if args.get("append") else "w"
        with path.open(mode, encoding="utf-8") as handle:
            handle.write(str(args["text"]))
        return {"ok": True, "text": f"wrote {path} ({path.stat().st_size} bytes)", "path": str(path)}

    def _tool_list_dir(self, args) -> dict:
        path = self._inside(args.get("path") or ".", must_exist=True)
        rows = []
        for entry in sorted(path.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))[:200]:
            rows.append(f"{'d' if entry.is_dir() else '-'} {entry.stat().st_size:>10} {entry.name}")
        return {"ok": True, "text": "\n".join(rows) or "(empty)", "path": str(path)}

    # ------------------------------------------------------------------ web
    def _tool_web_search(self, args) -> dict:
        template = str(self.cfg.get("search_url") or "")
        if not template:
            return {"ok": False, "error": "no search provider configured"}
        url = template.replace("{query}", quote_plus(str(args["query"])))
        url = url.replace("{k}", str(int(args.get("k", 5))))
        headers = {"User-Agent": "Mozilla/5.0 (Eve agent)"}
        key = str(self.cfg.get("search_key") or "").strip()
        if key:
            headers["Authorization"] = f"Bearer {key}"
            headers["X-API-KEY"] = key
        with httpx.Client(timeout=25.0, headers=headers, follow_redirects=True) as client:
            response = client.get(url, headers={"Accept": "application/json"})
        if response.status_code != 200:
            return {"ok": False, "error": f"search HTTP {response.status_code}"}
        return {"ok": True, "text": _format_results(response, int(args.get("k", 5))),
                "provider": urlparse(url).netloc}

    def _tool_web_fetch(self, args) -> dict:
        limit = int(args.get("max_chars", 6000))
        with httpx.Client(timeout=30.0, follow_redirects=True,
                          headers={"User-Agent": "Mozilla/5.0 (Eve agent)"}) as client:
            response = client.get(args["url"])
        body = response.text or ""
        if "html" in (response.headers.get("content-type") or "").lower():
            body = html_to_text(body)
        return {"ok": response.status_code == 200, "url": str(response.url),
                "title": _title(body), "text": body[:limit],
                "truncated": len(body) > limit}

    # ------------------------------------------------------------------ memory
    def _tool_memory_write(self, args) -> dict:
        note_id = self.memory.write(args["text"], args.get("tags", ""))
        return {"ok": True, "text": f"remembered note {note_id}", "id": note_id}

    def _tool_memory_recall(self, args) -> dict:
        rows = self.memory.recall(args["query"], int(args.get("k", 8)))
        if not rows:
            return {"ok": True, "text": "(nothing remembered about that)"}
        return {"ok": True, "text": "\n".join(f"{r['id']}: {r['text']}"
                                       f"{' [' + r['tags'] + ']' if r.get('tags') else ''}"
                                       for r in rows), "hits": len(rows)}

    # ------------------------------------------------------------------ helpers
    def _media_path(self, ref: str) -> Path:
        text = str(ref or "").strip().strip('"')
        if text.startswith("/api/media/"):
            text = text[len("/api/media/"):]
        try:
            return self.media.path_for(Path(text).name) if not Path(text).is_absolute() else Path(text)
        except FileNotFoundError:
            if Path(text).is_file():
                return Path(text)
            candidate = Path(self.cfg.get("workspace")) / text
            if candidate.is_file():
                return candidate
            raise FileNotFoundError(text)

    def _inside(self, ref: str, must_exist: bool = False) -> Path:
        root = Path(self.cfg.get("workspace")).resolve()
        root.mkdir(parents=True, exist_ok=True)
        candidate = Path(str(ref or "."))
        path = (candidate if candidate.is_absolute() else root / candidate).resolve()
        try:
            path.relative_to(root)
        except ValueError:
            raise ValueError(f"{ref!r} is outside the workspace {root}") from None
        if must_exist and not path.exists():
            raise FileNotFoundError(str(path))
        return path


# --------------------------------------------------------------------------- helpers


class _Text(HTMLParser):
    SKIP = {"script", "style", "head", "nav", "footer", "svg", "noscript"}
    BLOCK = {"p", "br", "div", "li", "h1", "h2", "h3", "h4", "tr", "table", "section", "article"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip and data.strip():
            self.out.append(data.strip() + " ")

    def text(self) -> str:
        joined = "".join(self.out)
        lines = [line.strip() for line in joined.splitlines()]
        return "\n".join(line for line in lines if line)


def html_to_text(html: str) -> str:
    parser = _Text()
    try:
        parser.feed(html)
    except Exception:
        return html[:20000]
    return parser.text()


def _title(text: str) -> str:
    for line in text.splitlines()[:8]:
        if len(line) > 3:
            return line[:120]
    return ""


def _format_results(response, k: int) -> str:
    try:
        data = response.json()
    except ValueError:
        return html_to_text(response.text)[:k * 600]
    rows = []
    for container in (data.get("web", {}).get("results") if isinstance(data, dict) else None,
                      data.get("results") if isinstance(data, dict) else None,
                      data.get("organic") if isinstance(data, dict) else None):
        if isinstance(container, list) and container:
            rows = container
            break
    lines = []
    for row in rows[:k]:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or "").strip()
        snippet = str(row.get("description") or row.get("content") or row.get("snippet") or "").strip()
        url = str(row.get("url") or row.get("link") or "")
        lines.append(f"- {title}\n  {snippet[:400]}\n  {url}")
    return "\n".join(lines) or "(no results)"


def _op_result(applied: list[dict], summary: str) -> dict:
    errors = [a.get("error") for a in applied if a.get("error")]
    if errors:
        return {"ok": False, "error": "; ".join(str(e) for e in errors)}
    detail = applied[0] if applied else {}
    return {"ok": True, "text": summary, "state": {k: detail.get(k) for k in
            ("id", "pos", "on_surface", "attached_to", "yaw") if k in detail}}


def _eye_report(camera: dict, avatar: dict, text: str, fallback: bool) -> str:
    """Say where the eyes were pointing, in the answer itself.

    A 1024x576 frame from the top of her head covers a narrow cone, and the desktop fallback may not
    contain the room at all. Without that stated in the result, a small brain concludes a stool does
    not exist because it was out of shot - which is exactly what happened.
    """
    from .world import compass

    yaw = math.degrees(float(camera.get("yaw") or 0.0))
    pitch = math.degrees(float(camera.get("pitch") or 0.0))
    fov = int(camera.get("fov") or 60)
    if abs(pitch) < 3.0:
        aim = "level"
    elif pitch < 0:
        aim = "%.0f deg down" % pitch
    else:
        aim = "%.0f deg up" % pitch
    if fallback:
        lead = ("what this machine's screen showed, not what your own eyes saw, so the room may not "
                f"even be in the picture: ")
    else:
        lead = (f"what your eyes saw from ({float(avatar.get('x', 0.0)):.2f}, "
                f"{float(avatar.get('z', 0.0)):.2f}) facing {compass(yaw)} ({yaw:.0f} deg), "
                f"{fov} deg cone, camera {aim}: ")
    return (lead + str(text).strip() +
            "\n[your view is a narrow cone. Something absent from this picture may still be in the "
            "room: the world context you were given is the authority on what exists and where.]")


def _digest(result) -> str:
    if isinstance(result, dict):
        for key in ("text", "error", "summary"):
            if result.get(key):
                return str(result[key])
        return json.dumps(result, default=str)
    return str(result)


def _vec(value) -> list[float]:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, (list, tuple)) or len(value) < 3:
        raise ValueError("expected [x, y, z]")
    return [float(value[0]), float(value[1]), float(value[2])]


def _r(value) -> float:
    return round(float(value), 3)
