// renderer.js - WebGL2 renderer, the scene, the lights that always exist (hemisphere plus a soft
// key), image based lighting from RoomEnvironment through PMREM, ACES tone mapping, PCF soft
// shadows, the live `quality` object from the contract, the bloom composer, the outline and
// anisotropy helpers, the camera rig (orbit|third|first|front), the fps-capped frame gate and
// the offscreen capture used for Eve's own eyes.
//
// Every key of the contract `quality` object is applied here except navmesh_visible and
// show_grid, which are handed to level.js / this.setGrid by main.js:
//   pixel_ratio_cap, resolution_scale, fps_cap, shadows, shadow_map, msaa, bloom, outline,
//   spring_bones, anisotropy, tone_mapping, background, fog, navmesh_visible, show_grid
// msaa and tone_mapping rebuild the renderer (camera and scene are kept). shadow_map disposes and
// re-creates each shadow map. bloom builds and disposes an EffectComposer.

import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { RoomEnvironment } from "three/addons/environments/RoomEnvironment.js";
import { EffectComposer } from "three/addons/postprocessing/EffectComposer.js";
import { RenderPass } from "three/addons/postprocessing/RenderPass.js";
import { UnrealBloomPass } from "three/addons/postprocessing/UnrealBloomPass.js";
import { OutputPass } from "three/addons/postprocessing/OutputPass.js";

export const QUALITY_DEFAULTS = {
  pixel_ratio_cap: 1.5,
  resolution_scale: 1.0,
  fps_cap: 60,
  shadows: true,
  shadow_map: 1024,
  msaa: 4,
  bloom: false,
  outline: true,
  spring_bones: true,
  anisotropy: 4,
  tone_mapping: "aces",
  background: "#0c0c10",
  fog: false,
  navmesh_visible: false,
  show_grid: false,
};

// mirrors QUALITY_PRESETS in eve/config.py so the preset row works with no backend
export const QUALITY_PRESETS = {
  low: { pixel_ratio_cap: 1.0, resolution_scale: 0.7, fps_cap: 30, shadows: false, shadow_map: 512,
         msaa: 0, bloom: false, outline: false, spring_bones: true, anisotropy: 1, tone_mapping: "none" },
  medium: { pixel_ratio_cap: 1.25, resolution_scale: 0.85, fps_cap: 45, shadows: true, shadow_map: 1024,
            msaa: 0, bloom: false, outline: true, spring_bones: true, anisotropy: 4, tone_mapping: "aces" },
  high: Object.assign({}, QUALITY_DEFAULTS),
  ultra: { pixel_ratio_cap: 2.0, resolution_scale: 1.0, fps_cap: 90, shadows: true, shadow_map: 2048,
           msaa: 4, bloom: true, outline: true, spring_bones: true, anisotropy: 8, tone_mapping: "aces",
           fog: true },
};

const TONE_MODES = {
  aces: THREE.ACESFilmicToneMapping,
  agx: THREE.AgXToneMapping,
  neutral: THREE.NeutralToneMapping,
  reinhard: THREE.ReinhardToneMapping,
  cineon: THREE.CineonToneMapping,
  linear: THREE.LinearToneMapping,
  none: THREE.NoToneMapping,
};

export function toneModeOf(name) {
  const key = String(name || "aces").toLowerCase();
  return TONE_MODES[key] !== undefined ? TONE_MODES[key] : THREE.ACESFilmicToneMapping;
}

export function normalizeQuality(q) {
  const out = Object.assign({}, QUALITY_DEFAULTS);
  if (!q) { return out; }
  for (const key of Object.keys(QUALITY_DEFAULTS)) {
    if (q[key] === undefined || q[key] === null) { continue; }
    out[key] = q[key];
  }
  // numbers the sliders can mangle
  out.pixel_ratio_cap = clamp(num(out.pixel_ratio_cap, 1.5), 0.25, 3);
  out.resolution_scale = clamp(num(out.resolution_scale, 1), 0.25, 2);
  out.fps_cap = clamp(Math.round(num(out.fps_cap, 60)), 0, 240);
  out.shadow_map = [512, 1024, 2048, 4096].includes(Number(out.shadow_map)) ? Number(out.shadow_map) : 1024;
  out.msaa = [0, 2, 4, 8].includes(Number(out.msaa)) ? Number(out.msaa) : 4;
  out.anisotropy = clamp(Math.round(num(out.anisotropy, 4)), 1, 16);
  for (const key of ["shadows", "bloom", "outline", "spring_bones", "fog", "navmesh_visible", "show_grid"]) {
    out[key] = !!out[key];
  }
  if (typeof out.background !== "string" || !out.background.trim()) { out.background = QUALITY_DEFAULTS.background; }
  return out;
}

