"""The Procibattle bridge: what a generated room tells the agent, and what can go wrong.

The pure functions (surfaces from part bounds, spawn picking, labels, menus) are tested without
Procibattle at all. The real builds are marked and skip cleanly if the checkout is missing, so the
suite still runs on a machine that only has Eve.
"""

from __future__ import annotations

import json
import pathlib

import pytest

from conftest import ROOT
from eve import media as M
from eve import procibridge

REAL = ROOT / "Procibattle"
OK, WHY = procibridge.available(REAL)
needs_procibattle = pytest.mark.skipif(not OK, reason=f"no Procibattle checkout: {WHY}")


# ---------------------------------------------------------------- the pure geometry helpers


def parts_fixture():
    return {
        "long_table_1/top": {"bounds": [[-1.0, 0.85, -0.5], [1.0, 0.92, 0.5]]},
        "long_table_1/leg": {"bounds": [[-0.9, 0.0, -0.4], [-0.8, 0.85, -0.3]]},
        "bar_counter_1/body": {"bounds": [[-2.0, 0.0, 3.0], [2.0, 1.23, 3.6]]},
        "keg_rack_1/shelf": {"bounds": [[-3.0, 0.4, -1.0], [-1.0, 0.84, -0.4]]},
        "stool_5/seat": {"bounds": [[0.2, 0.55, 0.2], [0.55, 0.62, 0.55]]},
        "floor_1/tiles": {"bounds": [[-6.0, 0.0, -6.0], [6.0, 0.02, 6.0]]},
        "wall_1/plaster": {"bounds": [[-6.0, 0.0, 6.0], [6.0, 3.0, 6.2]]},
        "stairs_1/tread": {"bounds": [[0.0, 0.0, 0.0], [1.0, 0.6, 2.0]]},
        "rug_1/body": {"bounds": [[-1.0, 0.0, -1.0], [1.0, 0.01, 1.0]]},
        "pillar_1/body": {"bounds": [[1.0, 0.0, 1.0], [1.4, 2.0, 1.4]]},
        "tiny_box/top": {"bounds": [[0.0, 0.5, 0.0], [0.05, 0.55, 0.05]]},
    }


def test_surfaces_are_the_tops_of_furniture_not_the_room():
    surfaces = procibridge.surfaces_from_parts(parts_fixture())
    ids = {s["id"] for s in surfaces}
    assert {"long_table_1", "bar_counter_1", "keg_rack_1", "stool_5"} == ids, ids
    for rejected in ("floor_1", "wall_1", "stairs_1", "rug_1", "pillar_1", "tiny_box"):
        assert rejected not in ids, f"{rejected} is not something you can put a mug on"


def test_surface_fields_are_what_the_agent_needs():
    surfaces = procibridge.surfaces_from_parts(parts_fixture())
    table = next(s for s in surfaces if s["id"] == "long_table_1")
    assert table["top_y"] == 0.92                       # the height things rest on
    assert table["rect"] == [[-1.0, -0.5], [1.0, 0.5]]  # where, in plan
    assert table["area"] == pytest.approx(2.0, abs=0.01)
    assert table["label"] == "long table 1"             # readable to a language model
    assert table["holder_id"] == "long_table_1/top"     # which part it came from
    assert table["height_ok"] is True
    stool = next(s for s in surfaces if s["id"] == "stool_5")
    assert 0.15 <= stool["top_y"] <= 2.2
    areas = [s["area"] for s in surfaces]
    assert areas == sorted(areas, reverse=True), "the biggest surfaces come first"
    assert len({s["id"] for s in surfaces}) == len(surfaces), "one entry per object"


def test_parts_may_be_empty_or_malformed():
    assert procibridge.surfaces_from_parts({}) == []
    assert procibridge.surfaces_from_parts(None) == []


