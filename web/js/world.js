// world.js - the object registry and the manipulation layer.
//
// world_init hands us the eve.world/1 snapshot: every object[] entry is loaded from its
// glb_url and cloned with SkeletonUtils.clone so several props can share one source. A patch
// ({rev, ops}) then moves, rotates, scales, shows, hides, spawns, deletes, lifts, drops, places,
// lights, opens, closes, states, moves the avatar or the camera. Local transforms glide to the
// server values over about 120 ms and never snap unless the op says so.
//
// Select and drag: TransformControls in translate mode, clamped to the surface plane; the drag
// posts the resulting move op back through POST /api/world/patch with actor "user" and waits for
// the server to echo it, because the server is the authority.

import * as THREE from "three";
import { GLTFLoader } from "three/addons/loaders/GLTFLoader.js";
import { DRACOLoader } from "three/addons/loaders/DRACOLoader.js";
import { TransformControls } from "three/addons/controls/TransformControls.js";
// r187 exports the functions directly: SkeletonUtils.js gives { retarget, retargetClip, clone }
import { clone as skeletonClone } from "three/addons/utils/SkeletonUtils.js";

const DRACO_PATH = "/vendor/three/examples/jsm/libs/draco/gltf/";
const SMOOTH = 11;           // 1 / (rate) ~= 120 ms glide
const SNAP_DISTANCE = 1.5;   // metres: past this a move is a teleport, not a walk across the room
const SNAP_YAW = 1.75;       // radians, same idea for a turn

// GLTFLoader defaults to crossOrigin 'anonymous', which turns a same-origin image request into a
// CORS request: the browser then insists the response is CORS-usable even though a python client
// (which sends no Origin header) is happy with the same bytes. For same-origin assets dropping the
// attribute is correct and keeps the texture origin-clean for WebGL. ?cors=anonymous restores the
// old mode so the two can be compared against the live server.
const CROSS_ORIGIN = new URLSearchParams(location.search).get("cors") === "anonymous"
  ? "anonymous" : null;

function num(v, f) { const n = Number(v); return Number.isFinite(n) ? n : f; }
function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
function shortestAngle(from, to) {
  let d = (to - from) % (Math.PI * 2);
  if (d > Math.PI) { d -= Math.PI * 2; }
  if (d < -Math.PI) { d += Math.PI * 2; }
  return d;
}
function dampTo(cur, target, rate, dt) {
  cur.x += (target.x - cur.x) * (1 - Math.exp(-rate * dt));
  cur.y += (target.y - cur.y) * (1 - Math.exp(-rate * dt));
  cur.z += (target.z - cur.z) * (1 - Math.exp(-rate * dt));
}

