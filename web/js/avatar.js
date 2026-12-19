// avatar.js - the visible body.
//
// Loading: three-vrm 3.6.1 does NOT export VRMManager, so the local helper fromArrayBuffer()
// below is the 3.x path: GLTFLoader with a VRMLoaderPlugin registered, then loader.parse().
// VRM 0.x and 1.x both come back as gltf.userData.vrm; VRMUtils.rotateVRM0() fixes the 0.x
// facing so both speak the same +Z yaw convention the contract uses.
//
// Life: procedural blink (a random 2 to 5 s timer, about 120 ms closed), breathing (chest
// scale plus a spine sway), an idle weight shift, lookAt through vrm.lookAt.target, weighted
// expression cross-fades over hold_ms, a small non-blocking keyframed gesture player that
// blends back to idle, a walk cycle while the body travels, and the mouth driven by
// lipsync.js visemes. With no VRM present it draws a placeholder capsule body that still
// blinks, breathes and mouths words, so the world keeps running.

import * as THREE from "three";
import { GLTFLoader } from "three/addons/loaders/GLTFLoader.js";
import { DRACOLoader } from "three/addons/loaders/DRACOLoader.js";
import { VRMLoaderPlugin, VRMUtils } from "@pixiv/three-vrm";

const DRACO_PATH = "/vendor/three/examples/jsm/libs/draco/gltf/";

const EMOTIONS = ["happy", "angry", "sad", "relaxed", "surprised"];
const VISEMES = ["aa", "ih", "ou", "ee", "oh"];

// VRM1 humanoid bones used by the pose player. The VRM convention is Y along the bone,
// so a lateral raise is a Z rotation and a forward raise is an X rotation; the left side
// mirrors the sign. Rigs with an unusual roll axis will read slightly differently.
const GESTURES = {
  wave: {
    ms: 2200,
    keys: [
      { t: 0.00, pose: {} },
      { t: 0.16, pose: { rightUpperArm: [0, 0, -1.15], rightLowerArm: [0, 0, -0.35] } },
      { t: 0.30, pose: { rightUpperArm: [0, 0, -1.35], rightLowerArm: [0, 0.75, -0.30] } },
      { t: 0.45, pose: { rightUpperArm: [0, 0, -1.30], rightLowerArm: [0, -0.70, -0.30] } },
      { t: 0.60, pose: { rightUpperArm: [0, 0, -1.35], rightLowerArm: [0, 0.70, -0.30] } },
      { t: 0.75, pose: { rightUpperArm: [0, 0, -1.20], rightLowerArm: [0, -0.35, -0.30] } },
      { t: 1.00, pose: {} },
    ],
  },
  point: {
    ms: 1800,
    keys: [
      { t: 0.00, pose: {} },
      { t: 0.22, pose: { rightUpperArm: [-0.55, 0, -0.75], rightLowerArm: [0.15, 0.15, 0], neck: [0.08, 0.12, 0] } },
      { t: 0.72, pose: { rightUpperArm: [-0.60, 0, -0.80], rightLowerArm: [0.10, 0.10, 0], neck: [0.10, 0.16, 0] } },
      { t: 1.00, pose: {} },
    ],
  },
  nod: {
    ms: 1100,
    loopable: true,
    keys: [
      { t: 0.00, pose: {} },
      { t: 0.25, pose: { neck: [0.30, 0, 0], head: [0.26, 0, 0], spine: [0.05, 0, 0] } },
      { t: 0.55, pose: { neck: [-0.06, 0, 0], head: [-0.05, 0, 0] } },
      { t: 0.80, pose: { neck: [0.22, 0, 0], head: [0.20, 0, 0] } },
      { t: 1.00, pose: {} },
    ],
  },
  shake: {
    ms: 1200,
    keys: [
      { t: 0.00, pose: {} },
      { t: 0.20, pose: { neck: [0, 0.30, 0], head: [0, 0.26, 0] } },
      { t: 0.45, pose: { neck: [0, -0.30, 0], head: [0, -0.26, 0] } },
      { t: 0.70, pose: { neck: [0, 0.20, 0], head: [0, 0.18, 0] } },
      { t: 1.00, pose: {} },
    ],
  },
  shrug: {
    ms: 1600,
    keys: [
      { t: 0.00, pose: {} },
      { t: 0.25, pose: { leftUpperArm: [0, 0, 0.55], rightUpperArm: [0, 0, -0.55],
                         leftLowerArm: [0.5, 0, 0.2], rightLowerArm: [0.5, 0, -0.2],
                         chest: [-0.06, 0, 0] } },
      { t: 0.72, pose: { leftUpperArm: [0, 0, 0.58], rightUpperArm: [0, 0, -0.58],
                         leftLowerArm: [0.55, 0, 0.2], rightLowerArm: [0.55, 0, -0.2],
                         chest: [-0.07, 0, 0] } },
      { t: 1.00, pose: {} },
    ],
  },
  bow: {
    ms: 1800,
    keys: [
      { t: 0.00, pose: {} },
      { t: 0.35, pose: { spine: [0.42, 0, 0], chest: [0.24, 0, 0], neck: [-0.30, 0, 0],
                         head: [-0.22, 0, 0], hips: [0.10, 0, 0] } },
      { t: 0.62, pose: { spine: [0.45, 0, 0], chest: [0.26, 0, 0], neck: [-0.32, 0, 0], head: [-0.24, 0, 0] } },
      { t: 1.00, pose: {} },
    ],
  },
  think: {
    ms: 2600,
    keys: [
      { t: 0.00, pose: {} },
      { t: 0.30, pose: { rightUpperArm: [-0.9, 0, -0.30], rightLowerArm: [1.35, 0.35, 0],
                         neck: [0.10, -0.22, 0], head: [0.12, -0.28, 0.06], spine: [0.05, 0, 0] } },
      { t: 0.75, pose: { rightUpperArm: [-0.95, 0, -0.32], rightLowerArm: [1.40, 0.40, 0],
                         neck: [0.12, -0.26, 0], head: [0.14, -0.34, 0.08] } },
      { t: 1.00, pose: {} },
    ],
  },
  dance: {
    ms: 2600,
    loopable: true,
    keys: [
      { t: 0.00, pose: {} },
      { t: 0.15, pose: { hips: [0, 0.16, 0.06], leftUpperArm: [0, 0, 0.95], rightUpperArm: [0, 0, -0.95],
                         chest: [0, -0.18, 0], head: [0.10, 0.18, 0] } },
      { t: 0.40, pose: { hips: [0, -0.16, -0.06], leftUpperArm: [0.4, 0, 0.45], rightUpperArm: [0.4, 0, -1.35],
                         chest: [0, 0.20, 0], head: [0.06, -0.20, 0] } },
      { t: 0.65, pose: { hips: [0, 0.18, 0.05], leftUpperArm: [0.4, 0, 1.35], rightUpperArm: [0.4, 0, -0.45],
                         chest: [0, -0.20, 0], head: [0.06, 0.20, 0] } },
      { t: 0.85, pose: { hips: [0, -0.08, -0.03], leftUpperArm: [0, 0, 0.6], rightUpperArm: [0, 0, -0.6],
                         chest: [0, 0.10, 0] } },
      { t: 1.00, pose: {} },
    ],
  },
  idle: {
    ms: 900,
    keys: [
      { t: 0.00, pose: {} },
      { t: 0.5, pose: { leftUpperArm: [0, 0, 0.06], rightUpperArm: [0, 0, -0.06], spine: [0.02, 0, 0] } },
      { t: 1.00, pose: {} },
    ],
  },
};