def test_spawn_points_stay_inside_the_room_and_away_from_the_avatar():
    surfaces = procibridge.surfaces_from_parts(parts_fixture())
    bounds = [[-6.0, 0.0, -6.0], [6.0, 3.0, 6.0]]
    picks = procibridge.pick_spawns(surfaces, [0.0, 0.0, 0.0], bounds)
    assert set(picks["surfaces"]) == {"long_table_1", "bar_counter_1", "keg_rack_1", "stool_5"}
    assert len(picks["floor"]) >= 5
    for x, y, z in picks["floor"]:
        assert -5.4 <= x <= 5.4 and -5.4 <= z <= 5.4, "inset from the walls"
        assert y == 0.0
        assert (x ** 2 + z ** 2) > 1.2 ** 2, "not on top of the avatar"
    without_bounds = procibridge.pick_spawns(surfaces, [0.0, 0.0, 0.0], None)
    assert without_bounds["floor"] == [] and without_bounds["surfaces"]


def test_labels_are_spaced_words(cfg):
    assert procibridge.label_for("items/tool", "watering_can") == "watering can"
    assert procibridge.label_for("items/tool", "") == "tool"
    assert procibridge.label_for("items/gear", "pouch") == "pouch"


def test_a_missing_checkout_reports_rather_than_crashing(tmp_path):
    ok, why = procibridge.available(tmp_path / "nowhere")
    assert ok is False and "nowhere" in why
    bridge = procibridge.Bridge(_bare_cfg(tmp_path))
    with pytest.raises(procibridge.BridgeError):
        bridge.catalogue()


def _bare_cfg(tmp_path):
    from eve import config as config_mod
    import os
    os.environ.pop("EVE_PROCIBATTLE_DIR", None)
    cfg = config_mod.Config(tmp_path)
    cfg.set("procibattle_dir", str(tmp_path / "nowhere"), save=False)
    cfg.set("data_dir", str(tmp_path / "data"), save=False)
    return cfg


# ---------------------------------------------------------------- the real generator


@needs_procibattle
def test_load_exposes_the_modules_the_bridge_needs(cfg):
    cfg.set("procibattle_dir", str(REAL), save=False)
    mods = procibridge.load(REAL)
    assert set(mods) >= {"registry", "levelpack", "gltf", "texgen", "pngio", "render", "mesh"}
    assert procibridge.load(REAL) is mods, "the import is cached, not repeated"


@needs_procibattle
def test_catalogue_describes_kits_levels_and_props(cfg):
    cfg.set("procibattle_dir", str(REAL), save=False)
    bridge = procibridge.Bridge(cfg)
    catalogue = bridge.catalogue()
    assert set(catalogue) >= {"kits", "levels", "world_kits"}
    room = next(a for k in catalogue["kits"] for a in k["assets"] if a["id"] == "interior/room")
    assert room["level"] is True
    assert room["variants"][:2] == ["tavern", "cottage"]
    assert "interior/room" in catalogue["levels"]
    prop_entries = [a for k in catalogue["kits"] for a in k["assets"] if a.get("prop")]
    assert prop_entries, "there must be carryable things to scatter"
    assert bridge.catalogue()["levels"] == catalogue["levels"], "the catalogue is memoised"


@needs_procibattle
def test_prop_menu_expands_kits_and_tolerates_nonsense(cfg):
    cfg.set("procibattle_dir", str(REAL), save=False)
    bridge = procibridge.Bridge(cfg)
    menu = bridge.prop_menu("items/tool,items/treasure")
    assert menu and all(asset.startswith("items/") for asset, variant in menu)
    assert ("items/tool", "lantern") in menu or any(v == "lantern" for _, v in menu)
    assert bridge.prop_menu("does/not_exist") == []
    assert bridge.prop_menu("") == []


@needs_procibattle
def test_atlas_png_is_valid_and_memoised(cfg):
    cfg.set("procibattle_dir", str(REAL), save=False)
    bridge = procibridge.Bridge(cfg)
    png = bridge.atlas_png("folk", style="textured", tile=64)
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 10000
    assert bridge.atlas_png("folk", style="textured", tile=64) is png
    assert bridge.atlas_png("folk", style="flat", tile=32) is not png
    with pytest.raises(ValueError):
        bridge.atlas_png("no-such-layout")


