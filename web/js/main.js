// main.js - boot, the frame loop, and the wiring between the modules.
//
// Modules are loaded with dynamic import() one at a time so that a missing web/vendor file names
// the exact module in the fatal overlay instead of leaving a blank page. ?mock=1 swaps in a
// scripted fake server (js/mock.js) and ?cdn=1 switches the import map to the pinned CDN builds.

const E = window.__EVE || { mock: false, cdn: false };

const overlay = (title, detail) => {
  if (typeof window.__eveFatal === "function") { window.__eveFatal(title, detail, !E.cdn); }
};

// one import at a time, so the failure names the module
const mods = {};
async function want(spec, label) {
  try {
    mods[spec] = await import(spec);
    return mods[spec];
  } catch (e) {
    console.error(`[main] import ${spec} failed: ${e && e.message ? e.message : e}`);
    overlay(`the module ${label} failed to load`,
            `${e && e.message ? e.message : e}. If this is a vendored file, run ` +
            `scripts/fetch_assets.ps1 and reload, or press the CDN button below.`);
    throw e;
  }
}

const { createUi } = await want("./ui.js", "ui.js");
const net = await want("./net.js", "net.js");
const { createEngine, normalizeQuality, QUALITY_DEFAULTS, QUALITY_PRESETS } = await want("./renderer.js", "renderer.js");
const { createLevel } = await want("./level.js", "level.js");
const { createAvatar } = await want("./avatar.js", "avatar.js");
const { createLipsync } = await want("./lipsync.js", "lipsync.js");
const { createWorld } = await want("./world.js", "world.js");
const { createControls } = await want("./controls.js", "controls.js");
const { createMic } = await want("./mic.js", "mic.js");
const { createMock } = E.mock ? await want("./mock.js", "mock.js") : { createMock: null };

window.__EVE.boot = true;

// anything that throws before the loop is running must not leave a silent, dead page; after the
// loop is up the same error is a toast, because the view is still usable
window.addEventListener("error", (ev) => {
  if (!ev || !ev.message) { return; }
  const text = `${ev.message} at ${ev.filename || "?"}:${ev.lineno || 0}`;
  if (state.loopStarted) {
    if (!seenErrorsPre.has(text)) {
      seenErrorsPre.add(text);
      ui.toast(`script error: ${text}`, "error", 9000);
      ui.log({ ts: Date.now() / 1000, level: "ERROR", msg: text });
    }
  } else {
    overlay("a script error stopped the page", text);
  }
});
const seenErrorsPre = new Set();

// ---------------------------------------------------------------- client preferences (eve.ui.*)
const prefs = {
  damping: Number(localStorage.getItem("eve.ui.damping") ?? 0.08),
  volume: Number(localStorage.getItem("eve.ui.volume") ?? 1),
  camMode: localStorage.getItem("eve.ui.camMode") || "third",
  autoSend: localStorage.getItem("eve.ui.autoSend") === "1",
};
function savePref(key, value) {
  try { localStorage.setItem(`eve.ui.${key}`, String(value)); } catch (e) { /* private mode */ }
}

const state = {
  mock: E.mock,
  clientId: null,
  config: {},
  quality: normalizeQuality(QUALITY_DEFAULTS),
  snapshot: null,
  lastTurn: null,
  speaking: false,
  droppedOnce: false,
  probe: new URLSearchParams(location.search).get("probe") === "1",
  probed: false,
};

// ---------------------------------------------------------------- ui
const ui = createUi({
  send: (text) => sendChat(text, "ui"),
  interrupt: () => interrupt(),
  mic: (edge) => {
    if (edge === "down") { mic.down(); }
    else if (edge === "up") { mic.up(); }
    else { mic.toggle(); }
  },
  cammode: (mode) => {
    engine.setCameraMode(mode);
    savePref("camMode", mode);
    ui.activity(`camera ${mode}`, "view");
  },
  select: (id) => { world.select(id); },
  objectAction: (id, action, extra) => { world.action(id, action, extra); },
  navmesh: () => toggleNavmesh(),
  grid: () => toggleGrid(),
  drawer: (open) => { if (open) { controls.refreshDevices(); } },
  replay: (url) => lipsync.replay(url),
});
if (ui.dom.micSend) {
  ui.dom.micSend.checked = !!prefs.autoSend;
  ui.dom.micSend.addEventListener("change", () => savePref("autoSend", ui.dom.micSend.checked ? "1" : "0"));
}

