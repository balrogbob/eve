"""The motion pack: which clips exist, and which of Eve's verbs should play one.

The clips themselves are static files the page reads (`/animations/<name>.json`, built by
`scripts/bvh_pack.py` from https://github.com/balrogbob/VRM-Assets-Pack-For-eve). The server never
touches the frames - it only answers two questions well enough that the animation is not the model's
burden:

* "is there a clip for the thing I am about to do?" - so lifting a bottle makes her bend and reach
  without the brain spending a token on `set_gesture`, and without the model having to remember a
  clip name it cannot see;
* "what may the brain ask for by name?" - the gesture tool's choices are the clips that actually
  exist on this machine, so a missing pack shrinks the enum instead of offering names that do nothing.

Everything here tolerates the pack being absent, because a checkout that has not run
`scripts/fetch_vrm_pack.ps1` should still run Eve.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

LOG = logging.getLogger("eve.motion")

MANIFEST_SCHEMA = "eve.motion-manifest/1"
CACHE_SECONDS = 300.0

#: expressions whose body language the pack can back. The face already changes on its own; this is
#: the shoulders and the weight behind it, played at a fraction of the strength.
EXPRESSION_CLIPS = {
    "happy": "joy",
    "sad": "sadness",
    "angry": "anger",
    "surprised": "surprise",
    "relaxed": "approval",
}

#: clips the gesture tool may name. Emotion clips are deliberately absent: those ride under an
#: expression, and offering them as a gesture invites the model to fight the face.
GESTURE_CATEGORIES = ("action", "move", "posture")


class MotionPack:
    """A read-only view of `web/animations`, cached and safe to call from any thread."""

    def __init__(self, web_root, cache_seconds: float = CACHE_SECONDS, uploads: Path | None = None):
        self.dir = Path(web_root) / "animations"
        #: the avatar the user uploaded, if any. Supplied rather than guessed, because `data/` can be
        #  relocated by configuration and the body picker must not quietly stop listing it
        self.uploads = Path(uploads) if uploads else None
        self.cache_seconds = float(cache_seconds)
        self._lock = threading.Lock()
        self._clips: dict[str, tuple] = {}
        self._manifest: dict | None = None
        self._loaded_at = 0.0
        self._error = ""

    # ------------------------------------------------------------------ loading
    def manifest(self, refresh: bool = False) -> dict:
        now = time.time()
        with self._lock:
            if self._manifest is not None and not refresh and now - self._loaded_at < self.cache_seconds:
                return self._manifest
        path = self.dir / "manifest.json"
        data: dict = {"schema": MANIFEST_SCHEMA, "clips": [], "source": ""}
        error = ""
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("clips"), list):
                data = loaded
            else:
                error = f"{path} has no clips list"
        except FileNotFoundError:
            error = ""                     # no pack at all is a normal state, not a fault
        except Exception as exc:            # a half-copied pack must not take the app down
            error = f"{type(exc).__name__}: {exc}"
        with self._lock:
            self._manifest, self._loaded_at, self._error = data, now, error
        return data

    def error(self) -> str:
        self.manifest()
        with self._lock:
            return self._error

    def clips(self) -> list[dict]:
        return list(self.manifest().get("clips") or [])

    def available(self) -> bool:
        return bool(self.clips())

    def by_name(self, name) -> dict | None:
        needle = str(name or "").strip().lower()
        if not needle:
            return None
        for clip in self.clips():
            if str(clip.get("name", "")).lower() == needle:
                return clip
        return None

    def names(self, category: str | None = None) -> list[str]:
        return [str(c["name"]) for c in self.clips()
                if category is None or str(c.get("category")) == category]

    # ------------------------------------------------------------------ mapping
    def for_tool(self, tool: str, args: dict | None = None) -> dict | None:
        """The clip that belongs with this tool call, if the pack has one.

        The manifest carries the table (`lift_object`, `set_gesture:wave`, `look_around`), so adding a
        clip is a data change and not an edit to Eve's brain.
        """
        args = args or {}
        key = str(tool or "")
        if key == "set_gesture" and args.get("name"):
            key = f"set_gesture:{str(args['name']).lower()}"
        best: tuple[float, dict] | None = None
        for clip in self.clips():
            weight = float((clip.get("tools") or {}).get(key, 0) or 0)
            if weight <= 0:
                continue
            if best is None or weight > best[0]:
                best = (weight, clip)
        return best[1] if best else None

    def for_expression(self, name: str) -> dict | None:
        clip = EXPRESSION_CLIPS.get(str(name or "").lower())
        return self.by_name(clip) if clip else None

    def gesture_choices(self) -> list[str]:
        """Names `set_gesture` may use: the procedural ones the client always understands, plus the
        clips that exist on this machine."""
        procedural = ["wave", "point", "nod", "shrug", "bow", "think", "dance"]
        out = list(procedural)
        for clip in self.clips():
            name = str(clip.get("name") or "")
            if name and name not in out and str(clip.get("category")) in GESTURE_CATEGORIES:
                out.append(name)
        return out

    def event(self, clip: dict, source: str, weight: float = 1.0) -> dict:
        return {"name": clip.get("name"), "ms": clip.get("duration_ms"),
                "loop": bool(clip.get("loop")), "weight": round(float(weight), 3),
                "category": clip.get("category"), "file": clip.get("file"),
                "source": source}

    # ------------------------------------------------------------------ bodies
    def bodies(self) -> list[dict]:
        """The VRM files the page can load. The pack's own rigs matter: the clips were authored for
        them, so the list says which ones that covers instead of leaving the user to discover it."""
        samples = Path(self.dir).parent / "samples"
        out: list[dict] = []
        models = samples / "models"
        if models.is_dir():
            for path in sorted(models.glob("*.vrm"), key=lambda p: p.name):
                out.append({"name": path.stem, "url": f"/samples/models/{path.name}",
                            "bytes": path.stat().st_size, "pack": True,
                            "tuned_for_motion": True})
        if samples.is_dir():
            for path in sorted(samples.glob("*.vrm"), key=lambda p: p.name):
                out.append({"name": f"{path.stem} (stock rig)",
                            "url": f"/samples/{path.name}", "bytes": path.stat().st_size,
                            "pack": False, "tuned_for_motion": False})
        guess = Path(self.dir).parent.parent / "data" / "uploads" / "avatar.vrm"
        uploads = self.uploads if self.uploads is not None else guess
        if uploads.is_file():
            out.insert(0, {"name": "uploaded avatar", "url": "/api/avatar",
                           "bytes": uploads.stat().st_size, "pack": False,
                           "tuned_for_motion": False})
        return out

    def clip_json(self, name) -> dict | None:
        """The clip's own JSON: the frames, not the manifest row.

        `by_name` answers "does this clip exist and what is it for"; the page fetching a clip wants
        the joint tracks. Serving the row from a route called `.json` would look like a working
        animation and render nothing, which is a bad way to find out.
        """
        entry = self.by_name(name)
        if entry is None:
            return None
        path = self.dir / (f"{entry['name']}.json" if entry.get("name") else "")
        if not path.is_file():
            return None
        try:
            mtime = path.stat().st_mtime
            cached = self._clips.get(entry["name"])
            if cached and cached[0] == mtime:
                return cached[1]
            data = json.loads(path.read_text(encoding="utf-8"))
            self._clips[entry["name"]] = (mtime, data)
            return data
        except Exception as exc:
            LOG.warning("clip %s could not be read: %s", entry["name"], exc)
            return None

    def summary(self) -> dict:
        clips = self.clips()
        categories: dict[str, int] = {}
        for clip in clips:
            categories[str(clip.get("category"))] = categories.get(str(clip.get("category")), 0) + 1
        return {"available": bool(clips), "clips": len(clips), "categories": categories,
                "bodies": len(self.bodies()), "error": self.error(),
                "dir": str(self.dir) if self.dir.is_dir() else ""}
