// level.js - the room the body stands in.
//
// load() takes snapshot.level: {glb_url, json_url, navmesh_url, bounds, start, rooms}.
// The GLB is fetched through GLTFLoader with a DRACOLoader pointed at the vendored decoder
// (setDecoderPath('/vendor/three/examples/jsm/libs/draco/gltf/')), the procibattle.level/1 JSON
// (start, lights, markers, doors, parts, rooms, navmesh) is read for the node registry, lights
// and surfaces, and every named node is indexed so doors and lids can be moved by name.
// If the level asset cannot be fetched (no backend yet) a procedural room is built instead, so
// the world is never an empty void.

import * as THREE from "three";
import { GLTFLoader } from "three/addons/loaders/GLTFLoader.js";
import { DRACOLoader } from "three/addons/loaders/DRACOLoader.js";
import { OBJLoader } from "three/addons/loaders/OBJLoader.js";

const DRACO_PATH = "/vendor/three/examples/jsm/libs/draco/gltf/";

function num(v, f) { const n = Number(v); return Number.isFinite(n) ? n : f; }
function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

export function createLevel({ engine, ui = null, api = null, dracoPath = DRACO_PATH } = {}) {
  const group = new THREE.Group();
  group.name = "level";
  engine.root.add(group);

  const navmeshGroup = new THREE.Group();
  navmeshGroup.name = "navmesh";
  navmeshGroup.visible = false;
  engine.root.add(navmeshGroup);

  const level = {
    group,
    nodes: new Map(),         // lowercased node name -> Object3D
    doors: new Map(),         // id -> {node, kind, openAmount, target, axis, rest}
    lights: [],               // THREE.PointLight added for level.json lamps
    surfaces: [],             // [{id, label, top_y, rect}]
    bounds: null,
    start: [0, 0, 0],
    rooms: [],
    json: null,
    glbUrl: null,
    navmeshUrl: null,
    procedural: false,
    loaded: false,
    summary: {},
  };

  const loader = new GLTFLoader();
  const draco = new DRACOLoader();
  draco.setDecoderPath(dracoPath);
  loader.setDRACOLoader(draco);

  const animating = [];       // [{door, from, to, at, ms}]

  // ---------------------------------------------------------------- registry
  function indexNodes(root) {
    level.nodes.clear();
    root.traverse((o) => {
      if (!o.name) { return; }
      const key = String(o.name).toLowerCase();
      if (!level.nodes.has(key)) { level.nodes.set(key, o); }
      // Procibattle names look like "door_01" or "Door_01_0"; also index the stripped prefix
      const short = key.replace(/_?\d+$/, "");
      if (short && short !== key && !level.nodes.has(short)) { level.nodes.set(short, o); }
    });
  }

  function findNode(name) {
    if (!name) { return null; }
    const key = String(name).toLowerCase();
    if (level.nodes.has(key)) { return level.nodes.get(key); }
    const stripped = key.replace(/_?\d+$/, "");
    if (level.nodes.has(stripped)) { return level.nodes.get(stripped); }
    for (const [k, node] of level.nodes) {
      if (k.includes(key) || key.includes(k)) { return node; }
    }
    return null;
  }
  level.findNode = findNode;

  // ---------------------------------------------------------------- light rig from level.json
  function clearLights() {
    for (const l of level.lights) {
      group.remove(l);
      if (l.shadow && l.shadow.map) { try { l.shadow.map.dispose(); } catch (e) { /* gone */ } }
    }
    level.lights = [];
  }

  function addLevelLights(json, snapshotLights) {
    clearLights();
    const entries = [];
    const push = (raw) => {
      if (!raw) { return; }
      if (Array.isArray(raw)) { raw.forEach(push); return; }
      if (typeof raw === "object") {
        if (raw.pos || raw.position || raw.translation) { entries.push(raw); return; }
        for (const v of Object.values(raw)) { push(v); }
      }
    };
    push(json && json.lights);
    push(snapshotLights);
    const seen = new Set();
    for (const raw of entries) {
      const pos = raw.pos || raw.position || raw.translation || [0, 2, 0];
      if (!Array.isArray(pos) || pos.length < 3) { continue; }
      const id = String(raw.id || raw.name || `lamp_${level.lights.length}`);
      if (seen.has(id)) { continue; }
      seen.add(id);
      const color = new THREE.Color(raw.color || "#ffd9a0");
      const intensity = clamp(num(raw.intensity, 1.2), 0, 12);
      const light = new THREE.PointLight(color, intensity * 6, clamp(num(raw.range, raw.distance, 9), 1, 40), 1.6);
      light.position.fromArray(pos);
      light.name = `level-light:${id}`;
      light.userData.id = id;
      light.castShadow = !!engine.quality.shadows && level.lights.length < 2;
      if (light.castShadow) {
        light.shadow.mapSize.set(engine.quality.shadow_map, engine.quality.shadow_map);
        light.shadow.bias = -0.004;
        light.shadow.camera.near = 0.1;
        light.shadow.camera.far = 14;
      }
      light.visible = raw.on !== false;
      const bulb = new THREE.Mesh(
        new THREE.SphereGeometry(0.035, 12, 10),
        new THREE.MeshBasicMaterial({ color }),
      );
      bulb.position.copy(light.position);
      bulb.name = `bulb:${id}`;
      light.userData.bulb = bulb;
      group.add(light);
      group.add(bulb);
      level.lights.push(light);
    }
    return level.lights.length;
  }
  level.addLights = addLevelLights;

  level.setLightState = function setLightState(id, patch = {}) {
    const light = level.lights.find((l) => l.userData.id === id);
    if (!light) { return false; }
    if (patch.on !== undefined) { light.visible = !!patch.on; if (light.userData.bulb) { light.userData.bulb.visible = !!patch.on; } }
    if (patch.intensity !== undefined) { light.intensity = clamp(num(patch.intensity, 1), 0, 12) * 6; }
    if (patch.color !== undefined) {
      const c = new THREE.Color(patch.color);
      light.color = c;
      if (light.userData.bulb) { light.userData.bulb.material.color = c; }
    }
    if (Array.isArray(patch.pos) && patch.pos.length === 3) {
      light.position.fromArray(patch.pos);
      if (light.userData.bulb) { light.userData.bulb.position.fromArray(patch.pos); }
    }
    return true;
  };

  // ---------------------------------------------------------------- doors and lids
  function registerOpenables(json) {
    level.doors.clear();
    const raw = (json && (json.doors || json.openables)) || [];
    const list = Array.isArray(raw) ? raw : Object.values(raw);
    let i = 0;
    for (const entry of list) {
      const item = typeof entry === "string" ? { id: entry, name: entry } : (entry || {});
      const id = String(item.id || item.name || item.label || `door_${i}`);
      const nodeName = item.node || item.name || item.id || id;
      const node = findNode(nodeName) || findNode(String(nodeName).replace(/^node:/, ""));
      if (!node) { continue; }
      const kind = String(item.kind || item.type || (/lid|chest|drawer|box|crate/i.test(id) ? "lid" : "door"));
      const axis = item.axis ? String(item.axis).toLowerCase() : (kind === "lid" ? "x" : "y");
      const amount = num(item.open_angle, num(item.amount, kind === "lid" ? 0.9 : 1.1));
      level.doors.set(id.toLowerCase(), {
        id,
        node,
        kind,
        axis,
        amount,
        rest: node.rotation.clone(),
        restPos: node.position.clone(),
        current: 0,
        target: 0,
      });
      i += 1;
    }
    return level.doors.size;
  }

  level.isOpen = (id) => {
    const door = level.doors.get(String(id).toLowerCase());
    return door ? door.target > 0.5 : null;
  };

  level.setOpen = function setOpen(id, open, { snap = false } = {}) {
    const door = level.doors.get(String(id).toLowerCase());
    if (!door) { return false; }
    door.target = open ? 1 : 0;
    animating.push({ door, from: door.current, to: door.target, at: performance.now(), ms: snap ? 1 : 420 });
    return true;
  };

  // apply a per-object state blob, e.g. {"lid":"open"} or {"on":true}
  level.applyState = function applyState(id, state = {}) {
    let touched = false;
    for (const [key, value] of Object.entries(state)) {
      const isOpen = /open|raised|unlocked/i.test(String(value));
      const isClosed = /closed|shut|lowered/i.test(String(value));
      if (!isOpen && !isClosed) { continue; }
      if (level.setOpen(id, isOpen, { snap: false })) { touched = true; }
      // the state key can also name the part: {"crate_lid": "open"}
      for (const door of level.doors.values()) {
        if (String(key).toLowerCase().includes(door.id.toLowerCase())) {
          level.setOpen(door.id, isOpen);
          touched = true;
        }
      }
    }
    if (state.on !== undefined) { touched = level.setLightState(id, { on: !!state.on }) || touched; }
    return touched;
  };

  function updateOpenables(dt) {
    for (let i = animating.length - 1; i >= 0; i--) {
      const job = animating[i];
      const u = clamp((performance.now() - job.at) / job.ms, 0, 1);
      const eased = u < 0.5 ? 2 * u * u : 1 - Math.pow(-2 * u + 2, 2) / 2;
      job.door.current = job.from + (job.to - job.from) * eased;
      const door = job.door;
      const a = door.current * door.amount;
      if (door.kind === "lid") {
        door.node.position.copy(door.restPos);
        door.node.position.y += a * 0.18;
        door.node.rotation.copy(door.rest);
        door.node.rotation.x = door.rest.x - a;
      } else {
        door.node.rotation.copy(door.rest);
        const sign = door.axis === "-y" ? -1 : 1;
        if (door.axis === "z") { door.node.rotation.z = door.rest.z + a * sign; }
        else { door.node.rotation.y = door.rest.y + a * sign; }
      }
      if (u >= 1) { animating.splice(i, 1); }
    }
  }
  level.update = (dt) => updateOpenables(dt);

  // ---------------------------------------------------------------- surfaces
  function readSurfaces(json) {
    const out = [];
    const push = (raw) => {
      if (!raw) { return; }
      if (Array.isArray(raw)) { raw.forEach(push); return; }
      if (typeof raw !== "object") { return; }
      const id = raw.id || raw.name;
      if (!id) { return; }
      const top = raw.top_y ?? raw.topY ?? (Array.isArray(raw.rect) ? null : null);
      if (top === null || top === undefined) { return; }
      out.push({ id: String(id), label: String(raw.label || raw.name || id), top_y: num(top, 0.74),
                 rect: Array.isArray(raw.rect) ? raw.rect : null, holder_id: raw.holder_id || null });
    };
    push(json && (json.surfaces || json.parts));
    return out;
  }

  // ---------------------------------------------------------------- procedural fallback
  function box(w, h, d, color, { rough = 0.8, metal = 0.02 } = {}) {
    const mesh = new THREE.Mesh(
      new THREE.BoxGeometry(w, h, d),
      new THREE.MeshStandardMaterial({ color: new THREE.Color(color), roughness: rough, metalness: metal }),
    );
    mesh.castShadow = true;
    mesh.receiveShadow = true;
    return mesh;
  }

  function buildProcedural({ bounds, seed = 1, rooms = ["room"] }) {
    const room = new THREE.Group();
    room.name = "procedural-room";
    const [[x0, y0, z0], [x1, y1, z1]] = bounds && bounds.length === 2 && Array.isArray(bounds[0])
      ? bounds : [[-4, 0, -4], [4, 3, 4]];
    const w = x1 - x0;
    const d = z1 - z0;
    const h = Math.max(1.8, y1 - y0);
    const cx = (x0 + x1) / 2;
    const cz = (z0 + z1) / 2;

    const floorMat = new THREE.MeshStandardMaterial({ color: 0x2b2f3a, roughness: 0.92 });
    const floor = new THREE.Mesh(new THREE.PlaneGeometry(w, d), floorMat);
    floor.rotation.x = -Math.PI / 2;
    floor.position.set(cx, y0, cz);
    floor.receiveShadow = true;
    floor.name = "floor";
    room.add(floor);

    const wallMat = new THREE.MeshStandardMaterial({ color: 0x3a3f4d, roughness: 0.95, side: THREE.DoubleSide });
    const walls = [
      { size: [w, h, 0.12], pos: [cx, y0 + h / 2, z0 - 0.06], name: "wall_north" },
      { size: [w, h, 0.12], pos: [cx, y0 + h / 2, z1 + 0.06], name: "wall_south" },
      { size: [0.12, h, d], pos: [x0 - 0.06, y0 + h / 2, cz], name: "wall_west" },
      { size: [0.12, h, d], pos: [x1 + 0.06, y0 + h / 2, cz], name: "wall_east" },
    ];
    for (const spec of walls) {
      const mesh = new THREE.Mesh(new THREE.BoxGeometry(...spec.size), wallMat);
      mesh.position.fromArray(spec.pos);
      mesh.receiveShadow = true;
      mesh.castShadow = true;
      mesh.name = spec.name;
      room.add(mesh);
    }
    const ceiling = new THREE.Mesh(new THREE.PlaneGeometry(w, d),
                                   new THREE.MeshStandardMaterial({ color: 0x2f333d, roughness: 1 }));
    ceiling.rotation.x = Math.PI / 2;
    ceiling.position.set(cx, y0 + h, cz);
    ceiling.name = "ceiling";
    room.add(ceiling);

    // furniture, named the way the level JSON would name it
    const desk = box(1.6, 0.06, 0.7, 0x7a5a3a, { rough: 0.6 });
    desk.position.set(1.1, 0.74, -0.9);
    desk.name = "desk_top";
    room.add(desk);
    for (const [dx, dz] of [[-0.72, -0.28], [0.72, -0.28], [-0.72, 0.28], [0.72, 0.28]]) {
      const leg = box(0.06, 0.72, 0.06, 0x4a4f5c);
      leg.position.set(1.1 + dx, 0.36, -0.9 + dz);
      leg.name = `desk_leg_${dx}_${dz}`;
      room.add(leg);
    }
    const shelf = box(0.9, 1.6, 0.3, 0x55504a, { rough: 0.75 });
    shelf.position.set(-2.4, 0.8, -2.2);
    shelf.name = "shelf";
    room.add(shelf);
    const crate = box(0.6, 0.5, 0.6, 0x6b5433, { rough: 0.85 });
    crate.position.set(-1.6, 0.25, 1.8);
    crate.name = "crate";
    room.add(crate);
    const lid = box(0.62, 0.05, 0.62, 0x7d6540, { rough: 0.8 });
    lid.geometry.translate(0, 0.025, 0.31);   // hinge along the back edge
    lid.position.set(-1.6, 0.5, 1.5);
    lid.name = "crate_lid";
    room.add(lid);

    const door = box(0.9, 2.05, 0.09, 0x60452f, { rough: 0.65 });
    door.geometry.translate(0.45, 0, 0);      // hinge at the left edge
    door.position.set(-0.45, 1.02, z0 - 0.02);
    door.name = "door_front";
    room.add(door);
    const frame = box(1.0, 2.15, 0.06, 0x30343d);
    frame.position.set(0.05, 1.05, z0 - 0.06);
    frame.name = "door_front_frame";
    room.add(frame);

    const rug = new THREE.Mesh(new THREE.CircleGeometry(1.4, 40),
                               new THREE.MeshStandardMaterial({ color: 0x38445a, roughness: 1 }));
    rug.rotation.x = -Math.PI / 2;
    rug.position.set(cx, y0 + 0.012, cz + 0.6);
    rug.name = "rug";
    room.add(rug);

    const lampPos = [cx + 1.0, y0 + h - 0.35, cz - 0.6];
    const lampCord = box(0.02, 0.35, 0.02, 0x20242c);
    lampCord.position.set(lampPos[0], y0 + h - 0.175, lampPos[2]);
    room.add(lampCord);
    const shade = new THREE.Mesh(new THREE.ConeGeometry(0.18, 0.2, 20, 1, true),
                                 new THREE.MeshStandardMaterial({ color: 0xdcc7a0, roughness: 0.7, side: THREE.DoubleSide }));
    shade.position.fromArray(lampPos);
    shade.name = "lamp_1_shade";
    room.add(shade);

    group.add(room);
    indexNodes(room);
    level.bounds = [[x0, y0, z0], [x1, y0 + h, z1]];
    level.start = Array.isArray(level.start) ? level.start : [0, 0, 0];
    level.rooms = rooms;
    level.surfaces = [
      { id: "table_1", label: "desk", top_y: 0.74, rect: [[0.3, -1.25], [1.9, -0.55]], holder_id: "node:desk_top" },
      { id: "floor_1", label: "floor", top_y: 0.0, rect: [[x0, z0], [x1, z1]], holder_id: null },
      { id: "shelf_1", label: "shelf", top_y: 1.6, rect: [[-2.85, -2.35], [-1.95, -2.05]], holder_id: "node:shelf" },
      { id: "crate_top", label: "crate", top_y: 0.5, rect: [[-1.9, 1.5], [-1.3, 2.1]], holder_id: "node:crate" },
    ];
    level.doors.clear();
    for (const [id, node, kind, amount] of [["door_front", findNode("door_front"), "door", 1.25],
                                            ["crate_lid", findNode("crate_lid"), "lid", 1.1]]) {
      if (!node) { continue; }
      level.doors.set(id, { id, node, kind, axis: kind === "lid" ? "x" : "y", amount,
                            rest: node.rotation.clone(), restPos: node.position.clone(), current: 0, target: 0 });
    }
    addLevelLights({ lights: [{ id: "lamp_1", kind: "point", pos: lampPos, color: "#ffd9a0", intensity: 1.6, on: true }] });
    level.procedural = true;
    engine.setLevelSpan(Math.max(w, d));
    return room;
  }
  level.buildProcedural = buildProcedural;

  // ---------------------------------------------------------------- the real level
  level.dispose = function dispose() {
    clearLights();
    animating.length = 0;
    level.doors.clear();
    level.nodes.clear();
    engine.disposeObject(group);
    for (const child of [...group.children]) { group.remove(child); }
    for (const child of [...navmeshGroup.children]) {
      navmeshGroup.remove(child);
      engine.disposeObject(child);
    }
    level.loaded = false;
    level.procedural = false;
  };

  level.load = async function load(desc = {}, snapshot = {}) {
    level.glbUrl = desc.glb_url || (api ? api.levelGlbUrl() : null);
    level.navmeshUrl = desc.navmesh_url || (api ? api.navmeshUrl() : null);
    level.start = Array.isArray(desc.start) ? desc.start : [0, 0, 0];
    level.rooms = Array.isArray(desc.rooms) ? desc.rooms : [];
    level.summary = desc.summary || {};
    const jsonUrl = desc.json_url || "/api/world/level.json";

    let json = null;
    // the level document is a plain file: fetch it directly so it works off python http.server too
    try {
      const res = await fetch(jsonUrl, { cache: "no-store" });
      if (res.ok) { json = await res.json(); }
    } catch (e) {
      console.warn("[level] level.json unavailable", e.message);
    }
    level.json = json;

    let adopted = null;
    if (level.glbUrl) {
      try {
        const res = await fetch(level.glbUrl, { cache: "no-store" });
        if (!res.ok) { throw new Error(`http ${res.status}`); }
        const bytes = await res.arrayBuffer();
        adopted = await new Promise((resolve, reject) =>
          loader.parse(bytes, "", (g) => resolve(g.scene), (e) => reject(e && e.message ? e : new Error("glb parse"))));
        adopted.name = "level-glb";
        adopted.traverse((o) => {
          if (o.isMesh) { o.castShadow = true; o.receiveShadow = true; }
        });
      } catch (e) {
        if (ui) { ui.toast(`level glb failed (${e.message}), building the room locally`, "warn", 6000); }
        adopted = null;
      }
    }

    level.dispose();
    if (adopted) {
      group.add(adopted);
      indexNodes(adopted);
      level.procedural = false;
      if (json && json.bounds) { level.bounds = json.bounds; }
      else if (desc.bounds) { level.bounds = desc.bounds; }
      const span = boundsSpan(level.bounds);
      engine.setLevelSpan(span);
    } else {
      buildProcedural({ bounds: desc.bounds || json?.bounds || [[-4, 0, -4], [4, 3, 4]],
                        seed: num(desc.seed, 1), rooms: level.rooms });
    }

    if (json) {
      registerOpenables(json);
      if (!level.lights.length) { addLevelLights(json); }
      const surfaces = readSurfaces(json);
      if (surfaces.length) { level.surfaces = surfaces; }
      if (Array.isArray(json.start)) { level.start = json.start; }
    } else {
      registerOpenables({});
    }
    if (snapshot.lights && snapshot.lights.length) { addLevelLights({ lights: snapshot.lights }); }
    if (Array.isArray(snapshot.surfaces) && snapshot.surfaces.length) {
      level.surfaces = snapshot.surfaces.map((s) => ({
        id: String(s.id), label: String(s.label || s.id), top_y: num(s.top_y, 0.74),
        rect: s.rect, holder_id: s.holder_id || null,
      }));
    }
    level.loaded = true;
    if (level.navmeshUrl) { loadNavmesh(level.navmeshUrl); }
    return {
      ok: true,
      procedural: level.procedural,
      nodes: level.nodes.size,
      doors: level.doors.size,
      lights: level.lights.length,
      surfaces: level.surfaces.length,
    };
  };

  function boundsSpan(bounds) {
    if (!bounds || bounds.length !== 2 || !Array.isArray(bounds[0])) { return 12; }
    const [a, b] = bounds;
    return clamp(Math.max(Math.abs(b[0] - a[0]), Math.abs(b[2] - a[2])) * 1.5, 4, 90);
  }
  level.boundsSpan = () => boundsSpan(level.bounds);

  // ---------------------------------------------------------------- navmesh overlay
  let navmeshLoaded = false;
  async function loadNavmesh(url) {
    if (navmeshLoaded || !url) { return; }
    try {
      const obj = await new OBJLoader().loadAsync(url);
      navmeshGroup.remove(...navmeshGroup.children);
      const solid = new THREE.Mesh(
        obj.children[0] ? obj.children[0].geometry.clone() : new THREE.BufferGeometry(),
        new THREE.MeshBasicMaterial({ color: 0x6fe3d0, transparent: true, opacity: 0.16,
                                      depthWrite: false, side: THREE.DoubleSide }),
      );
      solid.name = "navmesh-fill";
      const wire = new THREE.LineSegments(
        new THREE.WireframeGeometry(solid.geometry),
        new THREE.LineBasicMaterial({ color: 0x6fe3d0, transparent: true, opacity: 0.5 }),
      );
      wire.name = "navmesh-wire";
      solid.position.y = 0.02;
      wire.position.y = 0.021;
      navmeshGroup.add(solid, wire);
      engine.disposeObject(obj);
      navmeshLoaded = true;
    } catch (e) {
      console.warn("[level] navmesh overlay unavailable", e.message || e);
    }
  }

  level.setNavmeshVisible = function setNavmeshVisible(on) {
    navmeshGroup.visible = !!on;
    if (on && !navmeshLoaded && level.navmeshUrl) { loadNavmesh(level.navmeshUrl); }
    return !!on;
  };

  // a world position for a name, used by head_look with an object id
  level.worldOf = function worldOf(name) {
    const node = findNode(name);
    if (!node) { return null; }
    return node.getWorldPosition(new THREE.Vector3());
  };

  return level;
}