// ---------------------------------------------------------------- engine and the body
let api = null;
let stream = null;
let mock = null;

if (E.mock) {
  mock = createMock({
    onActivity: (text, kind) => ui.activity(text, kind === "mock" ? "info" : kind),
  });
  api = mock.api;
  stream = mock.stream;
  ui.setBrand("mock server", "mock");
  document.body.dataset.mock = "1";
} else {
  api = net.createApi("");
  ui.setBrand("connecting", "");
}

const engine = createEngine({ canvas: ui.dom.canvas, quality: state.quality, ui, uiPrefs: prefs });
const lipsync = createLipsync({ ui });
const level = createLevel({ engine, ui, api });
const avatar = createAvatar({ engine, ui, quality: state.quality });
const world = createWorld({
  engine, level, avatar, api, ui,
  hooks: {
    applyAvatar: (patch, opts) => {
      avatar.setTransform(patch, !!(opts && opts.snap) || !!patch.snap);
      if (patch.yaw !== undefined) { /* handled inside */ }
    },
    applyCamera: (patch) => engine.setCameraSpec(patch),
    applyBody: (op) => {
      if (op.op === "expression") { avatar.setExpression(op.name, op.weight ?? 1, op.ms ?? op.hold_ms ?? 1200); }
      else if (op.op === "gesture") { avatar.playGesture(op.name, op.ms, op.loop); }
    },
    applyQuality: (q, opts) => applyQuality(q, opts),
    postMove: (id, pos) => world.post([{ op: "move", id, pos }]),
    onNote: (text, kind) => ui.activity(text, kind || "warn"),
  },
});
const mic = createMic({ api, ui });
const controls = createControls({
  api, ui, engine, avatar, world, level, mic,
  onQualityChange: (q, opts) => applyQuality(q, opts),
  onConfigSaved: (cfg) => { if (cfg && cfg.quality) { state.quality = normalizeQuality(cfg.quality); } },
  onWorldLoaded: async (result) => {
    // only adopt a snapshot we actually got back; a failed build must leave the scene standing
    const snap = await api.world();
    if (snap.ok && snap.data && (snap.data.schema === "eve.world/1" || snap.data.level)) {
      await adoptWorld(snap.data);
    } else {
      ui.activity("load answered but GET /api/world gave no snapshot: keeping the current scene", "warn");
    }
  },
});
lipsync.setVolume(prefs.volume);

if (!engine.webgl2) {
  ui.toast("WebGL2 is not available: this renderer expects a WebGL2 context", "warn", 9000);
}

// ---------------------------------------------------------------- quality fan-out
function applyQuality(raw, opts = {}) {
  const q = normalizeQuality(raw);
  state.quality = engine.applyQuality(q, opts);
  if (state.quality.navmesh_visible !== q.navmesh_visible) { state.quality.navmesh_visible = q.navmesh_visible; }
  level.setNavmeshVisible(!!state.quality.navmesh_visible);
  avatar.applyQuality(state.quality);
  controls.syncQuality(state.quality);
  if (opts.source !== "drawer") { /* the drawer already shows it */ }
  ui.buttonState("btn-navmesh", !!state.quality.navmesh_visible);
  ui.buttonState("btn-grid", !!state.quality.show_grid);
  return state.quality;
}

function toggleNavmesh() {
  state.quality.navmesh_visible = !state.quality.navmesh_visible;
  level.setNavmeshVisible(state.quality.navmesh_visible);
  controls.syncQuality(state.quality);
  ui.buttonState("btn-navmesh", state.quality.navmesh_visible);
  ui.activity(`navmesh ${state.quality.navmesh_visible ? "on" : "off"}`, "view");
  api.postConfig({ quality: { navmesh_visible: state.quality.navmesh_visible } });
}

function toggleGrid() {
  state.quality.show_grid = !state.quality.show_grid;
  engine.grid.visible = state.quality.show_grid;
  controls.syncQuality(state.quality);
  ui.buttonState("btn-grid", state.quality.show_grid);
  ui.activity(`grid ${state.quality.show_grid ? "on" : "off"}`, "view");
  api.postConfig({ quality: { show_grid: state.quality.show_grid } });
}

