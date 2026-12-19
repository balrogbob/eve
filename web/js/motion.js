// motion.js - the clip player for web/animations/, layered on top of the VRM rig.
//
// The pack is static data: a manifest, one json per clip, and a list of bodies. None of it is
// required for the app to run - no manifest, or a clip that will not fetch, leaves Eve exactly as
// she was without this module.
//
// Order of application in the frame loop:
//   vrm.update(dt)     the humanoid writes its pose (idle life, procedural gestures, head look)
//   motion.update(dt)  the clip layers multiply their deltas onto the raw bones underneath it
// so a layer that fades to zero simply stops writing and everything else falls back on its own.
// The deltas are composed in each bone's own frame, which is what keeps a rig that does not share
// the pack's axes an approximation instead of a contortion.
import * as THREE from "three";
import { request } from "./net.js";

const MANIFEST_URL = "/animations/manifest.json";
const BODIES_URL = "/animations/bodies.json";
const TENTHS_PER_DEGREE = 0.1;
const MM = 1000;
const MIN_FADE = 0.05;
const FINGER = /Proximal|Intermediate|Distal/;

// face and eyes belong to the expression system and look_at; fingers are usually absent elsewhere
const JOINT_WEIGHT = { head: 0.4, neck: 0.4, leftEye: 0, rightEye: 0 };

const EMOTION_CLIPS = { happy: "joy", sad: "sadness", surprised: "surprise", angry: "anger",
                        relaxed: "approval" };

// the VRM humanoid names, used to seed resolution before any clip has been fetched
const CORE_JOINTS = ["hips", "spine", "chest", "upperChest", "neck", "head", "leftEye", "rightEye",
  "leftShoulder", "leftUpperArm", "leftLowerArm", "leftHand", "rightShoulder", "rightUpperArm",
  "rightLowerArm", "rightHand", "leftUpperLeg", "leftLowerLeg", "leftFoot", "leftToes",
  "rightUpperLeg", "rightLowerLeg", "rightFoot", "rightToes"];

// how the pack's number triples map onto a rig is not stated by the json beyond "order": "YXZ",
// so the page can be told: ?axis=yxz permutes the components, ?order=XYZ overrides the euler order,
// ?abs=1 writes the value as the bone's local rotation instead of multiplying it onto rest.
const MOTION_PARAMS = new URLSearchParams(location.search);
const AXIS_MAPS = { xyz: [0, 1, 2], yxz: [1, 0, 2], xzy: [0, 2, 1], zyx: [2, 1, 0], yzx: [1, 2, 0], zxy: [2, 0, 1] };
const AXIS_MAP = AXIS_MAPS[String(MOTION_PARAMS.get("axis") || "xyz").toLowerCase()] || AXIS_MAPS.xyz;
const ORDER_OVERRIDE = MOTION_PARAMS.get("order") ? String(MOTION_PARAMS.get("order")).toUpperCase() : null;
const ABSOLUTE = MOTION_PARAMS.get("abs") === "1";
// ?bind=0 falls back to multiplying the clip onto this rig's rest, which is what the player did
// before the pack carried a bind block; with the block the numbers are carried across frames instead
const BIND_ON = MOTION_PARAMS.get("bind") !== "0";
const READ_MODE = `components ${AXIS_MAP.join("")}, euler order ${ORDER_OVERRIDE || "from the clip (YXZ)"}`;

function clamp(v, lo, hi) { return v < lo ? lo : (v > hi ? hi : v); }
function num(v, fallback) {
  const n = typeof v === "number" ? v : Number(v);
  return Number.isFinite(n) ? n : fallback;
}

