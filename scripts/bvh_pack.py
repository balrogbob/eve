#!/usr/bin/env python3
"""Turn the VRM-Assets-Pack BVH clips into small JSON clips Eve's renderer can play.

The pack (https://github.com/balrogbob/VRM-Assets-Pack-For-eve) is 112 BioVision Hierarchy mocap
files whose joints are already named with VRM humanoid names - hips, spine, chest, upperChest, neck,
head, leftShoulder, leftUpperArm, leftIndexProximal - so the retarget is mostly a name match against
the rig, not a骨骼 soup. What is *not* portable is size: the originals run 80 KB to 3.5 MB of plain
text, which is far too much to fetch over a local socket for a 1.4 s walk cycle.

So this converts each clip into quantised integer tracks:

  * rotations are kept as the euler triples the BVH authored, in the BVH's own channel order, stored
    as tenths of a degree - the client rebuilds them with THREE.Euler(order), so nothing is lost to a
    second convention;
  * root motion is stored in millimetres, and the hips height is recorded so the client can scale the
    stride to whatever body it is driving;
  * frames are decimated to `--fps` and clips longer than `--max-frames` are trimmed, because a
    five-second pickup needs no more than 30 Hz.

A 1.4 s walk becomes a few kilobytes, and a manifest next to them says which category each belongs to
and which of Eve's tool calls should trigger it, so the server and the page agree without either
guessing.

Usage:
    python scripts/bvh_pack.py --src work/vrm_pack --out web/animations
    python scripts/bvh_pack.py --check action_walk
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

TOKEN = re.compile(r"[A-Za-z0-9_]+|\[|\]")
ORDER_LETTERS = "XYZ"

#: what each clip is for, and which of Eve's verbs should trigger it. The pack has more clips than
#: this table; anything not listed is still converted and simply has to be asked for by name.
CATALOG: dict[str, dict] = {
    # --- standing about: the layer that plays when she is doing nothing
    "neutral_idle": {"category": "idle", "loop": True},
    "neutral_idle2": {"category": "idle", "loop": True},
    "neutral": {"category": "idle", "loop": True},
    "neutral2": {"category": "idle", "loop": True},
    "neutral3": {"category": "idle", "loop": True},
    "sit_idle": {"category": "posture", "loop": True, "posture": "sit"},
    "sit_idle2": {"category": "posture", "loop": True, "posture": "sit"},
    "kneel_idle": {"category": "posture", "loop": True, "posture": "kneel"},
    "laying_idle": {"category": "posture", "loop": True, "posture": "lie"},
    "laying_idle2": {"category": "posture", "loop": True, "posture": "lie"},
    # --- getting around
    "action_walk": {"category": "move", "loop": True, "speed": 1.25},
    "action_jog": {"category": "move", "loop": True, "speed": 2.6},
    "action_run": {"category": "move", "loop": True, "speed": 4.5},
    "action_crawling": {"category": "move", "loop": True, "speed": 0.5},
    "action_jump": {"category": "move", "loop": False},
    "action_crouch": {"category": "move", "loop": False},
    "action_standup": {"category": "move", "loop": False},
    "action_laydown": {"category": "move", "loop": False},
    # --- doing things with her hands: these fire from tool calls without being asked
    "action_pickingup": {"category": "action", "loop": False,
                         "tools": {"lift_object": 1.0, "open_object": 0.8}},
    "action_pat": {"category": "action", "loop": False, "tools": {"place_object": 1.0}},
    "action_greeting": {"category": "action", "loop": False,
                        "tools": {"set_gesture:wave": 1.0, "greet": 1.0}},
    "action_gaming": {"category": "action", "loop": False},
    "action_attention_seeking": {"category": "action", "loop": False},
    "dance_1": {"category": "action", "loop": True, "tools": {"set_gesture:dance": 1.0}},
    "dance_dab": {"category": "action", "loop": False},
    "dance_northern_soul_spin": {"category": "action", "loop": False},
    # --- body language that rides under the face expression
    "joy": {"category": "emotion", "loop": False, "expression": "happy"},
    "joy2": {"category": "emotion", "loop": False, "expression": "happy"},
    "sadness": {"category": "emotion", "loop": False, "expression": "sad"},
    "anger": {"category": "emotion", "loop": False, "expression": "angry"},
    "fear": {"category": "emotion", "loop": False, "expression": "surprised"},
    "surprise": {"category": "emotion", "loop": False, "expression": "surprised"},
    "disgust": {"category": "emotion", "loop": False},
    "confusion": {"category": "emotion", "loop": False, "tools": {"look_around": 0.6}},
    "curiosity": {"category": "emotion", "loop": False, "tools": {"look_around": 1.0,
                                                                  "see_screen": 0.5}},
    "approval": {"category": "emotion", "loop": False, "tools": {"set_gesture:nod": 1.0}},
    "disapproval": {"category": "emotion", "loop": False, "tools": {"set_gesture:shrug": 0.6}},
    "embarrassment": {"category": "emotion", "loop": False},
    "gratitude": {"category": "emotion", "loop": False, "tools": {"set_gesture:bow": 1.0}},
    "pride": {"category": "emotion", "loop": False},
    "nervousness": {"category": "emotion", "loop": False},
    "excitement": {"category": "emotion", "loop": False},
    "love": {"category": "emotion", "loop": False},
    "amusement": {"category": "emotion", "loop": False},
    "admiration": {"category": "emotion", "loop": False},
}

#: BVH joint name -> the three names a client should try, in order. The pack's own rigs use the BVH
#: names verbatim; a stock VRM exposes VRM humanoid names instead.
ALIASES: dict[str, list[str]] = {
    "hips": ["hips", "Hips", "Joint_Hips", "LowerBody"],
    "spine": ["spine", "Spine", "Abdomen"],
    "chest": ["chest", "Chest", "Torso"],
    "upperChest": ["upperChest", "UpperChest", "Chest", "Thorax"],
    "neck": ["neck", "Neck", "Neck_01"],
    "head": ["head", "Head", "Neck_02"],
    "leftShoulder": ["leftShoulder", "LeftShoulder", "Shoulder_L"],
    "leftUpperArm": ["leftUpperArm", "LeftUpperArm", "Arm_L", "Left_Arm"],
    "leftLowerArm": ["leftLowerArm", "LeftLowerArm", "Forearm_L", "Left_Forearm"],
    "leftHand": ["leftHand", "LeftHand", "Hand_L"],
    "rightShoulder": ["rightShoulder", "RightShoulder", "Shoulder_R"],
    "rightUpperArm": ["rightUpperArm", "RightUpperArm", "Arm_R", "Right_Arm"],
    "rightLowerArm": ["rightLowerArm", "RightLowerArm", "Forearm_R", "Right_Forearm"],
    "rightHand": ["rightHand", "RightHand", "Hand_R"],
    "leftUpperLeg": ["leftUpperLeg", "LeftUpperLeg", "leftUpLeg", "Leg_L", "Left_Thigh"],
    "leftLowerLeg": ["leftLowerLeg", "LeftLowerLeg", "leftLeg", "Calf_L", "Left_Shin"],
    "leftFoot": ["leftFoot", "LeftFoot", "Foot_L"],
    "leftToes": ["leftToes", "LeftToes", "leftToe", "Toes_L", "Left_Ball"],
    "rightUpperLeg": ["rightUpperLeg", "RightUpperLeg", "rightUpLeg", "Leg_R", "Right_Thigh"],
    "rightLowerLeg": ["rightLowerLeg", "RightLowerLeg", "rightLeg", "Calf_R", "Right_Shin"],
    "rightFoot": ["rightFoot", "RightFoot", "Foot_R"],
    "rightToes": ["rightToes", "RightToes", "rightToe", "Toes_R", "Right_Ball"],
    "leftEye": ["leftEye", "LeftEye"],
    "rightEye": ["rightEye", "RightEye"],
}


def parse(text: str) -> dict:
    """BVH text -> {bones, fps, frames, data}.

    The format is line oriented - one token per line, braces on their own - so this walks it by line
    rather than trying to be clever with a token stream. `End Site` blocks are skipped, only
    ROOT/OFFSET/CHANNELS/JOINT matter.
    """
    lines = text.splitlines()
    bones: list[dict] = []
    stack: list[str | None] = []          # open bone names; None marks an End Site block
    index = 0
    # offsets arrive in scientific notation too (-7.04e-31); without the exponent a single line
    # yields the wrong three numbers and quietly corrupts the skeleton
    number = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")

    while index < len(lines):
        line = lines[index].strip()
        low = line.lower()
        index += 1
        if not line or line in ("{", "}"):
            if line == "}" and stack:
                stack.pop()
            if low == "motion":
                break
            continue
        if low.startswith("root") or low.startswith("joint"):
            parts = line.split(None, 1)
            name = parts[1].strip() if len(parts) > 1 else f"bone{len(bones)}"
            bones.append({"name": name, "parent": next((b for b in reversed(stack) if b), None),
                          "offset": [0.0, 0.0, 0.0], "channels": []})
            stack.append(name)
        elif low.startswith("end"):
            stack.append(None)
        elif low.startswith("offset"):
            if stack and stack[-1] is not None:
                values = [float(v) for v in number.findall(line)[:3]]
                if len(values) == 3:
                    bones[-1]["offset"] = values
        elif low.startswith("channels"):
            if stack and stack[-1] is not None:
                words = line.split()[1:]
                kinds = [w.lower() for w in words if not re.fullmatch(r"\d+", w)]
                bones[-1]["channels"] = [k.strip("[]") for k in kinds]
        elif low.startswith("motion"):
            break

    rest = "\n".join(lines[index - 1:]) + "\n" + "\n".join(lines[index:])
    frames = int(re.search(r"Frames:\s*(\d+)", rest, re.I).group(1))
    fps = 1.0 / float(re.search(r"Frame Time:\s*([0-9.eE+-]+)", rest, re.I).group(1))
    width = sum(len(b["channels"]) for b in bones)
    rows: list[list[float]] = []
    for line in rest.splitlines():
        line = line.strip()
        if not line or ":" in line:
            continue
        try:
            values = [float(v) for v in line.split()]
        except ValueError:
            continue
        if len(values) == width:
            rows.append(values)
    rows = rows[:frames]
    if not rows:
        raise ValueError("no motion data parsed")
    return {"bones": bones, "fps": fps, "frames": len(rows), "data": rows, "width": width}


def convert(path: Path, fps_out: float, max_frames: int) -> dict:
    raw = parse(path.read_text(encoding="utf-8", errors="replace"))
    bones = raw["bones"]
    step = max(1, int(round(raw["fps"] / fps_out)))
    kept = raw["data"][::step][:max_frames]
    duration = round(len(kept) / fps_out, 3)

    # the motion rows are laid out in hierarchy order: 3 root positions (if authored) then 3
    # rotations per bone
    layout = []
    cursor = 0
    for bone in bones:
        kinds = bone["channels"]
        if not kinds:
            continue
        positioned = any("position" in k for k in kinds)
        rotations = [k for k in kinds if "rotation" in k]
        layout.append({
            "name": bone["name"],
            "start": cursor,
            "position": positioned,
            "rot_start": cursor + (3 if positioned else 0),
            "rot_span": len(rotations),
            # the BVH names the axes it composes in; THREE.Euler takes the same letters
            "order": "".join(k[0].upper() for k in rotations) or "XYZ",
        })
        cursor += len(kinds)

    tracks = {}
    for entry in layout:
        values = []
        for row in kept:
            values.extend(int(round(v * 10)) for v in
                          row[entry["rot_start"]:entry["rot_start"] + entry["rot_span"]])
        tracks[entry["name"]] = {"order": entry["order"], "values": values}

    # This pack is authored in decimetres: the hips sit at 10.68 and the legs sum to 10.0, which is
    # a 1.07 m hip height on a 1.6 m body. Read as metres that is a 16 m giant; read as centimetres,
    # a 16 cm doll. The unit is recorded, positions come out in millimetres, and the client fits its
    # own ratio anyway, because bodies differ.
    unit = 0.1
    positions = []
    if layout and layout[0]["position"]:
        for row in kept:
            positions.extend(int(round(v * 1000 * unit)) for v in row[layout[0]["start"]:
                                                                           layout[0]["start"] + 3])
    travel = 0.0
    if positions:
        x0, z0 = positions[0], positions[2]
        for i in range(0, len(positions), 3):
            travel = max(travel, math.hypot(positions[i] - x0, positions[i + 2] - z0))
    travel_mm = travel

    by_name = {b["name"]: b for b in bones}

    def normalize(values):
        length = math.sqrt(sum(v * v for v in values))
        return [round(v / length, 4) for v in values] if length > 1e-9 else [0.0, 1.0, 0.0]

    children: dict[str, list[dict]] = {}
    for bone in bones:
        if bone["parent"]:
            children.setdefault(bone["parent"], []).append(bone)

    def bone_axis(name: str) -> dict:
        """The direction this bone points, in its own frame, and how long it is.

        A BVH child offset is expressed in its parent's frame, so this vector is the axis the clip's
        rotations swing around. The renderer agent measured the same thing on two live rigs -
        `upperArm +x toward the lower arm, upperLeg -y, spine +y` - and it falls straight out of the
        hierarchy. Shipping it turns retargeting into one quaternion between the source axis and the
        live axis, instead of a blend slider doing the retargeter's work.
        """
        kids = children.get(name, [])
        longest = max((math.sqrt(sum(v * v for v in k["offset"])) for k in kids), default=0.0)
        if not kids or longest * unit < 0.15:      # offsets are decimetres; the rule is 15 cm
            # a hand's children are fingers and a head's are eyes: those vectors say "finger", not
            # "this bone points here". The direction the parent points at this joint does.
            mine = by_name.get(name, {}).get("offset", [0, 1, 0])
            return dict({"axis": normalize(mine), "toward": "parent", "from": "self_offset",
                     "length_mm": int(round(longest * 1000 * unit))},
                    **second_column(name, normalize(mine)))
        primary = max(kids, key=lambda k: math.sqrt(sum(v * v for v in k["offset"])))
        length = math.sqrt(sum(v * v for v in primary["offset"]))
        return dict({"axis": normalize(primary["offset"]), "toward": primary["name"],
                     "from": "child", "length_mm": int(round(length * 1000 * unit))},
                    **second_column(name, normalize(primary["offset"])))

    def second_column(name: str, axis: list) -> dict:
        """The other half of the frame: one axis fixes where a limb points, not how it rolls.

        In a BVH rest every joint frame is parallel to its parent's, so a descendant's offset is
        already expressed in this joint's frame. The renderer agent asked for a second non-collinear
        correspondence so both frames can be built by the same construction instead of by a
        convention I invent. The most perpendicular branch wins, which for a forearm finds the thumb:
        the direction a hand's fingers splay in *is* the palm orientation the animator authored.
        """
        candidates = []
        for kid in children.get(name, []):
            for sub in children.get(kid["name"], []):
                candidates.append((sub["name"], sub["offset"], "via " + kid["name"]))
            candidates.append((kid["name"], kid["offset"], "direct"))
        best, best_angle = None, 0.0
        for label, offset, route in candidates:
            length = math.sqrt(sum(v * v for v in offset))
            if length < 0.05:
                continue
            dot = max(-1.0, min(1.0, sum(a * b for a, b in zip(axis, normalize(offset)))))
            angle = math.degrees(math.acos(dot))
            if angle > best_angle:
                best, best_angle = (label, offset, route), angle
        if best and best_angle >= 12.0:
            label, offset, route = best
            perpendicular = [b - d * a for a, b, d in zip(axis, normalize(offset),
                                                           [sum(x * y for x, y in zip(axis,
                                                                                      normalize(offset)))] * 3)]
            return {"second": normalize(perpendicular), "second_toward": label,
                    "second_via": route, "second_from": "authored",
                    "second_angle": round(best_angle, 1)}
        # a straight chain with no side branch (a toes joint, a ring finger) has no authored twist
        # in the hierarchy at all: give the player a deterministic perpendicular and say so, so it can
        # weight that bone's roll less rather than trusting a made-up palm
        for probe in ([0, 0, 1.0], [1.0, 0, 0], [0, 1.0, 0]):
            if math.degrees(math.acos(max(-1.0, min(1.0, abs(sum(a * b for a, b in
                                                                  zip(axis, probe))))))) >= 20.0:
                perpendicular = [b - sum(x * y for x, y in zip(axis, probe)) * a
                                 for a, b in zip(axis, probe)]
                return {"second": normalize(perpendicular), "second_toward": None,
                        "second_via": None, "second_from": "parent_projection",
                        "second_angle": round(best_angle, 1)}
        return {"second": None, "second_toward": None, "second_via": None,
                "second_from": "degenerate", "second_angle": round(best_angle, 1)}


    def chain_length(start: str, names: list[str]) -> float | None:
        """Rough distance along a chain of joints, for a scale the client can compare against its own
        rig - bodies differ, and a stride that is right for Aera is wrong for a stock VRM."""
        node, total = by_name.get(start), 0.0
        if node is None:
            return None
        for name in names:
            nxt = by_name.get(name)
            if nxt is None:
                return None
            total += math.sqrt(sum(v * v for v in nxt["offset"]))
            node = nxt
        return total * unit

    author = {
        "hips_to_head_m": _round_or_none(chain_length("hips", ["spine", "chest", "upperChest",
                                                               "neck", "head"])),
        "hips_to_floor_m": _round_or_none(chain_length("hips", ["leftUpperLeg", "leftLowerLeg",
                                                                "leftFoot", "leftToes"])),
        "arm_length_m": _round_or_none(chain_length("chest", ["leftShoulder", "leftUpperArm",
                                                              "leftLowerArm", "leftHand"])),
        "hip_height_m": _round_or_none(
            math.sqrt(sum(v * v for v in by_name["hips"]["offset"])) * unit
            if "hips" in by_name else None),
    }
    meta = CATALOG.get(path.stem, {})
    return {
        "schema": "eve.motion/1",
        "name": path.stem,
        "fps": fps_out,
        "frames": len(kept),
        "duration_ms": int(duration * 1000),
        "loop": bool(meta.get("loop", False)),
        "category": meta.get("category", "action"),
        "tools": meta.get("tools", {}),
        "expression": meta.get("expression"),
        "posture": meta.get("posture"),
        "speed": meta.get("speed"),
        "source_units": "decimetres",
        "source_unit_m": 0.1,
        "author_note": "these measure the source skeleton the clip was baked from, not the pack "
                       "models on this machine, which are shorter. Fit the live rig; do not trust "
                       "these numbers as body sizes.",
        "author": author,
        "root_motion_m": round(travel_mm / 1000, 3),
        "joints": [{"name": b["name"], "parent": b["parent"],
                    "offset_mm": [int(round(v * 1000 * unit)) for v in b["offset"]],
                    "children": [c["name"] for c in children.get(b["name"], [])],
                    "aliases": ALIASES.get(b["name"],
                                           [b["name"], b["name"][0].upper() + b["name"][1:]])}
                   for b in bones if b["channels"]],
        "bind": {b["name"]: bone_axis(b["name"]) for b in bones if b["channels"]},
        "root_positions_mm": positions,
        "tracks": tracks,
    }


def _round_or_none(value) -> float | None:
    return round(value, 3) if value else None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--src", default="work/vrm_pack", help="folder of .bvh files")
    ap.add_argument("--out", default="web/animations", help="where the clips go")
    ap.add_argument("--fps", type=float, default=20.0, help="decimate to this frame rate")
    ap.add_argument("--max-frames", type=int, default=360, help="trim clips this long")
    ap.add_argument("--check", metavar="NAME", help="parse one clip and report, without writing")
    args = ap.parse_args()

    src, out = Path(args.src), Path(args.out)
    if args.check:
        clip = convert(next(iter(sorted(src.glob(f"{args.check}*.bvh")))), args.fps, args.max_frames)
        print(f"{clip['name']}: {clip['frames']} frames at {clip['fps']} fps = "
              f"{clip['duration_ms']} ms, {len(clip['joints'])} joints, loop={clip['loop']}, "
              f"category={clip['category']}, root motion {clip['root_motion_m']} m")
        print("  authored body:", clip["author"])
        for probe in ("leftUpperArm", "leftUpperLeg", "spine", "chest", "head"):
            entry = (clip.get("bind") or {}).get(probe)
            if entry:
                print(f"    {probe:<14} axis {str(entry['axis']):>22} "
                      f"toward {str(entry['toward']):<18}"
                      f" second {str(entry.get('second')):>24} {entry.get('second_from')}"
                      f" ({entry.get('second_angle')} deg)"
                      + (f" via {entry['second_toward']}" if entry.get("second_toward") else ""))
        print("  first joints:", [j["name"] for j in clip["joints"][:8]])
        print("  leg joints:", [j["name"] for j in clip["joints"] if "Leg" in j["name"]
                                or "Foot" in j["name"] or "Toe" in j["name"]])
        print("  euler orders seen:", sorted({t["order"] for t in clip["tracks"].values()}))
        return 0

    files = sorted(p for p in src.glob("*.bvh") if p.stem.lower() != "desktop")
    if not files:
        print(f"no .bvh files in {src}", file=sys.stderr)
        return 1
    out.mkdir(parents=True, exist_ok=True)
    manifest = {"schema": "eve.motion-manifest/1", "source":
                "https://github.com/balrogbob/VRM-Assets-Pack-For-eve (animations from mixamo.com, "
                "converted with SystemAnimatorOnline; rigs by Nitral)", "clips": []}
    converted = []
    for path in files:
        try:
            clip = convert(path, args.fps, args.max_frames)
        except Exception as exc:                                  # a bad clip must not stop the pack
            print(f"  skipped {path.name}: {type(exc).__name__}: {exc}")
            continue
        converted.append(clip)

    # The bone frames belong to the source skeleton, not to a clip, so they go in the manifest once:
    # the player then knows how to retarget before it has fetched a single animation. A clip whose
    # own hierarchy disagrees - the sources are not all built to the same lengths - keeps just the
    # joints that differ, which turns out to be a handful of them.
    reference = next((c for c in converted if c["name"] == "neutral_idle"),
                     (converted[0] if converted else None))
    canonical = dict((reference or {}).get("bind") or {})

    def diverges(entry, base) -> bool:
        if not base:
            return True

        def angle(x, y):
            if not x or not y:
                return 180.0
            return math.degrees(math.acos(max(-1.0, min(1.0, abs(sum(a * b for a, b in zip(x, y)))))))
        return (angle(entry.get("axis"), base.get("axis")) > 5.0
                or angle(entry.get("second"), base.get("second")) > 5.0
                or abs(int(entry.get("length_mm", 0)) - int(base.get("length_mm", 0)))
                > 0.04 * max(1, int(base.get("length_mm", 1))))

    manifest["bind"] = canonical
    manifest["bind_joints"] = len(canonical)
    manifest["bind_note"] = (
        "per-joint frames of the skeleton these clips were baked from, hoisted out of the clip "
        "files because they are a property of the hierarchy, not of an animation. `axis` is where "
        "the bone points in its own frame (a BVH child offset is expressed in the parent's frame, so "
        "this is not a guess); `second` is a non-collinear branch that resolves the roll about it - "
        "for a forearm that lands on the thumb, which is the palm the animator authored - and "
        "`second_from` says whether that direction was authored (`authored`), only inferable by "
        "projection (`parent_projection`, safe to weight less), or absent (`degenerate`). Frames are "
        "parallel down the chain at rest, so these vectors are already in the joint's own frame. A "
        "clip that disagrees carries `bind_overrides` for just those joints.")
    def chain_mm(start: str, end: str) -> int:
        """The source skeleton's distance along the hierarchy between two joints, in millimetres.

        The renderer agent measured Aera's arm chain at 0.450 m where the source had 0.717 m, so a
        clip whose whole point is reaching a 1.05 m counter falls short on this body. Summing
        `bind.length_mm` along the parent chain gives the reach factor cheaply, per frame, and it is
        for translation only - rotations are already correct and must never be scaled.
        """
        chain: list[str] = []
        node = end
        while node and node not in chain:
            chain.append(node)
            node = parent_of.get(node)
        if start not in chain:
            return 0
        total = 0
        for joint in chain[:chain.index(start)]:
            total += int((canonical.get(joint) or {}).get("length_mm") or 0)
        return total

    parent_of = {j["name"]: j.get("parent") for j in (reference or {}).get("joints", [])}
    manifest["reach"] = {
        "note": "source skeleton lengths along the hierarchy; fit the live rig to these, never "
                "scale rotations by them",
        "hips_to_hand_m": round(chain_mm("hips", "leftHand") / 1000.0, 3),
        "hips_to_head_m": round(chain_mm("hips", "head") / 1000.0, 3),
        "shoulder_to_hand_m": round(chain_mm("upperChest", "leftHand") / 1000.0, 3),
        "hip_to_foot_m": round(chain_mm("hips", "leftFoot") / 1000.0, 3),
        "thigh_to_toes_m": round(chain_mm("leftUpperLeg", "leftToes") / 1000.0, 3),
        "upper_arm_m": int((canonical.get("leftUpperArm") or {}).get("length_mm") or 0) / 1000.0,
        "forearm_m": int((canonical.get("leftLowerArm") or {}).get("length_mm") or 0) / 1000.0,
        "thigh_m": int((canonical.get("leftUpperLeg") or {}).get("length_mm") or 0) / 1000.0,
        "shin_m": int((canonical.get("leftLowerLeg") or {}).get("length_mm") or 0) / 1000.0,
    }

    total = 0
    for clip in converted:
        overrides = {joint: entry for joint, entry in (clip.get("bind") or {}).items()
                     if diverges(entry, canonical.get(joint))}
        clip.pop("bind", None)
        if overrides:
            clip["bind_overrides"] = overrides
        target = out / f"{clip['name']}.json"
        text = json.dumps(clip, separators=(",", ":"))
        target.write_text(text, encoding="utf-8")
        total += len(text)
        tools = sorted(clip["tools"]) if clip["tools"] else []
        manifest["clips"].append({
            "name": clip["name"],
            # the static path is the one that has always worked; the API route is an alias. A
            # manifest that 404s leaves the body frozen in its bind pose while every screenshot of
            # it reads like an animation bug, so say both and let the client fall back.
            "file": f"/animations/{clip['name']}.json",
            "routes": [f"/animations/{clip['name']}.json", f"/api/motion/{clip['name']}.json"],
            "category": clip["category"], "duration_ms": clip["duration_ms"],
            "loop": clip["loop"], "joints": len(clip["joints"]),
            "root_motion_m": clip["root_motion_m"], "tools": clip["tools"],
            "expression": clip["expression"], "posture": clip["posture"], "speed": clip["speed"],
            # the manifest lists which joints differ; the clip file carries the entries
            "bind_override_joints": sorted(overrides),
            "bytes": len(text),
        })
        print(f"  {clip['name']:<26} {clip['category']:<8} {clip['duration_ms']:>6} ms  "
              f"{len(text) / 1024:>7.1f} KB  overrides={len(overrides):<3} "
              f"tools={','.join(tools) or '-'}")
    manifest["clips"].sort(key=lambda c: (c["category"], c["name"]))
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")    # bodies.json: the same rule as MotionPack.bodies(), so a fresh checkout knows what to offer and
    # the count stops drifting from what the running server says. The server stays authoritative: it
    # sees the avatar the user uploaded *after* this file was generated.
    bodies: list[dict] = []
    models = out.parent / "samples" / "models"
    if models.is_dir():
        for path in sorted(models.glob("*.vrm"), key=lambda q: q.name):
            bodies.append({"name": path.stem, "url": f"/samples/models/{path.name}",
                           "bytes": path.stat().st_size, "pack": True, "tuned_for_motion": True})
    samples = out.parent / "samples"
    for path in sorted(samples.glob("*.vrm"), key=lambda q: q.name):
        bodies.append({"name": f"{path.stem} (stock rig)", "url": f"/samples/{path.name}",
                       "bytes": path.stat().st_size, "pack": False, "tuned_for_motion": False})
    avatar = out.resolve().parents[1] / "data" / "uploads" / "avatar.vrm"
    if avatar.is_file():
        bodies.insert(0, {"name": "uploaded avatar", "url": "/api/avatar",
                          "bytes": avatar.stat().st_size, "pack": False,
                          "tuned_for_motion": False})
    (out / "bodies.json").write_text(json.dumps({
        "schema": "eve.bodies/1", "bodies": bodies, "count": len(bodies),
        "default": "uploaded avatar" if avatar.is_file() else (bodies[0]["name"] if bodies else None),
        "authoritative": "/api/bodies",
        "note": "generated by scripts/bvh_pack.py so a mock or a fresh checkout has something to "
                "offer; the running server knows about avatars uploaded since this file was written"},
        indent=1), encoding="utf-8")
    print(f"{len(bodies)} bodies ({sum(1 for b in bodies if b['tuned_for_motion'])} authored for the "
          f"clips) in bodies.json")


    credits = (
        "# Motion clips\n\n"
        f"Converted from {manifest['source']}.\n\n"
        f"- {len(manifest['clips'])} clips chosen for what Eve can actually do: idles, "
        "posture, walking and running, "
        "picking things up, pointing, greeting, dancing, and body language that rides under a face "
        "expression.\n"
        "- The rigs the clips were authored for live in `web/samples/models/` (Aera, Dhahlia, "
        "Epithet, Lara Lightland, Onyx, Velara). The pack's README is blunt that these BVH files "
        "expect modified rigs, so on a stock VRM the blend dial in the drawer is doing real work.\n"
        "- Source animations are Mixamo content converted to BVH with "
        "https://github.com/ButzYung/SystemAnimatorOnline by @test157t; the models are shared "
        "\"do with as you will\" by Nitral.\n"
        "- Regenerate with `scripts/fetch_vrm_pack.ps1`, which downloads, converts and writes this "
        "file. The JSON here is generated: the BVH sources live in `work/vrm_pack/`.\n"
    )
    (out / "CREDITS.md").write_text(credits, encoding="utf-8")
    print(f"\n{len(manifest['clips'])} clips, {total / 1e6:.1f} MB of JSON in {out}")
    print("trigger table for the server:")
    for entry in manifest["clips"]:
        for tool in sorted(entry["tools"]):
            print(f"  {tool:<24} -> {entry['name']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
