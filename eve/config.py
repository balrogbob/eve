"""Runtime configuration: defaults, .env, a saved GUI config file, and live edits.

Precedence is defaults < .env < data/config.json < set() at runtime, except that an API key found
in the environment always wins over the saved file so a shared machine cannot leak one user's key
into another user's session.

Everything is a plain string/int/float/bool/dict so it round-trips through JSON for the web GUI.
The spec table below is also what powers GET /api/config, so the GUI never hardcodes a key list.
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# base url for each OpenAI-compatible provider. each is polled with GET /v1/models by `eve models`,
# so a wrong guess here is a warning, not a failure.
BRAIN_PRESETS: dict[str, str] = {
    "openai": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "zai": "https://api.z.ai/api/paas/v4",
    "opencode": "https://opencode.ai/zen/v1",
}

QUALITY_DEFAULTS: dict = {
    "pixel_ratio_cap": 1.5,
    "resolution_scale": 1.0,
    "fps_cap": 60,
    "shadows": True,
    "shadow_map": 1024,
    "msaa": 4,
    "bloom": False,
    "outline": True,
    "spring_bones": True,
    "anisotropy": 4,
    "tone_mapping": "aces",
    "background": "#0c0c10",
    "fog": False,
    "navmesh_visible": False,
    "show_grid": False,
}

QUALITY_PRESETS: dict[str, dict] = {
    "low": {"pixel_ratio_cap": 1.0, "resolution_scale": 0.7, "fps_cap": 30, "shadows": False,
            "shadow_map": 512, "msaa": 0, "bloom": False, "outline": False, "spring_bones": True,
            "anisotropy": 1, "tone_mapping": "none"},
    "medium": {"pixel_ratio_cap": 1.25, "resolution_scale": 0.85, "fps_cap": 45, "shadows": True,
               "shadow_map": 1024, "msaa": 0, "bloom": False, "outline": True, "spring_bones": True,
               "anisotropy": 4, "tone_mapping": "aces"},
    "high": dict(QUALITY_DEFAULTS),
    "ultra": {"pixel_ratio_cap": 2.0, "resolution_scale": 1.0, "fps_cap": 90, "shadows": True,
              "shadow_map": 2048, "msaa": 4, "bloom": True, "outline": True, "spring_bones": True,
              "anisotropy": 8, "tone_mapping": "aces", "fog": True},
}

# key -> (type, default, group, doc). groups drive the settings drawer layout.
SPEC: dict[str, tuple] = {
    # body: the local omni model
    "omni_base_url": (str, "http://127.0.0.1:9931/v1", "omni", "LFM3-Omni llama-server base url"),
    "omni_model": (str, "eve-omni", "omni", "model name sent to the server"),
    "omni_timeout_s": (float, 180.0, "omni", "read timeout for vision and video calls"),
    "omni_binary": (str, str(ROOT / "llama-b13368-bin-win-vulkan-x64" / "llama-server.exe"), "omni",
                    "path to llama-server.exe (vulkan build)"),
    "omni_model_path": (str, str(ROOT / "LFM3-Omni-2B-Abliter8-Q6_K.gguf"), "omni", "main GGUF"),
    "omni_mmproj_path": (str, str(ROOT / "mmproj-LFM3-Omni-2B-Abliter8-BF16.gguf"), "omni",
                         "multimodal projector GGUF (vision, audio in, speech out)"),
    "omni_device": (str, "Vulkan0", "omni", "ggml device; `llama-server --list-devices` to check"),
    "omni_ctx": (int, 16384, "omni", "context tokens to reserve"),
    "omni_port": (int, 9931, "omni", "port for llama-server"),
    # brain: the remote model
    "brain_provider": (str, "openrouter", "brain", "preset name, or custom with an empty base url"),
    "brain_base_url": (str, "", "brain", "overrides the preset base url"),
    "brain_api_key": (str, "", "brain", "bearer token for the brain endpoint"),
    "brain_model": (str, "", "brain", "model id from GET /v1/models"),
    "brain_max_msgs": (int, 24, "brain", "how much history to keep before summarising"),
    "brain_temperature": (float, 0.6, "brain", "sampling temperature for the brain"),
    "brain_max_tokens": (int, 0, "brain", "output budget in tokens, thinking included; 0 means one "
                                          "eighth of brain_context, leaving the other seven eighths "
                                          "for the prompt. A reasoning model spends most of this "
                                          "before it says anything, and a cap in the hundreds "
                                          "truncates the answer into silence"),
    "brain_timeout_s": (float, 300.0, "brain", "seconds to wait for the brain to answer; local and "
                                         "queued models are slow, do not set this below a minute"),
    "brain_context": (int, 0, "brain", "context window of the brain model in tokens; 0 means take "
                                       "whatever the endpoint reports when models are polled. Set it "
                                       "by hand when detection fails or lies - a value you typed is "
                                       "never overwritten"),
    "brain_context_detected": (int, 0, "brain", "what the endpoint last reported, kept separate so a "
                                                "hand-set brain_context survives a models poll"),
    "brain_max_tokens": (int, 0, "brain", "output budget, thinking included; 0 means one eighth of "
                                          "brain_context, which is what leaves room for the room "
                                          "description and the history in the other seven eighths"),
    "brain_reasoning_cap": (int, 0, "brain", "how much of the output budget the model may spend "
                                             "thinking; 0 means three quarters of it, so some of the "
                                             "budget is always left for the answer itself"),
    "context_compact": (bool, True, "brain", "when the prompt nears the model's window, write a "
                                         "handoff document to the OS temp folder and continue with "
                                         "the newest fifth of the window kept verbatim"),
    "compact_trigger_fraction": (float, 0.0, "brain", "fraction of the context window that starts "
                                                      "compaction; 0 means the window minus the "
                                                      "reply budget, which is seven eighths at the "
                                                      "default budget and moves if you raise it"),
    "compact_keep_fraction": (float, 0.2, "brain", "how much of the window stays in the transcript "
                                                   "word for word after a compaction"),
    "skills_enabled": (bool, True, "skills", "let Eve load skill folders from data/skills"),
    "skills_in_prompt": (bool, True, "skills", "list the installed skills, one line each, in every "
                                               "prompt so she knows they exist"),
    "world_context_chars": (int, 0, "brain", "how much of the room to describe in every prompt; 0 "
                                             "scales with brain_context, so a 128k model is told "
                                             "where everything is and a small local one is not "
                                             "drowned in it"),
    # voice
    "voice_name": (str, "female", "voice", "omni TTS voice: female or male"),
    "voice_lang": (str, "en", "voice", "omni TTS language code"),
    "asr_lang": (str, "English", "voice", "language passed to `Perform ASR in <lang>`"),
    "auto_speak": (bool, True, "voice", "read the agent reply aloud"),
    "audio_backend": (str, "native", "voice", "native (miniaudio dll) or ffmpeg"),
    "mic_device": (str, "", "voice", "capture device name substring; empty is the system default"),
    "output_device": (str, "", "voice", "playback device name substring"),
    "loopback_device": (str, "", "voice", "loopback (desktop audio) device name substring"),
    "loopback_enabled": (bool, False, "voice", "also listen to what the PC is playing"),
    "vad_gain": (float, 8.0, "voice", "dB above the noise floor that counts as speech"),
    "barge_gain": (float, 18.0, "voice", "dB needed to interrupt while Eve is speaking"),
    "max_utter_s": (float, 30.0, "voice", "longest single utterance before it is split"),
    "barge_in": (bool, False, "voice", "let speech be interrupted by the mic"),
    # sight
    "screen_watch_s": (float, 0.0, "sight", "0 keeps the screen off; else seconds between captions"),
    "vision_max_w": (int, 1280, "sight", "downscale captures wider than this"),
    "video_max_s": (float, 90.0, "sight", "trim video files to this many seconds"),
    "camera_device": (str, "", "sight", "dshow webcam name, e.g. `Meta Quest 3`"),
    # agency
    "action_policy": (str, "ask", "agency", "ask, auto or off for commands and file writes"),
    "agent_max_steps": (int, 8, "agency", "tool calls allowed per turn before it must answer"),
    "workspace": (str, str(ROOT / "work"), "agency", "directory file and shell tools live in"),
    "search_url": (str, "", "agency", "search api template; empty disables web_search"),
    "search_key": (str, "", "agency", "search api key"),
    # gui and data
    "gui_host": (str, "127.0.0.1", "gui", "http bind for the web app"),
    "gui_port": (int, 8790, "gui", "http port for the web app"),
        "avatar_motion": (bool, True, "motion", "play body clips from the motion pack when she moves, "
                                        "lifts things or feels something"),
    "motion_idle": (str, "neutral_idle", "motion", "the clip that plays while she stands still; "
                                                   "empty keeps the procedural breathing only"),
    "motion_blend": (float, 0.0, "motion", "how strongly clips drive the skeleton, 0-1; 0 means "
                                           "automatic: full strength on the pack's own rigs, less on "
                                           "a stock VRM whose bone axes differ"),
    "avatar_body": (str, "", "motion", "which VRM to load; empty is the uploaded avatar, otherwise "
                                       "a name from GET /api/bodies"),
    "gui_browser": (str, "auto", "gui", "which browser opens the page: auto (firefox, then edge, "
                                        "then chrome), firefox, chrome, edge, brave, none"),
    "data_dir": (str, str(ROOT / "data"), "gui", "sessions, media, memory, uploads"),
    "log_level": (str, "INFO", "gui", "DEBUG, INFO, WARNING or ERROR"),
    "procibattle_dir": (str, str(ROOT / "Procibattle"), "world", "root of the Procibattle checkout"),
    # world
    "world_asset": (str, "interior/room", "world", "Procibattle level asset id"),
    "world_variant": (str, "tavern", "world", "variant of that asset (interior/room: tavern, "
                                           "cottage, shop, smithy, chapel, bedroom)"),
    "world_seed": (int, 7, "world", "deterministic seed for the build"),
    "world_props": (str, "items/tool,items/treasure,items/consumable,items/gear", "world",
                    "comma separated asset ids that may be scattered as manipulable props"),
    "world_prop_count": (int, 8, "world", "how many props to place"),
    "world_encounters": (bool, False, "world", "include the level's foes and loot markers"),
    "quality": (dict, dict(QUALITY_DEFAULTS), "render", "three.js renderer settings (see CONTRACT)"),
}

# a config change to any of these needs llama-server restarted, not just a client refresh
RESTART_KEYS = frozenset({"omni_binary", "omni_model_path", "omni_mmproj_path", "omni_device",
                          "omni_ctx", "omni_port"})

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _env_name(key: str) -> str:
    return "EVE_" + key.upper()


def _coerce(kind, raw, current):
    if kind is bool:
        if isinstance(raw, bool):
            return raw
        s = str(raw).strip().lower()
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off", ""):
            return False
        raise ValueError(f"{raw!r} is not a yes/no value")
    if kind is int:
        return int(float(raw))
    if kind is float:
        return float(raw)
    if kind is dict:
        if isinstance(raw, dict):
            return dict(raw)
        return json.loads(str(raw))
    return str(raw)


def load_env_file(path: Path) -> dict[str, str]:
    """Read a KEY=VALUE .env file, ignoring comments and `export`. Later lines win."""
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key] = value
    return out


class Config:
    def __init__(self, root: Path | str | None = None):
        self.root = Path(root) if root else ROOT
        self.env_path = self.root / ".env"
        self.lock = threading.RLock()
        self._values: dict[str, object] = {}
        self._from_env: set[str] = set()
        self._listeners: list = []
        self.reload()

    # ---------------------------------------------------------------- loading
    def reload(self) -> None:
        with self.lock:
            values = {k: _coerce(spec[0], spec[1], None) for k, spec in SPEC.items()}
            self._values = values
            self._from_env = set()
            # data_dir must be settled from the environment BEFORE data/config.json is read, or a
            # stray config file in the project root would win over an explicit EVE_DATA_DIR
            env_file = load_env_file(self.env_path)
            for source in (env_file, os.environ):
                raw = source.get(_env_name("data_dir")) if source is os.environ else \
                    source.get(_env_name("data_dir"), source.get("data_dir"))
                if raw:
                    self._values["data_dir"] = str(raw)
            file_values = self._read_file()
            for source in (env_file, os.environ, file_values):  # file last, but see the key rule
                for key, spec in SPEC.items():
                    name = _env_name(key)
                    if isinstance(source, dict):
                        raw = source.get(name, source.get(key))
                    else:  # os.environ
                        raw = source.get(name)
                    if raw is None:
                        continue
                    try:
                        self._values[key] = _coerce(spec[0], raw, values.get(key))
                        if source is os.environ:
                            self._from_env.add(key)
                    except (ValueError, json.JSONDecodeError):
                        pass  # a broken .env line must not stop the app
            # quality is a merge, so a partial config.json keeps the missing defaults
            merged = dict(QUALITY_DEFAULTS)
            for src in (env_file, os.environ, file_values):
                raw = src.get(_env_name("quality")) if not isinstance(src, dict) else \
                    src.get(_env_name("quality"), src.get("quality"))
                if raw:
                    try:
                        merged.update(json.loads(raw) if isinstance(raw, str) else raw)
                    except (json.JSONDecodeError, TypeError):
                        pass
            self._values["quality"] = merged
            self._saved = file_values

    def _config_file(self) -> Path:
        return Path(self._values.get("data_dir") or (self.root / "data")) / "config.json"

    def _read_file(self) -> dict[str, str]:
        try:
            data = json.loads(self._config_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {k: v for k, v in data.items() if k in SPEC} if isinstance(data, dict) else {}

    def save(self) -> Path:
        """Persist the current values (a partial config.json is fine; reload merges defaults)."""
        with self.lock:
            path = self._config_file()
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {k: v for k, v in self._values.items()}
            path.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
            self._saved = data
            return path

    # ---------------------------------------------------------------- access
    def get(self, key: str, default=None):
        with self.lock:
            if key not in SPEC:
                return default
            value = self._values[key]
            return dict(value) if isinstance(value, dict) else value

    def __getitem__(self, key: str):
        return self.get(key)

    def paths(self) -> dict[str, Path]:
        """Every directory the app writes to, created on demand."""
        with self.lock:
            data = Path(self.get("data_dir"))
            out = {
                "root": self.root,
                "data": data,
                "media": data / "media",
                "sessions": data / "sessions",
                "uploads": data / "uploads",
                "world": data / "world",
                "memory": data / "memory.sqlite",
                "logs": self.root / "logs",
                "work": Path(self.get("workspace")),
                "web": self.root / "web",
                "skills": data / "skills",
            }
        for key, path in out.items():
            if key == "memory":
                Path(path).parent.mkdir(parents=True, exist_ok=True)  # a file, not a directory
                continue
            if key == "root":
                continue
            try:
                Path(path).mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
        return out

    def brain_base_url(self) -> str:
        url = (self.get("brain_base_url") or "").rstrip("/")
        if url:
            return url
        return BRAIN_PRESETS.get(self.get("brain_provider"), "").rstrip("/")

    def model_root(self) -> Path:
        return Path(self.get("omni_model_path")).resolve().parent

    def as_dict(self, redact: bool = True) -> dict:
        with self.lock:
            out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in self._values.items()}
        if redact and out.get("brain_api_key"):
            key = str(out["brain_api_key"])
            out["brain_api_key"] = f"<set:{len(key)}…{key[-4:]}>"
        out["_spec"] = {k: {"type": spec[0].__name__, "group": spec[2], "doc": spec[3],
                            "default": spec[1] if not isinstance(spec[1], dict) else dict(spec[1])}
                        for k, spec in SPEC.items()}
        out["_presets"] = {"brain": BRAIN_PRESETS, "quality": QUALITY_PRESETS}
        out["_restart_keys"] = sorted(RESTART_KEYS)
        return out

    def set(self, key: str, value, save: bool = True) -> bool:
        """Set one key. Returns True when the value actually changed."""
        if key not in SPEC:
            raise KeyError(f"unknown config key {key!r}")
        kind, _, _, _ = SPEC[key]
        with self.lock:
            if key == "quality" and isinstance(value, dict):
                merged = dict(self._values["quality"])
                merged.update(value)
                new: object = merged
            else:
                new = _coerce(kind, value, self._values.get(key))
            changed = new != self._values[key]
            if changed:
                self._values[key] = new
        if changed and save:
            self.save()
            self._notify([key])
        return changed

    def set_many(self, updates: dict, save: bool = True) -> tuple[list[str], bool]:
        """Apply a partial config object. Returns (changed keys, needs_omni_restart)."""
        changed: list[str] = []
        for key, value in (updates or {}).items():
            if key.startswith("_") or key not in SPEC:
                continue
            if key == "brain_api_key" and str(value).startswith("<set:"):
                continue  # the GUI echoed the redacted form back at us
            if self.set(key, value, save=False):
                changed.append(key)
        if changed and save:
            self.save()
            self._notify(changed)
        return changed, bool(set(changed) & RESTART_KEYS)

    def on_change(self, callback) -> None:
        self._listeners.append(callback)

    def _notify(self, changed: list[str]) -> None:
        for callback in list(self._listeners):
            try:
                callback(changed)
            except Exception:  # a listener must never break a setter
                pass

    def safe_name(self, name: str) -> str:
        """Reject anything that could escape an upload or media directory."""
        name = str(name or "").strip()
        if not name or not _NAME_RE.match(name.split("/")[-1]) or ".." in name:
            raise ValueError(f"unsafe file name {name!r}")
        return name.split("/")[-1]


_DEFAULT: Config | None = None


def load(root: Path | str | None = None) -> Config:
    """The process-wide config; call once at start-up, then import `config.get()`."""
    global _DEFAULT
    if _DEFAULT is None or root is not None:
        _DEFAULT = Config(root)
    return _DEFAULT


def get() -> Config:
    return _DEFAULT if _DEFAULT is not None else load()
