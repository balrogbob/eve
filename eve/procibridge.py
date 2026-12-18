"""Bridge to Procibattle: the generator that makes Eve's room, its furniture and its props.

Procibattle is a separate, actively developed checkout (`EVE_PROCIBATTLE_DIR`), so every call goes
through this module and nothing else imports it. It is imported lazily and under one lock: the kits
keep module level state while they build, exactly as procibattle's own GUI serialises with
BUILD_LOCK. Sync the checkout with scripts/sync_procibattle.ps1 when new kits land.

Measured on this machine: interior/room tavern builds in 0.2 s and writes level.glb (3.5 MB, atlas
embedded), level.json, navmesh.obj in 2.0 s; items are 0.14 to 0.4 m objects with grip sockets.
"""

from __future__ import annotations

import json
import os
import random
import sys
import threading
import time
from pathlib import Path

from . import log

LOG = log.get("procibattle")

_ATLAS: dict[tuple[str, int, str], bytes] = {}  # layout/tile/style -> generated PNG
LOCK = threading.RLock()
_LOADED: dict = {}
_LEVEL_PREFIXES = ("interior/", "walkable/", "dungeon/", "castle/", "tomb/", "arena/", "space/",
                   "megablock/")
_PROP_KITS = ("items", "props", "nature", "gear")
_SURFACE_HINTS = ("table", "desk", "counter", "shelf", "shelves", "chest", "crate", "cabinet",
                  "sideboard", "nightstand", "bench", "bed", "stool", "anvil", "altar", "wagon",
                  "barrel", "coffin", "sarcophagus", "dais", "lectern", "workbench", "console",
                  "dresser", "kitchen", "lab_bench", "pullman")
_HEAVY_HINTS = ("wall", "floor", "ceiling", "roof", "stair", "doorframe", "window", "chimney",
                "fireplace", "column", "pillar", "foundation", "room", "corridor", "hall")


class BridgeError(RuntimeError):
    pass


def load(procibattle_dir: Path | str) -> dict:
    """Import the Procibattle modules once, adding its root to sys.path."""
    with LOCK:
        root = Path(procibattle_dir).resolve()
        if not (root / "procibattle" / "__init__.py").is_file():
            raise BridgeError(f"no procibattle package under {root}")
        if _LOADED:
            if _LOADED["root"] == root:
                return _LOADED
            # python keeps one `procibattle` module per process: a second checkout in the same run
            # would silently build from the first one, so say so instead
            raise BridgeError(f"Procibattle is already loaded from {_LOADED['root']}, not {root} - "
                              f"restart Eve after changing EVE_PROCIBATTLE_DIR")
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        try:
            from procibattle import (assembly, gltf, levelpack, mesh, nav, pngio,  # noqa: F401
                                     registry, render, texgen)
        except Exception as exc:  # numpy missing, syntax drift after a sync
            raise BridgeError(f"cannot import Procibattle from {root}: {exc}") from exc
        _LOADED.update(registry=registry, gltf=gltf, levelpack=levelpack, mesh=mesh, texgen=texgen,
                       pngio=pngio, render=render, assembly=assembly, nav=nav, root=root)
        try:
            registry.kits()  # load every kit before the first build, like procibattle's GUI does
        except Exception as exc:
            LOG.warning("procibattle kit preload failed: %s", exc)
        LOG.info("procibattle loaded from %s (%d assets)", root, len(registry.assets()))
        return _LOADED


def available(procibattle_dir: Path | str) -> tuple[bool, str]:
    try:
        mods = load(procibattle_dir)
        return True, f"{len(mods['registry'].assets())} assets"
    except BridgeError as exc:
        return False, str(exc)