// ---------------------------------------------------------------- world adoption
async function adoptWorld(snapshot = {}) {
  state.snapshot = snapshot;
  ui.setRev(snapshot.rev ?? 0);
  if (snapshot.quality) { applyQuality(snapshot.quality, { notify: false }); }
  const desc = snapshot.level || {};
  if (desc.asset) { controls.preselectWorld(String(desc.asset), String(desc.variant || "")); }
  try {
    await level.load(desc, snapshot);
  } catch (e) {
    console.error("[main] level load failed", e);
    ui.toast(`level load failed: ${e.message}`, "error", 7000);
  }
  world.init(snapshot);
  engine.setBounds(level.bounds || (snapshot.level && snapshot.level.bounds) || null);
  level.setNavmeshVisible(!!state.quality.navmesh_visible);
  engine.grid.visible = !!state.quality.show_grid;
  if (snapshot.avatar) { avatar.setTransform(snapshot.avatar, true); }
  if (snapshot.camera) {
    engine.setCameraSpec(snapshot.camera);
    ui.setCameraMode(snapshot.camera.mode || prefs.camMode);
  }
  if (state.camSpec) {
    engine.setCameraSpec(state.camSpec);
    ui.setCameraMode("front");
  }
  // ?probe=1 asks the page to test the prop texture urls itself and print what it sees
  if (state.probe && !state.probed) {
    state.probed = true;
    setTimeout(async () => {
      try {
        for (const line of await world.probeTextures()) {
          ui.activity(line, "info");
          ui.toast(line, "hint", 14000);
        }
      } catch (e) {
        ui.activity(`probe failed: ${e.message}`, "warn");
      }
    }, 3000);
  }
  ui.activity(`world rev ${snapshot.rev}: ${level.procedural ? "local room" : desc.asset || "level"} ` +
              `with ${(snapshot.objects || []).length} objects`, "world");
  const expectProps = Number((state.config || {}).world_prop_count || 0);
  if (!(snapshot.objects || []).length && expectProps > 0) {
    const kits = String((state.config || {}).world_props || "");
    ui.toast(`this build scattered 0 of the ${expectProps} expected props; kits were "${kits}"`, "warn", 9000);
    ui.activity(`world has 0 objects although world_prop_count is ${expectProps}: the server's ` +
                `scatter found nothing for kits "${kits}"`, "warn");
  }
  return snapshot;
}

// ---------------------------------------------------------------- event dispatch
async function handleEvent(type, data) {
  switch (type) {
    case "hello":
      state.clientId = data.client_id || null;
      ui.setClientId(state.clientId);
      ui.setBrand(E.mock ? "mock server" : "live", E.mock ? "mock" : "live");
      ui.activity(`hello, client ${state.clientId || "?"} at rev ${data.rev ?? "-"}`, "info");
      break;
    case "state":
      ui.setHealth(data);
      break;
    case "config": {
      state.config = Object.assign({}, state.config, data);
      if (data.quality) { applyQuality(data.quality, { notify: false }); }
      if (data.camera) { engine.setCameraSpec(data.camera); }
      if (data.brain) { ui.stat("brain", `${data.brain.provider || ""} ${data.brain.model || ""}`, "ok"); }
      controls.syncFromConfig(data);
      // a config event only changes the avatar line while nothing is loaded locally
      if (data.avatar && data.avatar.url && !avatar.present) {
        ui.setAvatar(data.avatar.bytes ? "stored" : "capsule", data.avatar.bytes ? "ok" : "warn");
      }
      break;
    }
    case "chat_user":
      ui.chatUser(data);
      state.lastTurn = data.turn_id || null;
      break;
    case "chat_delta":
      ui.chatDelta(data);
      break;
    case "chat_agent":
      ui.chatAgent(data);
      break;
    case "tool_call":
      ui.toolCall(data);
      break;
    case "tool_result":
      ui.toolResult(data);
      break;
    case "speech_start":
      state.speaking = true;
      lipsync.speechStart(data);
      if (data.text) { ui.chatDelta({ turn_id: data.turn_id, text: data.text }); }
      ui.activity(`speech start ${data.voice || ""} ${data.rate} Hz`, "voice");
      break;
    case "speech_chunk":
      lipsync.speechChunk(data);
      break;
    case "speech_end":
      state.speaking = false;
      lipsync.speechEnd(data);
      if (data.wav_url) { ui.replay(data); }
      ui.activity(`speech end ${(data.ms || 0) / 1000}s`, "voice");
      break;
    case "expression":
      avatar.setExpression(data.name, data.weight ?? 1, data.hold_ms ?? 1200);
      break;
    case "gesture":
      avatar.playGesture(data.name, data.ms, data.loop);
      break;
    case "head_look":
      avatar.setLook(data.target);
      ui.activity(`head look ${JSON.stringify(data.target)}`, "body");
      break;
    case "listen_open":
      ui.setMicState("armed");
      break;
    case "listen_close":
      ui.setMicState("idle");
      break;
    case "avatar":
      avatar.setTransform(data);
      break;
    case "world_init":
      await adoptWorld(data);
      break;
    case "world_patch": {
      const n = world.applyPatch(data);
      if (n) { ui.activity(`world_patch rev ${data.rev}: ${n} op(s)`, "world"); }
      break;
    }
    case "render_request":
      await answerRenderRequest(data);
      break;
    case "log":
      ui.log(data);
      break;
    case "note":
      ui.note(data);
      break;
    case "ping":
      break;
    default:
      ui.activity(`event ${type}`, "info");
  }
}