function num(v, fallback) {
  const n = Number(v);
  return Number.isFinite(n) ? n : fallback;
}
function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
function damp(current, target, rate, dt) {
  return THREE.MathUtils.damp(current, target, rate, dt);
}
function dampV3(current, target, rate, dt) {
  const k = 1 - Math.exp(-rate * dt);
  current.lerp(target, clamp(k, 0, 1));
}

export function createEngine({ canvas, quality, ui = null, uiPrefs = {} }) {
  const engine = {
    quality: normalizeQuality(quality),
    scene: null,
    root: null,
    camera: null,
    renderer: null,
    orbit: null,
    composer: null,
    hemi: null,
    key: null,
    grid: null,
    maxAnisotropy: 1,
    stats: { fps: 0, frameMs: 0, drew: 0, skipped: 0 },
    webgl2: false,
    lost: false,
  };

  engine.scene = new THREE.Scene();
  engine.root = new THREE.Group();
  engine.root.name = "eve-root";
  engine.scene.add(engine.root);
  engine.camera = new THREE.PerspectiveCamera(engine.quality.fov || 55, 1, 0.05, 260);
  engine.camera.position.set(0, 1.6, 3.2);

  // the always-on lights: hemisphere ambience plus one soft shadow-casting key
  engine.hemi = new THREE.HemisphereLight(0xcfe0ff, 0x30261f, 0.9);
  engine.hemi.name = "hemi";
  engine.scene.add(engine.hemi);
  engine.key = new THREE.DirectionalLight(0xfff2df, 1.5);
  engine.key.name = "key";
  engine.key.position.set(2.6, 3.4, 2.2);
  engine.key.castShadow = true;
  engine.key.shadow.mapSize.set(engine.quality.shadow_map, engine.quality.shadow_map);
  engine.key.shadow.camera.near = 0.4;
  engine.key.shadow.camera.far = 24;
  Object.assign(engine.key.shadow.camera, { left: -7, right: 7, top: 7, bottom: -7 });
  engine.key.shadow.bias = -0.0012;
  engine.key.shadow.normalBias = 0.02;
  engine.scene.add(engine.key);
  engine.scene.add(engine.key.target);

  engine.grid = new THREE.GridHelper(16, 32, 0x2c3550, 0x1a2033);
  engine.grid.material.opacity = 0.5;
  engine.grid.material.transparent = true;
  engine.grid.visible = !!engine.quality.show_grid;
  engine.grid.name = "grid";
  engine.root.add(engine.grid);

  const uiDamping = num(uiPrefs.damping, 0.08);
  engine.orbit = new OrbitControls(engine.camera, canvas);
  engine.orbit.enableDamping = true;
  engine.orbit.dampingFactor = clamp(uiDamping, 0.01, 0.4);
  engine.orbit.target.set(0, 1.05, 0);
  engine.orbit.minDistance = 0.4;
  engine.orbit.maxDistance = 26;
  engine.orbit.maxPolarAngle = Math.PI * 0.495;
  engine.orbit.screenSpacePanning = false;

  // ---------------------------------------------------------------- renderer creation
  function makeRenderer(q) {
    const r = new THREE.WebGLRenderer({
      canvas,
      antialias: q.msaa >= 2,
      alpha: false,
      stencil: false,
      depth: true,
      powerPreference: "high-performance",
      // no preserveDrawingBuffer: the eyes path renders to its own target and reads that back
      preserveDrawingBuffer: false,
      failIfMajorPerformanceCaveat: false,
    });
    r.outputColorSpace = THREE.SRGBColorSpace;
    r.toneMapping = toneModeOf(q.tone_mapping);
    r.toneMappingExposure = 1.18;
    r.shadowMap.enabled = !!q.shadows;
    // r187 removed PCFSoftShadowMap (three warns and falls back), so ask for what exists
    r.shadowMap.type = THREE.PCFShadowMap;
    r.shadowMap.autoUpdate = true;
    r.info.autoReset = true;
    r.setClearColor(new THREE.Color(q.background), 1);
    engine.webgl2 = !!(r.capabilities && r.capabilities.isWebGL2);
    engine.maxAnisotropy = r.capabilities ? r.capabilities.getMaxAnisotropy() : 1;
    applyPixelRatio(r, q);
    r.domElement.addEventListener("webglcontextlost", (ev) => {
      ev.preventDefault();
      engine.lost = true;
      if (ui) { ui.toast("the GL context was lost - reloading the view", "error", 8000); }
    });
    r.domElement.addEventListener("webglcontextrestored", () => {
      engine.lost = false;
      buildEnvironment();
      if (ui) { ui.toast("GL context restored", "hint"); }
    });
    return r;
  }

  function applyPixelRatio(r, q) {
    const cap = clamp(num(q.pixel_ratio_cap, 1.5), 0.25, 3);
    const scale = clamp(num(q.resolution_scale, 1), 0.25, 2);
    r.setPixelRatio(Math.min(window.devicePixelRatio || 1, cap) * scale);
  }

  function rebuildRenderer(reason) {
    const old = engine.renderer;
    engine.renderer = makeRenderer(engine.quality);
    engine.orbit.object = engine.camera;
    if (old) {
      try { old.dispose(); } catch (e) { /* already gone */ }
      try { old.forceContextLoss(); } catch (e) { /* context already lost */ }
    }
    setFog(!!engine.quality.fog);
    if (reason && ui) { ui.activity(`renderer rebuilt (${reason})`, "info"); }
    buildEnvironment();
    rebuildComposer();
  }

  engine.renderer = makeRenderer(engine.quality);

  // ---------------------------------------------------------------- environment (PMREM from RoomEnvironment)
  let envRT = null;
  function buildEnvironment() {
    const r = engine.renderer;
    if (envRT) { envRT.dispose(); envRT = null; }
    let pmrem = null;
    try {
      pmrem = new THREE.PMREMGenerator(r);
      pmrem.compileEquirectangularShader();
      const room = new RoomEnvironment();
      const target = pmrem.fromScene(room, 0.04);
      envRT = target;
      engine.scene.environment = target.texture;
      engine.scene.environmentIntensity = 0.7;
      room.traverse((o) => {
        if (o.geometry) { o.geometry.dispose(); }
        if (o.material) { for (const m of [].concat(o.material)) { if (m) { m.dispose(); } } }
      });
    } catch (e) {
      console.warn("[renderer] PMREM from RoomEnvironment failed", e);
      engine.scene.environment = null;
      if (ui) { ui.toast("soft image based lighting unavailable: " + e.message, "warn", 6000); }
    } finally {
      if (pmrem) { pmrem.dispose(); }
    }
  }
  engine.buildEnvironment = buildEnvironment;

  // ---------------------------------------------------------------- bloom composer
  function composerSize() {
    const w = Math.max(1, canvas.clientWidth || window.innerWidth);
    const h = Math.max(1, canvas.clientHeight || window.innerHeight);
    return [w, h];
  }
  function rebuildComposer() {
    const old = engine.composer;
    engine.composer = null;
    if (old) {
      for (const pass of old.passes || []) {
        try { if (pass.dispose) { pass.dispose(); } } catch (e) { /* ignore */ }
      }
      try { if (old.renderTarget1) { old.renderTarget1.dispose(); } } catch (e) { /* ignore */ }
      try { if (old.renderTarget2) { old.renderTarget2.dispose(); } } catch (e) { /* ignore */ }
      try { if (old.dispose) { old.dispose(); } } catch (e) { /* ignore */ }
    }
    if (!engine.quality.bloom) { return; }
    const [w, h] = composerSize();
    const composer = new EffectComposer(engine.renderer);
    composer.addPass(new RenderPass(engine.scene, engine.camera));
    const bloom = new UnrealBloomPass(new THREE.Vector2(w, h), 0.42, 0.85, 0.82);
    bloom.threshold = 0.82;
    bloom.strength = 0.42;
    bloom.radius = 0.85;
    composer.addPass(bloom);
    composer.addPass(new OutputPass());
    composer.setPixelRatio(engine.renderer.getPixelRatio());
    composer.setSize(w, h);
    engine.composer = composer;
  }
  engine.rebuildComposer = rebuildComposer;

  // ---------------------------------------------------------------- background and fog
  function setFog(on) {
    if (!on) {
      engine.scene.fog = null;
      return;
    }
    const bg = new THREE.Color(engine.quality.background);
    const span = engine.levelSpan || 12;
    engine.scene.fog = new THREE.Fog(bg.getHex(), span * 0.35, span * 1.9);
  }
  engine.setLevelSpan = (span) => {
    engine.levelSpan = clamp(num(span, 12), 2, 120);
    if (engine.grid) {
      const size = Math.round(engine.levelSpan);
      engine.grid.geometry.dispose();
      engine.grid.geometry = new THREE.BufferGeometry();
      engine.root.remove(engine.grid);
      engine.grid = new THREE.GridHelper(size, Math.max(4, Math.round(size * 2)), 0x2c3550, 0x1a2033);
      engine.grid.material.opacity = 0.5;
      engine.grid.material.transparent = true;
      engine.grid.visible = !!engine.quality.show_grid;
      engine.root.add(engine.grid);
    }
    setFog(!!engine.quality.fog);
  };

  // ---------------------------------------------------------------- shadow maps
  function rebuildShadowMaps(size) {
    engine.scene.traverse((obj) => {
      const light = obj.isLight ? obj : null;
      if (!light || !light.shadow) { return; }
      const map = light.shadow.map;
      if (map) {
        try { map.dispose(); } catch (e) { /* ignore */ }
        light.shadow.map = null;
      }
      light.shadow.mapSize.set(size, size);
      if (light.shadow.mapSizeWide && light.shadow.mapSizeTall) {
        light.shadow.mapSizeWide = size;
        light.shadow.mapSizeTall = size;
      }
      light.shadow.needsUpdate = true;
    });
    if (engine.renderer) { engine.renderer.shadowMap.needsUpdate = true; }
  }
  engine.rebuildShadowMaps = rebuildShadowMaps;

  function markMaterialsDirty() {
    engine.scene.traverse((o) => {
      if (!o.material) { return; }
      for (const m of [].concat(o.material)) { if (m) { m.needsUpdate = true; } }
    });
  }

  // ---------------------------------------------------------------- quality application
  engine.applyQuality = function applyQuality(nextRaw, opts = {}) {
    const next = normalizeQuality(nextRaw);
    const prev = engine.quality;
    engine.quality = next;

    if (String(prev.tone_mapping) !== String(next.tone_mapping) ||
        (prev.msaa >= 2) !== (next.msaa >= 2)) {
      // keep camera and scene, swap the renderer underneath them
      rebuildRenderer(prev.msaa >= 2 !== (next.msaa >= 2) ? "msaa" : "tone_mapping");
    } else {
      const r = engine.renderer;
      r.toneMapping = toneModeOf(next.tone_mapping);
      if (!!r.shadowMap.enabled !== !!next.shadows) {
        r.shadowMap.enabled = !!next.shadows;
        markMaterialsDirty();
      }
      applyPixelRatio(r, next);
      r.setClearColor(new THREE.Color(next.background), 1);
    }

    const r = engine.renderer;
    r.shadowMap.enabled = !!next.shadows;
    engine.key.castShadow = !!next.shadows;
    if (prev.shadow_map !== next.shadow_map) { rebuildShadowMaps(next.shadow_map); }
    if (String(prev.background) !== String(next.background)) {
      r.setClearColor(new THREE.Color(next.background), 1);
      if (engine.scene.fog) { engine.scene.fog.color = new THREE.Color(next.background); }
      document.documentElement.style.setProperty("--bg", next.background);
    }
    if (!!prev.fog !== !!next.fog) { setFog(!!next.fog); }
    else if (next.fog) { setFog(true); }
    if (!!prev.bloom !== !!next.bloom) { rebuildComposer(); }
    if (engine.composer) {
      engine.composer.setPixelRatio(r.getPixelRatio());
      engine.composer.setSize(composerSize()[0], composerSize()[1]);
    }
    if (engine.grid && !!prev.show_grid !== !!next.show_grid) { engine.grid.visible = !!next.show_grid; }
    if (prev.anisotropy !== next.anisotropy) { applyAnisotropy(engine.root, next.anisotropy); }
    if (prev.outline !== next.outline) { applyOutline(engine.root, next.outline); }

    engine.orbit.enableDamping = uiDamping !== 0;
    engine.orbit.dampingFactor = clamp(num(uiPrefs.damping, 0.08), 0.01, 0.4);
    if (opts.notify !== false && ui) {
      ui.activity(`quality: pr ${next.pixel_ratio_cap} scale ${next.resolution_scale} fps ${next.fps_cap} ` +
                  `shadows ${next.shadows ? next.shadow_map : "off"} msaa ${next.msaa} ` +
                  `bloom ${next.bloom ? "on" : "off"} outline ${next.outline ? "on" : "off"}`, "info");
    }
    return next;
  };

  // ---------------------------------------------------------------- material helpers shared with avatar/level
  function setTextureAnisotropy(texture, want) {
    if (!texture || !texture.isTexture || !texture.image) { return; }
    const value = Math.min(want, engine.maxAnisotropy);
    if (texture.anisotropy === value) { return; }
    texture.anisotropy = value;
    texture.needsUpdate = true;
  }

  function applyAnisotropyTo(root, n) {
    const want = clamp(Math.round(num(n, 4)), 1, 16);
    if (!root) { return; }
    root.traverse((o) => {
      if (!o.material) { return; }
      for (const m of [].concat(o.material)) {
        if (!m) { continue; }
        for (const key of ["map", "normalMap", "roughnessMap", "metalnessMap", "emissiveMap",
                           "aoMap", "alphaMap", "shadeMultiplyTexture", "litColorMultiplyTexture",
                           "matcapTexture", "rimMultiplyTexture", "outlineWidthMultiplyTexture"]) {
          if (m[key]) { setTextureAnisotropy(m[key], want); }
          if (m.uniforms && m.uniforms[key]) { setTextureAnisotropy(m.uniforms[key].value, want); }
        }
        if (m.map) { setTextureAnisotropy(m.map, want); }
      }
    });
  }
  engine.applyAnisotropy = (n) => applyAnisotropyTo(engine.root, n);
  const applyAnisotropy = applyAnisotropyTo;

  // three-vrm 3.6.1 exports no VRMOutlineRenderer, so quality.outline is a rim. MToon already has
  // parametric rim lighting in its shader (fresnel powered, with a lift), which is what we drive;
  // a VRM material that is not MToon gets a subtle emissive lift instead. Materials are only
  // touched when the avatar tagged them (userData.eveOutline) or when they are MToon, so the room
  // keeps its own look.
  //
  // Note: MToonMaterial.isOutline is NOT used. It selects the extruded-shell pass, which paints a
  // surface in outlineColorFactor and only makes sense on a duplicate back-face mesh; setting it
  // on the body's own materials turns the whole avatar flat black.
  function applyOutlineTo(root, on, opts = {}) {
    if (!root) { return; }
    const rim = new THREE.Color(opts.rim || "#9dc4e8");
    const emissive = new THREE.Color(opts.emissive || "#1b2a33");
    const power = num(opts.power, 2.4);
    const lift = num(opts.lift, 0.05);
    let mtoon = 0;
    let other = 0;
    root.traverse((o) => {
      if (!o.material) { return; }
      for (const m of [].concat(o.material)) {
        if (!m) { continue; }
        if (m.isMToonMaterial) {
          const u = m.uniforms || {};
          if (m.userData.__eveOutline === undefined) {
            m.userData.__eveOutline = {
              color: u.parametricRimColorFactor ? u.parametricRimColorFactor.value.clone() : null,
              power: u.parametricRimFresnelPowerFactor ? u.parametricRimFresnelPowerFactor.value : 1,
              lift: u.parametricRimLiftFactor ? u.parametricRimLiftFactor.value : 0,
              mix: u.rimLightingMixFactor ? u.rimLightingMixFactor.value : 0,
            };
          }
          const saved = m.userData.__eveOutline;
          if (on) {
            if (u.parametricRimColorFactor) {
              u.parametricRimColorFactor.value.copy(saved.color || blackish()).lerp(rim, 0.6);
            }
            if (u.parametricRimFresnelPowerFactor) { u.parametricRimFresnelPowerFactor.value = power; }
            if (u.parametricRimLiftFactor) { u.parametricRimLiftFactor.value = lift; }
            if (u.rimLightingMixFactor) { u.rimLightingMixFactor.value = Math.max(0.35, saved.mix); }
          } else {
            if (u.parametricRimColorFactor && saved.color) { u.parametricRimColorFactor.value.copy(saved.color); }
            if (u.parametricRimFresnelPowerFactor) { u.parametricRimFresnelPowerFactor.value = saved.power; }
            if (u.parametricRimLiftFactor) { u.parametricRimLiftFactor.value = saved.lift; }
            if (u.rimLightingMixFactor) { u.rimLightingMixFactor.value = saved.mix; }
          }
          m.needsUpdate = true;
          mtoon += 1;
        } else if (m.emissive && m.userData.eveOutline) {
          // keep the original emissive so toggling outline off is lossless
          if (m.userData.__eveEmissive === undefined) {
            m.userData.__eveEmissive = m.emissive.clone();
            m.userData.__eveEmissiveIntensity = m.emissiveIntensity;
          }
          const base = m.userData.__eveEmissive;
          if (on) { m.emissive.copy(base).lerp(emissive, 0.4); }
          else { m.emissive.copy(base); }
          if (m.emissiveIntensity !== undefined) {
            m.emissiveIntensity = on ? Math.max(0.35, num(m.userData.__eveEmissiveIntensity, 0.4))
                                     : num(m.userData.__eveEmissiveIntensity, 1);
          }
          m.needsUpdate = true;
          other += 1;
        }
      }
    });
    return { mtoon, other };
  }
  function blackish() { return new THREE.Color(0, 0, 0); }
  engine.applyOutline = (root, on, opts) => applyOutlineTo(root || engine.root, on, opts);
  const applyOutline = applyOutlineTo;
  engine.outlineImplementation = "mtoon parametric rim (fresnel) plus an emissive rim fallback for " +
    "non-mtoon VRM materials; three-vrm 3.6.1 exports no VRMOutlineRenderer";

  // ---------------------------------------------------------------- sizing
  function resize() {
    const w = Math.max(1, canvas.clientWidth || window.innerWidth);
    const h = Math.max(1, canvas.clientHeight || window.innerHeight);
    const aspect = w / h;
    if (engine.camera.aspect !== aspect) {
      engine.camera.aspect = aspect;
      engine.camera.updateProjectionMatrix();
    }
    engine.renderer.setSize(w, h, false);
    if (engine.composer) {
      engine.composer.setPixelRatio(engine.renderer.getPixelRatio());
      engine.composer.setSize(w, h);
    }
  }
  engine.resize = resize;
  resize();

  // ---------------------------------------------------------------- camera rig
  const rig = {
    mode: "third",
    follow: true,
    pos: new THREE.Vector3(0, 1.6, 3.2),
    look: new THREE.Vector3(0, 1.05, 0),
    fov: 55,
    focus: new THREE.Vector3(0, 1.05, 0),
    yaw: 0,
    pitch: 0,
    yawTarget: 0,
    pitchTarget: 0,
    dragging: false,
  };
  engine.rig = rig;
  engine.eyeHeight = 0.06;

  function applyFov(fov) {
    const want = clamp(num(fov, 55), 12, 120);
    if (Math.abs(engine.camera.fov - want) < 0.01) { return; }
    engine.camera.fov = want;
    engine.camera.updateProjectionMatrix();
  }

  engine.setCameraMode = function setCameraMode(mode) {
    const want = ["orbit", "third", "first", "front"].includes(mode) ? mode : "third";
    if (rig.mode === want) { return; }
    rig.mode = want;
    if (want === "first") {
      const dir = new THREE.Vector3();
      engine.camera.getWorldDirection(dir);
      rig.yaw = Math.atan2(dir.x, dir.z);
      rig.pitch = Math.asin(clamp(dir.y, -1, 1));
      rig.yawTarget = rig.yaw;
      rig.pitchTarget = rig.pitch;
    }
    engine.orbit.enabled = want === "orbit" || want === "third";
    if (want === "orbit") { engine.orbit.target.copy(rig.focus); }
  };
  engine.cameraMode = () => rig.mode;

  engine.setCameraSpec = function setCameraSpec(spec = {}) {
    if (spec.mode) { engine.setCameraMode(spec.mode); }
    if (Array.isArray(spec.fov) === false && spec.fov !== undefined) { rig.fov = num(spec.fov, rig.fov); }
    if (Array.isArray(spec.pos) && spec.pos.length === 3) { rig.pos.fromArray(spec.pos); }
    if (Array.isArray(spec.look) && spec.look.length === 3) { rig.look.fromArray(spec.look); }
    if (spec.follow_avatar !== undefined) { rig.follow = !!spec.follow_avatar; }
    if (rig.mode === "front" || rig.mode === "orbit") { rig.focus.copy(rig.look); }
    applyFov(rig.fov);
  };

  // where the third/orbit camera centres: the head of the body when we have one
  engine.setFocus = function setFocus(v3) {
    if (!v3) { return; }
    rig.look.copy(v3);
    if (rig.follow) { dampV3(rig.focus, v3, 4.5, engine.lastDt || 0.016); }
  };

  // first person look, dragged with the pointer while in first mode
  canvas.addEventListener("pointerdown", (ev) => {
    if (rig.mode !== "first") { return; }
    if (ev.button !== 0) { return; }
    rig.dragging = true;
    canvas.setPointerCapture(ev.pointerId);
  });
  canvas.addEventListener("pointermove", (ev) => {
    if (!rig.dragging || rig.mode !== "first") { return; }
    rig.yawTarget -= ev.movementX * 0.0035;
    rig.pitchTarget = clamp(rig.pitchTarget - ev.movementY * 0.0035, -1.2, 1.2);
  });
  const endDrag = (ev) => {
    if (!rig.dragging) { return; }
    rig.dragging = false;
    try { canvas.releasePointerCapture(ev.pointerId); } catch (e) { /* not captured */ }
  };
  canvas.addEventListener("pointerup", endDrag);
  canvas.addEventListener("pointercancel", endDrag);

  // keep the view inside the level: a body hidden behind a wall is the worst outcome of all
  let bounds = null;
  engine.setBounds = function setBounds(b) {
    if (Array.isArray(b) && b.length === 2 && Array.isArray(b[0]) && Array.isArray(b[1])) { bounds = b; }
    else { bounds = null; }
  };
  function containCamera(dt) {
    if (!bounds) { return; }
    const m = 0.22;
    const [[x0, y0, z0], [x1, y1, z1]] = bounds;
    const p = engine.camera.position;
    const lim = (v, lo, hi) => {
      if (v < lo) { return lo; }
      if (v > hi) { return hi; }
      return v;
    };
    const want = new THREE.Vector3(lim(p.x, x0 + m, x1 - m), lim(p.y, Math.max(0.25, y0 + 0.2), Math.max(0.6, y1 - m)),
                                   lim(p.z, z0 + m, z1 - m));
    dampV3(p, want, 12, dt);
  }

  engine.updateCamera = function updateCamera(dt) {
    engine.lastDt = dt;
    applyFov(rig.fov);
    const rate = 6.5;
    if (rig.mode === "first") {
      rig.yaw = damp(rig.yaw, rig.yawTarget, 14, dt);
      rig.pitch = damp(rig.pitch, rig.pitchTarget, 14, dt);
      const head = rig.focus;
      const offset = new THREE.Vector3(0, engine.eyeHeight, 0);
      engine.camera.position.lerp(head.clone().add(offset), 1 - Math.exp(-18 * dt));
      const dir = new THREE.Vector3(Math.sin(rig.yaw) * Math.cos(rig.pitch), Math.sin(rig.pitch),
                                    Math.cos(rig.yaw) * Math.cos(rig.pitch));
      engine.camera.lookAt(engine.camera.position.clone().add(dir));
    } else if (rig.mode === "front") {
      dampV3(engine.camera.position, rig.pos, rate, dt);
      dampV3(rig.focus, rig.look, rate, dt);
      engine.camera.lookAt(rig.focus);
    } else if (rig.mode === "third") {
      dampV3(engine.orbit.target, rig.follow ? rig.look : rig.focus, 8, dt);
      engine.orbit.update();
    } else {
      dampV3(engine.orbit.target, rig.focus, 3, dt);
      engine.orbit.update();
    }
    if (rig.mode !== "first") { containCamera(dt); }
  };

  // ---------------------------------------------------------------- picking
  const raycaster = new THREE.Raycaster();
  engine.pick = function pick(ndc, targets, recursive = true) {
    raycaster.setFromCamera(ndc, engine.camera);
    return raycaster.intersectObjects(targets || [engine.root], recursive);
  };
  engine.rayFor = (ndc) => {
    raycaster.setFromCamera(ndc, engine.camera);
    return raycaster;
  };

  // ---------------------------------------------------------------- frame gate (fps_cap)
  let acc = 0;
  let fpsAcc = 0;
  let fpsFrames = 0;
  let lastFpsAt = 0;

  engine.frame = function frame(dt) {
    const cap = num(engine.quality.fps_cap, 60);
    engine.lastDt = dt;
    let draw = true;
    if (cap > 0) {
      const step = 1 / cap;
      acc += dt;
      if (acc + 1e-6 < step) {
        draw = false;
      } else {
        // fixed-step accumulation: burn exactly one step, keep the remainder, never spiral
        acc = Math.min(acc - step, step * 2);
      }
    }
    engine.stats.skipped += draw ? 0 : 1;
    fpsAcc += dt;
    fpsFrames += 1;
    const now = performance.now();
    if (now - lastFpsAt > 500) {
      engine.stats.fps = fpsFrames / Math.max(0.0001, fpsAcc);
      engine.stats.frameMs = (fpsAcc / Math.max(1, fpsFrames)) * 1000;
      engine.stats.drew += 1;
      fpsAcc = 0;
      fpsFrames = 0;
      lastFpsAt = now;
      const info = engine.renderer.info;
      engine.stats.calls = info ? info.render.calls : 0;
      engine.stats.triangles = info ? info.render.triangles : 0;
      if (ui) { ui.setFps(Math.round(engine.stats.fps), engine.stats.frameMs, engine.stats.triangles); }
    }
    return draw;
  };

  engine.draw = function draw() {
    if (engine.lost || !engine.renderer || engine.renderer.getContext() === null) { return; }
    if (engine.composer) { engine.composer.render(); }
    else { engine.renderer.render(engine.scene, engine.camera); }
  };

  // ---------------------------------------------------------------- own eyes: one offscreen frame
  // three writes linear, un-tonemapped pixels into a non-XR render target, so the ACES curve and
  // the sRGB transfer happen here, in JS, exactly once per capture.
  const ACES_IN = [
    0.59719, 0.35458, 0.04823,
    0.07600, 0.90834, 0.01566,
    0.02840, 0.13383, 0.83777,
  ];
  const ACES_OUT = [
    1.60475, -0.53108, -0.07367,
    -0.10288, 1.10813, -0.00605,
    -0.00322, -0.07276, 1.07197,
  ];
  function aces1(v) {
    const a = v * (v + 0.0245847) - 0.00090537;
    const b = v * (v + 0.432951) + 0.238081;
    return a / b;
  }
  function srgb1(c) {
    const v = clamp(c, 0, 1);
    return v <= 0.0031308 ? v * 12.92 : 1.055 * Math.pow(v, 1 / 2.4) - 0.055;
  }

  let scratchCanvas = null;
  let scratchCtx = null;
  let captureCam = null;

  engine.capture = async function capture(spec = {}) {
    const pos = Array.isArray(spec.pos) ? spec.pos : [0, 1.6, 3.2];
    const look = Array.isArray(spec.look) ? spec.look : [0, 1.05, 0];
    const fov = clamp(num(spec.fov, 55), 12, 120);
    const w = Math.max(16, Math.min(1920, Math.round(num(spec.width, 1024))));
    const hh = Math.max(16, Math.min(1080, Math.round(num(spec.height, 576))));

    if (!captureCam) { captureCam = new THREE.PerspectiveCamera(fov, w / hh, 0.05, 260); }
    captureCam.fov = fov;
    captureCam.aspect = w / hh;
    captureCam.near = 0.05;
    captureCam.far = 260;
    captureCam.position.fromArray(pos);
    captureCam.lookAt(new THREE.Vector3().fromArray(look));
    captureCam.updateMatrixWorld(true);
    captureCam.updateProjectionMatrix();

    const samples = engine.quality.msaa >= 2 ? Math.min(4, engine.quality.msaa) : 0;
    const rt = new THREE.WebGLRenderTarget(w, hh, {
      minFilter: THREE.LinearFilter,
      magFilter: THREE.LinearFilter,
      format: THREE.RGBAFormat,
      type: THREE.UnsignedByteType,
      colorSpace: THREE.LinearSRGBColorSpace,
      samples,
      depthBuffer: true,
      stencilBuffer: false,
    });
    const target = engine.renderer.getRenderTarget();
    const pixels = new Uint8Array(w * hh * 4);
    let url = null;
    let b64 = null;
    try {
      engine.renderer.setRenderTarget(rt);
      engine.renderer.clear(true, true, true);
      engine.renderer.render(engine.scene, captureCam);
      engine.renderer.readRenderTargetPixels(rt, 0, 0, w, hh, pixels);
      engine.renderer.setRenderTarget(target);

      if (!scratchCanvas) {
        scratchCanvas = document.createElement("canvas");
        scratchCtx = scratchCanvas.getContext("2d", { alpha: false });
      }
      if (scratchCanvas.width !== w || scratchCanvas.height !== hh) {
        scratchCanvas.width = w;
        scratchCanvas.height = hh;
      }
      const image = scratchCtx.createImageData(w, hh);
      const out = image.data;
      const exposure = engine.renderer.toneMappingExposure || 1;
      const doTone = engine.renderer.toneMapping === THREE.ACESFilmicToneMapping;
      for (let y = 0; y < hh; y++) {
        const srcRow = (hh - 1 - y) * w * 4; // readRenderTargetPixels is bottom-up
        const dstRow = y * w * 4;
        for (let x = 0; x < w; x++) {
          const s = srcRow + x * 4;
          const d = dstRow + x * 4;
          let r = (pixels[s] / 255) * exposure;
          let g = (pixels[s + 1] / 255) * exposure;
          let b = (pixels[s + 2] / 255) * exposure;
          if (doTone) {
            const lr = ACES_IN[0] * r + ACES_IN[1] * g + ACES_IN[2] * b;
            const lg = ACES_IN[3] * r + ACES_IN[4] * g + ACES_IN[5] * b;
            const lb = ACES_IN[6] * r + ACES_IN[7] * g + ACES_IN[8] * b;
            r = ACES_OUT[0] * aces1(lr) + ACES_OUT[1] * aces1(lg) + ACES_OUT[2] * aces1(lb);
            g = ACES_OUT[3] * aces1(lr) + ACES_OUT[4] * aces1(lg) + ACES_OUT[5] * aces1(lb);
            b = ACES_OUT[6] * aces1(lr) + ACES_OUT[7] * aces1(lg) + ACES_OUT[8] * aces1(lb);
          } else if (engine.renderer.toneMapping === THREE.ReinhardToneMapping) {
            r = r / (1 + r); g = g / (1 + g); b = b / (1 + b);
          } else if (engine.renderer.toneMapping === THREE.LinearToneMapping) {
            r *= exposure; g *= exposure; b *= exposure;
          }
          out[d] = Math.round(srgb1(r) * 255);
          out[d + 1] = Math.round(srgb1(g) * 255);
          out[d + 2] = Math.round(srgb1(b) * 255);
          out[d + 3] = 255;
        }
      }
      scratchCtx.putImageData(image, 0, 0);
      url = scratchCanvas.toDataURL("image/jpeg", 0.85);
      b64 = url.slice(url.indexOf(",") + 1);
    } catch (e) {
      console.warn("[renderer] capture failed", e);
      throw e;
    } finally {
      engine.renderer.setRenderTarget(target);
      rt.dispose();
    }
    return { image_b64: b64, w, h: hh, url };
  };

  // ---------------------------------------------------------------- teardown
  engine.disposeObject = (obj) => {
    if (!obj) { return; }
    obj.traverse((o) => {
      if (o.geometry) { o.geometry.dispose(); }
      for (const m of [].concat(o.material || [])) {
        if (!m) { continue; }
        for (const key of Object.keys(m)) {
          const v = m[key];
          if (v && v.isTexture) { v.dispose(); }
        }
        if (m.uniforms) {
          for (const u of Object.values(m.uniforms)) {
            if (u && u.value && u.value.isTexture) { u.value.dispose(); }
          }
        }
        m.dispose();
      }
    });
  };
  engine.dispose = function dispose() {
    engine.orbit.dispose();
    rebuildComposer();
    if (envRT) { envRT.dispose(); }
    engine.renderer.dispose();
  };

  // first paint setup
  buildEnvironment();
  setFog(!!engine.quality.fog);
  rebuildComposer();
  applyFov(engine.quality.fov || 55);

  return engine;
}