class Bridge:
    def __init__(self, cfg):
        self.cfg = cfg

    # ------------------------------------------------------------------ catalogue
    def catalogue(self, refresh: bool = False) -> dict:
        mods = load(self.cfg.get("procibattle_dir"))
        with LOCK:
            assets = mods["registry"].assets()
            out: dict[str, list] = {}
            for a in assets:
                doc = (a.doc or (getattr(a.builder, "__doc__", "") or "").strip().split("\n")[0] or "")
                params = {k: {"default": p.default, "choices": p.choices, "doc": p.doc}
                          for k, p in list(a.params.items())[:14]}
                out.setdefault(a.kit, []).append({
                    "id": a.id, "name": a.name, "kit": a.kit, "variants": list(a.variants),
                    "doc": doc.strip()[:240], "layout": a.layout, "params": params,
                    "level": a.id.startswith(_LEVEL_PREFIXES),
                    "prop": a.kit in _PROP_KITS or "items/" in a.id,
                })
            kits = [{"kit": k, "assets": v} for k, v in sorted(out.items())]
        return {"kits": kits, "world_kits": sorted({k for k in out if any(
            a["level"] for a in out[k])}), "levels": sorted(
            a["id"] for k in kits for a in k["assets"] if a["level"])}

    # ------------------------------------------------------------------ textures
    def atlas_png(self, layout: str = "rts", tile: int = 64, style: str = "textured") -> bytes:
        """The atlas for a layout is deterministic, so it is generated once and kept: a page with
        eight props asks for the same PNG eight times within a second."""
        key = (str(layout), int(tile), str(style))
        cached = _ATLAS.get(key)
        if cached is not None:
            return cached
        mods = load(self.cfg.get("procibattle_dir"))
        with LOCK:
            cached = _ATLAS.get(key)
            if cached is not None:
                return cached
            image = mods["texgen"].atlas_image(layout=layout, tile=int(tile), style=style)
            png = mods["pngio"].encode_png(image)
            _ATLAS[key] = png
        try:  # and written to disk for the next start, atomically so no reader sees half a file
            out = Path(self.cfg.get("data_dir")) / "world" / "atlas"
            out.mkdir(parents=True, exist_ok=True)
            tmp = out / f".{key[0]}-{key[2]}-{key[1]}.png.tmp"
            tmp.write_bytes(png)
            os.replace(tmp, out / f"{key[0]}-{key[2]}-{key[1]}.png")
        except OSError:
            LOG.debug("atlas cache write failed", exc_info=True)
        return png

    def thumbnail(self, asset: str, variant: str | None = None, seed: int = 0,
                  size: int = 256) -> bytes:
        mods = load(self.cfg.get("procibattle_dir"))
        with LOCK:
            model = mods["registry"].build(asset, variant, int(seed))
            image = mods["texgen"].atlas_image(layout=model.meta.get("atlas", "rts"), tile=64,
                                               style="textured")
            return mods["pngio"].encode_png(mods["render"].render(model, image, int(size), 35, 28,
                                                                  shadow="under"))

    # ------------------------------------------------------------------ the room
    def build_level(self, asset: str, variant: str | None = None, seed: int = 7,
                    out_dir: Path | str | None = None, encounters: bool = False,
                    level: int = 1, difficulty: str = "normal") -> dict:
        """Write level.glb / level.json / navmesh.obj and return the parsed data plus derived facts."""
        mods = load(self.cfg.get("procibattle_dir"))
        out = Path(out_dir or (Path(self.cfg.get("data_dir")) / "world" / "current"))
        out.mkdir(parents=True, exist_ok=True)
        started = time.time()
        with LOCK:
            model = mods["registry"].build(asset, variant, int(seed))
            data = mods["levelpack"].write(model, str(out), engine="gltf", level=int(level),
                                           seed=int(seed), difficulty=difficulty,
                                           encounters=bool(encounters))
            meta = dict(model.meta)
            parts = {}
            for name, part in model.parts.items():
                world = _world_bounds(model, name)
                parts[name] = {"pivot_world": [round(v, 4) for v in _col(model.world_matrix(name))],
                               "bounds": [[round(v, 4) for v in world[0]],
                                          [round(v, 4) for v in world[1]]],
                               "local_bounds": [[round(v, 4) for v in part.mesh.bounds()[0]],
                                                [round(v, 4) for v in part.mesh.bounds()[1]]],
                               "triangles": len(part.mesh), "parent": part.parent}
        data["parts"] = parts
        data["surfaces"] = surfaces_from_parts(parts)
        data["spawn"] = pick_spawns(data["surfaces"], data.get("start"), data.get("bounds"))
        (out / "eve_level.json").write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        result = {"asset": data.get("asset"), "variant": data.get("variant"), "seed": data.get("seed"),
                  "data": data, "surfaces": data["surfaces"], "spawn": data["spawn"],
                  "bounds": data.get("bounds"), "start": data.get("start"),
                  "lights": data.get("lights", []), "doors": data.get("doors", []),
                  "moving_parts": data.get("moving_parts", []), "markers": data.get("markers", []),
                  "rooms": data.get("rooms", []), "atlas": meta.get("atlas"), "kind": meta.get("kind"),
                  "triangles": model.triangle_count(), "parts_named": len(parts),
                  "ms": round((time.time() - started) * 1000, 1),
                  "files": {k: str(out / v) for k, v in
                            (("glb", "level.glb"), ("json", "level.json"), ("navmesh", "navmesh.obj"),
                             ("map", "map.png")) if (out / v).exists()}}
        LOG.info("built %s variant=%s seed=%s: %d tris, %d lights, %d surfaces in %.1fs",
                 asset, variant, seed, result["triangles"], len(result["lights"]),
                 len(result["surfaces"]), result["ms"] / 1000.0)
        return result

    # ------------------------------------------------------------------ the props
    def build_prop(self, asset: str, variant: str, seed: int, media, tile: int = 64) -> dict:
        """One small object as a GLB plus its measurements.

        The atlas is referenced by uri (`/api/atlas/<layout>.png`, served and cached by Eve) rather
        than embedded: embedding cost 3.4 MB per prop, referencing costs one shared image.
        """
        mods = load(self.cfg.get("procibattle_dir"))
        name = f"obj_{asset.replace('/', '_')}_{variant}_{int(seed)}.glb"
        existing = Path(media.dir) / name
        started = time.time()
        with LOCK:
            model = mods["registry"].build(asset, variant, int(seed))
            lo, hi = model.world_mesh().bounds()
            meta = dict(model.meta)
            layout = meta.get("atlas", "items")
            # no query string: some loaders treat the whole reference, "?" included, as a cache
            # key or fail to resolve it, and the route defaults to this style and tile anyway
            atlas_url = f"/api/atlas/{layout}.png"
            if existing.is_file() and existing.stat().st_size > 0:
                stored = {"name": name, "url": f"/api/media/{name}", "path": str(existing),
                          "bytes": existing.stat().st_size}
            else:
                with LOCK:
                    mods["gltf"].export(model, str(existing), texture_uri=atlas_url)
                stored = media.save(existing.read_bytes(), "obj", "glb", name=name)
        size = [round(hi[i] - lo[i], 4) for i in range(3)]
        return {"glb": stored, "asset": asset, "variant": variant, "seed": int(seed),
                "bounds": [[round(v, 4) for v in lo], [round(v, 4) for v in hi]], "size": size,
                "half": [round(s / 2, 4) for s in size], "rest_offset": round(-lo[1], 4),
                "mass": round(max(0.05, size[0] * size[1] * size[2] * 260.0), 3),
                "sockets": meta.get("sockets") or {}, "hold": meta.get("hold"),
                "label": label_for(asset, variant), "atlas": meta.get("atlas"),
                "atlas_url": atlas_url,
                "triangles": model.triangle_count(), "ms": round((time.time() - started) * 1000, 1)}

    def prop_menu(self, wanted: str) -> list[tuple[str, str]]:
        """[(asset, variant)] for the asset ids named in config, across their carryable variants."""
        mods = load(self.cfg.get("procibattle_dir"))
        out: list[tuple[str, str]] = []
        with LOCK:
            for token in [t.strip() for t in str(wanted or "").split(",") if t.strip()]:
                try:
                    asset = mods["registry"].get(token)
                except Exception:
                    LOG.warning("unknown prop asset %r in world_props", token)
                    continue
                for variant in asset.variants:
                    out.append((asset.id, variant))
        return out