export function createMotion({ avatar, ui, hooks = {} } = {}) {
  const motion = {
    enabled: false,
    reason: "no manifest loaded",
    clips: [],
    byName: new Map(),
    categories: new Map(),
    gestureClips: new Map(),        // procedural gesture name -> better clip, from manifest tools
    postureClips: new Map(),
    moveClips: [],                  // looping move clips, slowest first
    idleClips: [],
    bodies: [],
    defaultBody: null,
    body: null,
    weight: 0.85,                   // the global blend the drawer exposes
    autoWeight: 0.85,               // what the blend would pick by itself for this rig
    master: true,                   // avatar_motion: the off switch, above every layer
    blendSetting: 0,                // motion_blend from config; 0 means "decide per rig"
    idle: "neutral_idle",
    posture: null,
    rig: null,
    playing: [],
    unresolved: [],
    lastError: "",
    clipSource: "",             // which URL the clips actually came from (manifest route or static)
    speed: 0,
  };

  const compiled = new Map();       // clip name -> Promise<compiled clip>
  const logged = new Set();         // clip names whose unresolved joints have been reported
  const layers = {
    base: makeLayer("base"),
    move: makeLayer("move"),
    emotion: makeLayer("emotion"),
    action: makeLayer("action"),
  };
  const ORDER = ["base", "move", "emotion", "action"];   // weakest folded in first
  const SCRATCH_A = new THREE.Quaternion();
  const SCRATCH_B = new THREE.Quaternion();

  function makeLayer(name) {
    return {
      name, clip: null, data: null, loading: false,
      time: 0, weight: 0, target: 0, fade: 0.25,
      oneShot: false, startedAt: 0, clearWhenQuiet: false,
    };
  }

  function note(text, kind = "info") {
    if (ui && ui.activity) { ui.activity(text, kind); }
    else { console.info(`[motion] ${text}`); }
  }

  // ---------------------------------------------------------------- the pack
  motion.loadManifest = async function loadManifest() {
    // a re-packaged manifest must be seen by the next page load; it is small enough to revalidate
    const res = await request("GET", `${MANIFEST_URL}?ts=${Math.floor(Date.now() / 1000)}`, { quiet: true });
    if (!res.ok || !res.data || !Array.isArray(res.data.clips)) {
      motion.reason = `manifest unavailable (${res.error || "no clips"})`;
      note(`motion: ${motion.reason}; Eve keeps her procedural animation`, "warn");
      return null;
    }
    motion.clips = res.data.clips;
    motion.byName = new Map();
    motion.categories = new Map();
    motion.gestureClips = new Map();
    motion.postureClips = new Map();
    motion.moveClips = [];
    motion.idleClips = [];
    for (const clip of motion.clips) {
      const name = String(clip.name);
      motion.byName.set(name, clip);
      const cat = String(clip.category || "action");
      if (!motion.categories.has(cat)) { motion.categories.set(cat, []); }
      motion.categories.get(cat).push(clip);
      // the manifest tags each clip with the agent tools it belongs to; set_gesture:<name> says
      // which procedural gesture this clip is a better version of
      for (const key of Object.keys(clip.tools || {})) {
        const m = /^set_gesture:(.+)$/.exec(String(key));
        if (m) { motion.gestureClips.set(m[1], name); }
      }
      if (clip.posture) { motion.postureClips.set(String(clip.posture), name); }
      if (cat === "move" && clip.loop && Number.isFinite(Number(clip.speed))) {
        motion.moveClips.push({ name, speed: Number(clip.speed) });
      }
      if (cat === "idle") { motion.idleClips.push(name); }
    }
    motion.moveClips.sort((a, b) => a.speed - b.speed);
    if (!motion.idleClips.includes(motion.idle)) {
      motion.idle = motion.idleClips.includes("neutral_idle") ? "neutral_idle" : (motion.idleClips[0] || "");
    }
    motion.enabled = true;
    motion.reason = `${motion.clips.length} clips`;
    // the frames come with the manifest, so the basis is known before a single clip is fetched
    PACK_BIND = res.data.bind ? parseBind(res.data.bind) : null;
    note(`motion: ${motion.clips.length} clip(s) across ${[...motion.categories.keys()].join(", ")}, ` +
         `idle ${motion.idle}, gestures covered by clips: ${[...motion.gestureClips.keys()].join(", ") || "none"}` +
         (PACK_BIND ? `, ${res.data.bind_joints || PACK_BIND.size} source joint frames in the manifest`
                    : ", no bind block in the manifest"));
    loadBodies();
    return res.data;
  };

  async function loadBodies() {
    const res = await request("GET", BODIES_URL, { quiet: true });
    if (!res.ok || !res.data || !Array.isArray(res.data.bodies)) {
      motion.bodies = [];
      motion.lastError = res.error || "no bodies.json";
      return [];
    }
    motion.bodies = res.data.bodies;
    motion.defaultBody = res.data.default || null;
    if (hooks.onBodies) { hooks.onBodies(motion.bodies); }
    return motion.bodies;
  }
  motion.loadBodies = loadBodies;

  motion.clipMeta = (name) => motion.byName.get(String(name)) || null;
  motion.hasClip = (name) => motion.byName.has(String(name));
  motion.clipNames = () => motion.clips.map((c) => String(c.name)).sort();

  function loadClip(name) {
    const key = String(name);
    if (compiled.has(key)) { return compiled.get(key); }
    const meta = motion.byName.get(key) || {};
    const stamp = meta.bytes ? String(meta.bytes) : "";
    // the manifest names a primary file and, since the converter rewrite, the routes that serve it:
    // try them in order rather than trusting one. The byte count rides along as ?v= because the
    // converter rewrites the same filenames and a stale cached copy of an old build is otherwise
    // guaranteed -- which is exactly how a whole morning of screenshots ended up showing no clip.
    const listed = Array.isArray(meta.routes) && meta.routes.length ? meta.routes.map(String)
      : [meta.file ? String(meta.file) : `/animations/${key}.json`];
    const urls = listed.map((raw) => {
      const base = raw.startsWith("http") || raw.startsWith("/") ? raw : `/${raw}`;
      return base + (stamp ? `${base.includes("?") ? "&" : "?"}v=${encodeURIComponent(stamp)}` : "");
    });
    const attempt = async (target) => {
      const r = await request("GET", target, { quiet: true });
      if (r.ok && r.data && r.data.tracks) { return r; }
      return { ok: false, status: r.status, error: r.error || "no tracks in the response" };
    };
    const job = (async () => {
      let res = null;
      const tried = [];
      for (let i = 0; i < urls.length; i++) {
        res = await attempt(urls[i]);
        tried.push(`${urls[i].split("?")[0]} -> ${res.ok ? "ok" : `${res.status || "?"} ${res.error}`}`);
        if (res.ok) {
          motion.clipSource = urls[i].split("?")[0];
          if (i > 0) { note(`motion clip ${key}: ${urls[i].split("?")[0]} served the frames after the ` +
                             `first route failed`, "warn"); }
          break;
        }
      }
      if (!res.ok) { throw new Error(`no route gave frames (${tried.join("; ")})`); }
      return compile(res.data);
    })().catch((err) => {
      compiled.delete(key);
      motion.lastError = `${key}: ${err.message}`;
      note(`motion clip ${key} could not load: ${err.message}`, "warn");
      throw err;
    });
    compiled.set(key, job);
    return job;
  }

  function compile(data) {
    const fps = Math.max(1, num(data.fps, 20));
    const frames = Math.max(2, num(data.frames, 2));
    const tracks = new Map();
    const aliases = new Map();
    for (const meta of data.joints || []) {
      if (meta && meta.name) { aliases.set(String(meta.name), (meta.aliases || []).map(String)); }
    }
    for (const [joint, track] of Object.entries(data.tracks || {})) {
      if (!track || !Array.isArray(track.values) || track.values.length < 3) { continue; }
      tracks.set(String(joint), {
        order: String(track.order || "XYZ"),
        values: track.values,
        frames: Math.floor(track.values.length / 3),
      });
    }
    const root = Array.isArray(data.root_positions_mm) && data.root_positions_mm.length >= 3
      ? data.root_positions_mm : null;
    const clip = {
      name: String(data.name || "clip"),
      fps, frames, tracks, aliases, root,
      duration: num(data.duration_ms, (frames / fps) * 1000) / 1000,
      loop: !!data.loop,
      category: String(data.category || "action"),
      speed: data.speed === undefined || data.speed === null ? null : num(data.speed, null),
      posture: data.posture ? String(data.posture) : null,
      expression: data.expression ? String(data.expression) : null,
      rootMotion: num(data.root_motion_m, 0),
      author: data.author && typeof data.author === "object" ? data.author : {},
      authorNote: String(data.author_note || ""),
      // the clip file carries only the joints whose frames differ from the manifest's canonical ones
      bind: data.bind_overrides && typeof data.bind_overrides === "object" ? data.bind_overrides
        : (data.bind && typeof data.bind === "object" ? data.bind : null),
    };
    if (!(clip.duration > 0)) { clip.duration = clip.frames / clip.fps; }
    return clip;
  }

  // ---------------------------------------------------------------- the rig
  function nameIndex(vrm) {
    const map = new Map();
    const walk = (node) => {
      if (node.name) {
        if (!map.has(node.name)) { map.set(node.name, node); }
        const key = String(node.name).toLowerCase().replace(/[^a-z0-9]/g, "");
        if (key && !map.has(key)) { map.set(key, node); }
      }
      for (const child of node.children) { walk(child); }
    };
    walk(vrm.scene || vrm);
    return map;
  }

  function resolve(name, aliases) {
    const rig = motion.rig;
    if (!rig) { return null; }
    const cached = rig.joints.get(name);
    if (cached !== undefined) { return cached; }
    const vrm = rig.vrm;
    let node = null;
    try {
      if (vrm.humanoid.getRawBoneNode) { node = vrm.humanoid.getRawBoneNode(name); }
      if (!node && vrm.humanoid.getNormalizedBoneNode) { node = vrm.humanoid.getNormalizedBoneNode(name); }
    } catch (e) { /* a bone the file does not carry is normal */ }
    if (!node) { node = rig.index.get(name) || null; }
    if (!node && vrm.scene) { node = vrm.scene.getObjectByName(name) || null; }
    for (const alias of aliases || []) {
      if (node) { break; }
      node = rig.index.get(alias) ||
        rig.index.get(String(alias).toLowerCase().replace(/[^a-z0-9]/g, "")) || null;
      if (!node && vrm.scene) { node = vrm.scene.getObjectByName(alias) || null; }
    }
    rig.joints.set(name, node || null);
    if (node) { rig.rest.set(name, node.quaternion.clone()); }
    return node || null;
  }

  // called whenever a VRM finishes loading: rebuild the lookup, capture rest, measure the body
  motion.attach = function attach() {
    const vrm = avatar && avatar.vrm ? avatar.vrm() : null;
    if (!vrm || !vrm.humanoid) {
      motion.rig = null;
      motion.enabled = motion.clips.length > 0 ? false : motion.enabled;
      motion.reason = "no VRM humanoid";
      resetLayers();
      return null;
    }
    motion.rig = {
      vrm,
      index: nameIndex(vrm),
      joints: new Map(),      // name -> node, or null when this rig has no such bone (memoised)
      rest: new Map(),
      hips: null,
      hipsRestY: 0,
      parentScale: 1,
      hipsToHead: 0,
      hipsToFloor: 0,
      armSpan: 0,
      armChain: 0,
      liveAxis: new Map(),      // which way each live bone points, in that bone's own rest frame
      boneLen: new Map(),       // and how long it is, to compare with the clip's bind block
      align: null,              // joint -> change of basis from the source frame, computed lazily
    };
    for (const name of CORE_JOINTS) { resolve(name, [name]); }
    const hips = resolve("hips", ["hips", "Hips", "Joint_Hips", "LowerBody"]);
    const head = resolve("head", ["head", "Head", "Neck_02"]);
    const feet = [resolve("leftFoot", ["leftFoot"]), resolve("rightFoot", ["rightFoot"])].filter(Boolean);
    if (hips) {
      motion.rig.hips = hips;
      motion.rig.hipsRestY = hips.position.y;
      motion.rig.parentScale = worldScale(hips.parent || hips);
    }
    motion.rig.hipsToHead = hips && head
      ? hips.getWorldPosition(new THREE.Vector3()).distanceTo(head.getWorldPosition(new THREE.Vector3())) : 0;
    motion.rig.hipsToFloor = hips && feet.length
      ? Math.abs(hips.getWorldPosition(new THREE.Vector3()).y
          - Math.min(...feet.map((f) => f.getWorldPosition(new THREE.Vector3()).y))) : 0;
    motion.rig.armSpan = measure("leftUpperArm", "rightUpperArm");
    // the pack's arm_length_m is a chain length (upper arm + lower arm + hand), so measure the same
    // thing here rather than comparing it to a shoulder-to-shoulder distance
    motion.rig.armChain = measure("leftUpperArm", "leftLowerArm") + measure("leftLowerArm", "leftHand");
    measureBasis();
    const resolved = [...motion.rig.joints.values()].filter(Boolean).length;
    motion.enabled = true;
    motion.reason = `${resolved} core joints resolved`;
    // measurements, not guesses: this is what the stride fit is based on, and what tells us when a
    // rig's rest pose differs from the one the pack was authored against. The author block measures
    // the source skeleton the clips were baked from, not the models on this machine.
    const src = AUTHOR;
    const r3 = (v) => (Number.isFinite(v) ? v.toFixed(3) : "0");
    note(`motion: rig attached, ${resolved} core joint(s); hips->head ${r3(motion.rig.hipsToHead)} m ` +
         `(source ${src.head}, fit ${(motion.rig.hipsToHead / src.head).toFixed(3)}), ` +
         `hips->floor ${r3(motion.rig.hipsToFloor)} m (source ${src.floor} / hip height ${src.hipHeight}, ` +
         `fit ${(motion.rig.hipsToFloor / src.floor).toFixed(3)}), ` +
         `arm chain ${r3(motion.rig.armChain)} m (source ${src.armLength}, ` +
         `fit ${(motion.rig.armChain / src.armLength).toFixed(3)}); ${READ_MODE}; ${basisText()}; ${motion.axisReport()}`, "view");
    logged.clear();
    motion.unresolved = [];
    pickDefaultBlend();
    if (MOTION_PARAMS.get("blend") !== null) { motion.setBlend(Number(MOTION_PARAMS.get("blend"))); }
    if (hooks.onWeight) { hooks.onWeight(motion.weight); }
    if (MOTION_PARAMS.get("debug") === "1") {
      document.title = `${motion.body ? motion.body.name : "rig"} blend ${motion.weight.toFixed(2)} ` +
        `[${ABSOLUTE ? "absolute" : BIND_ON ? "bind-basis" : "delta"} ${AXIS_MAP.join("")}] ${motion.axisReport()}`;
    }
    startIdle();
    return motion.rig;
  };

  motion.detach = function detach() {
    motion.rig = null;
    resetLayers();
  };

  function measure(a, b) {
    const na = resolve(a, [a]);
    const nb = resolve(b, [b]);
    if (!na || !nb) { return 0; }
    return na.getWorldPosition(new THREE.Vector3()).distanceTo(nb.getWorldPosition(new THREE.Vector3()));
  }

  function worldScale(node) {
    node.updateWorldMatrix(true, false);
    const o = new THREE.Vector3(0, 0, 0).applyMatrix4(node.matrixWorld);
    const v = new THREE.Vector3(1, 1, 1).applyMatrix4(node.matrixWorld);
    const s = v.distanceTo(o);
    return s > 1e-5 ? s : 1;
  }

  // The pack's author block describes the skeleton the clips were baked from, not the models on
  // this machine -- the converter says so in author_note. These are only ever fit factors.
  const AUTHOR = { head: 0.544, floor: 1.123, armLength: 0.717, hipHeight: 1.052 };

  // Which bone a bone points at: the next link in the chain. Where a chain ends (a hand's children
  // are fingers, a head's are eyes) the clip's bind block says so and the direction comes from the
  // parent pointing at it instead.
  const LIVE_CHILD = {
    hips: "spine", spine: "chest", chest: "neck", neck: "head",
    leftShoulder: "leftUpperArm", rightShoulder: "rightUpperArm",
    leftUpperArm: "leftLowerArm", rightUpperArm: "rightLowerArm",
    leftLowerArm: "leftHand", rightLowerArm: "rightHand",
    leftHand: "leftIndexProximal", rightHand: "rightIndexProximal",
    leftUpperLeg: "leftLowerLeg", rightUpperLeg: "rightLowerLeg",
    leftLowerLeg: "leftFoot", rightLowerLeg: "rightFoot",
    leftFoot: "leftToes", rightFoot: "rightToes",
  };

  // The frames the clip numbers were written in, hoisted into the manifest as `bind` with a
  // per-joint `axis` (the bone's own direction) and `second` (a non-collinear branch that resolves
  // the roll about it, named in `second_toward`). A clip whose source really is built on different
  // bones carries `bind_overrides` for just those joints, so the effective frames depend on the clip.
  let PACK_BIND = null;             // parsed canonical bind, from the manifest
  const EMPTY_BIND = new Map();

  function parseBind(raw) {
    const out = new Map();
    for (const [joint, entry] of Object.entries(raw || {})) {
      if (!entry || !Array.isArray(entry.axis)) { continue; }
      const axis = new THREE.Vector3(entry.axis[0], entry.axis[1], entry.axis[2]);
      if (axis.lengthSq() < 1e-6) { continue; }
      const second = Array.isArray(entry.second)
        ? new THREE.Vector3(entry.second[0], entry.second[1], entry.second[2]) : null;
      out.set(joint, {
        axis: axis.normalize(),
        toward: entry.toward ? String(entry.toward) : "",
        from: String(entry.from || "child"),
        second: second && second.lengthSq() > 1e-6 ? second.normalize() : null,
        secondToward: entry.second_toward ? String(entry.second_toward) : "",
        secondFrom: String(entry.second_from || ""),
        lengthMm: num(entry.length_mm, 0),
      });
    }
    return out;
  }

  // the frames in force for one clip: the manifest's canonical bind, with that clip's overrides on top
  function bindFor(clip) {
    const base = PACK_BIND || EMPTY_BIND;
    if (!clip || !clip.bind) { return base; }
    if (clip._bind) { return clip._bind; }
    const over = parseBind(clip.bind);
    if (!over.size) { clip._bind = base; return base; }
    const merged = new Map(base);
    for (const [joint, entry] of over) { merged.set(joint, entry); }
    clip._bind = merged;
    return merged;
  }

  function basisSource() {
    return PACK_BIND || EMPTY_BIND;
  }

  // Measure, per joint, which way the live bone points inside its own frame and how long it is, plus
  // the live direction of the very bone the pack names for the roll. Both are read off the rest pose,
  // before anything has written to a bone, and expressed with the parent factored out -- the clip's
  // axis is a vector in this joint's frame, not in the world.
  function measureBasis() {
    const rig = motion.rig;
    rig.liveAxis = new Map();
    rig.liveSecond = new Map();
    rig.boneLen = new Map();
    rig.align = null;
    const scale = rig.parentScale > 1e-6 ? rig.parentScale : 1;
    const bind = basisSource();
    const wanted = new Map();
    if (!bind.size) {
      for (const [joint, child] of Object.entries(LIVE_CHILD)) { wanted.set(joint, child); }
    } else {
      for (const [joint, entry] of bind) {
        if (entry.toward && entry.from !== "self_offset") { wanted.set(joint, entry.toward); }
        else { wanted.set(joint, ""); }
      }
    }
    for (const [joint, childName] of wanted) {
      const node = resolve(joint, [joint]);
      if (!node) { continue; }
      node.updateWorldMatrix(true, false);
      const here = node.getWorldPosition(new THREE.Vector3());
      const intoLocal = new THREE.Matrix4().copy(node.matrixWorld).invert();
      let dir = null;
      const child = childName ? resolve(childName, [childName]) : null;
      if (child) {
        child.updateWorldMatrix(true, false);
        dir = child.getWorldPosition(new THREE.Vector3()).sub(here);
      }
      if ((!dir || dir.lengthSq() < 1e-8) && node.parent) {
        // no usable child: the bone points where its parent pointed at it
        node.parent.updateWorldMatrix(true, false);
        dir = here.clone().sub(node.parent.getWorldPosition(new THREE.Vector3()));
      }
      if (!dir || dir.lengthSq() < 1e-8) { continue; }
      const mm = (dir.length() * 1000) / scale;
      rig.liveAxis.set(joint, dir.normalize().transformDirection(intoLocal).normalize());
      rig.boneLen.set(joint, mm);
      const entry = bind.get(joint);
      if (entry && entry.secondToward) {
        const other = resolve(entry.secondToward, [entry.secondToward]);
        if (other && other !== node) {
          other.updateWorldMatrix(true, false);
          const sd = other.getWorldPosition(new THREE.Vector3()).sub(here).transformDirection(intoLocal);
          const along = sd.dot(rig.liveAxis.get(joint));
          sd.addScaledVector(rig.liveAxis.get(joint), -along);      // only the part off the axis matters
          if (sd.lengthSq() > 1e-8) { rig.liveSecond.set(joint, sd.normalize()); }
        }
      }
    }
  }

  // The change of basis: a rotation built from two corresponding directions, so the swing axis AND
  // the roll about it both land where the animator had them. Where the pack has no second direction
  // (a thigh or an upper arm, whose only descendant is straight down the chain) the roll is not in
  // the data at all, so fall back to the shortest arc and say so rather than inventing a convention.
  function frameAlign(aSrc, bSrc, aLive, bLive) {
    const cSrc = new THREE.Vector3().crossVectors(aSrc, bSrc).normalize();
    const bSrc2 = new THREE.Vector3().crossVectors(cSrc, aSrc).normalize();
    const cLive = new THREE.Vector3().crossVectors(aLive, bLive).normalize();
    const bLive2 = new THREE.Vector3().crossVectors(cLive, aLive).normalize();
    if (cSrc.lengthSq() < 1e-6 || cLive.lengthSq() < 1e-6) { return null; }
    const src = new THREE.Matrix4().makeBasis(aSrc.clone(), bSrc2, cSrc).transpose();
    const live = new THREE.Matrix4().makeBasis(aLive.clone(), bLive2, cLive);
    return new THREE.Quaternion().setFromRotationMatrix(live.multiply(src));
  }

  function alignOf(joint, clip) {
    const rig = motion.rig;
    if (!rig.align) { rig.align = new Map(); }
    const key = clip && clip.name ? String(clip.name) : "";
    if (!rig.align.has(key)) { rig.align.set(key, new Map()); }
    const cache = rig.align.get(key);
    if (cache.has(joint)) { return cache.get(joint); }
    const entry = bindFor(clip).get(joint);
    const live = rig.liveAxis && rig.liveAxis.get(joint);
    let q = null;
    let mode = "none";
    if (entry && live) {
      const liveSecond = rig.liveSecond && rig.liveSecond.get(joint);
      if (entry.second && entry.secondFrom !== "degenerate" && liveSecond) {
        q = frameAlign(entry.axis, entry.second, live, liveSecond);
        mode = q ? (entry.secondFrom === "authored" ? "roll pinned by " + entry.secondToward : "roll pinned (projected)") : null;
      }
      if (!q) {
        q = new THREE.Quaternion().setFromUnitVectors(entry.axis, live);
        mode = "shortest arc only";
      }
    }
    cache.set(joint, q);
    if (!cache.modes) { cache.modes = new Map(); }
    cache.modes.set(joint, mode);
    return q;
  }

  function alignMode(joint, clip) {
    alignOf(joint, clip);
    const key = clip && clip.name ? String(clip.name) : "";
    const cache = motion.rig && motion.rig.align && motion.rig.align.get(key);
    return cache && cache.modes ? cache.modes.get(joint) : "none";
  }

  function basisText() {
    if (ABSOLUTE) { return "basis: ?abs=1 writing the value as the local rotation"; }
    if (!BIND_ON) { return "basis: ?bind=0 multiplying onto this rig's rest"; }
    const bind = basisSource();
    if (!bind.size) { return "basis: no bind block in the manifest, multiplying onto this rig's rest"; }
    let pinned = 0;
    let arcs = 0;
    const rig = motion.rig;
    for (const joint of (rig && rig.liveAxis ? rig.liveAxis.keys() : [])) {
      const entry = bind.get(joint);
      if (!entry) { continue; }
      if (entry.second && entry.secondFrom !== "degenerate" && rig.liveSecond.has(joint)) { pinned += 1; }
      else { arcs += 1; }
    }
    return `basis: ${bind.size} source frames from the manifest, carried onto ${pinned} joint(s) with ` +
      `the roll pinned by a named branch and ${arcs} by the swing axis alone (their twist is not in the data)`;
  }

  // default blend: full for the rigs the pack was made for, dialled back for a stock VRM
  function pickDefaultBlend() {
    if (motion.body && motion.body.tuned_for_motion) { motion.autoWeight = 1.0; }
    else if (motion.body) { motion.autoWeight = 0.6; }
    else { motion.autoWeight = 0.7; }
    motion.weight = motion.blendSetting > 0 ? motion.blendSetting : motion.autoWeight;
    if (hooks.onWeight) { hooks.onWeight(motion.weight); }
    return motion.weight;
  }

  function fitOf(clip) {
    const rig = motion.rig;
    if (!rig || !clip.author) { return { head: 1, floor: 1, arm: 1 }; }
    const head = num(clip.author.hips_to_head_m, 0);
    const floor = num(clip.author.hips_to_floor_m, 0) || num(clip.author.hip_height_m, 0);
    const arm = num(clip.author.arm_length_m, 0);
    return {
      head: head > 0 && rig.hipsToHead > 0 ? rig.hipsToHead / head : 1,
      floor: floor > 0 && rig.hipsToFloor > 0 ? rig.hipsToFloor / floor : 1,
      // arm_length_m is a chain length, so it is compared with the chain measured here
      arm: arm > 0 && rig.armChain > 0 ? rig.armChain / arm : 1,
    };
  }
  motion.fit = fitOf;

  // report the bones a clip wants that this rig does not have - once per clip, not per frame
  function reportJoints(clip) {
    if (logged.has(clip.name)) { return; }
    logged.add(clip.name);
    const missing = [];
    for (const joint of clip.tracks.keys()) {
      if (!resolve(joint, clip.aliases.get(joint) || [joint])) { missing.push(joint); }
    }
    motion.unresolved = [...new Set([...motion.unresolved, ...missing])];
    if (!missing.length) {
      note(`${clip.name}: every joint found (${clip.tracks.size})`, "view");
      return;
    }
    const bones = missing.filter((n) => !FINGER.test(n));
    const fingers = missing.filter(FINGER);
    note(`${clip.name}: ${bones.length ? `missing ${bones.slice(0, 8).join(", ")}; ` : ""}` +
         `${fingers.length} finger joint(s) not on this rig`, "warn");
  }

  // ---------------------------------------------------------------- layers
  function resetLayers() {
    for (const name of ORDER) {
      const layer = layers[name];
      Object.assign(layer, { clip: null, data: null, loading: false, time: 0, weight: 0, target: 0,
                             oneShot: false, clearWhenQuiet: false });
    }
    motion.playing = [];
  }

  function startLayer(name, clipName, opts = {}) {
    if (!motion.byName.has(String(clipName))) { return false; }
    const layer = layers[name];
    const fade = Math.max(MIN_FADE, num(opts.fade, name === "action" ? 0.18 : 0.25));
    layer.target = clamp(num(opts.weight, 1), 0, 1);
    layer.fade = fade;
    if (layer.clip === String(clipName)) {
      if (layer.data) { reportJoints(layer.data); }
      return true;
    }
    layer.clip = String(clipName);
    layer.data = null;
    layer.loading = true;
    layer.time = 0;
    layer.oneShot = !!opts.oneShot;
    layer.clearWhenQuiet = false;
    layer.startedAt = performance.now();
    loadClip(clipName).then((data) => {
      if (layer.clip !== String(clipName)) { return; }        // superseded while fetching
      layer.data = data;
      layer.loading = false;
      if (data.posture) { motion.posture = data.posture; }
      reportJoints(data);
    }).catch(() => {
      if (layer.clip === String(clipName)) {
        layer.clip = null; layer.data = null; layer.loading = false; layer.target = 0;
      }
    });
    return true;
  }

  function stopLayer(name, fade = 0.3) {
    const layer = layers[name];
    if (!layer.clip) { return false; }
    layer.target = 0;
    layer.fade = Math.max(MIN_FADE, fade);
    layer.clearWhenQuiet = true;
    return true;
  }

  function startIdle(name) {
    if (name) { motion.idle = String(name); }
    const posture = motion.posture && motion.postureClips.get(motion.posture);
    const clip = posture || motion.idle;
    if (!clip || !motion.byName.has(clip)) { return false; }
    return startLayer("base", clip, { weight: 1 });
  }
  motion.startIdle = startIdle;

  function pickLayer(meta) {
    if (meta.posture || meta.category === "idle") { return "base"; }
    if (meta.category === "move") { return "move"; }
    if (meta.category === "emotion") { return "emotion"; }
    return "action";
  }

  motion.play = function play(name, opts = {}) {
    const meta = motion.byName.get(String(name));
    if (!meta) { return false; }
    const layer = opts.layer ? String(opts.layer) : pickLayer(meta);
    if (!layers[layer]) { return false; }
    if (opts.restart) {
      layers[layer].clip = null;
      layers[layer].data = null;
      layers[layer].time = 0;
    }
    const ok = startLayer(layer, meta.name, {
      weight: opts.weight, fade: opts.fade, oneShot: !meta.loop,
    });
    if (ok && hooks.onPlay) { hooks.onPlay(meta, opts); }
    return ok;
  };

  motion.stop = function stop(name) {
    if (!name) {
      let any = false;
      for (const n of ["move", "emotion", "action"]) { any = stopLayer(n) || any; }
      return any;
    }
    let hit = false;
    for (const n of ORDER) { if (layers[n].clip === String(name)) { hit = stopLayer(n) || hit; } }
    return hit;
  };

  motion.playGesture = function playGesture(name, ms) {
    const clip = motion.gestureClips.get(String(name));
    if (!clip || !motion.byName.has(clip)) { return false; }
    return motion.play(clip, { weight: ms && ms < 1500 ? 0.7 : 1 });
  };

  // an expression has body language too: play it quietly, and never over a fresh action clip
  motion.playExpressionClip = function playExpressionClip(expression, weight = 0.35) {
    const clip = EMOTION_CLIPS[String(expression || "")];
    if (!clip || !motion.byName.has(clip)) { return false; }
    const action = layers.action;
    if (action.clip && performance.now() - action.startedAt < 1200) { return false; }
    return motion.play(clip, { weight, layer: "emotion" });
  };

  motion.setPosture = function setPosture(name) {
    const want = name ? String(name) : null;
    motion.posture = want && motion.postureClips.has(want) ? want : null;
    if (!motion.posture && want) { note(`no posture clip for "${want}"`, "warn"); }
    motion.startIdle();
    return motion.posture;
  };

  motion.setWeight = function setWeight(w) { motion.weight = clamp(num(w, motion.weight), 0, 1); return motion.weight; };

  // the config value: 0 is not "off", it is "let the player decide for this rig", which is what
  // makes a pack rig play at full strength and a stock VRM at a fraction of it
  motion.setBlend = function setBlend(v) {
    motion.blendSetting = clamp(num(v, 0), 0, 1);
    motion.weight = motion.blendSetting > 0 ? motion.blendSetting : motion.autoWeight;
    if (hooks.onWeight) { hooks.onWeight(motion.weight); }
    return motion.weight;
  };

  motion.setMaster = function setMaster(on) {
    motion.master = !!on;
    if (!motion.master) {
      for (const name of ORDER) { layers[name].target = 0; layers[name].clearWhenQuiet = true; }
      motion.playing = [];
    } else {
      startIdle();
    }
    return motion.master;
  };

  motion.setIdle = function setIdle(name) {
    const clip = String(name || "");
    motion.idle = clip;
    if (!clip) {
      layers.base.target = 0;
      layers.base.clearWhenQuiet = true;
      return false;
    }
    return startLayer("base", clip, { weight: 1 });
  };

  function setMoveForSpeed(speed) {
    if (!motion.moveClips.length) { return false; }
    if (speed < 0.25) {
      if (layers.move.clip) { stopLayer("move", 0.3); }
      return false;
    }
    let best = motion.moveClips[0];
    for (const candidate of motion.moveClips) {
      if (Math.abs(candidate.speed - speed) < Math.abs(best.speed - speed)) { best = candidate; }
    }
    if (layers.move.clip === best.name) { return true; }
    return startLayer("move", best.name, { weight: 1, fade: 0.25 });
  }
  motion.setMoveForSpeed = setMoveForSpeed;

  // ---------------------------------------------------------------- the frame
  const lastPos = new THREE.Vector3();
  let haveLast = false;

  const triple = [0, 0, 0];
  const euler = new THREE.Euler();
  const delta = new THREE.Quaternion();
  const blended = new THREE.Quaternion();

  function sampleDelta(clip, track, quat) {
    // time is seconds into the clip; map it onto this track's own frame count and lerp the
    // tenths-of-a-degree triples, which is smooth enough at 20 fps and allocates nothing
    const span = Math.max(1e-4, clip.duration);
    const t = clipFrames(clip);
    const p = clamp((t / span) * (track.frames - 1), 0, track.frames - 1);
    const i0 = Math.floor(p);
    const i1 = Math.min(track.frames - 1, i0 + 1);
    const u = p - i0;
    for (let c = 0; c < 3; c++) {
      const a = track.values[i0 * 3 + c];
      const b = track.values[i1 * 3 + c];
      triple[c] = (a + (b - a) * u) * TENTHS_PER_DEGREE;
    }
    euler.set(triple[AXIS_MAP[0]] * THREE.MathUtils.DEG2RAD,
              triple[AXIS_MAP[1]] * THREE.MathUtils.DEG2RAD,
              triple[AXIS_MAP[2]] * THREE.MathUtils.DEG2RAD,
              ORDER_OVERRIDE || track.order);
    quat.setFromEuler(euler);
    return quat;
  }

  function clipFrames(clip) {
    for (const name of ORDER) {
      const layer = layers[name];
      if (layer.data === clip) { return layer.time; }
    }
    return 0;
  }

  function decay(dt) {
    for (const name of ORDER) {
      const layer = layers[name];
      if (!layer.clip) { continue; }
      const rate = 1 / Math.max(MIN_FADE, layer.fade);
      if (layer.weight < layer.target) { layer.weight = Math.min(layer.target, layer.weight + rate * dt); }
      else if (layer.weight > layer.target) { layer.weight = Math.max(layer.target, layer.weight - rate * dt); }
      if (layer.oneShot && layer.data && layer.time >= layer.data.duration) {
        layer.target = 0;
        layer.clearWhenQuiet = true;
      }
      if (layer.clearWhenQuiet && layer.weight <= 0.001) {
        layer.clip = null; layer.data = null; layer.oneShot = false; layer.clearWhenQuiet = false;
      }
    }
    if (motion.master && !layers.base.clip) { startIdle(); }
  }

  function advance(dt) {
    for (const name of ORDER) {
      const layer = layers[name];
      if (!layer.data) { continue; }
      layer.time += dt;
      if (layer.data.loop) {
        if (layer.time > layer.data.duration) { layer.time %= layer.data.duration; }
      } else if (layer.time > layer.data.duration) {
        layer.time = layer.data.duration;
      }
    }
  }

  function applyLayers() {
    const rig = motion.rig;
    const active = ORDER.map((n) => layers[n]).filter((l) => l.data && l.weight > 0.001)
      .sort((a, b) => a.weight - b.weight);
    if (!active.length) { return; }
    const wanted = new Set();
    for (const layer of active) {
      for (const joint of layer.data.tracks.keys()) { wanted.add(joint); }
    }
    let rootDy = 0;
    let rootFit = 1;
    for (const joint of wanted) {
      const weight = JOINT_WEIGHT[joint] === undefined ? 1 : JOINT_WEIGHT[joint];
      if (weight <= 0) { continue; }
      const node = resolve(joint, active[0].data.aliases.get(joint) || [joint]);
      if (!node) { continue; }
      blended.identity();
      let any = false;
      let dominant = null;
      for (const layer of active) {
        const track = layer.data.tracks.get(joint);
        if (!track) { continue; }
        any = true;
        sampleDelta(layer.data, track, delta);
        blended.slerp(delta, clamp(layer.weight * motion.weight * weight, 0, 1));
        if (!dominant || layer.weight > dominant.weight) { dominant = layer; }
      }
      if (any) {
        // whose frames to carry from: the clip that dominates this joint right now, since a clip may
        // override the canonical frames for exactly the joints its source was built on
        const align = (BIND_ON && !ABSOLUTE) ? alignOf(joint, dominant ? dominant.data : null) : null;
        if (align) {
          // the clip's value is absolute in the frame it was baked in, so carry it into this bone's
          // own frame and set it outright: multiplying it onto the live rest would count the bind
          // twice, which is what left Aera's arms out at the sides
          SCRATCH_A.copy(align).multiply(blended).multiply(SCRATCH_B.copy(align).invert());
          node.quaternion.copy(SCRATCH_A);
        } else if (ABSOLUTE) {
          const rest = rig.rest.get(joint) || node.quaternion;
          node.quaternion.copy(rest).slerp(blended, clamp(motion.weight * weight, 0, 1));
        } else {
          node.quaternion.multiply(blended);
        }
      }
      if (joint === "hips" && rig.hips === node) {
        for (const layer of active) {
          if (!layer.data.root) { continue; }
          const frame = Math.round(clamp(layer.time / Math.max(1e-4, layer.data.duration), 0, 1)
            * (layer.data.frames - 1));
          const dy = num(layer.data.root[frame * 3 + 1], 0);
          rootDy += dy * layer.weight * motion.weight;
          rootFit = fitOf(layer.data).floor;
        }
        const want = rig.hipsRestY + ((rootDy / MM) * rootFit) / rig.parentScale;
        node.position.y = clamp(want, rig.hipsRestY * 0.12, rig.hipsRestY * 1.6);
      }
    }
    // a clip authored in place: only the crouch and lie offsets move the hips, never the stride
    if (rootDy === 0 && rig.hips) { rig.hips.position.y = rig.hipsRestY; }
  }

  motion.update = function update(dt, ctx = {}) {
    if (!motion.enabled || !motion.rig) { return false; }
    if (!motion.master) {
      decay(dt);                       // fade whatever was playing, then write nothing
      motion.playing = [];
      haveLast = false;
      return false;
    }
    if (motion.weight <= 0.001) {
      // nothing writes, so whatever the humanoid put on the bones stands: the old behaviour
      haveLast = false;
      decay(dt);
      motion.playing = [];
      return false;
    }
    if (avatar && avatar.world) {
      const here = avatar.world();
      if (haveLast) {
        const moved = here.distanceTo(lastPos) / Math.max(dt, 1e-3);
        const reported = ctx.speed !== undefined ? num(ctx.speed, 0) : 0;
        const speed = (ctx.walking || moved > 0.25) ? Math.max(moved, reported) : 0;
        motion.speed += (speed - motion.speed) * (1 - Math.exp(-9 * dt));
        setMoveForSpeed(motion.speed);
      }
      lastPos.copy(here);
      haveLast = true;
    }
    decay(dt);
    advance(dt);
    applyLayers();
    reportBones(dt);
    motion.playing = ORDER.filter((n) => layers[n].clip && layers[n].data && layers[n].weight > 0.02)
      .map((n) => `${layers[n].clip} ${layers[n].weight.toFixed(2)}`);
    return true;
  };

  // which way a bone points in its own local frame: the single number that says whether a clip's
  // channel for "swing the leg" can land on the right axis here. Measured, not assumed.
  function axisSignature(joint, continuation) {
    const node = resolve(joint, [joint]);
    if (!node || !node.children.length) { return "?"; }
    // follow the named limb bone, not just the first child: a skirt or a chest piece hanging off
    // the same parent would otherwise be measured instead of the limb
    const clean = (s) => String(s || "").toLowerCase().replace(/[^a-z0-9]/g, "");
    const tail = clean(continuation).replace(/^(left|right|l|r)/, "");
    let child = null;
    if (tail) {
      for (const c of node.children) {
        if (clean(c.name).endsWith(tail)) { child = c; break; }
      }
    }
    if (!child) { child = node.children[0]; }
    node.updateWorldMatrix(true, false);
    child.updateWorldMatrix(true, false);
    const dir = child.getWorldPosition(new THREE.Vector3())
      .sub(node.getWorldPosition(new THREE.Vector3())).normalize();
    const local = dir.clone().transformDirection(new THREE.Matrix4().copy(node.matrixWorld).invert());
    const comps = [local.x, local.y, local.z];
    let best = 0;
    for (let i = 1; i < 3; i++) { if (Math.abs(comps[i]) > Math.abs(comps[best])) { best = i; } }
    const names = ["x", "y", "z"];
    const sign = comps[best] < 0 ? "-" : "+";
    return `${sign}${names[best]} (${comps.map((v) => v.toFixed(2)).join(", ")}) toward ${child.name || "?"}`;
  }

  // the pack's numbers are absolute-in-the-source-bind rotations, so a foreign rig needs to match
  // that bind or the pose inherits the difference; ?debug=1 puts the comparison in the tab title
  motion.axisReport = function axisReport() {
    if (!motion.rig) { return "no rig"; }
    return `hips->floor ${motion.rig.hipsToFloor.toFixed(3)} m, upperArm ${axisSignature("leftUpperArm", "leftLowerArm")}, ` +
      `upperLeg ${axisSignature("leftUpperLeg", "leftLowerLeg")}, spine ${axisSignature("spine", "chest")}, ` +
      `bones live ${Math.round(motion.rig.boneLen.get("leftUpperArm") || 0)}/${Math.round(motion.rig.boneLen.get("leftLowerLeg") || 0)} mm ` +
      `vs source ${Math.round((basisSource().get("leftUpperArm") || {}).lengthMm || 0)}/${Math.round((basisSource().get("leftLowerLeg") || {}).lengthMm || 0)} mm`;
  };

  // ?bones=1 prints where the limbs actually ended up in the world, plus the frames the change of
  // basis was built from. That is the only way to tell an aligned swing from a mis-set twist.
  const IDENTITY_Q = new THREE.Quaternion();
  let boneTimer = 0;

  function fmtVec(v) {
    return v ? `[${v.x.toFixed(2)}, ${v.y.toFixed(2)}, ${v.z.toFixed(2)}]` : "-";
  }

  function reportBones(dt) {
    if (MOTION_PARAMS.get("bones") !== "1" || !motion.rig) { return; }
    const rig = motion.rig;
    boneTimer += dt;
    if (boneTimer < 2) { return; }
    boneTimer = 0;
    const bits = [];
    for (const joint of ["leftUpperArm", "leftLowerArm", "leftHand", "leftUpperLeg"]) {
      const node = rig.joints.get(joint);
      const child = rig.joints.get(LIVE_CHILD[joint]);
      if (!node || !child) { bits.push(`${joint} unmapped`); continue; }
      node.updateWorldMatrix(true, false);
      child.updateWorldMatrix(true, false);
      const dir = child.getWorldPosition(new THREE.Vector3())
        .sub(node.getWorldPosition(new THREE.Vector3())).normalize();
      const align = alignOf(joint, null);
      const entry = basisSource().get(joint) || {};
      const srcAxis = entry.axis || null;
      // which bone is being carried across and how firmly: named branch, projection, or the axis only
      const roll = alignMode(joint, null);
      // which bone am I actually writing: the skinned mesh only follows the raw one
      const vrm = avatar && avatar.vrm ? avatar.vrm() : null;
      let kind = "no vrm";
      if (vrm) {
        try {
          if (vrm.humanoid.getRawBoneNode(joint) === node) { kind = "raw"; }
          else if (vrm.humanoid.getNormalizedBoneNode(joint) === node) { kind = "NORMALIZED"; }
          else { kind = `tree:${node.name}`; }
        } catch (e) { kind = `?${e.message}`; }
      }
      // three.js r187 has no Quaternion.axis(); take it from the components
      let alignText = "none";
      if (align) {
        const ax = new THREE.Vector3(align.x, align.y, align.z);
        alignText = ax.lengthSq() < 1e-8
          ? `${(align.angleTo(IDENTITY_Q) * 57.3).toFixed(0)} deg (no axis)`
          : `${(align.angleTo(IDENTITY_Q) * 57.3).toFixed(0)} deg about ${fmtVec(ax.normalize())}`;
      }
      bits.push(`${joint}: world [${dir.x.toFixed(2)}, ${dir.y.toFixed(2)}, ${dir.z.toFixed(2)}] ` +
        `down ${(-dir.y).toFixed(2)} ${kind} ${node.name} | live ${fmtVec(rig.liveAxis.get(joint))} ` +
        `2nd ${fmtVec(rig.liveSecond.get(joint))} src ${fmtVec(srcAxis)} | ` +
        `roll ${roll}${entry.secondToward ? " via " + entry.secondToward : ""}, ` +
        `align ${alignText}`);
    }
    // ?armtest=1 forces a known rotation on the raw upper arm *after* the layers wrote, so the
    // probe can tell "the clip numbers are wrong" apart from "my writes do not survive the frame"
    if (MOTION_PARAMS.get("armtest") === "1") {
      const joint = "leftUpperArm";
      const node = rig.joints.get(joint);
      const child = rig.joints.get(LIVE_CHILD[joint]);
      if (node && child) {
        const rest = rig.rest.get(joint) || node.quaternion;
        const forced = new THREE.Quaternion().copy(rest).multiply(
          new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(0, 0, 1), 60 * Math.PI / 180));
        node.quaternion.copy(forced);
        node.updateWorldMatrix(true, false);
        child.updateWorldMatrix(true, false);
        const d2 = child.getWorldPosition(new THREE.Vector3())
          .sub(node.getWorldPosition(new THREE.Vector3())).normalize();
        bits.push(`ARMTEST 60deg about local z -> world [${d2.x.toFixed(2)}, ${d2.y.toFixed(2)}, ` +
          `${d2.z.toFixed(2)}] down ${(-d2.y).toFixed(2)}`);
      }
    }
    note(`bones (${motion.playing.join(", ") || "idle"}): ${bits.join(" ; ")}`, "view");
    if (MOTION_PARAMS.get("debug") === "1") {
      document.title = `${motion.playing.join(",") || "idle"} [${motion.clipSource || "manifest route"}]: ` +
        `${bits.join(" ; ")}`.slice(0, 1500);
    }
  }

  motion.state = function state() {
    const rig = motion.rig;
    return {
      enabled: motion.enabled,
      master: motion.master,
      blendSetting: Number(motion.blendSetting.toFixed(2)),
      reason: motion.reason,
      weight: Number(motion.weight.toFixed(2)),
      idle: motion.idle,
      posture: motion.posture,
      body: motion.body ? motion.body.name : null,
      playing: motion.playing,
      unresolved: motion.unresolved,
      speed: Number(motion.speed.toFixed(2)),
      joints: rig ? [...rig.joints.values()].filter(Boolean).length : 0,
      hipsToHead: rig ? Number(rig.hipsToHead.toFixed(3)) : 0,
      hipsToFloor: rig ? Number(rig.hipsToFloor.toFixed(3)) : 0,
      clips: motion.clips.length,
    };
  };

  motion.describe = function describe() {
    const s = motion.state();
    const blend = s.blendSetting > 0 ? `${s.blendSetting}` : `0 (automatic: ${s.weight})`;
    return `motion ${s.master ? (s.enabled ? "on" : "off") : "off by avatar_motion"} (${s.reason}), ` +
      `blend ${blend}, ${basisText()}, ` +
      `hips->head ${s.hipsToHead} m, clips [${s.playing.join(", ") || "none"}]`;
  };

  motion.setBody = function setBody(record) {
    motion.body = record || null;
    pickDefaultBlend();
    return motion.body;
  };

  motion.layers = () => ORDER.map((n) => ({ name: n, ...layers[n] }));

  return motion;
}