// Eve's own eyes: only the client named in the request answers
async function answerRenderRequest(data = {}) {
  const addressed = data.client_id || data.to || data.client;
  if (addressed && state.clientId && String(addressed) !== String(state.clientId)) {
    ui.activity(`render_request ${data.render_id} was for another client`, "info");
    return;
  }
  ui.setLooking(true);
  const started = performance.now();
  try {
    const shot = await engine.capture(data.camera || data);
    const res = await api.renderDone(data.render_id, shot.image_b64, shot.w, shot.h);
    const ms = Math.round(performance.now() - started);
    if (!res.ok) { ui.toast(`render_done failed: ${res.error}`, "error", 5000); }
    ui.activity(`render ${data.render_id} ${shot.w}x${shot.h} answered in ${ms} ms ` +
                `(${Math.round((shot.image_b64.length * 3) / 4 / 1024)} kB jpeg)`, "view");
  } catch (e) {
    ui.toast(`could not render for Eve: ${e.message}`, "error", 6000);
  } finally {
    setTimeout(() => ui.setLooking(false), 400);
  }
}

// ---------------------------------------------------------------- user actions
async function sendChat(text, source = "ui") {
  ui.typing(true);
  const res = await api.chat(text, source, true);
  if (!res.ok) {
    ui.typing(false);
    ui.toast(`could not reach the agent: ${res.error}`, res.status === 0 ? "warn" : "error", 6000);
    ui.setChatText(text, false);
    return;
  }
  const data = res.data || {};
  if (data.text !== undefined || data.reply !== undefined) {
    ui.chatAgent({ turn_id: data.turn_id, text: data.text || data.reply || "", ms: data.ms, usage: data.usage });
  }
  ui.typing(false);
}

async function interrupt() {
  lipsync.flush();
  state.speaking = false;
  const res = await api.interrupt(null);
  if (!res.ok) { ui.toast(`interrupt failed: ${res.error}`, "warn", 4000); }
  else { ui.activity("interrupt sent", "info"); }
}

// ---------------------------------------------------------------- stream lifecycle
function wireStream() {
  stream.onEvent = (type, data, id) => {
    Promise.resolve(handleEvent(type, data)).catch((e) => console.error("[main] event", type, e));
  };
  stream.onStatus = (online, note) => {
    if (online) {
      ui.setOffline(false);
      if (state.droppedOnce) { ui.toast("event stream back up", "hint", 3000); }
      ui.setBrand(E.mock ? "mock server" : "live", E.mock ? "mock" : "live");
    } else {
      ui.setOffline(true, `event stream down${note ? ` (${note})` : ""} - reconnecting with Last-Event-ID`);
      ui.setBrand("offline", "");
      state.droppedOnce = true;
    }
  };
  stream.start();
}