@needs_procibattle
def test_a_real_room_carries_the_facts_the_agent_acts_on(cfg, tmp_path):
    cfg.set("procibattle_dir", str(REAL), save=False)
    bridge = procibridge.Bridge(cfg)
    out = tmp_path / "room"
    built = bridge.build_level("interior/room", "tavern", 7, out_dir=out)
    assert built["asset"] == "interior/room" and built["variant"] == "tavern" and built["seed"] == 7
    assert built["triangles"] > 1000, built["triangles"]
    written = {p.name for p in out.iterdir()}
    assert {"level.glb", "level.json", "navmesh.obj", "eve_level.json"} <= written, written
    assert (out / "level.glb").read_bytes()[:4] == b"glTF"
    assert built["files"], "the bridge reports what it wrote"
    assert any("level.glb" in str(v) for v in built["files"].values()), built["files"]
    assert (out / "level.json").is_file() and json.loads((out / "level.json")
                                                         .read_text(encoding="utf-8"))["format"]
    surfaces = built["surfaces"]
    assert len(surfaces) >= 5, "a tavern has places to put things"
    # a chandelier at 2.3 m is a real surface; height_ok is what marks the ones props get
    # scattered onto, so the two ideas must stay separate
    tops = sorted(s["top_y"] for s in surfaces)
    assert 0.3 <= tops[0] <= 2.4, tops
    assert all(s["top_y"] <= 4.0 for s in surfaces), tops
    scatterable = [s for s in surfaces if s["height_ok"]]
    assert 0.15 <= min(s["top_y"] for s in scatterable) and \
        max(s["top_y"] for s in scatterable) <= 2.2, "only reachable heights are seeded"
    assert len(scatterable) >= 5, "a tavern must offer places to put things"
    assert all(s["area"] > 0.0064 and s["rect"][0][0] < s["rect"][1][0] for s in surfaces)
    (x0, _, z0), (x1, _, z1) = built["bounds"]
    spawn = built["spawn"]
    assert spawn["surfaces"] and spawn["floor"]
    assert all(x0 <= p[0] <= x1 and z0 <= p[2] <= z1 for p in spawn["floor"])
    assert built["lights"], "the room is lit"
    assert built["parts_named"], "every part has a measured world box"
    assert built["start"] and built["atlas"]
    stored = json.loads((out / "eve_level.json").read_text(encoding="utf-8"))
    assert stored["format"] == "procibattle.level/1"
    assert stored["surfaces"] and stored["spawn"]
    again = bridge.build_level("interior/room", "tavern", 7, out_dir=out)
    assert [s["id"] for s in again["surfaces"]] == [s["id"] for s in surfaces], "deterministic"


@needs_procibattle
def test_a_real_prop_is_small_measured_and_stands_on_its_own_base(cfg):
    cfg.set("procibattle_dir", str(REAL), save=False)
    bridge = procibridge.Bridge(cfg)
    media = M.Media(cfg.paths()["media"])
    prop = bridge.build_prop("items/tool", "lantern", 3, media)
    assert prop["glb"]["name"].endswith(".glb")
    assert 0 < prop["glb"]["bytes"] < 200_000, "no embedded atlas, please"
    assert all(d > 0 for d in prop["size"]) and max(prop["size"]) < 2.0
    assert prop["half"] == [round(s / 2, 4) for s in prop["size"]]
    assert prop["rest_offset"] >= -0.001, "the origin sits at or above the bottom"
    assert 0.001 < prop["mass"] < 80, prop["mass"]
    assert prop["label"] == "lantern" and prop["asset"] == "items/tool"
    body = media.read(prop["glb"]["name"])
    assert body[:4] == b"glTF"
    assert b"/api/atlas/" in body, "props share one cached atlas instead of carrying their own"
    same = bridge.build_prop("items/tool", "lantern", 3, media)
    assert same["glb"]["name"] == prop["glb"]["name"] and same["size"] == prop["size"]


@needs_procibattle
def test_a_bad_asset_is_a_clear_error(cfg):
    cfg.set("procibattle_dir", str(REAL), save=False)
    bridge = procibridge.Bridge(cfg)
    with pytest.raises((procibridge.BridgeError, ValueError)):
        bridge.build_level("nope/nope", "nothing", 1, out_dir=cfg.paths()["world"])