def _col(matrix) -> list:
    """The translation column of a 4x4 row-major matrix, as a list of three floats."""
    return [float(matrix[i][3]) for i in range(3)]


def _world_bounds(model, name: str) -> tuple[list, list]:
    """Axis aligned world box of one part: its local box pushed through its world matrix."""
    lo, hi = model.parts[name].mesh.bounds()
    m = model.world_matrix(name)
    corners = []
    for x in (lo[0], hi[0]):
        for y in (lo[1], hi[1]):
            for z in (lo[2], hi[2]):
                corners.append([m[r][0] * x + m[r][1] * y + m[r][2] * z + m[r][3] for r in range(3)])
    return ([min(c[i] for c in corners) for i in range(3)],
            [max(c[i] for c in corners) for i in range(3)])


def label_for(asset: str, variant: str) -> str:
    words = str(variant or "").replace("_", " ").strip()
    return words or str(asset).split("/")[-1]


def surfaces_from_parts(parts: dict) -> list[dict]:
    """Furniture tops become places things can be put. Names carry the hint, the bounds carry the shape."""
    surfaces: list[dict] = []
    for name, info in (parts or {}).items():
        leaf = name.split("/")[-1]
        stem = name.split("/")[0]
        if not leaf in ("body", "top", "surface", "seat", "lid", "shore", "deck", "table_top",
                        "counter", "shelf"):
            if not any(h in stem.lower() for h in _SURFACE_HINTS):
                continue
        if any(h in stem.lower() for h in _HEAVY_HINTS):
            continue
        lo, hi = info["bounds"]
        if lo[1] < -0.05 or hi[1] < 0.15:  # nothing to rest on below ankle height
            continue
        width, depth = hi[0] - lo[0], hi[2] - lo[2]
        if width < 0.08 or depth < 0.08 or width * depth > 12.0:
            continue
        surfaces.append({"id": stem, "label": stem.replace("_", " "), "top_y": round(hi[1], 4),
                         "rect": [[round(lo[0], 4), round(lo[2], 4)],
                                  [round(hi[0], 4), round(hi[2], 4)]],
                         "area": round(width * depth, 4), "holder_id": name,
                         "height_ok": 0.15 <= hi[1] <= 2.2})
    surfaces.sort(key=lambda s: -s["area"])
    seen, unique = set(), []
    for surface in surfaces:
        if surface["id"] in seen:
            continue
        seen.add(surface["id"])
        unique.append(surface)
    return unique


def pick_spawns(surfaces: list[dict], start, bounds) -> dict:
    """Where props may appear: on furniture tops, and on the floor away from the avatar's start."""
    tops = [s for s in surfaces if s.get("height_ok")]
    floor = []
    if bounds:
        (x0, _, z0), (x1, _, z1) = bounds
        rng = random.Random(11)
        sx = start[0] if start and len(start) > 0 else 0.0
        sz = start[2] if start and len(start) > 2 else 0.0
        for _ in range(24):
            x, z = rng.uniform(x0 + 0.6, x1 - 0.6), rng.uniform(z0 + 0.6, z1 - 0.6)
            if (x - sx) ** 2 + (z - sz) ** 2 < 1.2 ** 2:
                continue
            floor.append([round(x, 3), 0.0, round(z, 3)])
    return {"surfaces": [s["id"] for s in tops[:24]], "floor": floor}