// ---------------------------------------------------------------- pointer: select and drag
const canvas = ui.dom.canvas;
let downAt = null;
canvas.addEventListener("pointerdown", (ev) => {
  if (ev.button !== 0) { return; }
  downAt = { x: ev.clientX, y: ev.clientY, at: performance.now() };
});
canvas.addEventListener("pointerup", (ev) => {
  if (ev.button !== 0 || !downAt) { return; }
  const moved = Math.hypot(ev.clientX - downAt.x, ev.clientY - downAt.y);
  downAt = null;
  if (moved > 6 || helperIsDragging()) { return; }
  const id = world.pickAt(ev.clientX, ev.clientY);
  if (id) {
    world.select(id);
    ui.activity(`selected ${id}`, "world");
  } else {
    world.select(null);
  }
});
canvas.addEventListener("dblclick", (ev) => {
  const id = world.pickAt(ev.clientX, ev.clientY);
  if (!id) { return; }
  world.select(id);
  world.action(id, "open");
});
function helperIsDragging() {
  return !!(world.dragging);
}

// ---------------------------------------------------------------- keyboard
window.addEventListener("keydown", (ev) => {
  const tag = (ev.target && ev.target.tagName) || "";
  const typingField = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" ||
    (ev.target && ev.target.isContentEditable);
  if (ev.code === "Space" && !typingField) {
    ev.preventDefault();
    if (!ev.repeat) { mic.down(); }
    return;
  }
  if (ev.key === "Escape") {
    if (world.selected) { world.select(null); }
    else if (ui.drawerOpen()) { ui.setDrawer(false); }
    else if (ui.dom.help && !ui.dom.help.hidden) { ui.setHelp(false); }
    else { interrupt(); }
    return;
  }
  if (typingField) { return; }
  switch (ev.key) {
    case "1": ui.setCameraMode("orbit"); break;
    case "2": ui.setCameraMode("third"); break;
    case "3": ui.setCameraMode("first"); break;
    case "4": ui.setCameraMode("front"); break;
    case "n": case "N": toggleNavmesh(); break;
    case "g": case "G": toggleGrid(); break;
    case "c": case "C": ui.setDrawer(!ui.drawerOpen()); break;
    case "?": ui.setHelp(!(ui.dom.help && ui.dom.help.hidden)); break;
    case "f": case "F": {
      if (document.fullscreenElement) { document.exitFullscreen(); }
      else { document.documentElement.requestFullscreen().catch(() => {}); }
      break;
    }
    case "v": case "V": {
      const on = !engine.quality.bloom;
      applyQuality(Object.assign({}, state.quality, { bloom: on }));
      api.postConfig({ quality: { bloom: on } });
      break;
    }
    default: break;
  }
});
window.addEventListener("keyup", (ev) => {
  const tag = (ev.target && ev.target.tagName) || "";
  if (ev.code === "Space" && tag !== "INPUT" && tag !== "TEXTAREA") { mic.up(); }
});

// ---------------------------------------------------------------- resize
function onResize() { engine.resize(); }
window.addEventListener("resize", onResize);
window.addEventListener("orientationchange", onResize);
if (window.ResizeObserver) { new ResizeObserver(onResize).observe(canvas); }

// ---------------------------------------------------------------- console tail
// the guard in index.html records console traffic; surface it in the activity feed and make
// anything that looks like a real error impossible to miss
const seenErrors = new Set();
let consoleCursor = 0;
let consoleDrainAt = 0;
function drainConsole() {
  const entries = (window.__EVE && window.__EVE.entries) || [];
  while (consoleCursor < entries.length) {
    const e = entries[consoleCursor++];
    const level = e.level === "error" ? "ERROR" : e.level === "warn" ? "WARNING" : "INFO";
    ui.log({ ts: e.at / 1000, level, msg: e.text });
    if (level === "ERROR" && !seenErrors.has(e.text)) {
      seenErrors.add(e.text);
      ui.toast(`console error: ${String(e.text).slice(0, 180)}`, "error", 9000);
    }
  }
}