export function createWorld({ engine, level, avatar, api, ui, hooks = {} }) {
  const world = {
    objects: new Map(),      // id -> record
    rev: 0,
    built: false,
    snapshot: null,
    selected: null,
    dragging: false,
    generation: 0,           // bumped by every world_init so stale loads are thrown away
    failedUrls: new Set(),   // URLs the LoadingManager could not fetch, for the probe
    seenUrls: new Set(),     // every URL this generation asked the server for
    crossOrigin: CROSS_ORIGIN === null ? "(unset)" : String(CROSS_ORIGIN),
    loading: false,          // true between "snapshot accepted" and "records exist"
  };
  const group = new THREE.Group();
  group.name = "objects";
  engine.root.add(group);

  const cache = new Map();   // glb_url -> Promise<THREE.Group>, cleared on every world_init
  const loaders = new Map(); // world generation -> GLTFLoader, so a rebuild cannot inherit a load
  const managers = new Map();

  let notes = new Map();
  let noteTimer = 0;
  function noteFailure(text) {
    notes.set(text, (notes.get(text) || 0) + 1);
    clearTimeout(noteTimer);
    // one line per distinct URL per batch, not one per prop
    noteTimer = setTimeout(() => {
      const lines = [...notes.entries()];
      notes = new Map();
      for (const [text, count] of lines) {
        const suffix = count > 1 ? ` (x${count} in this batch)` : "";
        console.warn(`[world] ${text}${suffix}`);
        if (hooks.onNote) { hooks.onNote(`${text}${suffix}`, "warn"); }
      }
    }, 350);
  }

  function managerFor(gen) {
    if (managers.has(gen)) { return managers.get(gen); }
    const manager = new THREE.LoadingManager();
    manager.onError = (url) => {
      world.failedUrls.add(String(url));
      noteFailure(`asset request failed: ${url}`);
    };
    manager.onProgress = (url) => { world.seenUrls.add(String(url)); };
    managers.set(gen, manager);
    return manager;
  }

  function loaderFor(gen) {
    if (loaders.has(gen)) { return loaders.get(gen); }
    const gl = new GLTFLoader(managerFor(gen));
    const draco = new DRACOLoader(managerFor(gen));
    draco.setDecoderPath(DRACO_PATH);
    gl.setDRACOLoader(draco);
    try { gl.setCrossOrigin(CROSS_ORIGIN); } catch (e) { /* loader without the setter keeps its default */ }
    loaders.set(gen, gl);
    return gl;
  }

  const canvas = engine.renderer.domElement;
  const helper = new TransformControls(engine.camera, canvas);
  helper.setMode("translate");
  helper.setSize(0.75);
  helper.showY = false;                       // props slide on their surface
  helper.addEventListener("dragging-changed", (ev) => {
    world.dragging = ev.value;
    engine.orbit.enabled = ev.value ? false : (engine.cameraMode() === "orbit" || engine.cameraMode() === "third");
    if (!ev.value) { commitDrag(); }
  });
  helper.addEventListener("objectChange", () => {
    const rec = world.objects.get(world.selected);
    if (!rec) { return; }
    rec.cur.copy(helper.object.position);
    rec.target.copy(helper.object.position);
    rec.data.pos = [rec.cur.x, rec.cur.y, rec.cur.z];
  });
  engine.root.add(helper.getHelper());
  const gizmo = helper.getHelper();     // r187: the drag widget is a separate Object3D, not a method
  gizmo.visible = false;

  // ---------------------------------------------------------------- loading props
  function placeholderMesh(rec) {
    const size = Array.isArray(rec.size) && rec.size.length === 3 ? rec.size : [0.1, 0.1, 0.1];
    const box = new THREE.BoxGeometry(Math.max(0.01, size[0]), Math.max(0.01, size[1]), Math.max(0.01, size[2]));
    const mat = new THREE.MeshStandardMaterial({
      color: new THREE.Color(rec.kind === "furniture" ? 0x535a6b : 0x7a6a55),
      roughness: 0.6,
      metalness: 0.05,
    });
    const mesh = new THREE.Mesh(box, mat);
    mesh.castShadow = true;
    mesh.receiveShadow = true;
    mesh.position.y = Math.max(0.005, size[1]) / 2;
    mesh.name = `ph:${rec.id}`;
    return mesh;
  }

  // A prop model whose atlas texture failed to arrive leaves the slot holding a Texture with no
  // image, which three complains about on every single frame. Drop those slots and fall back to a
  // matte colour so the object still reads as a solid thing instead of vanishing or spamming.
  function matteColorFor(rec) {
    const key = String(rec && rec.id || "x");
    let hash = 0;
    for (let i = 0; i < key.length; i++) { hash = (hash * 31 + key.charCodeAt(i)) % 360; }
    return new THREE.Color().setHSL(hash / 360, 0.18, 0.42);
  }

  function textureIsDead(tex) {
    if (!tex || !tex.isTexture) { return false; }
    const src = tex.source || tex;
    const data = src.data;
    if (!data) { return true; }
    if (data.width === 0 || data.height === 0) { return true; }
    if (typeof ImageBitmap !== "undefined" && data instanceof ImageBitmap) { return false; }
    if (data.width !== undefined && data.height !== undefined) { return false; }
    return false;
  }

  function hardenTextures(node, rec) {
    const slots = ["map", "normalMap", "metalnessMap", "roughnessMap", "emissiveMap", "aoMap",
                   "alphaMap", "lightMap", "specularMap", "sheenColorMap"];
    let broken = 0;
    node.traverse((o) => {
      if (!o.material) { return; }
      for (const m of [].concat(o.material)) {
        if (!m) { continue; }
        let hit = false;
        for (const slot of slots) {
          const tex = m[slot];
          if (!texIsThere(tex)) { continue; }
          if (textureIsDead(tex)) {
            m[slot] = null;
            try { tex.dispose(); } catch (e) { /* already gone */ }
            hit = true;
            broken += 1;
          }
        }
        if (hit) {
          m.userData.eveMatte = true;
          if (m.color && !m.userData.eveTinted) {
            m.color.copy(matteColorFor(rec));
            m.roughness = 0.92;
            if (m.metalness !== undefined) { m.metalness = 0.02; }
            m.userData.eveTinted = true;
          }
          m.needsUpdate = true;
        }
      }
    });
    return broken;
  }
  function texIsThere(tex) { return !!(tex && tex.isTexture); }

  function normalizeClone(source, rec) {
    const node = skeletonClone(source);
    hardenTextures(node, rec);
    const bbox = new THREE.Box3().setFromObject(node);
    const size = new THREE.Vector3();
    bbox.getSize(size);
    const want = Array.isArray(rec.size) && rec.size.length === 3
      ? new THREE.Vector3(Math.max(0.005, rec.size[0]), Math.max(0.005, rec.size[1]), Math.max(0.005, rec.size[2]))
      : null;
    if (want && size.lengthSq() > 1e-9) {
      const scale = Math.min(want.x / Math.max(1e-6, size.x), want.y / Math.max(1e-6, size.y), want.z / Math.max(1e-6, size.z));
      if (Number.isFinite(scale) && scale > 0) { node.scale.setScalar(clamp(scale, 0.001, 400)); }
    }
    node.updateMatrixWorld(true);
    const box2 = new THREE.Box3().setFromObject(node);
    // keep pos as the contact point: lift the model so its lowest point sits at local y = 0
    node.position.y -= box2.min.y;
    node.traverse((o) => {
      if (o.isMesh || o.isSkinnedMesh) { o.castShadow = true; o.receiveShadow = true; o.frustumCulled = false; }
    });
    return node;
  }

  // The prop GLBs reference their atlas with a host-relative URI ("/api/atlas/folk.png"). GLTFLoader
  // resolves URIs with a plain `path + url` concatenation, so loading with load(url) glued the model
  // directory in front and asked for "/api/media//api/atlas/folk.png", which 404s; python never
  // tripped on it because it fetched the absolute path straight. So: fetch the bytes ourselves,
  // parse with an empty base (host-relative URIs then survive untouched), and only if a texture
  // still came back dead retry once with the model's own directory as the base, which is what a
  // GLB with genuinely relative URIs needs.
  function absolute(url) {
    return url.startsWith("http") || url.startsWith("/") ? url : "/" + url;
  }

  function parseGlb(bytes, path, gen) {
    return new Promise((resolve, reject) => {
      loaderFor(gen).parse(bytes, path, (gltf) => resolve(gltf.scene), (err) => reject(err));
    });
  }

  function countDeadTextures(root) {
    let dead = 0;
    root.traverse((o) => {
      if (!o.material) { return; }
      for (const m of [].concat(o.material)) {
        // hardenProbe() tags every material that lost a texture to a dead image
        if (m && m.userData.eveMatte) { dead += 1; }
      }
    });
    return dead;
  }

  function loadSource(url) {
    if (cache.has(url)) { return cache.get(url); }
    const gen = world.generation;
    const abs = absolute(url);
    const base = urlBase(abs);
    const job = (async () => {
      const res = await fetch(abs, { cache: "no-store" });
      if (!res.ok) { throw new Error(`http ${res.status} for ${abs}`); }
      const bytes = await res.arrayBuffer();
      let scene = await parseGlb(bytes, "", gen);
      let dead = countDeadTextures(hardenProbe(scene));
      if (dead > 0 && base) {
        const second = await parseGlb(bytes, base, gen);
        const dead2 = countDeadTextures(hardenProbe(second));
        if (dead2 < dead) {
          try { engine.disposeObject(scene); } catch (e) { /* ignore */ }
          scene = second;
          dead = dead2;
        } else {
          try { engine.disposeObject(second); } catch (e) { /* ignore */ }
        }
      }
      return scene;
    })().catch((err) => {
      if (gen === world.generation) { cache.delete(url); }
      throw err;
    });
    cache.set(url, job);
    return job;
  }

  // a texture check that does not mutate: hardenTextures() runs later, on the clone
  function hardenProbe(root) {
    root.traverse((o) => {
      if (!o.material) { return; }
      for (const m of [].concat(o.material)) {
        if (!m) { continue; }
        for (const slot of ["map", "normalMap", "metalnessMap", "roughnessMap", "emissiveMap",
                            "aoMap", "alphaMap", "lightMap", "specularMap", "sheenColorMap"]) {
          if (m[slot] && textureIsDead(m[slot])) { m.userData.eveMatte = true; }
        }
      }
    });
    return root;
  }

  function urlBase(abs) {
    const clean = String(abs).split("?")[0].split("#")[0];
    const at = clean.lastIndexOf("/");
    return at <= 0 ? "" : clean.slice(0, at + 1);
  }

  function makeRecord(raw) {
    const rec = {
      id: String(raw.id),
      label: String(raw.label || raw.name || raw.variant || raw.id),
      kind: String(raw.kind || "prop"),
      asset: raw.asset || null,
      variant: raw.variant || null,
      seed: raw.seed ?? null,
      glb_url: raw.glb_url || null,
      size: Array.isArray(raw.size) ? raw.size.slice(0, 3) : [0.1, 0.1, 0.1],
      mass: raw.mass ?? null,
      rest_y: raw.rest_y ?? 0,
      on_surface: raw.on_surface || null,
      attached_to: raw.attached_to || null,
      state: Object.assign({}, raw.state || {}),
      hidden: !!raw.hidden,
      spawned: raw.spawned !== false,
      pos: Array.isArray(raw.pos) && raw.pos.length === 3 ? raw.pos.slice(0, 3) : [0, 0, 0],
      yaw: num(raw.yaw, 0),
      node: null,
      cur: new THREE.Vector3(),
      target: new THREE.Vector3(),
      curYaw: num(raw.yaw, 0),
      targetYaw: num(raw.yaw, 0),
      loaded: false,
    };
    const node = new THREE.Group();
    node.name = `obj:${rec.id}`;
    node.userData.eveId = rec.id;
    node.position.fromArray(rec.pos);
    node.rotation.y = rec.yaw;
    node.visible = !rec.hidden;
    rec.node = node;
    rec.data = rec;          // the server-side field view: rec.data.pos is rec.pos
    rec.cur.copy(node.position);
    rec.target.copy(node.position);
    group.add(node);
    world.objects.set(rec.id, rec);
    attachModel(rec, rec.glb_url);
    return rec;
  }

  function attachModel(rec, url) {
    if (!url) {
      rec.node.add(placeholderMesh(rec));
      rec.loaded = false;
      return;
    }
    const abs = url.startsWith("http") || url.startsWith("/") ? url : "/" + url;
    if (rec.node.userData.src === abs) { return; }
    rec.node.userData.src = abs;
    const gen = world.generation;      // a world_init while this is in flight throws the result away
    loadSource(abs).then((source) => {
      if (gen !== world.generation || !world.objects.has(rec.id)) {
        return;                      // the source stays cached for the new scene; this record is gone
      }
      for (const child of [...rec.node.children]) {
        rec.node.remove(child);
        engine.disposeObject(child);
      }
      rec.node.add(normalizeClone(source, rec));
      rec.loaded = true;
      if (rec.id === world.selected) { world.select(rec.id); }
    }).catch((err) => {
      if (gen !== world.generation) { return; }
      console.warn("[world] prop model failed", abs, err && err.message);
      if (rec.node.userData.__warned) { return; }
      rec.node.userData.__warned = true;
      rec.node.add(placeholderMesh(rec));
      if (ui) { ui.toast(`could not load ${abs}`, "warn", 4000); }
    });
  }

  function removeRecord(id) {
    const rec = world.objects.get(id);
    if (!rec) { return false; }
    if (world.selected === id) { world.select(null); }
    group.remove(rec.node);
    engine.disposeObject(rec.node);
    world.objects.delete(id);
    return true;
  }

  world.clearProps = function clearProps() {
    for (const id of [...world.objects.keys()]) {
      const rec = world.objects.get(id);
      if (rec.spawned) { removeRecord(id); }
    }
  };

  // ---------------------------------------------------------------- snapshot and patches
  function levelKeyOf(snapshot = {}) {
    const desc = snapshot.level || {};
    return [desc.asset || "", desc.variant || "", desc.seed ?? "", desc.glb_url || "", desc.json_url || ""].join("|");
  }

  // the same level, only positions/state moved: move the existing records instead of throwing away
  // every geometry and re-cloning it, which is what a reconnect does to a room full of props
  function reconcileInPlace(snapshot) {
    const wanted = new Set();
    for (const raw of snapshot.objects || []) {
      const id = String(raw.id);
      wanted.add(id);
      const rec = world.objects.get(id);
      if (!rec) {
        const fresh = makeRecord(Object.assign({}, raw, { spawned: true }));
        fresh.cur.copy(fresh.node.position);
        fresh.target.copy(fresh.node.position);
        continue;
      }
      rec.label = String(raw.label || raw.name || raw.variant || raw.id);
      rec.kind = String(raw.kind || "prop");
      rec.size = Array.isArray(raw.size) ? raw.size.slice(0, 3) : rec.size;
      if (Array.isArray(raw.pos) && raw.pos.length === 3) {
        placeTarget(rec, new THREE.Vector3().fromArray(raw.pos), true, { on_surface: raw.on_surface });
      }
      turnTarget(rec, num(raw.yaw, rec.targetYaw), true);
      applyEcho(rec, raw);
      const url = raw.glb_url || null;
      if (url !== rec.glb_url) {
        rec.glb_url = url;
        rec.node.userData.src = null;
        rec.loaded = false;
        attachModel(rec, url);
      }
    }
    for (const id of [...world.objects.keys()]) {
      if (!wanted.has(id)) { removeRecord(id); }
    }
  }

  world.init = function init(snapshot = {}) {
    const key = levelKeyOf(snapshot);
    const rebuilt = key !== world.levelKey;
    if (rebuilt) {
      world.generation += 1;
      // a rebuild regenerates the atlas, so nothing from the previous generation may be reused
      cache.clear();
      world.seenUrls = new Set();
      world.failedUrls = new Set();
    }
    world.levelKey = key;
    world.snapshot = snapshot;
    world.rev = num(snapshot.rev, world.rev);
    snapshotRev = world.rev;
    world.built = !!snapshot.built;
    if (!rebuilt && world.objects.size) {
      reconcileInPlace(snapshot);
    } else {
      for (const id of [...world.objects.keys()]) { removeRecord(id); }
      for (const raw of snapshot.objects || []) {
        const rec = makeRecord(Object.assign({}, raw, { spawned: true }));
        // a fresh record must not glide in from the origin: put it exactly where the server says
        rec.cur.copy(rec.node.position);
        rec.target.copy(rec.node.position);
        rec.curYaw = rec.targetYaw;
        rec.node.rotation.y = rec.targetYaw;
        if (isAttachedValue(raw.attached_to) && avatar && avatar.present) {
          const side = /left/i.test(String(raw.attached_to)) ? "left" : "right";
          if (avatar && avatar.present) { world.attachToHand(rec, side); }
        }
      }
    }
    if (hooks.applyAvatar && snapshot.avatar) { hooks.applyAvatar(snapshot.avatar, { snap: true }); }
    if (hooks.applyCamera && snapshot.camera) { hooks.applyCamera(snapshot.camera); }
    if (hooks.applyQuality && snapshot.quality) { hooks.applyQuality(snapshot.quality, { notify: false }); }
    world.replayPending();      // patches that arrived while the level and the props were loading
    refreshLists();
    return world;
  };

  function surfaceTopY(surfaceId) {
    const s = (level.surfaces || []).find((x) => x.id === surfaceId);
    return s ? s.top_y : 0;
  }

  // ---------------------------------------------------------------- reconciling with the server
  // The renderer is never authoritative. A snapshot may arrive at any moment and must win, and a
  // patch may arrive while a snapshot is still being prepared (the level glb and the prop glbs load
  // asynchronously) - those ops used to be dropped because their object id had no record yet, which
  // is what made a refreshed tab sit in the initial state and later moves look like nothing.
  let pendingOps = [];               // [{op, rev}] that had no object to act on, in arrival order
  let snapshotRev = -1;              // rev of the snapshot the current generation was built from

  world.shouldAdopt = function shouldAdopt(snapshot = {}) {
    const rev = Number(snapshot.rev);
    if (!Number.isFinite(rev)) { return true; }
    // the stream replays world_init from the ring buffer, so an older snapshot can land after we
    // have already reconciled to a newer one; that one must not put the furniture back
    return rev >= world.rev;
  };

  // a fresh stream means a fresh server, and a restarted server counts revs from scratch again
  world.forgetRev = function forgetRev() {
    world.rev = -1;
    snapshotRev = -1;
    pendingOps = [];
    world.loading = false;
  };

  function bufferOp(op, rev) {
    pendingOps.push({ op, rev: num(rev, world.rev) });
    if (pendingOps.length > 400) { pendingOps.splice(0, pendingOps.length - 400); }
  }

  // once the records exist, replay whatever arrived during the load; anything still without an
  // object stays queued, and anything older than the snapshot we just adopted is already reflected
  world.replayPending = function replayPending() {
    const queue = pendingOps;
    pendingOps = [];
    let applied = 0;
    for (const entry of queue) {
      if (entry.rev <= snapshotRev) { continue; }
      if (world.applyOp(entry.op, { echo: true })) { applied += 1; }
      else { bufferOp(entry.op, entry.rev); }
    }
    world.loading = false;
    if (applied && ui) {
      ui.activity(`replayed ${applied} patch op(s) that arrived while the world was loading`, "info");
    }
    return applied;
  };

  function isAttachedValue(value) {
    return value !== undefined && value !== null && String(value) !== "null" && String(value).length > 0;
  }

  // a move is a glide when it is a nudge across a table and a teleport when the server has moved
  // something across the room, onto another surface, or into her hand
  function placeTarget(rec, want, forceSnap, op = {}, opts = {}) {
    const surfaceChanged = op.on_surface !== undefined
      && String(op.on_surface || "") !== String(rec.on_surface || "");
    if (op.on_surface !== undefined) { rec.on_surface = op.on_surface || null; }
    const delta = rec.cur.distanceTo(want);
    const far = delta > SNAP_DISTANCE;
    rec.target.copy(want);
    rec.pos = [want.x, want.y, want.z];
    const snapped = !!(forceSnap || far || surfaceChanged);
    if (snapped) {
      rec.cur.copy(want);
      rec.node.position.copy(want);
    }
    if (opts.log && delta > 0.02 && ui && ui.activity) {
      ui.activity(`${rec.id} moved ${delta.toFixed(2)} m -> ${snapped ? "snap" : "glide"}` +
                  `${surfaceChanged ? ` (onto ${rec.on_surface || "the floor"})` : ""}`, "world");
    }
    return { snapped, far, surfaceChanged, delta };
  }

  function turnTarget(rec, yaw, forceSnap) {
    const turned = Math.abs(shortestAngle(rec.curYaw, yaw)) > SNAP_YAW;
    rec.targetYaw = yaw;
    rec.yaw = yaw;
    if (forceSnap || turned) {
      rec.curYaw = yaw;
      rec.node.rotation.y = yaw;
    }
  }

  // the server echoes the whole object state on every op, so apply all of it, not just the pos
  function applyEcho(rec, op) {
    if (op.yaw !== undefined && op.yaw !== null) {
      turnTarget(rec, num(op.yaw, rec.targetYaw), Math.abs(shortestAngle(rec.curYaw, num(op.yaw, rec.curYaw))) > SNAP_YAW);
    }
    if (op.hidden !== undefined && op.hidden !== null) {
      rec.hidden = !!op.hidden;
      rec.node.visible = !rec.hidden;
      if (rec.hidden && world.selected === rec.id) { world.select(null); }
    }
    if (op.state && typeof op.state === "object") {
      rec.state = Object.assign({}, rec.state, op.state);
      level.applyState(rec.id, rec.state);
    }
    if (isAttachedValue(op.attached_to)) {
      const side = /left/i.test(String(op.attached_to)) ? "left" : "right";
      if (!rec.attached) { world.attachToHand(rec, side); }
      rec.attached_to = String(op.attached_to);
    } else if (op.attached_to === null && rec.attached) {
      world.detachFromHand(rec);
      rec.attached_to = null;
    }
  }

  // apply one op. `echo` marks ops that came from the server (never posted back).
  world.applyOp = function applyOp(op = {}, { echo = true } = {}) {
    const kind = String(op.op || "").toLowerCase();
    const id = op.id !== undefined && op.id !== null ? String(op.id) : null;
    const rec = id ? world.objects.get(id) : null;
    switch (kind) {
      case "move": {
        if (!rec) { return false; }
        if (Array.isArray(op.pos) && op.pos.length === 3) {
          placeTarget(rec, new THREE.Vector3().fromArray(op.pos), !!(op.snap || op.instant), op, { log: true });
        } else if (op.to || op.surface || op.on_surface) {
          const surf = String(op.to || op.surface || op.on_surface);
          const top = surfaceTopY(surf);
          const holder = (level.surfaces || []).find((s) => s.id === surf);
          const rect = holder && Array.isArray(holder.rect) && holder.rect.length === 2 ? holder.rect : null;
          if (rect) {
            const [[rx0, rz0], [rx1, rz1]] = rect;
            placeTarget(rec, new THREE.Vector3((rx0 + rx1) / 2, top + 0.001, (rz0 + rz1) / 2), true, op, { log: true });
          } else {
            const want = rec.target.clone();
            want.y = top + 0.001;
            placeTarget(rec, want, true, op, { log: true });
          }
        }
        applyEcho(rec, op);
        return true;
      }
      case "rotate": {
        if (!rec) { return false; }
        const yaw = op.yaw !== undefined ? num(op.yaw, rec.targetYaw)
          : rec.targetYaw + num(op.yaw_delta, 0);
        turnTarget(rec, yaw, !!(op.snap || op.instant));
        if (Array.isArray(op.pos) && op.pos.length === 3) {
          placeTarget(rec, new THREE.Vector3().fromArray(op.pos), !!(op.snap || op.instant), op, { log: true });
        }
        applyEcho(rec, op);
        return true;
      }
      case "nudge": {
        if (!rec) { return false; }
        const dist = num(op.dist, 0.25);
        const dir = String(op.dir || "north").toLowerCase();
        const step = { north: [0, 0, -1], south: [0, 0, 1], east: [1, 0, 0], west: [-1, 0, 0],
                       up: [0, 1, 0], down: [0, -1, 0] }[dir] || [0, 0, -1];
        const want = rec.target.clone();
        want.x += step[0] * dist;
        want.y += step[1] * dist;
        want.z += step[2] * dist;
        placeTarget(rec, want, !!op.snap, {}, { log: true });   // a nudge glides, unless it crosses the room
        applyEcho(rec, op);
        return true;
      }
      case "scale": {
        if (!rec || !Array.isArray(op.size) || op.size.length !== 3) { return false; }
        rec.size = op.size.slice(0, 3);
        rec.data.size = rec.size;
        const model = rec.node.children[0];
        if (model && rec.loaded) {
          for (const child of [...rec.node.children]) { rec.node.remove(child); engine.disposeObject(child); }
          const url = rec.node.userData.src;
          if (url && cache.has(url)) {
            cache.get(url).then((src) => { if (world.objects.has(rec.id)) { rec.node.add(normalizeClone(src, rec)); } });
          } else {
            rec.node.add(placeholderMesh(rec));
            rec.loaded = false;
          }
        }
        return true;
      }
      case "spawn": {
        if (!op.object || !op.object.id) { return false; }
        const raw = Object.assign({}, op.object);
        if (world.objects.has(String(raw.id))) { removeRecord(String(raw.id)); }
        const rec2 = makeRecord(Object.assign(raw, { spawned: true }));
        if (raw.yaw === undefined) { rec2.yaw = 0; }
        return true;
      }
      case "delete":
        return removeRecord(id);
      case "show":
        if (!rec) { return false; }
        rec.hidden = false;
        rec.data.hidden = false;
        rec.node.visible = true;
        return true;
      case "hide":
        if (!rec) { return false; }
        rec.hidden = true;
        rec.data.hidden = true;
        rec.node.visible = false;
        if (world.selected === id) { world.select(null); }
        return true;
      case "state": {
        if (!rec) { return false; }
        rec.state = Object.assign({}, rec.state, op.state || {});
        rec.data.state = rec.state;
        level.applyState(id, rec.state);
        return true;
      }
      case "open":
      case "close": {
        const want = kind === "open";
        let done = false;
        if (rec) {
          rec.state = Object.assign({}, rec.state, { state: want ? "open" : "closed" });
          rec.data.state = rec.state;
          done = level.applyState(id, want ? { open: "open" } : { open: "closed" });
        }
        done = level.setOpen(id, want) || done;
        if (rec && !done) {
          // furniture with a named node but no door entry: rotate the node itself a little
          const node = level.findNode(id);
          if (node) { animNode(node, want); done = true; }
        }
        return done;
      }
      case "lift": {
        if (!rec) { return false; }
        const side = /left/i.test(String(op.attached_to || op.hand || "")) ? "left" : "right";
        world.attachToHand(rec, side);
        rec.attached_to = String(op.attached_to || "avatar_hand");
        if (Array.isArray(op.pos) && op.pos.length === 3) {
          rec.pos = op.pos.slice(0, 3);          // the server's record of where it was picked up
        }
        if (op.yaw !== undefined) { rec.yaw = num(op.yaw, rec.yaw); }
        return true;
      }
      case "drop": {
        if (!rec) { return false; }
        world.detachFromHand(rec);
        rec.attached_to = null;
        if (Array.isArray(op.pos) && op.pos.length === 3) {
          placeTarget(rec, new THREE.Vector3().fromArray(op.pos), true, op, { log: true });   // lands where it lands
        }
        applyEcho(rec, op);
        return true;
      }
      case "place": {
        if (!rec) { return false; }
        // the server sends the settled position along with the surface; use it. Only fall back to
        // the centre of the surface rect when it named a surface without a position.
        if (Array.isArray(op.pos) && op.pos.length === 3) {
          placeTarget(rec, new THREE.Vector3().fromArray(op.pos), true, op, { log: true });
        } else if (op.surface || op.on_surface || op.to) {
          return world.applyOp({ op: "move", id, to: String(op.surface || op.on_surface || op.to) }, { echo });
        } else {
          return false;
        }
        applyEcho(rec, op);
        return true;
      }
      case "light":
        return level.setLightState(id, op);
      case "clear":
        world.clearProps();
        return true;
      case "avatar":
      case "camera":
      case "expression":
      case "gesture":
      case "quality":
        return false;   // main.js routes these to the avatar, the camera or the renderer
      default:
        console.warn("[world] unknown op", kind);
        return false;
    }
  };

  const nodeAnims = [];
  function animNode(node, wantOpen) {
    const rest = node.userData.__restYaw !== undefined ? node.userData.__restYaw : node.rotation.y;
    node.userData.__restYaw = rest;
    nodeAnims.push({ node, from: node.rotation.y, to: rest + (wantOpen ? 1.1 : 0), at: performance.now(), ms: 420 });
  }

  // a patch from the server, with the rev the caller already knows
  world.applyPatch = function applyPatch(patch = {}) {
    const ops = Array.isArray(patch.ops) ? patch.ops : [];
    const rev = num(patch.rev, world.rev + 1);
    const stale = Number.isFinite(rev) && rev < world.rev;
    world.rev = Math.max(world.rev, rev);
    let buffered = 0;
    for (const op of ops) {
      const kind = String(op.op || "").toLowerCase();
      if (kind === "avatar" && hooks.applyAvatar) { hooks.applyAvatar(op, { snap: false }); continue; }
      if (kind === "camera" && hooks.applyCamera) { hooks.applyCamera(op); continue; }
      if ((kind === "expression" || kind === "gesture") && hooks.applyBody) { hooks.applyBody(op); continue; }
      if (kind === "quality") { continue; }
      const id = op.id !== undefined && op.id !== null ? String(op.id) : null;
      const missing = id && !world.objects.has(id);
      // a body we have not built yet (mid-load) must not swallow the move that names it
      if (!stale && (world.loading || (missing && kind !== "spawn" && kind !== "delete" && kind !== "clear"))) {
        bufferOp(op, rev);
        buffered += 1;
        continue;
      }
      if (!stale) { world.applyOp(op, { echo: true }); }
    }
    if (ui) { ui.setRev(world.rev); }
    if (buffered) {
      ui.activity(`${buffered} op(s) queued until their objects exist (rev ${rev})`, "info");
    }
    refreshLists();
    return ops.length;
  };

  // user intent goes to the server, which answers with the settled state
  world.post = async function post(ops, actor = "user") {
    if (!api) { return { ok: false, error: "no api" }; }
    const res = await api.patchWorld(ops, actor);
    if (!res.ok && ui) {
      ui.toast(`world patch failed: ${res.error || "server"}`, "error", 5000);
    } else if (res.ok && res.data) {
      // POST /api/world/patch replies {ops, world}: the echoed ops carry the settled object state,
      // so reconcile from them straight away instead of waiting for the broadcast to come back
      const snapshot = res.data.world && res.data.world.schema ? res.data.world : res.data;
      const rev = num(snapshot.rev, null);
      if (rev !== null && rev >= world.rev) {
        world.rev = rev;
        for (const op of (Array.isArray(res.data.ops) ? res.data.ops : [])) {
          world.applyOp(op, { echo: true });
        }
        if (ui) { ui.setRev(world.rev); }
        refreshLists();
      }
    }
    return res;
  };

  // ---------------------------------------------------------------- hands
  world.attachToHand = function attachToHand(rec, side = "right") {
    if (!rec) { return false; }
    rec.node.updateWorldMatrix(true, false);
    const before = rec.node.getWorldPosition(new THREE.Vector3()).clone();
    avatar.attach(rec.node, side);
    rec.attached = side;
    rec.node.updateWorldMatrix(true, false);
    const after = rec.node.getWorldPosition(new THREE.Vector3());
    const hand = avatar.handNode(side);
    if (hand && hooks.onNote) {
      hand.updateWorldMatrix(true, false);
      const h = hand.getWorldPosition(new THREE.Vector3());
      hooks.onNote(`${rec.id} now held in her ${side} hand: hand at [${h.toArray().map((n) => n.toFixed(2)).join(", ")}], ` +
                   `object moved [${before.toArray().map((n) => n.toFixed(2)).join(", ")}] -> ` +
                   `[${after.toArray().map((n) => n.toFixed(2)).join(", ")}]`, "info");
    }
    if (world.selected === rec.id) { world.select(rec.id); }
    return true;
  };
  world.detachFromHand = function detachFromHand(rec) {
    if (!rec || !rec.attached) { return false; }
    const where = rec.node.getWorldPosition(new THREE.Vector3()).clone();   // before re-parenting
    avatar.detach(rec.node, group);
    rec.node.position.copy(where);
    rec.node.scale.setScalar(1);          // the hand's scale compensation is gone with the parent
    rec.node.rotation.set(0, rec.curYaw, 0);
    rec.attached = null;
    rec.cur.copy(where);
    rec.target.copy(where);
    rec.pos = [where.x, where.y, where.z];
    if (world.selected === rec.id) { world.select(rec.id); }
    return true;
  };

  // ---------------------------------------------------------------- selection and dragging
  const raycast = new THREE.Raycaster();
  const ndc = new THREE.Vector2();

  world.pickAt = function pickAt(clientX, clientY) {
    const rect = canvas.getBoundingClientRect();
    ndc.set(((clientX - rect.left) / rect.width) * 2 - 1, -((clientY - rect.top) / rect.height) * 2 + 1);
    const targets = [];
    for (const rec of world.objects.values()) { if (rec.node.visible) { targets.push(rec.node); } }
    if (!targets.length) { return null; }
    raycast.setFromCamera(ndc, engine.camera);
    const hits = raycast.intersectObjects(targets, true);
    for (const hit of hits) {
      let node = hit.object;
      while (node && !node.userData.eveId) { node = node.parent; }
      if (node) { return node.userData.eveId; }
    }
    return null;
  };

  world.select = function select(id) {
    world.selected = id && world.objects.has(id) ? id : null;
    const rec = world.selected ? world.objects.get(world.selected) : null;
    if (rec) {
      helper.attach(rec.node);
      gizmo.visible = true;
    } else {
      helper.detach();
      gizmo.visible = false;
    }
    if (ui) {
      ui.setSelected(rec ? { id: rec.id, pos: [rec.cur.x, rec.cur.y, rec.cur.z] } : null);
      refreshLists();
    }
    return world.selected;
  };

  function commitDrag() {
    const rec = world.objects.get(world.selected);
    if (!rec) { return; }
    const pos = [round3(rec.node.position.x), round3(rec.node.position.y), round3(rec.node.position.z)];
    rec.data.pos = pos;
    rec.target.fromArray(pos);
    if (hooks.postMove) { hooks.postMove(rec.id, pos); }
    else { world.post([{ op: "move", id: rec.id, pos }]); }
    if (ui) { ui.activity(`moved ${rec.id} to ${pos.join(", ")}`, "world"); }
  }
  function round3(v) { return Math.round(v * 1000) / 1000; }

  world.action = function action(id, actionName, extra) {
    const rec = world.objects.get(id);
    if (!rec) { return false; }
    switch (actionName) {
      case "lift":
        world.applyOp({ op: "lift", id }, { echo: false });
        world.post([{ op: "lift", id }]);
        return true;
      case "drop":
        world.applyOp({ op: "drop", id }, { echo: false });
        world.post([{ op: "drop", id }]);
        return true;
      case "hide":
        world.applyOp({ op: "hide", id }, { echo: false });
        world.post([{ op: "hide", id }]);
        return true;
      case "show":
        world.applyOp({ op: "show", id }, { echo: false });
        world.post([{ op: "show", id }]);
        return true;
      case "delete":
        world.applyOp({ op: "delete", id }, { echo: false });
        world.post([{ op: "delete", id }]);
        return true;
      case "place":
        if (!extra) { return false; }
        world.applyOp({ op: "move", id, to: extra }, { echo: false });
        world.post([{ op: "place", id, surface: extra }]);
        return true;
      case "open":
        world.applyOp({ op: "open", id }, { echo: false });
        world.post([{ op: "open", id }]);
        return true;
      default:
        console.warn("[world] unknown action", actionName);
        return false;
    }
  };

  // ---------------------------------------------------------------- per frame
  let listAt = 0;
  let retryAt = 0;
  world.update = function update(dt) {
    for (const rec of world.objects.values()) {
      if (world.selected === rec.id && world.dragging) { continue; }
      if (rec.attached) { continue; }
      dampTo(rec.cur, rec.target, SMOOTH, dt);
      rec.node.position.copy(rec.cur);
      rec.curYaw += shortestAngle(rec.curYaw, rec.targetYaw) * (1 - Math.exp(-SMOOTH * dt));
      rec.node.rotation.y = rec.curYaw;
    }
    for (let i = nodeAnims.length - 1; i >= 0; i--) {
      const job = nodeAnims[i];
      const u = clamp((performance.now() - job.at) / job.ms, 0, 1);
      const eased = u < 0.5 ? 2 * u * u : 1 - Math.pow(-2 * u + 2, 2) / 2;
      job.node.rotation.y = job.from + (job.to - job.from) * eased;
      if (u >= 1) { nodeAnims.splice(i, 1); }
    }
    const now = performance.now();
    if (now - retryAt > 4000) {
      // a spawn can arrive before its glb is generated; retry the ones that are still placeholders
      retryAt = now;
      for (const rec of world.objects.values()) {
        if (!rec.loaded && rec.glb_url) {
          rec.node.userData.src = null;
          attachModel(rec, rec.glb_url);
        }
      }
    }
    if (now - listAt > 250) {
      listAt = now;
      if (world.objects.size) { refreshLists(); }
      const rec = world.selected ? world.objects.get(world.selected) : null;
      if (rec && ui && !world.dragging) {
        ui.setSelected({ id: rec.id, pos: [rec.cur.x, rec.cur.y, rec.cur.z] });
      }
    }
  };

  function refreshLists() {
    if (!ui) { return; }
    const list = [];
    const held = new THREE.Vector3();
    for (const rec of world.objects.values()) {
      let pos;
      if (rec.attached) {
        rec.node.getWorldPosition(held);          // show where it actually is, which is in her hand
        pos = [held.x, held.y, held.z];
      } else {
        pos = [rec.cur.x, rec.cur.y, rec.cur.z];
      }
      list.push({
        id: rec.id,
        label: rec.label,
        kind: rec.kind,
        hidden: rec.hidden,
        attached_to: rec.attached || rec.attached_to || null,
        on_surface: rec.on_surface || null,
        pos,
        yaw: rec.curYaw,
      });
    }
    list.sort((a, b) => a.id.localeCompare(b.id));
    ui.renderObjects(list, level.surfaces);
  }

  world.list = refreshLists;
  world.worldOf = (id) => {
    const rec = world.objects.get(String(id));
    return rec ? rec.node.getWorldPosition(new THREE.Vector3()) : null;
  };
  // head_look accepts "mug_1", "node:desk_top" and level node names alike
  world.resolveName = function resolveName(name) {
    const key = String(name || "");
    if (world.objects.has(key)) { return world.objects.get(key).node.getWorldPosition(new THREE.Vector3()); }
    if (key.startsWith("node:")) { return level.worldOf(key.slice(5)); }
    const fromLevel = level.worldOf(key);
    if (fromLevel) { return fromLevel; }
    return null;
  };

  // A load that "works from python but not from the page" is almost always the image element's
  // mode, not the server. Ask for the same URL three ways and report what each one sees; this is
  // the evidence the Network tab would give, printed into the activity feed.
  function probeImage(url, crossOrigin) {
    return new Promise((resolve) => {
      const img = new Image();
      const label = crossOrigin === undefined ? "no crossOrigin" : `crossOrigin=${crossOrigin}`;
      const timer = setTimeout(() => resolve(`timeout (${label})`), 9000);
      img.onload = () => {
        clearTimeout(timer);
        resolve(`ok ${img.naturalWidth}x${img.naturalHeight} (${label})`);
      };
      img.onerror = () => {
        clearTimeout(timer);
        resolve(`FAILED (${label})`);
      };
      if (crossOrigin !== undefined) { img.crossOrigin = crossOrigin; }
      img.src = url;
    });
  }

  world.probeTextures = async function probeTextures(urlsIn) {
    const loaded = [...world.objects.values()].filter((r) => r.loaded).length;
    const total = world.objects.size;
    const urls = (urlsIn && urlsIn.length ? urlsIn : [...world.failedUrls]).slice(0, 3);
    const lines = [`props: ${loaded}/${total} loaded their glb, crossOrigin ${world.crossOrigin}, ` +
                   `${world.seenUrls.size} url(s) requested, ${world.failedUrls.size} failed`];
    for (const url of urls) {
      const abs = url.startsWith("http") || url.startsWith("/") ? url : "/" + url;
      const plain = await probeImage(abs, undefined);
      const cors = await probeImage(abs, "anonymous");
      let viaFetch = "threw";
      try {
        const res = await fetch(`${abs}${abs.includes("?") ? "&" : "?"}probe=${Date.now()}`, { cache: "no-store" });
        const buf = await res.arrayBuffer();
        viaFetch = `fetch ${res.status} ${buf.byteLength} bytes type ${res.headers.get("content-type") || "?"}`;
      } catch (e) {
        viaFetch = `fetch threw ${e.name}`;
      }
      lines.push(`${url}: ${plain} | ${cors} | ${viaFetch}`);
    }
    if (!urls.length) { lines.push("no failed texture urls this generation"); }
    return lines;
  };

  world.dispose = function dispose() {
    helper.detach();
    for (const id of [...world.objects.keys()]) { removeRecord(id); }
  };

  return world;
}
