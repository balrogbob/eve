"""Eve's local world: the room Procibattle generated, the props in it, and the avatar standing there.

The server owns the truth. The browser only draws what this module says and sends back intent (a
drag, a click). That way the agent can manipulate the same world whether or not anybody is looking,
and a reconnecting tab can rebuild everything from `snapshot()`.

Physics is deliberately small: gravity, landing on a furniture top or the floor, the room's walls.
No stacking, no sleeping contacts, no solver. Objects the avatar carries skip physics entirely.
"""

from __future__ import annotations

import math
import re
import random
import threading
import time

from . import log

LOG = log.get("world")
G = -9.81
TICK = 1.0 / 30.0
SETTLED_V = 0.05           # m/s under which a falling object is put to rest
WAKE_MS = 4000             # how long the physics loop keeps running after the last change
MAX_STEP_S = 0.12          # clamp a frame gap so a paused tab cannot tunnel through the floor


class WorldError(ValueError):
    pass


def compass(degrees: float) -> str:
    """A bearing in words, the way a person would say it."""
    octant = int(((degrees % 360.0) + 22.5) // 45) % 8
    return ("straight ahead", "ahead and to your right", "to your right",
            "behind and to your right", "behind you", "behind and to your left",
            "to your left", "ahead and to your left")[octant]


def _surface_centre(surface: dict) -> tuple | None:
    """The middle of a surface's footprint, from the rect the bridge measured for it."""
    rect = surface.get("rect")
    try:
        (x0, z0), (x1, z1) = rect
    except (TypeError, ValueError):
        return None
    return (round((float(x0) + float(x1)) / 2, 2), round((float(z0) + float(z1)) / 2, 2))


def _fmt_centre(surface: dict, here: tuple | None = None) -> str:
    """Where a surface is, and - when we know where she stands - how far away and in which direction.
    The count alone let her say there were thirteen stools; the bearing is what lets her name one."""
    centre = _surface_centre(surface)
    if centre is None:
        return ""
    if here is None:
        return " (%.2f, %.2f)" % centre
    x, z, yaw = here
    dx, dz = centre[0] - float(x), centre[1] - float(z)
    bearing = compass(math.degrees(math.atan2(dx, dz)) - math.degrees(yaw))
    return " (%.2f, %.2f) %.2f m %s" % (centre[0], centre[1], math.hypot(dx, dz), bearing)


def _surface_digest(surfaces: list[dict], all_ids: bool = False, coords: bool = False,
                    here: tuple | None = None) -> str:
    """What the room can be stood on: one line per kind, with a count, the heights, and - as soon as
    the context window can afford the characters - where each one is.

    Listing the first eight surfaces hid thirteen stools, and the brain then reported, honestly, that
    the room had no stools. Grouping keeps every kind visible and costs less than the flat list did;
    the centres are what let her say which stool is nearest rather than only that thirteen exist.
    """

    def natural(ident: str) -> list:
        return [int(part) if part.isdigit() else part.lower()
                for part in re.split(r"(\d+)", ident)]

    kinds: dict[str, list[dict]] = {}
    for surface in surfaces:
        ident = str(surface.get("id") or "")
        kinds.setdefault(ident.rsplit("_", 1)[0] or ident, []).append(surface)

    parts = []
    for stem, group in kinds.items():
        group = sorted(group, key=lambda s: natural(str(s.get("id"))))
        tops = sorted(round(float(s.get("top_y") or 0.0), 2) for s in group)
        height = ("top %.2fm" % tops[0] if len(set(tops)) == 1
                  else "tops %.2f-%.2fm" % (tops[0], tops[-1]))
        named = [f"{s.get('id')}{_fmt_centre(s, here)}" if coords else str(s.get("id"))
                 for s in group]
        if len(named) == 1:
            parts.append(f"{named[0]} ({height})")
            continue
        shown = named if (all_ids or coords) else named[:3]
        tail = ", ..." if len(named) > len(shown) else ""
        parts.append(f"{stem} x{len(named)} ({', '.join(shown)}{tail}, {height})")
    return "; ".join(parts) if parts else "none"


class World:
    def __init__(self, cfg, media, bridge, emit=None):
        self.cfg = cfg
        self.media = media
        self.bridge = bridge
        self._emit = emit or (lambda event, data: None)
        self._muted = False  # while True, intermediate client events are dropped
        self.lock = threading.RLock()
        self.state = _empty_state()
        self.rev = 0
        self._frame_provider = None
        self._physics = None
        self._wake_until = 0.0
        self._listeners: list = []

    # ------------------------------------------------------------------ state
    def on_change(self, callback) -> None:
        """Extra observers (memory, transcripts) get (ops, actor) after every applied patch."""
        self._listeners.append(callback)

    def set_emitter(self, emit) -> None:
        self._emit = emit

    def register_frame_provider(self, provider) -> None:
        """A callable(camera: dict, w: int, h: int, timeout: float) -> png bytes | None."""
        self._frame_provider = provider

    def snapshot(self) -> dict:
        with self.lock:
            state = self.state
            out = {
                "schema": "eve.world/1", "rev": self.rev, "built": bool(state["built"]),
                "level": dict(state["level"]), "avatar": dict(state["avatar"]),
                "lights": [dict(x) for x in state["lights"]],
                "objects": [_object_public(o) for o in state["objects"]],
                "surfaces": [dict(s) for s in state["surfaces"]],
                "camera": dict(state["camera"]), "quality": dict(self.cfg.get("quality")),
                "t": round(time.time(), 3),
            }
        return out

    def context_budget(self) -> int:
        """How much room description this brain can be given, in characters.

        We generated the room, so we know exactly where everything is and telling the model costs
        nothing but tokens - the only reason to trim it is a small context window. Cloud models live
        in 128k-1m, so they get the whole room; the limit follows whatever the endpoint advertised.
        """
        configured = int(self.cfg.get("world_context_chars") or 0)
        if configured > 0:
            return configured
        tokens = int(self.cfg.get("brain_context") or 0)
        if tokens >= 128_000:
            return 9000
        if tokens >= 32_000:
            return 3500
        if tokens >= 8_000:
            return 1600
        return 900

    def summary_text(self, limit: int | None = None) -> str:
        """A description of the world for the brain, so it rarely needs a vision call."""
        limit = int(limit or self.context_budget())
        verbose = limit >= 3000
        with self.lock:
            state = self.state
            if not state["built"]:
                return "the world is not built yet"
            lines = [f"room: {state['level'].get('asset')} {state['level'].get('variant') or ''} "
                     f"seed {state['level'].get('seed')}, bounds "
                     f"{_fmt_bounds(state['level'].get('bounds'))}"]
            avatar = state["avatar"]
            held = next((o["label"] for o in state["objects"] if o.get("attached_to")), None)
            lines.append(f"you are at ({avatar['x']:.2f}, {avatar['z']:.2f}) facing "
                         f"{math.degrees(avatar['yaw']):.0f} deg, expression {avatar['expression']}"
                         + (f", holding {held}" if held else ", hands empty"))
            lights = [x for x in state["lights"] if x.get("on", True)]
            lines.append(f"{len(lights)} lights on" if lights else "no lights are on")
            lines.append("surfaces: " + _surface_digest(
                state["surfaces"], all_ids=verbose, coords=verbose,
                here=(float(avatar["x"]), float(avatar["z"]), float(avatar["yaw"]))))
            lines.append("objects:")
            avatar = state["avatar"]
            for obj in state["objects"]:
                where = ("held in your hand" if obj.get("attached_to") else
                         f"on {obj['on_surface']}" if obj.get("on_surface") else "on the floor")
                pos = obj["pos"]
                dx = float(pos[0]) - float(avatar["x"])
                dz = float(pos[2]) - float(avatar["z"])
                distance = math.hypot(dx, dz)
                bearing = compass(math.degrees(math.atan2(dx, dz)) - math.degrees(avatar["yaw"]))
                lines.append(f"  {obj['id']} {obj['label']!r} at ({pos[0]:.2f}, {pos[1]:.2f}, "
                             f"{pos[2]:.2f}) {where}, {distance:.2f} m {bearing}")
        if verbose:
            lines.append("convention: metres, y up, at yaw 0 you face +z and +x is to your right; "
                         "bearings are from where you are facing now, and this list is the whole "
                         "room, seen or not")
        text = "\n".join(lines)
        return text if len(text) <= limit else text[:limit] + "\n  (…)"

    # ------------------------------------------------------------------ building
    def _publish(self, name: str, payload: dict) -> None:
        """The one gate for client events. A rebuild emits world_init, which replaces everything,
        so the patches generated underneath it are dropped rather than raced against."""
        if self._muted and name != "world_init":
            return
        try:
            self._emit(name, payload)
        except Exception:
            LOG.debug("world event %s dropped", name, exc_info=True)

    def build(self, asset: str | None = None, variant: str | None = None, seed: int | None = None,
              encounters: bool | None = None, props: str | None = None,
              prop_count: int | None = None, place: bool = True) -> dict:
        asset = asset or self.cfg.get("world_asset")
        variant = variant if variant is not None else self.cfg.get("world_variant")
        seed = int(self.cfg.get("world_seed") if seed is None else seed)
        encounters = bool(self.cfg.get("world_encounters") if encounters is None else encounters)
        props = props if props is not None else self.cfg.get("world_props")
        prop_count = int(self.cfg.get("world_prop_count") if prop_count is None else prop_count)
        out_dir = self.cfg.paths()["world"] / "current"
        built = self.bridge.build_level(asset, variant or None, seed, out_dir=out_dir,
                                        encounters=encounters)
        surfaces = built["surfaces"]
        lights = [{"id": f"light_{i + 1}", "kind": "point",
                   "pos": [round(v, 3) for v in (light["pos"] if isinstance(light, dict) else light)],
                   "color": _rgb_hex(light.get("color") if isinstance(light, dict) else None),
                   "intensity": float(light.get("energy", 1.0)) if isinstance(light, dict) else 1.0,
                   "range": float(light.get("range", 0.0)), "on": True,
                   "node": (light.get("part") if isinstance(light, dict) else None)}
                  for i, light in enumerate(built["lights"])]
        start = built.get("start") or [0.0, 0.0, 0.0, 0.0]
        with self.lock:
            self.state = _empty_state()
            self.state["built"] = True
            self.state["level"] = {
                "asset": built["asset"], "variant": built["variant"], "seed": built["seed"],
                "glb_url": "/api/world/level.glb", "json_url": "/api/world/level.json",
                "navmesh_url": "/api/world/navmesh.obj", "bounds": built["bounds"],
                "start": start[:3], "kind": built.get("kind"), "atlas": built.get("atlas"),
                "triangles": built["triangles"], "moving_parts": built["moving_parts"][:40],
                "doors": [d if isinstance(d, dict) else {"name": d} for d in built["doors"][:40]],
                "rooms": built["rooms"][:24], "markers": len(built["markers"]),
                "build_ms": built["ms"]}
            self.state["surfaces"] = surfaces
            self.state["lights"] = lights
            self.state["avatar"].update({"x": start[0], "y": start[1], "z": start[2],
                                         "yaw": start[3] if len(start) > 3 else 0.0})
            self.state["camera"].update({"look": [start[0], 1.1, start[2]]})
            self.state["spawn"] = built["spawn"]
            self.rev += 1
        ops: list[dict] = []
        if place and props:
            self._muted = True  # one world_init, not a patch the client starts loading too early
            try:
                ops = self.scatter_props(props, prop_count, seed)
            finally:
                self._muted = False
        payload = self.snapshot()
        LOG.info("world ready: %s (%d surfaces, %d lights, %d props)", self.state["level"]["asset"],
                 len(surfaces), len(lights), len(payload["objects"]))
        self._publish("world_init", payload)
        return payload

    def scatter_props(self, wanted: str | list | tuple, count: int, seed: int) -> list[dict]:
        if isinstance(wanted, (list, tuple)):
            # the API accepts a JSON array of kit names as happily as a comma-joined string
            wanted = ",".join(str(w) for w in wanted)
        wanted = str(wanted or "").strip()
        menu = self.bridge.prop_menu(wanted)
        if not menu:
            return []
        rng = random.Random(seed * 977 + 13)
        surfaces = [s for s in self.state["surfaces"] if s.get("height_ok")]
        floor = list(self.state["spawn"].get("floor") or [])
        ops: list[dict] = []
        used: dict[str, int] = {}
        for i in range(max(0, int(count))):
            asset, variant = menu[rng.randrange(len(menu))]
            key = variant
            used[key] = used.get(key, 0) + 1
            obj_seed = (seed * 31 + i * 7) % 9973
            try:
                built = self.bridge.build_prop(asset, variant, obj_seed, self.media)
            except Exception as exc:  # one bad variant must not lose the whole room
                LOG.warning("prop %s/%s failed: %s", asset, variant, exc)
                continue
            size = built["size"]
            # a Procibattle item's origin is usually at its base ("they stand on their own"), so the
            # height to add is the measured distance from origin down to the bottom, not half the box
            base = float(built.get("rest_offset") or size[1] / 2)
            if surfaces and (not floor or rng.random() < 0.72):
                surface = surfaces[i % len(surfaces)]
                (x0, z0), (x1, z1) = surface["rect"]
                pad = max(size[0], size[2]) / 2 + 0.03
                x = rng.uniform(x0 + pad, max(x0 + pad, x1 - pad))
                z = rng.uniform(z0 + pad, max(z0 + pad, z1 - pad))
                y = surface["top_y"] + base
                on_surface = surface["id"]
            else:
                spot = floor[i % len(floor)] if floor else [0.0, 0.0, 0.0]
                x, z = spot[0], spot[2]
                y = self._floor_y(x, z) + base
                on_surface = None
            ops.append({"op": "spawn", "object": {
                "id": f"{variant}_{used[key]}", "label": built["label"], "asset": asset,
                "variant": variant, "seed": obj_seed, "glb_url": built["glb"]["url"],
                "atlas_url": built.get("atlas_url"), "pos": [round(x, 3), round(y, 3), round(z, 3)],
                "yaw": round(rng.uniform(-3.14, 3.14), 3), "size": size, "half": built["half"],
                "base_offset": round(base, 4),
                "mass": built["mass"], "kind": "prop", "rest_y": round(y - base, 3),
                "sockets": sorted((built.get("sockets") or {}).keys()), "on_surface": on_surface,
                "state": {}}})
        self.apply_ops(ops, actor="world")
        return ops

    # ------------------------------------------------------------------ objects
    def objects(self) -> list[dict]:
        with self.lock:
            return [_object_public(o) for o in self.state["objects"]]

    def find(self, ref) -> dict | None:
        """Look an object up by id, by label, or by a word that appears in either."""
        if ref is None:
            return None
        needle = str(ref).strip().lower()
        with self.lock:
            items = self.state["objects"]
            for obj in items:
                if obj["id"].lower() == needle:
                    return obj
            for obj in items:
                if needle and (needle in obj["id"].lower() or needle in obj["label"].lower()):
                    return obj
        return None

    def surfaces(self) -> list[dict]:
        with self.lock:
            return [dict(s) for s in self.state["surfaces"]]

    def _surface_names(self, limit: int = 8) -> list[str]:
        """Some surface ids to offer in an error, preferring the kinds a person would ask for."""
        names = [str(s.get("id")) for s in self.state["surfaces"]]
        return names[:limit] if names else ["the floor"]

    def find_surface(self, ref) -> dict | None:
        needle = str(ref or "").strip().lower()
        for surface in self.surfaces():
            if surface["id"].lower() == needle or needle and needle in surface["label"].lower():
                return surface
        return None

    def _floor_y(self, x: float, z: float) -> float:
        bounds = (self.state.get("level") or {}).get("bounds")
        if not bounds:
            return 0.0
        lo = bounds[0][1]
        return max(0.0, lo + 0.2) if lo < -0.05 else 0.0

    def _support_height(self, x: float, z: float, from_y: float) -> float:
        """The highest surface top at or below from_y that this column passes through."""
        best = self._floor_y(x, z)
        for surface in self.state["surfaces"]:
            (x0, z0), (x1, z1) = surface["rect"]
            if not (x0 - 0.02 <= x <= x1 + 0.02 and z0 - 0.02 <= z <= z1 + 0.02):
                continue
            top = surface["top_y"]
            if top <= from_y + 0.06 and top > best:
                best = top
        return best

    def _surface_at(self, x: float, z: float, bottom: float) -> str | None:
        """Which named piece of furniture a box's bottom is resting on, None for the floor."""
        best = None
        for surface in self.state["surfaces"]:
            (x0, z0), (x1, z1) = surface["rect"]
            if not (x0 - 0.02 <= x <= x1 + 0.02 and z0 - 0.02 <= z <= z1 + 0.02):
                continue
            if abs(bottom - surface["top_y"]) < 0.10:
                if best is None or surface["top_y"] > best["top_y"]:
                    best = surface
        return best["id"] if best else None

    # ------------------------------------------------------------------ ops
    def apply_ops(self, ops, actor: str = "agent") -> list[dict]:
        if isinstance(ops, dict):
            ops = [ops]
        applied: list[dict] = []
        with self.lock:
            for raw in ops or []:
                try:
                    op = self._apply_one(dict(raw or {}), actor)
                except WorldError as exc:
                    op = {"op": str((raw or {}).get("op")), "error": str(exc)}
                except Exception as exc:
                    LOG.exception("world op %r failed", (raw or {}).get("op"))
                    op = {"op": str((raw or {}).get("op")), "error": f"{type(exc).__name__}: {exc}"}
                if op:
                    applied.append(op)
            changed = [a for a in applied if "error" not in a]
            if changed:
                self.rev += 1
                self.wake()
        changed = [a for a in applied if "error" not in a]
        if changed:
            payload = {"rev": self.rev, "ops": changed, "actor": actor}
            self._publish("world_patch", payload)
            for listener in self._listeners:
                try:
                    listener(applied, actor)
                except Exception:
                    pass
        return applied

    def _apply_one(self, op: dict, actor: str) -> dict:
        kind = str(op.get("op") or "").lower()
        if kind in ("move", "rotate", "nudge", "scale", "lift", "drop", "place", "show", "hide",
                    "state", "open", "close", "delete"):
            obj = self.find(op.get("id"))
            if obj is None:
                raise WorldError(f"no object {op.get('id')!r}")
        if kind == "move":
            wanted = op.get("to") or op.get("surface") or op.get("on_surface")
            if wanted:
                surface = self.find_surface(wanted)
                if surface is None:
                    raise WorldError(f"no surface {str(wanted)!r}; try one of "
                                     f"{', '.join(self._surface_names(6))}")
                (x0, z0), (x1, z1) = surface["rect"]
                pos = [(x0 + x1) / 2, surface["top_y"] + obj["size"][1] / 2, (z0 + z1) / 2]
                obj["on_surface"] = surface["id"]
            else:
                pos = _vec(op.get("pos"))
                if pos is None:
                    raise WorldError("move needs pos, or a surface to move onto")
            if op.get("yaw") is not None:      # rotate is the pure verb, but do not silently drop it
                obj["yaw"] = _round(float(op["yaw"]))
            obj["pos"] = [_round(v) for v in pos]
            obj["vel"] = [0.0, 0.0, 0.0]
            obj["attached_to"] = None
            obj["rest_y"] = _round(obj["pos"][1] - obj["size"][1] / 2)
            obj["on_surface"] = self._surface_at(obj["pos"][0], obj["pos"][2], obj["rest_y"])
        elif kind == "rotate":
            if op.get("yaw_delta") is not None:
                obj["yaw"] = _round(float(obj.get("yaw", 0.0)) + float(op["yaw_delta"]))
            else:
                obj["yaw"] = _round(float(op.get("yaw", obj.get("yaw", 0.0))))
        elif kind == "nudge":
            direction = str(op.get("dir", "north")).lower()
            dist = float(op.get("dist", 0.25))
            dx, dz = {"north": (0, -1), "south": (0, 1), "east": (1, 0), "west": (-1, 0),
                      "up": (0, 0), "down": (0, 0)}.get(direction, (0, -1))
            if direction in ("up", "down"):
                obj["pos"][1] = _round(obj["pos"][1] + (dist if direction == "up" else -dist))
            else:
                obj["pos"][0] = _round(obj["pos"][0] + dx * dist)
                obj["pos"][2] = _round(obj["pos"][2] + dz * dist)
            obj["vel"] = [dx * dist * 4.0, 0.0, dz * dist * 4.0]
            obj["rest_y"] = _round(obj["pos"][1] - obj["size"][1] / 2)
            obj["on_surface"] = self._surface_at(obj["pos"][0], obj["pos"][2], obj["rest_y"])
        elif kind == "scale":
            size = _vec(op.get("size"))
            if size is None:
                raise WorldError("scale needs size")
            obj["size"] = [_round(v) for v in size]
            obj["half"] = [_round(v / 2) for v in obj["size"]]
        elif kind == "lift":
            avatar = self.state["avatar"]
            if self._held():
                raise WorldError(f"already holding {self._held()['id']}")
            obj["attached_to"] = "avatar_hand"
            obj["on_surface"] = None
            obj["vel"] = [0.0, 0.0, 0.0]
            obj["pos"] = [_round(v) for v in self._hand_position()]  # the renderer parents it to the hand
            self.state["avatar"]["holding"] = obj["id"]
            self.state["avatar"]["facing_object"] = obj["id"]
            obj["yaw"] = _round(avatar["yaw"])
        elif kind == "drop":
            obj["attached_to"] = None
            self.state["avatar"]["holding"] = None
            hand = self._hand_position()
            obj["pos"] = [hand[0], hand[1], hand[2]]
            obj["vel"] = [0.0, -0.4, 0.0]
            obj["on_surface"] = None
            obj["rest_y"] = _round(obj["pos"][1] - obj["size"][1] / 2)
        elif kind == "place":
            wanted = op.get("surface") or op.get("on_surface") or op.get("to")
            surface = self.find_surface(wanted)
            if surface is None:
                raise WorldError(f"no surface {str(wanted)!r}; try one of "
                                 f"{', '.join(self._surface_names(6))}")
            (x0, z0), (x1, z1) = surface["rect"]
            offset = _vec(op.get("offset")) or [0.0, 0.0, 0.0]
            pos = [(x0 + x1) / 2 + offset[0], surface["top_y"] + obj["size"][1] / 2,
                   (z0 + z1) / 2 + offset[2]]
            obj["pos"] = [_round(v) for v in pos]
            obj["attached_to"] = None
            obj["on_surface"] = surface["id"]
            obj["vel"] = [0.0, 0.0, 0.0]
            self.state["avatar"]["holding"] = None
        elif kind == "spawn":
            record = dict(op.get("object") or {})
            for key in ("id", "label", "pos"):
                if key not in record:
                    raise WorldError(f"spawn needs {key}")
            if self.find(record["id"]):
                record["id"] = f"{record['id']}_{self.rev}"
            size = _vec(record.get("size")) or [0.1, 0.1, 0.1]
            record.setdefault("size", [_round(v) for v in size])
            record.setdefault("half", [_round(v / 2) for v in record["size"]])
            record.setdefault("yaw", 0.0)
            record.setdefault("mass", 0.3)
            record.setdefault("kind", "prop")
            record.setdefault("glb_url", None)
            record.setdefault("asset", None)
            record.setdefault("variant", None)
            record.setdefault("seed", 0)
            record.setdefault("sockets", [])
            record.setdefault("state", {})
            record.setdefault("hidden", False)
            record.setdefault("attached_to", None)
            record.setdefault("vel", [0.0, 0.0, 0.0])
            record["pos"] = [_round(v) for v in (record["pos"] if isinstance(record["pos"], list)
                                                 else _vec(record["pos"]) or [0, 0, 0])]
            record["rest_y"] = _round(record["pos"][1] - record["size"][1] / 2)
            found = self._surface_at(record["pos"][0], record["pos"][2], record["rest_y"])
            record["on_surface"] = found or record.get("on_surface")
            self.state["objects"].append(record)
            obj = record
        elif kind == "delete":
            self.state["objects"] = [o for o in self.state["objects"] if o is not obj]
            if self.state["avatar"].get("holding") == obj["id"]:
                self.state["avatar"]["holding"] = None
        elif kind == "show":
            obj["hidden"] = False
        elif kind == "hide":
            obj["hidden"] = True
        elif kind == "state":
            obj["state"] = dict(obj.get("state") or {})
            obj["state"].update(dict(op.get("state") or {}))
        elif kind in ("open", "close"):
            obj["state"] = dict(obj.get("state") or {})
            obj["state"]["open"] = kind == "open"
        elif kind == "clear":
            self.state["objects"] = [o for o in self.state["objects"]
                                     if o.get("kind") not in ("prop", "spawned")]
            self.state["avatar"]["holding"] = None
        elif kind == "light":
            applied = self._apply_light(op)
            return {"op": "light", **applied}
        elif kind == "avatar":
            avatar = self.state["avatar"]
            for key in ("x", "y", "z", "yaw", "scale"):
                if key in op:
                    avatar[key] = _round(float(op[key]))
            if op.get("look"):
                avatar["look"] = op["look"]
            self._drop_carried_if_left_behind()
            return {"op": "avatar", "avatar": dict(avatar)}
        elif kind == "camera":
            camera = self.state["camera"]
            for key in ("mode", "fov", "follow_avatar"):
                if key in op:
                    camera[key] = op[key]
            for key in ("pos", "look"):
                if op.get(key) is not None:
                    value = _vec(op[key])
                    if value is None:
                        raise WorldError(f"camera {key} needs three numbers")
                    camera[key] = [_round(v) for v in value]
            return {"op": "camera", "camera": dict(camera)}
        elif kind in ("expression", "gesture"):
            if kind == "expression":
                self.state["avatar"]["expression"] = str(op.get("name", "neutral"))
            return {"op": kind, "name": op.get("name"), "weight": op.get("weight", 1.0),
                    "ms": op.get("ms", 1200)}
        elif kind == "face":
            target = op.get("target") or op.get("id")
            if isinstance(target, str):
                found = self.find(target)
                pos = found["pos"] if found else None
            else:
                pos = _vec(target)
            if pos is None:
                raise WorldError("face needs an object id or a position")
            avatar = self.state["avatar"]
            avatar["yaw"] = _round(math.atan2(pos[0] - avatar["x"], pos[2] - avatar["z"]))
            avatar["facing_object"] = target if isinstance(target, str) else None
            self.state["avatar"]["look"] = target
            return {"op": "face", "yaw": avatar["yaw"], "target": target}
        else:
            raise WorldError(f"unknown op {kind!r}")
        return {"op": kind, "id": obj["id"], "pos": obj["pos"], "yaw": obj.get("yaw"),
                "attached_to": obj.get("attached_to"), "on_surface": obj.get("on_surface"),
                "state": obj.get("state"), "hidden": obj.get("hidden")}

    def _apply_light(self, op: dict) -> dict:
        lights = self.state["lights"]
        light_id = str(op.get("id") or "")
        light = next((x for x in lights if x["id"] == light_id), None)
        if light is None:
            pos = _vec(op.get("pos")) or self._hand_position()
            light = {"id": light_id or f"light_{len(lights) + 1}", "kind": op.get("kind", "point"),
                     "pos": [_round(v) for v in pos], "color": op.get("color", "#ffffff"),
                     "intensity": float(op.get("intensity", 1.0)), "range": float(op.get("range", 0)),
                     "on": True, "node": op.get("node")}
            lights.append(light)
        else:
            if "on" in op:
                light["on"] = bool(op["on"])
            if "intensity" in op:
                light["intensity"] = float(op["intensity"])
            if "color" in op:
                light["color"] = str(op["color"])
            if op.get("pos") is not None:
                light["pos"] = [_round(v) for v in (_vec(op["pos"]) or light["pos"])]
        self._publish("light", {"id": light["id"], "on": light.get("on", True),
                             "intensity": light.get("intensity"), "color": light.get("color")})
        return dict(light)

    def _held(self) -> dict | None:
        return next((o for o in self.state["objects"] if o.get("attached_to")), None)

    def _hand_position(self) -> list[float]:
        avatar = self.state["avatar"]
        yaw = float(avatar.get("yaw", 0.0))
        reach, height = 0.42, 1.05
        return [_round(avatar["x"] + math.sin(yaw) * reach), height,
                _round(avatar["z"] + math.cos(yaw) * reach)]

    def _drop_carried_if_left_behind(self) -> None:
        held = self._held()
        if held:
            hand = self._hand_position()
            held["pos"] = hand

    # ------------------------------------------------------------------ body helpers
    def set_avatar(self, **fields) -> None:
        self.apply_ops([{"op": "avatar", **fields}], actor="body")

    def _surface_target(self, ref) -> dict | None:
        """A piece of furniture expressed the way an object is, so one verb covers both."""
        surface = self.find_surface(ref)
        if surface is None:
            return None
        (x0, z0), (x1, z1) = surface["rect"]
        return {"id": surface["id"], "label": surface.get("label") or surface["id"],
                "pos": [_round((x0 + x1) / 2), float(surface.get("top_y") or 0.0),
                        _round((z0 + z1) / 2)],
                "size": [_round(abs(x1 - x0)), 0.0, _round(abs(z1 - z0))]}

    def _point_target(self, ref) -> dict | None:
        """[x, z], [x, y, z], or the same numbers inside a string. Small models hand coordinates over
        in whatever shape they happened to write, and `"[1.4, 0.5, -2.2]"` is not a thing worth
        failing a turn over."""
        value = ref
        if isinstance(value, str):
            value = [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", value)]
        if not isinstance(value, (list, tuple)) or len(value) not in (2, 3):
            return None
        try:
            x, z = float(value[0]), float(value[-1])
        except (TypeError, ValueError):
            return None
        return {"id": f"({x:.2f}, {z:.2f})", "label": "that spot", "pos": [x, 0.0, z],
                "size": [0.0, 0.0, 0.0]}

    def _name_suggestions(self, limit: int = 6) -> list[str]:
        """A handful of real ids, for an error message the model can act on."""
        names = [str(o["id"]) for o in self.state["objects"][:3]]
        names += [str(s["id"]) for s in self.state["surfaces"][:3]]
        return names[:limit]

    def walk_to(self, ref, step: float = 0.0) -> dict:
        """Straight line to a thing, a piece of furniture, or a spot - clamped to the room, then face
        it. The browser animates the move.

        The world list names surfaces (`stool_4`) just as readily as objects, so this resolves
        objects, surfaces and a bare [x, z] alike. Refusing `stool_4` because it is not technically an
        *object* is what made her face a stool from across the room instead of walking up to it.
        """
        target = self.find(ref) or self._surface_target(ref) or self._point_target(ref)
        if target is None:
            raise WorldError(f"nothing in the room answers to {ref!r}; use an id from your world "
                             f"list (for example {', '.join(self._name_suggestions())}) or a "
                             f"[x, z] position")
        avatar = dict(self.state["avatar"])
        tx, tz = target["pos"][0], target["pos"][2]
        dx, dz = tx - avatar["x"], tz - avatar["z"]
        distance = math.hypot(dx, dz)
        # stand beside the footprint, not behind the tallest dimension: a 1.2 m shovel is narrow
        footprint = max(target["size"][0], target["size"][-1])
        stop = float(step) or max(0.55, (footprint / 2) + 0.45)
        if distance > stop:
            scale = (distance - stop) / distance
            nx, nz = avatar["x"] + dx * scale, avatar["z"] + dz * scale
        else:
            nx, nz = avatar["x"], avatar["z"]
        bounds = (self.state.get("level") or {}).get("bounds")
        if bounds:
            nx = min(max(nx, bounds[0][0] + 0.35), bounds[1][0] - 0.35)
            nz = min(max(nz, bounds[0][2] + 0.35), bounds[1][2] - 0.35)
        yaw = math.atan2(tx - nx, tz - nz)
        self.apply_ops([{"op": "avatar", "x": _round(nx), "z": _round(nz), "yaw": _round(yaw),
                         "walking": True, "travel": {"to": target["id"], "distance":
                                                     _round(distance)}}], actor="body")
        return {"id": target["id"], "label": target["label"], "moved_to": [round(nx, 3), round(nz, 3)],
                "distance": round(distance, 3)}

    def face_position(self, pos) -> float:
        avatar = self.state["avatar"]
        yaw = math.atan2(pos[0] - avatar["x"], pos[2] - avatar["z"])
        self.apply_ops([{"op": "avatar", "yaw": _round(yaw)}], actor="body")
        return yaw

    def request_frame(self, camera: dict, width: int = 1024, height: int = 576,
                      timeout: float = 8.0) -> tuple[bytes | None, str]:
        if self._frame_provider is None:
            return None, "no renderer is connected"
        try:
            png = self._frame_provider(camera, int(width), int(height), float(timeout))
        except Exception as exc:
            LOG.warning("avatar frame failed: %s", exc)
            return None, f"frame failed: {exc}"
        if not png:
            return None, "the renderer did not answer"
        return png, "avatar eyes"

    # ------------------------------------------------------------------ physics
    def wake(self, ms: float = WAKE_MS) -> None:
        self._wake_until = max(self._wake_until, time.time() + ms / 1000.0)

    def start_physics(self) -> None:
        if self._physics is not None:
            return
        self._physics = threading.Thread(target=self._physics_loop, name="eve-physics", daemon=True)
        self._physics.start()

    def stop_physics(self) -> None:
        self._physics = None

    def _physics_loop(self) -> None:
        last = time.time()
        while self._physics is not None or time.time() < self._wake_until:
            now = time.time()
            dt = min(MAX_STEP_S, max(0.0, now - last))
            last = now
            if now < self._wake_until:
                moved = self._step(dt)
                if moved:
                    self._publish("world_patch", {"rev": self.rev, "ops": moved, "actor": "physics"})
            time.sleep(TICK)

    def _step(self, dt: float) -> list[dict]:
        moved: list[dict] = []
        with self.lock:
            for obj in self.state["objects"]:
                if obj.get("attached_to") or obj.get("hidden"):
                    continue
                vel = list(obj.get("vel") or [0.0, 0.0, 0.0])
                if not any(abs(v) > 1e-4 for v in vel):
                    continue
                vel[1] += G * dt
                pos = [obj["pos"][i] + vel[i] * dt for i in range(3)]
                bounds = (self.state.get("level") or {}).get("bounds")
                if bounds:
                    half = obj["half"]
                    pos[0] = min(max(pos[0], bounds[0][0] + half[0]), bounds[1][0] - half[0])
                    pos[2] = min(max(pos[2], bounds[0][2] + half[2]), bounds[1][2] - half[2])
                bottom_prev = obj["pos"][1] - obj["size"][1] / 2
                support = self._support_height(pos[0], pos[2], bottom_prev)
                rest = support + obj["size"][1] / 2
                if pos[1] <= rest:
                    pos[1] = rest
                    if abs(vel[1]) > 1.2:
                        vel[1] = -vel[1] * 0.24  # one small bounce, then it settles
                    else:
                        vel = [vel[0] * 0.35, 0.0, vel[2] * 0.35]
                        if math.hypot(vel[0], vel[2]) < SETTLED_V:
                            vel = [0.0, 0.0, 0.0]
                            obj["on_surface"] = self._surface_at(pos[0], pos[2], support)
                obj["pos"] = [_round(v) for v in pos]
                obj["vel"] = [_round(v) for v in vel]
                obj["rest_y"] = _round(pos[1] - obj["size"][1] / 2)
                moved.append({"op": "move", "id": obj["id"], "pos": obj["pos"],
                              "on_surface": obj.get("on_surface"), "quiet": True})
            if moved:
                self.rev += 1
        return moved


# --------------------------------------------------------------------------- helpers


def _empty_state() -> dict:
    return {"built": False,
            "level": {"asset": None, "variant": None, "seed": 0, "bounds": None, "start": [0, 0, 0],
                      "glb_url": None, "json_url": None, "navmesh_url": None},
            "avatar": {"x": 0.0, "y": 0.0, "z": 0.0, "yaw": 0.0, "scale": 1.0,
                       "expression": "neutral", "gesture": None, "holding": None,
                       "look": "camera", "facing_object": None, "walking": False},
            "lights": [], "objects": [], "surfaces": [], "spawn": {},
            "camera": {"mode": "third", "pos": [0.0, 1.6, 3.2], "look": [0.0, 1.1, 0.0],
                       "fov": 55, "follow_avatar": True}}


_PHYSICS_FIELDS = ("vel", "rest_y", "sockets", "atlas_url", "asset", "variant", "seed")


def _object_public(obj: dict) -> dict:
    out = {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v)
           for k, v in obj.items() if k in
           ("id", "label", "asset", "variant", "seed", "glb_url", "atlas_url", "pos", "yaw",
            "size", "half", "mass", "kind", "rest_y", "attached_to", "on_surface", "state",
            "hidden", "sockets")}
    out["moving"] = any(abs(float(v)) > 1e-4 for v in (obj.get("vel") or [0, 0, 0]))
    return out


def _vec(value) -> list[float] | None:
    if value is None:
        return None
    if isinstance(value, dict):
        value = [value.get("x", 0), value.get("y", 0), value.get("z", 0)]
    if isinstance(value, (list, tuple)) and len(value) >= 3:
        try:
            return [float(value[0]), float(value[1]), float(value[2])]
        except (TypeError, ValueError):
            return None
    return None


def _round(value) -> float:
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        return 0.0


def _rgb_hex(color) -> str:
    if not color or not isinstance(color, (list, tuple)) or len(color) < 3:
        return "#ffd9a0"
    parts = [max(0, min(255, int(round(float(c) * 255)))) for c in color[:3]]
    return "#{:02x}{:02x}{:02x}".format(*parts)


def _fmt_bounds(bounds) -> str:
    if not bounds:
        return "unknown"
    (x0, y0, z0), (x1, y1, z1) = bounds
    return f"{x1 - x0:.1f} by {z1 - z0:.1f} m, {y1 - y0:.1f} m tall"