// ---------------------------------------------------------------- the loop
let last = performance.now();
function tick(now) {
  const dt = Math.min(0.1, Math.max(0.0005, (now - last) / 1000));
  last = now;
  const visemes = lipsync.update(dt);
  level.update(dt);
  world.update(dt);
  if (engine.frame(dt)) {
    avatar.update(dt, { visemes: lipsync.getVisemes(), lookResolver: (name) => world.resolveName(name) });
    engine.setFocus(avatar.headWorld());
    engine.updateCamera(dt);
    engine.draw();
    if (!state.census) {
      state.census = true;
      const info = engine.renderer.info;
      const at = (v) => v.toArray().map((n) => n.toFixed(2)).join(", ");
      ui.activity(`view census: ${info.render.calls} calls, ${(info.render.triangles / 1000).toFixed(1)}k tris, ` +
                  `${info.memory.geometries} geometries, ${info.memory.textures} textures`, "view");
      ui.activity(`camera ${engine.cameraMode()} pos [${at(engine.camera.position)}] ` +
                  `target [${at(engine.orbit.target)}] fov ${engine.camera.fov} ` +
                  `root children ${engine.root.children.length}`, "view");
    }
  }
  if (now - consoleDrainAt > 1200) {
    consoleDrainAt = now;
    drainConsole();
  }
  requestAnimationFrame(tick);
}
requestAnimationFrame(tick);

// ---------------------------------------------------------------- boot
async function boot() {
  const cfgRes = await api.config();
  if (cfgRes.ok && cfgRes.data) {
    state.config = cfgRes.data;
    controls.syncFromConfig(cfgRes.data);
    if (cfgRes.data.quality) { applyQuality(cfgRes.data.quality, { notify: false }); }
  } else {
    ui.toast("no config from the server - running renderer-only (is python -m eve gui up?)", "warn", 9000);
  }

  const healthRes = await api.health();
  if (healthRes.ok) {
    ui.setHealth(healthRes.data);
    const stored = healthRes.data && healthRes.data.body && healthRes.data.body.avatar;
    if (stored) { await avatar.loadUrl(api.avatarUrl()); }
  } else {
    ui.stat("omni", "no backend", "warn");
  }

  await controls.refreshDevices();
  controls.refreshSamples();
  controls.refreshKits();
  controls.refreshModels();          // quietly fill the brain picker; the button does it loudly

  // ?avatar=<path or url> loads a body straight away; handy for checking a VRM without the drawer
  const avatarParam = new URLSearchParams(location.search).get("avatar");
  if (avatarParam) {
    ui.toast(`loading avatar ${avatarParam}`, "hint", 3000);
    await avatar.loadUrl(avatarParam);
  }

  if (!E.mock) {
    // the snapshot arrives as world_init on connect; ask once too, in case the hub is slow
    const snap = await api.world();
    if (snap.ok) { await adoptWorld(snap.data); }
    stream = new net.EventStream(api.streamUrl(), { onEvent: () => {}, onStatus: () => {} });
  } else {
    stream = mock.stream;
  }
  wireStream();
  const logRes = await api.logs();
  if (logRes.ok && Array.isArray(logRes.data)) {
    for (const line of logRes.data) { ui.log(line); }
  }
  if (E.mock && mock.stream.simulateDrop) { mock.stream.simulateDrop(42000); }

  // ?cam=pos|look|fov parks the stored view, handy for inspecting the face and the lip-sync
  const camParam = new URLSearchParams(location.search).get("cam");
  if (camParam) {
    const parts = camParam.split("|");
    const arr = (s) => String(s || "").split(",").map(Number).filter((n) => Number.isFinite(n));
    state.camSpec = { mode: "front", pos: arr(parts[0]), look: arr(parts[1]),
                      fov: Number(parts[2]) || 40, follow_avatar: false };
    engine.setCameraSpec(state.camSpec);
    ui.setCameraMode("front");
  } else {
    ui.setCameraMode(prefs.camMode);
  }
  ui.activity(`renderer r187 webgl2 ${engine.webgl2 ? "yes" : "no"} max anisotropy ${engine.maxAnisotropy}`, "info");
  ui.activity(`outline: ${engine.outlineImplementation}`, "info");
  ui.toast(E.mock ? "mock mode: every POST is logged to the activity feed" :
           "connected - hold space to talk, drag objects to move them", "hint", 7000);
}

boot().catch((e) => {
  console.error("[main] boot failed", e);
  overlay("Eve failed to boot", e && e.message ? e.message : String(e), !E.cdn);
});

// debug handle
window.__eve = { state, ui, engine, api, world, avatar, level, lipsync, mic, controls, mock, applyQuality };