const LEFT = ["leftShoulder", "leftUpperArm", "leftLowerArm", "leftHand",
              "leftUpperLeg", "leftLowerLeg", "leftFoot"];

function num(v, f) { const n = Number(v); return Number.isFinite(n) ? n : f; }
function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
function smoothTo(cur, target, rate, dt) { return cur + (target - cur) * (1 - Math.exp(-rate * dt)); }
function easeInOut(t) { return t < 0.5 ? 2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2; }

export function createAvatar({ engine, ui = null, quality = {}, dracoPath = DRACO_PATH } = {}) {
  const group = new THREE.Group();
  group.name = "avatar";
  engine.root.add(group);

  const avatar = {
    group,
    present: false,        // true when a real VRM is loaded
    kind: "placeholder",
    name: "",
    meta: null,
    spec: "unknown",       // "0" or "1" from vrm.meta.metaVersion
    loaded: false,
    error: null,
  };

  // ---- transform state, smoothed over about 120 ms unless an op says to snap
  const cur = { x: 0, y: 0, z: 0, yaw: 0, scale: 1 };
  const tgt = { x: 0, y: 0, z: 0, yaw: 0, scale: 1 };
  avatar.transform = cur;
  avatar.target = tgt;

  let vrm = null;
  let placeholder = null;
  let springs = null;             // the spring bone manager, kept aside while spring_bones is off
  let lookTarget = new THREE.Object3D();
  let lookSpec = "camera";
  let lookResolved = new THREE.Vector3(0, 1.4, 3);
  const rest = new Map();         // bone name -> rest quaternion
  const boneCache = new Map();
  let walk = { phase: 0, speed: 0, active: false };
  let blink = { next: 1.2, at: 0, closing: false, w: 0 };
  let breath = 0;
  let idlePhase = Math.random() * 6.283;
  let qualityState = Object.assign({ spring_bones: true, outline: true, anisotropy: 4 }, quality);
  let expressionState = {};       // name -> {cur, target, rate, until}
  let gesture = null;             // {name, def, t, ms, loop, blend}
  let hand = { right: null, left: null };
  let holder = new THREE.Object3D();
  holder.name = "eye-line";
  engine.root.add(holder);

  const loader = new GLTFLoader();
  const draco = new DRACOLoader();
  draco.setDecoderPath(dracoPath);
  loader.setDRACOLoader(draco);
  loader.register((parser) => new VRMLoaderPlugin(parser));

  // ---------------------------------------------------------------- bone helpers
  function bone(name) {
    if (boneCache.has(name)) { return boneCache.get(name); }
    let node = null;
    if (vrm && vrm.humanoid) {
      try { node = vrm.humanoid.getNormalizedBoneNode(name) || vrm.humanoid.getRawBoneNode(name); }
      catch (e) { node = null; }
    }
    boneCache.set(name, node);
    return node;
  }

  function restQ(name) {
    const node = bone(name);
    if (!node) { return null; }
    if (!rest.has(name)) { rest.set(name, node.quaternion.clone()); }
    return rest.get(name);
  }

  function mirrorOf(boneName) {
    return boneName.startsWith("left") ? boneName.replace(/^left/, "right") : boneName;
  }
  function sideSign(boneName) { return boneName.startsWith("left") ? 1 : -1; }

  // ---------------------------------------------------------------- placeholder body
  function buildPlaceholder() {
    const ph = new THREE.Group();
    ph.name = "placeholder-body";
    const skin = new THREE.MeshStandardMaterial({ color: 0x3a4256, roughness: 0.55, metalness: 0.05 });
    const cloth = new THREE.MeshStandardMaterial({ color: 0x232a3a, roughness: 0.7 });
    const glow = new THREE.MeshBasicMaterial({ color: 0x6fe3d0 });
    const dark = new THREE.MeshBasicMaterial({ color: 0x0d1018 });

    const body = new THREE.Mesh(new THREE.CapsuleGeometry(0.20, 0.62, 8, 20), cloth);
    body.position.set(0, 0.72, 0);
    body.castShadow = true;
    ph.add(body);

    const hips = new THREE.Mesh(new THREE.CapsuleGeometry(0.17, 0.34, 8, 18), cloth);
    hips.position.set(0, 0.44, 0);
    hips.scale.set(1.12, 1, 0.86);
    hips.castShadow = true;
    ph.add(hips);

    const legL = new THREE.Mesh(new THREE.CapsuleGeometry(0.075, 0.36, 6, 12), skin);
    legL.position.set(-0.10, 0.22, 0);
    legL.castShadow = true;
    ph.add(legL);
    const legR = legL.clone();
    legR.position.x = 0.10;
    ph.add(legR);
    ph.userData.legs = [legL, legR];

    const neck = new THREE.Mesh(new THREE.CylinderGeometry(0.055, 0.07, 0.10, 14), skin);
    neck.position.set(0, 1.13, 0);
    ph.add(neck);

    const head = new THREE.Mesh(new THREE.SphereGeometry(0.135, 28, 22), skin);
    head.position.set(0, 1.28, 0);
    head.castShadow = true;
    ph.add(head);
    ph.userData.head = head;

    const eyeL = new THREE.Mesh(new THREE.SphereGeometry(0.020, 14, 12), glow);
    eyeL.position.set(-0.05, 1.30, 0.118);
    ph.add(eyeL);
    const eyeR = eyeL.clone();
    eyeR.position.x = 0.05;
    ph.add(eyeR);
    ph.userData.eyes = [eyeL, eyeR];

    const brow = new THREE.Mesh(new THREE.BoxGeometry(0.11, 0.008, 0.01), dark);
    brow.position.set(0, 1.345, 0.122);
    ph.add(brow);

    const mouth = new THREE.Mesh(new THREE.SphereGeometry(0.03, 16, 12), dark);
    mouth.position.set(0, 1.235, 0.112);
    mouth.scale.set(1, 0.25, 0.5);
    ph.add(mouth);
    ph.userData.mouth = mouth;

    const armL = new THREE.Mesh(new THREE.CapsuleGeometry(0.055, 0.42, 6, 12), skin);
    armL.position.set(-0.27, 0.80, 0);
    armL.rotation.z = 0.14;
    armL.castShadow = true;
    ph.add(armL);
    const armR = armL.clone();
    armR.position.x = 0.27;
    armR.rotation.z = -0.14;
    ph.add(armR);
    ph.userData.arms = [armL, armR];

    const ring = new THREE.Mesh(new THREE.TorusGeometry(0.42, 0.006, 8, 44),
                                new THREE.MeshBasicMaterial({ color: 0x2a3550 }));
    ring.rotation.x = Math.PI / 2;
    ring.position.y = 0.012;
    ph.add(ring);

    return ph;
  }

  function setPlaceholder() {
    if (placeholder) {
      placeholder.visible = true;
      return;
    }
    placeholder = buildPlaceholder();
    group.add(placeholder);
  }

  function hidePlaceholder() {
    if (placeholder) { placeholder.visible = false; }
  }

  // ---------------------------------------------------------------- loading
  function disposeVrm() {
    if (vrm) {
      try {
        if (vrm.scene && vrm.scene.parent) { vrm.scene.parent.remove(vrm.scene); }
        engine.disposeObject(vrm.scene);
      } catch (e) { console.warn("[avatar] teardown", e); }
    }
    vrm = null;
    boneCache.clear();
    rest.clear();
    avatar.present = false;
    avatar.kind = "placeholder";
  }

  // the three-vrm 3.x equivalent of VRMManager.fromArrayBuffer
  function fromArrayBuffer(bytes) {
    return new Promise((resolve, reject) => {
      loader.parse(bytes, "", (gltf) => {
        const found = gltf && (gltf.userData?.vrm || gltf.userData?.vrmCore);
        if (!found) {
          reject(new Error("that file has no VRM humanoid (is it a .vrm?)"));
          return;
        }
        resolve(found);
      }, (err) => {
        const msg = err && err.message ? err.message : String(err);
        reject(new Error(`VRM parse failed: ${msg}`));
      });
    });
  }

  avatar.loadBytes = async function loadBytes(bytes, name = "avatar.vrm") {
    let next = null;
    try {
      next = await fromArrayBuffer(bytes);
    } catch (e) {
      avatar.error = e.message;
      if (ui) { ui.toast(e.message, "error", 7000); }
      ui && ui.setAvatar("failed", "bad");
      return false;
    }
    disposeVrm();
    vrm = next;
    avatar.name = name;
    avatar.error = null;
    try {
      VRMUtils.rotateVRM0(vrm);                 // VRM 0.x faces -Z in rest pose
      VRMUtils.removeUnnecessaryVertices(vrm.scene);
      vrm.scene.traverse((o) => {
        o.frustumCulled = false;
        if (o.isMesh || o.isSkinnedMesh) { o.castShadow = true; o.receiveShadow = true; }
      });
      group.add(vrm.scene);
      hidePlaceholder();
      // mark this body's materials so the quality.outline rim only ever touches the avatar
      vrm.scene.traverse((o) => {
        for (const m of [].concat(o.material || [])) { if (m) { m.userData.eveOutline = true; } }
      });
      vrm.lookAt && (vrm.lookAt.target = holder);
      springs = vrm.springBoneManager || null;
      applySprings(!!qualityState.spring_bones);
      applyOutlineToMaterials(!!qualityState.outline);
      applyAnisotropyToMaterials(qualityState.anisotropy);
      avatar.present = true;
      avatar.kind = "vrm";
      avatar.spec = (vrm.meta && vrm.meta.metaVersion) || "?";
      avatar.meta = {
        name: (vrm.meta && (vrm.meta.name || (vrm.meta.meta && vrm.meta.meta.name))) || name,
        author: (vrm.meta && (vrm.meta.author || (vrm.meta.meta && vrm.meta.meta.author))) || "",
        version: avatar.spec,
      };
      const expressions = vrm.expressionManager ? Object.keys(vrm.expressionManager.expressionMap || {}) : [];
      avatar.expressions = expressions;
      applyTransform(1);
      if (ui) {
        ui.toast(`avatar loaded: ${avatar.meta.name || name} (VRM ${avatar.spec})`, "hint", 5000);
        ui.setAvatar(`vrm ${avatar.spec}`, "ok");
      }
      return true;
    } catch (e) {
      console.error("[avatar] adopt failed", e);
      disposeVrm();
      setPlaceholder();
      avatar.error = e.message;
      if (ui) { ui.toast(`avatar loaded but could not be shown: ${e.message}`, "error", 7000); }
      return false;
    }
  };

  avatar.loadUrl = async function loadUrl(url, name) {
    try {
      const res = await fetch(url, { cache: "no-store" });
      if (!res.ok) { throw new Error(`http ${res.status} for ${url}`); }
      const bytes = await res.arrayBuffer();
      if (!bytes.byteLength) { throw new Error(`${url} is empty`); }
      return await avatar.loadBytes(bytes, name || url.split("/").pop());
    } catch (e) {
      avatar.error = e.message;
      console.warn("[avatar]", e.message);
      if (ui) { ui.toast(e.message, "error", 7000); }
      ui && ui.setAvatar("none", "warn");
      setPlaceholder();
      return false;
    }
  };

  avatar.clear = function clear() {
    disposeVrm();
    setPlaceholder();
    if (ui) { ui.setAvatar("capsule", "warn"); }
  };

  // ---------------------------------------------------------------- quality hooks
  function applySprings(on) {
    if (!vrm) { return; }
    if (on) { vrm.springBoneManager = springs; }
    else { vrm.springBoneManager = null; }
  }
  function applyOutlineToMaterials(on) {
    if (!vrm) { return; }
    engine.applyOutline(group, on);
  }
  function applyAnisotropyToMaterials(n) {
    if (!vrm) { return; }
    engine.applyAnisotropy(n);
  }
  avatar.applyQuality = function applyQuality(q) {
    qualityState = Object.assign({}, qualityState, q || {});
    applySprings(!!qualityState.spring_bones);
    applyOutlineToMaterials(!!qualityState.outline);
    applyAnisotropyToMaterials(qualityState.anisotropy);
  };

  // ---------------------------------------------------------------- transform and walking
  avatar.setTransform = function setTransform(patch = {}, snap = false) {
    if (patch.x !== undefined) { tgt.x = num(patch.x, tgt.x); }
    if (patch.y !== undefined) { tgt.y = num(patch.y, tgt.y); }
    if (patch.z !== undefined) { tgt.z = num(patch.z, tgt.z); }
    if (patch.yaw !== undefined) { tgt.yaw = num(patch.yaw, tgt.yaw); }
    if (patch.scale !== undefined) { tgt.scale = clamp(num(patch.scale, tgt.scale), 0.05, 8); }
    if (patch.look !== undefined) { avatar.setLook(patch.look); }
    // walking is a glide; a jump across the room is a teleport and should not be walked off
    if (!snap && Math.hypot(tgt.x - cur.x, tgt.z - cur.z) > 1.5) { snap = true; }
    if (snap) { applyTransform(1); walk.active = false; }
  };

  function shortestAngle(from, to) {
    let d = (to - from) % (Math.PI * 2);
    if (d > Math.PI) { d -= Math.PI * 2; }
    if (d < -Math.PI) { d += Math.PI * 2; }
    return d;
  }

  function applyTransform(k) {
    group.position.set(cur.x, cur.y, cur.z);
    group.rotation.y = cur.yaw;
    group.scale.setScalar(cur.scale);
    if (k === 1) { /* nothing extra, kept for clarity */ }
  }

  avatar.snapTo = function snapTo() {
    cur.x = tgt.x; cur.y = tgt.y; cur.z = tgt.z; cur.yaw = tgt.yaw; cur.scale = tgt.scale;
    applyTransform(1);
    walk.active = false;
  };

  // ---------------------------------------------------------------- look
  avatar.setLook = function setLook(target) {
    lookSpec = target;
  };
  avatar.lookTarget = () => lookSpec;

  // resolve "camera" | "user" | object id | [x,y,z] into a world point
  avatar.resolveLook = function resolveLook(resolver) {
    let point = null;
    if (Array.isArray(lookSpec) && lookSpec.length >= 3) {
      point = new THREE.Vector3(num(lookSpec[0], 0), num(lookSpec[1], 1.4), num(lookSpec[2], 0));
    } else if (lookSpec === "camera" || lookSpec === "user") {
      point = engine.camera.getWorldPosition(new THREE.Vector3());
    } else if (typeof lookSpec === "string" && typeof resolver === "function") {
      const found = resolver(lookSpec);
      if (found) { point = found.clone(); }
    }
    if (!point) { point = engine.camera.getWorldPosition(new THREE.Vector3()); }
    return point;
  };

  // ---------------------------------------------------------------- expressions
  function expressionNames(name) {
    const key = String(name || "").trim();
    if (!vrm || !vrm.expressionManager) { return []; }
    const map = vrm.expressionManager.expressionMap || {};
    if (map[key]) { return [key]; }
    const lower = key.toLowerCase();
    const alias = {
      neutral: ["neutral", "aa"],
      happy: ["happy"],
      angry: ["angry"],
      sad: ["sad"],
      relaxed: ["relaxed"],
      surprised: ["surprised"],
      blink: ["blink", "blinkLeft"],
    };
    const want = alias[lower] || [key];
    const found = [];
    for (const candidate of want) {
      for (const actual of Object.keys(map)) {
        if (actual.toLowerCase() === String(candidate).toLowerCase()) { found.push(actual); }
      }
    }
    return found;
  }

  avatar.setExpression = function setExpression(name, weight = 1, holdMs = 1200) {
    const w = clamp(num(weight, 1), 0, 1);
    const hold = clamp(num(holdMs, 1200), 0, 60000);
    if (!name) { return; }
    if (String(name).toLowerCase() === "neutral") {
      for (const e of EMOTIONS) { queueExpression(e, 0, hold); }
      queueExpression("neutral", w, hold);
      return;
    }
    if (vrm && vrm.expressionManager && !expressionNames(name).length && !VISEMES.includes(String(name))) {
      if (ui) { ui.toast(`this avatar has no "${name}" expression`, "warn", 4200); }
    }
    // a named emotion replaces the others, cross-fading over hold_ms
    for (const e of EMOTIONS) {
      if (e !== name) { queueExpression(e, 0, hold); }
    }
    queueExpression(name, w, hold);
    if (ui) { ui.activity(`expression ${name} ${w.toFixed(2)} for ${hold} ms`, "body"); }
  };

  function queueExpression(name, target, holdMs) {
    const names = expressionNames(name);
    if (!names.length) { return; }
    const rate = 1000 / Math.max(120, holdMs || 400);       // reach the target across hold_ms
    for (const n of names) {
      const prev = expressionState[n] || { cur: 0 };
      expressionState[n] = { cur: prev.cur, target, rate, hold: holdMs };
    }
  }

  function updateExpressions(dt) {
    if (!vrm || !vrm.expressionManager) { return; }
    for (const [name, st] of Object.entries(expressionState)) {
      st.cur = smoothTo(st.cur, st.target, st.rate, dt);
      if (Math.abs(st.cur - st.target) < 0.002) { st.cur = st.target; }
      vrm.expressionManager.setValue(name, st.cur);
    }
  }

  // ---------------------------------------------------------------- gestures
  avatar.playGesture = function playGesture(name, ms, loop = false) {
    const key = String(name || "").toLowerCase();
    const def = GESTURES[key];
    if (!def) {
      if (ui) { ui.toast(`unknown gesture "${name}"`, "warn", 4200); }
      return false;
    }
    const duration = clamp(num(ms, def.ms), 250, 30000);
    gesture = { name: key, def, t: 0, ms: duration, loop: !!loop, blend: 0, out: false };
    if (ui) { ui.activity(`gesture ${key} (${duration} ms${loop ? ", loop" : ""})`, "body"); }
    return true;
  };
  avatar.gesture = () => (gesture ? gesture.name : null);
  avatar.stopGesture = () => { if (gesture) { gesture.out = true; } };

  function samplePose(def, u) {
    const keys = def.keys;
    let a = keys[0];
    let b = keys[keys.length - 1];
    for (let i = 0; i < keys.length - 1; i++) {
      if (u >= keys[i].t && u <= keys[i + 1].t) { a = keys[i]; b = keys[i + 1]; break; }
    }
    const span = Math.max(1e-6, b.t - a.t);
    const k = easeInOut(clamp((u - a.t) / span, 0, 1));
    const pose = {};
    const merge = (src, scale) => {
      for (const [name, rot] of Object.entries(src || {})) {
        const target = pose[name] || [0, 0, 0];
        const sign = sideSign(name);
        for (let i = 0; i < 3; i++) { target[i] += (rot[i] || 0) * scale; }
        pose[name] = target;
      }
    };
    merge(a.pose, 1 - k);
    merge(b.pose, k);
    return pose;
  }

  const eulerTmp = new THREE.Euler();
  const quatTmp = new THREE.Quaternion();

  function applyPoseBone(name, rot, weight) {
    const node = bone(name);
    const base = restQ(name);
    if (!node || !base) { return; }
    eulerTmp.set(rot[0] * weight, rot[1] * weight, rot[2] * weight, "XYZ");
    quatTmp.setFromEuler(eulerTmp);
    node.quaternion.copy(base).multiply(quatTmp);
  }

  function updateGesture(dt) {
    if (!vrm) { return; }
    if (gesture) {
      gesture.t += dt;
      const u = clamp(gesture.t / (gesture.ms / 1000), 0, 1);
      const ramp = gesture.out ? 1 - clamp((gesture.t - gesture.ms / 1000) / 0.35, 0, 1)
                               : clamp(gesture.t / 0.22, 0, 1);
      gesture.blend = ramp;
      const pose = samplePose(gesture.def, gesture.loop ? (u % 1) : u);
      for (const [name, rot] of Object.entries(pose)) { applyPoseBone(name, rot, gesture.blend); }
      if (gesture.loop && u >= 1) { gesture.t = 0; }
      else if (!gesture.loop && u >= 1) { gesture.out = true; }
      if (gesture.out && gesture.blend <= 0.001) { gesture = null; }
    }
  }

  // ---------------------------------------------------------------- the life signs
  function updateLife(dt, visemes) {
    breath += dt;
    idlePhase += dt * 0.55;
    const breathValue = Math.sin(breath * 1.15) * 0.5 + Math.sin(breath * 0.43) * 0.5;

    // blink: a fresh random gap of 2 to 5 s, closed for about 120 ms
    if (!blink.closing) {
      blink.at += dt;
      if (blink.at >= blink.next) {
        blink.closing = true;
        blink.at = 0;
        blink.next = 2 + Math.random() * 3;
      }
    } else {
      blink.at += dt;
      const half = 0.06;
      if (blink.at < half) { blink.w = blink.at / half; }
      else if (blink.at < half * 2) { blink.w = 1 - (blink.at - half) / half; }
      else { blink.w = 0; blink.closing = false; blink.at = 0; }
    }

    if (!vrm) {
      if (placeholder) {
        const head = placeholder.userData.head;
        const mouth = placeholder.userData.mouth;
        const eyes = placeholder.userData.eyes;
        const body = group;
        body.position.y = cur.y + breathValue * 0.006;
        if (head) {
          head.position.y = 1.28 + breathValue * 0.004;
          head.rotation.z = Math.sin(idlePhase) * 0.05;
        }
        for (const eye of eyes) { eye.scale.y = Math.max(0.08, 1 - blink.w); }
        if (mouth) {
          const open = visemes ? 0.22 + visemes.open * 2.2 : 0.25;
          mouth.scale.set(1 + (visemes ? visemes.ee * 0.8 : 0), open, 0.5);
          mouth.position.y = 1.235 - (visemes ? visemes.aa * 0.012 : 0);
        }
        const legs = placeholder.userData.legs;
        if (walk.active) {
          const s = Math.sin(walk.phase) * 0.55;
          legs[0].rotation.x = s;
          legs[1].rotation.x = -s;
          legs[0].position.z = Math.sin(walk.phase) * 0.05;
          legs[1].position.z = -Math.sin(walk.phase) * 0.05;
        } else {
          legs[0].rotation.x = 0;
          legs[1].rotation.x = 0;
          legs[0].position.z = 0;
          legs[1].position.z = 0;
          const arms = placeholder.userData.arms;
          arms[0].rotation.z = 0.14 + Math.sin(idlePhase) * 0.02;
          arms[1].rotation.z = -0.14 - Math.sin(idlePhase) * 0.02;
        }
        const mouthWorld = new THREE.Vector3();
        if (mouth) { mouth.getWorldPosition(mouthWorld); }
      }
      return;
    }

    // ---- breathing and weight shift on the humanoid rig
    const chest = bone("chest");
    const spine = bone("spine");
    const hips = bone("hips");
    const head = bone("head");
    const neck = bone("neck");
    if (chest) {
      const s = 1 + breathValue * 0.012;
      chest.scale.set(s, 1 + breathValue * 0.006, s);
    }
    if (spine) {
      const base = restQ("spine");
      eulerTmp.set(0.012 + breathValue * 0.012, Math.sin(idlePhase * 0.7) * 0.03,
                   Math.sin(idlePhase * 0.45) * 0.018, "XYZ");
      quatTmp.setFromEuler(eulerTmp);
      spine.quaternion.copy(base).multiply(quatTmp);
    }
    if (hips) {
      const base = restQ("hips");
      const shift = Math.sin(idlePhase * 0.6) * 0.035;
      eulerTmp.set(walk.active ? 0.03 : 0, shift * 0.7, -shift, "XYZ");
      quatTmp.setFromEuler(eulerTmp);
      hips.quaternion.copy(base).multiply(quatTmp);
      hips.position.x = Math.sin(idlePhase * 0.6) * 0.012;
    }
    if (head && !gesture) {
      const base = restQ("head");
      eulerTmp.set(Math.sin(breath * 0.9) * 0.012, Math.sin(idlePhase * 0.8) * 0.03, 0, "XYZ");
      quatTmp.setFromEuler(eulerTmp);
      head.quaternion.copy(base).multiply(quatTmp);
    }

    // ---- walk cycle while the body travels: legs swing, arms counter-swing, slight lean
    if (walk.active) {
      const s = Math.sin(walk.phase);
      const c = Math.cos(walk.phase * 0.5) * 0.1;
      const legs = [["leftUpperLeg", s], ["rightUpperLeg", -s]];
      for (const [name, v] of legs) {
        const node = bone(name);
        const base = restQ(name);
        if (!node || !base) { continue; }
        eulerTmp.set(v * 0.55, 0, 0, "XYZ");
        quatTmp.setFromEuler(eulerTmp);
        node.quaternion.copy(base).multiply(quatTmp);
        const knee = bone(name.replace("UpperLeg", "LowerLeg"));
        const kbase = restQ(name.replace("UpperLeg", "LowerLeg"));
        if (knee && kbase) {
          eulerTmp.set(Math.max(0, -v) * 0.7, 0, 0, "XYZ");
          quatTmp.setFromEuler(eulerTmp);
          knee.quaternion.copy(kbase).multiply(quatTmp);
        }
      }
      const arms = [["leftUpperArm", -s], ["rightUpperArm", s]];
      for (const [name, v] of arms) {
        if (gesture && name === "rightUpperArm") { continue; }
        const node = bone(name);
        const base = restQ(name);
        if (!node || !base) { continue; }
        eulerTmp.set(v * 0.28, 0, 0, "XYZ");
        quatTmp.setFromEuler(eulerTmp);
        node.quaternion.copy(base).multiply(quatTmp);
      }
      if (spine) {
        const base = restQ("spine");
        eulerTmp.set(0.05 + c * 0.02, s * 0.06, 0, "XYZ");
        quatTmp.setFromEuler(eulerTmp);
        spine.quaternion.copy(base).multiply(quatTmp);
      }
    } else if (!gesture) {
      // let the rest pose breathe back: the pose player only writes bones it touches, so
      // anything else is restored here
      for (const name of ["leftUpperLeg", "rightUpperLeg", "leftLowerLeg", "rightLowerLeg",
                          "leftUpperArm", "rightUpperArm", "leftLowerArm", "rightLowerArm"]) {
        const node = bone(name);
        const base = restQ(name);
        if (node && base) { node.quaternion.slerp(base, 1 - Math.exp(-6 * dt)); }
      }
    }

    // ---- blink through the expression manager (falls back to the eye bones by VRM design)
    if (vrm.expressionManager) {
      for (const n of expressionNames("blink")) { vrm.expressionManager.setValue(n, blink.w); }
    }

    // ---- mouth
    if (vrm.expressionManager && visemes) {
      for (const v of VISEMES) { vrm.expressionManager.setValue(v, visemes[v] || 0); }
      // keep the jaw from drifting shut at rest: aa carries openness when other visemes are low
      const sum = VISEMES.reduce((a, v) => a + (visemes[v] || 0), 0);
      if (sum < 0.06) {
        for (const v of VISEMES) { vrm.expressionManager.setValue(v, 0); }
      }
    }
  }

  // ---------------------------------------------------------------- walking between points
  avatar.walkToward = function walkToward(x, z, yaw, { snap = false } = {}) {
    tgt.x = num(x, tgt.x);
    tgt.y = num(tgt.y, tgt.y);
    tgt.z = num(z, tgt.z);
    if (yaw !== undefined && yaw !== null) { tgt.yaw = num(yaw, tgt.yaw); }
    if (snap) { avatar.snapTo(); }
  };

  // ---------------------------------------------------------------- hands
  // the RAW hand is the one the skinned mesh follows. The normalized rig is for posing only, and it
  // does not move when a clip, a spring bone or a bone constraint animates the skeleton - so an
  // object parented to it hangs in the air where the rest pose used to be.
  avatar.handNode = (side = "right") => {
    const name = side === "left" ? "leftHand" : "rightHand";
    if (vrm && vrm.humanoid && vrm.humanoid.getRawBoneNode) {
      try {
        const raw = vrm.humanoid.getRawBoneNode(name);
        if (raw) { return raw; }
      } catch (e) { /* a rig without that bone falls through */ }
    }
    return bone(name);
  };

  avatar.attach = function attach(object3D, side = "right") {
    const node = avatar.handNode(side);
    if (!object3D) { return false; }
    if (!node) {
      // no rig (placeholder or a VRM without that bone): hold it in front of the chest instead
      hand[side] = object3D;
      holder.userData.holdFallback = object3D;
      return true;
    }
    node.updateWorldMatrix(true, false);
    const origin = new THREE.Vector3(0, 0, 0).applyMatrix4(node.matrixWorld);
    const unit = new THREE.Vector3(1, 1, 1).applyMatrix4(node.matrixWorld);
    const handScale = Math.max(1e-4, unit.distanceTo(origin) / Math.sqrt(3));
    node.add(object3D);
    // the server's pos for a held object is where it was picked up, which can be metres from her:
    // a held thing belongs in the palm, so park it at the wrist in the hand's own frame and undo the
    // rig scale so it keeps the size the level gave it
    object3D.position.set(0.01 / handScale, 0.02 / handScale, 0.03 / handScale);
    object3D.quaternion.identity();
    object3D.scale.setScalar(1 / handScale);
    hand[side] = object3D;
    return true;
  };

  avatar.detach = function detach(object3D, worldParent) {
    if (!object3D) { return false; }
    for (const side of ["right", "left"]) {
      if (hand[side] === object3D) { hand[side] = null; }
    }
    (worldParent || engine.root).add(object3D);
    return true;
  };

  avatar.held = () => [hand.right, hand.left].filter(Boolean);

  // ---------------------------------------------------------------- world positions
  const headWorld = new THREE.Vector3();
  avatar.headWorld = function headWorldPos() {
    if (vrm) {
      const head = bone("head") || bone("neck");
      if (head) { return head.getWorldPosition(headWorld); }
    }
    if (placeholder && placeholder.userData.head) {
      return placeholder.userData.head.getWorldPosition(headWorld);
    }
    return headWorld.set(cur.x, cur.y + 1.25, cur.z);
  };
  avatar.handWorld = function handWorld(side = "right") {
    const node = avatar.handNode(side);
    if (node) { return node.getWorldPosition(new THREE.Vector3()); }
    return new THREE.Vector3(cur.x + (side === "left" ? -0.25 : 0.25), cur.y + 0.8, cur.z);
  };
  avatar.mouthWorld = function mouthWorld() {
    if (vrm) {
      const head = bone("head");
      if (head) {
        const p = head.getWorldPosition(new THREE.Vector3());
        p.y -= 0.09;
        return p;
      }
    }
    return new THREE.Vector3(cur.x, cur.y + 1.24, cur.z);
  };
  avatar.world = () => new THREE.Vector3(cur.x, cur.y, cur.z);
  avatar.vrm = () => vrm;
  avatar.isPlaceholder = () => !vrm;

  // ---------------------------------------------------------------- per frame
  let lookSmooth = new THREE.Vector3(0, 1.4, 3);
  avatar.update = function update(dt, { visemes = null, lookResolver = null } = {}) {
    // position and yaw glide (about 120 ms), which is also what makes walk_to look like travel
    const rate = 9.5;
    const px = cur.x; const pz = cur.z;
    cur.x = smoothTo(cur.x, tgt.x, rate, dt);
    cur.y = smoothTo(cur.y, tgt.y, rate, dt);
    cur.z = smoothTo(cur.z, tgt.z, rate, dt);
    cur.yaw = smoothTo(cur.yaw, cur.yaw + shortestAngle(cur.yaw, tgt.yaw), 7, dt);
    cur.scale = smoothTo(cur.scale, tgt.scale, 6, dt);
    applyTransform();

    const moved = Math.hypot(cur.x - px, cur.z - pz);
    const speed = moved / Math.max(0.001, dt);
    walk.active = speed > 0.05;
    walk.speed = speed;
    if (walk.active) { walk.phase += dt * clamp(speed * 3.2, 4, 11); }

    // the eye line object that vrm.lookAt aims at
    const want = avatar.resolveLook(lookResolver);
    lookSmooth.lerp(want, 1 - Math.exp(-6 * dt));
    holder.position.copy(lookSmooth);
    holder.updateMatrixWorld(true);

    updateExpressions(dt);
    updateGesture(dt);
    updateLife(dt, visemes);

    if (vrm) {
      try { vrm.update(dt); } catch (e) {
        console.warn("[avatar] vrm.update failed", e);
        avatar.error = e.message;
        disposeVrm();
        setPlaceholder();
      }
    }
  };

  setPlaceholder();
  avatar.applyQuality(qualityState);
  if (ui) { ui.setAvatar("capsule", "warn"); }
  return avatar;
}
