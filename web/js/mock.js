// mock.js - a fake Eve server, entirely client side, for ?mock=1.
//
// It hands back the same object shapes as net.createApi() and an event source with the same
// surface as net.EventStream, so main.js runs the identical code path with the backend missing.
// The scripted tape delivers world_init with a plausible room, speech as real base64 s16 24 kHz
// PCM chunks (a small formant synthesiser, so lip-sync visibly moves), expression, gesture,
// head_look, tool_call/tool_result, chat_delta, render_request and world_patch streams. Every
// POST is echoed into the activity feed instead of hitting the network.

import { bytesToB64 } from "./net.js";
import { QUALITY_DEFAULTS } from "./renderer.js";

const TTS_RATE = 24000;

function rid(prefix = "") {
  return prefix + Math.random().toString(36).slice(2, 8);
}

// a spoken-like utterance: one syllable per character of the text, each a two-formant buzz
function synthesize(text, seed = 1) {
  let rnd = seed * 7919 % 65521;
  const rand = () => {
    rnd = (rnd * 1103515245 + 12345) % 2147483648;
    return rnd / 2147483648;
  };
  const letters = String(text || "hello there").replace(/[^a-z]/gi, "").toLowerCase();
  const syllables = Math.max(3, Math.min(18, Math.round(letters.length / 2.2)));
  const total = Math.round(syllables * 0.19 * TTS_RATE) + TTS_RATE / 6;
  const out = new Float32Array(total);
  let phase = 0;
  let at = 0;
  for (let s = 0; s < syllables && at < total; s++) {
    const vowel = "aeiou".indexOf(letters[s % Math.max(1, letters.length)] || "a");
    const f0 = 165 + rand() * 55;
    const f1 = vowel < 0 ? 400 + rand() * 500 : [700, 400, 300, 600, 350][vowel] + rand() * 180;
    const f2 = vowel < 0 ? 1400 + rand() * 900 : [1200, 2200, 2600, 1900, 900][vowel] + rand() * 250;
    const len = Math.round(TTS_RATE * (0.11 + rand() * 0.09));
    for (let i = 0; i < len && at < total; i++, at++) {
      const t = i / TTS_RATE;
      const env = Math.sin((Math.PI * i) / len) ** 0.7;
      phase += (2 * Math.PI * f0 * (1 + 0.012 * Math.sin(2 * Math.PI * 4.6 * t))) / TTS_RATE;
      let v = 0.5 * Math.sin(phase) + 0.2 * Math.sin(2 * phase) + 0.1 * Math.sin(3 * phase);
      v += 0.22 * Math.sin(2 * Math.PI * f1 * t) + 0.14 * Math.sin(2 * Math.PI * f2 * t);
      v += (rand() - 0.5) * 0.05;
      out[at] += v * env * 0.42;
    }
    // a short silence between syllables
    at += Math.round(TTS_RATE * 0.02);
  }
  return out;
}

function toChunks(samples, chunkMs = 120) {
  const per = Math.round((TTS_RATE * chunkMs) / 1000);
  const chunks = [];
  for (let i = 0; i < samples.length; i += per) {
    const slice = samples.subarray(i, Math.min(samples.length, i + per));
    const pcm = new Int16Array(slice.length);
    for (let j = 0; j < slice.length; j++) {
      pcm[j] = Math.max(-32768, Math.min(32767, Math.round(slice[j] * 30000)));
    }
    chunks.push(new Uint8Array(pcm.buffer));
  }
  return chunks;
}

export function createMock({ onActivity, onPatchEcho } = {}) {
  const log = (text, kind = "mock") => { if (onActivity) { onActivity(text, kind); } };

  const snapshot = {
    schema: "eve.world/1",
    rev: 41,
    built: true,
    level: {
      asset: "interior/room", variant: "tavern", seed: 7,
      glb_url: null, json_url: null, navmesh_url: null,
      bounds: [[-3.4, 0, -3.0], [3.4, 2.7, 3.0]], start: [0, 0, 0.6],
      rooms: ["office"], summary: { rooms: 1, doors: 1, lights: 1, markers: 2, objects: 8 },
    },
    avatar: { x: 0, y: 0, z: 0.4, yaw: 0, scale: 1, expression: "neutral", gesture: null,
              holding: null, look: "camera", facing_object: null },
    lights: [{ id: "lamp_1", kind: "point", pos: [1.0, 2.2, -0.6], color: "#ffd9a0", intensity: 1.6, on: true }],
    objects: [],
    surfaces: [
      { id: "table_1", label: "desk", top_y: 0.74, rect: [[0.3, -1.25], [1.9, -0.55]], holder_id: "node:desk_top" },
      { id: "shelf_1", label: "shelf", top_y: 1.6, rect: [[-2.85, -2.35], [-1.95, -2.05]], holder_id: "node:shelf" },
      { id: "crate_top", label: "crate", top_y: 0.5, rect: [[-1.9, 1.5], [-1.3, 2.1]], holder_id: "node:crate" },
      { id: "floor_1", label: "floor", top_y: 0, rect: [[-3.4, -3], [3.4, 3]], holder_id: null },
    ],
    camera: { mode: "third", pos: [0.8, 1.7, 2.35], look: [0.1, 1.1, 0.35], fov: 55, follow_avatar: true },
    quality: Object.assign({}, QUALITY_DEFAULTS),
  };

  const props = [
    ["mug_1", "white mug", [1.1, 0.75, -0.9], 0.4, [0.09, 0.1, 0.09], 0.3, "items/tool", "mug"],
    ["book_1", "green book", [0.55, 0.78, -0.75], 1.2, [0.16, 0.04, 0.22], 0.6, "items/resource", "book"],
    ["pen_1", "pen", [1.55, 0.755, -0.7], 2.2, [0.14, 0.012, 0.014], 0.02, "items/tool", "pen"],
    ["lamp_2", "desk lamp", [1.75, 0.86, -1.1], 0.1, [0.16, 0.24, 0.16], 1.2, "items/gear", "lamp"],
    ["plant_1", "small plant", [-2.4, 1.66, -2.2], 0.7, [0.14, 0.22, 0.14], 0.9, "items/consumable", "plant"],
    ["crate_2", "ammo crate", [-1.6, 0.56, 1.8], 0.2, [0.4, 0.28, 0.4], 8, "items/gear", "crate"],
    ["bottle_1", "water bottle", [1.35, 0.87, -1.0], 5.1, [0.07, 0.24, 0.07], 0.6, "items/consumable", "bottle"],
    ["key_1", "brass key", [-2.35, 0.02, 0.85], 1.9, [0.06, 0.02, 0.03], 0.05, "items/tool", "key"],
  ];
  for (const [id, label, pos, yaw, size, mass, asset, variant] of props) {
    snapshot.objects.push({
      id, label, asset, variant, seed: Math.floor(Math.random() * 99), glb_url: null,
      pos: pos.slice(), yaw, size: size.slice(), mass, kind: "prop", rest_y: 0,
      attached_to: null, on_surface: id === "key_1" ? "floor_1" : null, state: {}, hidden: false,
    });
  }

  const health = () => ({
    ok: true,
    ts: Date.now() / 1000,
    omni: { state: "ready", url: "http://127.0.0.1:9931/v1", caps: { image: true, audio: true, video: true, voices: ["female", "male"] } },
    brain: { provider: "openrouter", base_url: "https://openrouter.ai/api/v1", model: "anthropic/claude-sonnet-4.5", ok: true },
    audio: { backend: "native", built: true, mic: [{ id: "mock-mic", name: "Mock microphone" }],
             output: [{ id: "mock-out", name: "Mock speakers" }], loopback: [] },
    world: { built: true, asset: "interior/room", rev: snapshot.rev, objects: snapshot.objects.length },
    skills: { enabled: config.skills_enabled, skills: mockSkills.size, dir: "./data/skills",
              names: [...mockSkills.keys()] },
    body: { clients: mockClients, avatar: avatarStored,
            motion: { available: true, clips: 36, bodies: 7, error: "",
                      categories: { idle: 3, move: 4, action: 20, posture: 3, emotion: 6 } } },
    gpu: { name: "Mock GPU", vram_used_mb: 5120, vram_total_mb: 24576 },
  });

  let avatarStored = false;
  let mockClients = 1;
  let lastEventId = 0;
  const timers = [];
  const listeners = [];
  const config = {
    omni_base_url: "http://127.0.0.1:9931/v1",
    omni_model: "eve-omni",
    omni_port: 9931,
    omni_device: "Vulkan0",
    omni_ctx: 16384,
    brain_provider: "openrouter",
    brain_base_url: "",
    brain_api_key: "<set:35...abcd>",
    brain_model: "anthropic/claude-sonnet-4.5",
    brain_max_msgs: 24,
    brain_temperature: 0.6,
    voice_name: "female",
    voice_lang: "en",
    asr_lang: "English",
    auto_speak: true,
    audio_backend: "native",
    mic_device: "mock-mic",
    output_device: "mock-out",
    loopback_device: "",
    loopback_enabled: false,
    vad_gain: 8,
    barge_gain: 18,
    max_utter_s: 30,
    barge_in: false,
    screen_watch_s: 0,
    vision_max_w: 1280,
    video_max_s: 90,
    camera_device: "",
    action_policy: "ask",
    workspace: "./work",
    search_url: "",
    search_key: "",
    data_dir: "./data",
    gui_host: "127.0.0.1",
    gui_port: 8790,
    log_level: "INFO",
    procibattle_dir: "./Procibattle",
    world_asset: "interior/room",
    world_variant: "tavern",
    world_seed: 7,
    world_props: "items/tool,items/consumable,items/gear,items/resource",
    world_prop_count: 8,
    world_encounters: false,
    skills_enabled: true,
    skills_in_prompt: true,
    avatar_motion: true,
    motion_idle: "neutral_idle",
    motion_blend: 0.0,
    avatar_body: "",
    quality: Object.assign({}, QUALITY_DEFAULTS),
    _presets: { quality: { low: 1, medium: 1, high: 1, ultra: 1 } },
    _restart_keys: ["omni_port"],
  };

  function emit(type, data) {
    lastEventId += 1;
    for (const fn of listeners) {
      try { fn(type, data || {}, String(lastEventId)); }
      catch (e) { console.warn("[mock] listener", e); }
    }
  }
  function later(ms, fn) {
    const t = setTimeout(() => {
      try { fn(); } catch (e) { console.warn("[mock] tape", e); }
    }, ms);
    timers.push(t);
    return t;
  }

  // skills, in memory: folder -> Map(relative path -> text)
  const mockSkills = new Map();
  const DOC_NAMES = ["SKILL.md", "skill.md", "Skill.md", "skills.md", "README.md", "readme.md"];

  function skillListing() {
    const out = [];
    for (const [name, files] of mockSkills) {
      const doc = DOC_NAMES.find((d) => files.has(d));
      if (!doc) { continue; }
      const text = files.get(doc);
      out.push({
        name,
        title: name,
        description: String(text).replace(/^---[\s\S]*?---/, "").replace(/[#*>`|-]/g, " ")
          .replace(/\s+/g, " ").trim().slice(0, 160) || "no description",
        document: doc,
        url: `/api/skill/${name}`,
        bytes: text.length,
        files: files.size,
        extras: [...files.keys()].filter((p) => p !== doc).slice(0, 24),
        updated: Date.now() / 1000,
        use_when: "",
      });
    }
    return out;
  }

  // ---------------------------------------------------------------- fake api
  const ok = (data, status = 200) => ({ ok: true, status, data, error: null });
  const bad = (error, status = 404) => ({ ok: false, status, data: null, error });

  const api = {
    base: "",
    streamUrl: () => "mock://events",
    avatarUrl: () => (avatarStored ? "/api/avatar" : "./samples/none.vrm"),
    levelGlbUrl: () => null,
    navmeshUrl: () => null,
    health: async () => ok(health()),
    config: async () => ok(JSON.parse(JSON.stringify(config))),
    providers: async () => ok([
      { id: "openai", base_url: "https://api.openai.com/v1", label: "openai" },
      { id: "openrouter", base_url: "https://openrouter.ai/api/v1", label: "openrouter" },
      { id: "zai", base_url: "https://api.z.ai/api/paas/v4", label: "zai" },
      { id: "opencode", base_url: "https://opencode.ai/zen/v1", label: "opencode" },
    ]),
    models: async () => ok([
      { id: "anthropic/claude-sonnet-4.5", label: "claude sonnet 4.5", context: 200000, tool_calling: true },
      { id: "openai/gpt-5-mini", label: "gpt-5-mini", context: 128000, tool_calling: true },
      { id: "deepseek/deepseek-chat", label: "deepseek chat", context: 64000, tool_calling: true },
      { id: "meta-llama/llama-3.3-70b", label: "llama 3.3 70b", context: 131072, tool_calling: false },
    ]),
    postConfig: async (patch = {}) => {
      const restart = Object.keys(patch).some((k) => k.startsWith("omni_") && k !== "omni_base_url");
      for (const [k, v] of Object.entries(patch)) {
        if (k === "quality" && v) { Object.assign(config.quality, v); }
        else { config[k] = v; }
      }
      log(`POST /api/config ${Object.keys(patch).join(", ")}${restart ? " (restart needed)" : ""}`);
      emit("config", { quality: config.quality, avatar: { url: api.avatarUrl(), bytes: avatarStored ? 1048576 : 0 },
                       camera: snapshot.camera, brain: { model: config.brain_model, provider: config.brain_provider } });
      return ok(Object.assign({}, config, restart ? { restart_needed: true } : {}));
    },
    setKey: async (body) => {
      const key = typeof body === "string" ? body : (body && body.key) || "";
      config.brain_api_key = `<set:${String(key).length}...${String(key).slice(-4)}>`;
      log("POST /api/config/key (not logged)");
      return ok(config);
    },
    restartOmni: async () => { log("POST /api/omni/restart"); return ok(health()); },
    skills: async () => ok({ enabled: config.skills_enabled, skills: skillListing(),
                             index: skillListing().map((e) => `- ${e.name}`).join("\n"),
                             dir: "./data/skills" }),
    skill: async (name) => {
      const files = mockSkills.get(String(name));
      const doc = files && DOC_NAMES.find((d) => files.has(d));
      if (!doc) { return bad(`no skill named ${name}`, 404); }
      return ok({ name: String(name), body: files.get(doc) });
    },
    putSkill: async (name, path, bytes) => {
      const folder = String(name || "").trim();
      if (!/^[A-Za-z0-9][A-Za-z0-9._ -]{0,63}$/.test(folder)) { return bad(`unusable skill name ${name}`, 400); }
      if (!bytes || !bytes.byteLength) { return bad("empty upload", 400); }
      if (bytes.byteLength > 512000) { return bad("file is over 512 KB", 400); }
      const files = mockSkills.get(folder) || new Map();
      files.set(String(path || "SKILL.md"), new TextDecoder().decode(bytes));
      mockSkills.set(folder, files);
      log(`PUT /api/skill ${folder}/${path} (${bytes.byteLength} bytes)`);
      return ok({ ok: true, name: folder, loadable: DOC_NAMES.some((d) => files.has(d)), skills: skillListing() });
    },
    zipSkill: async (bytes, name) => {
      // the mock cannot unzip: the folder is recorded with one document so the drawer flow still runs
      const folder = String(name || "zipped-skill").trim() || "zipped-skill";
      if (!bytes || !bytes.byteLength) { return bad("the zip is empty", 400); }
      mockSkills.set(folder, new Map([["SKILL.md",
        `# ${folder}\n\ninstalled from a zip in mock mode; the real server unpacks every file`]]));
      log(`POST /api/skills/zip ${folder} (${(bytes.byteLength / 1024).toFixed(0)} KB)`);
      return ok({ ok: true, name: folder, skills: skillListing() });
    },
    deleteSkill: async (name) => {
      if (!mockSkills.delete(String(name))) { return bad(`no skill named ${name}`, 404); }
      log(`DELETE /api/skill/${name}`);
      return ok({ ok: true, removed: String(name) });
    },
    bodies: async () => bad("the mock server has no /api/bodies", 404),
    stopOmni: async () => { log("POST /api/omni/stop"); return ok(health()); },
    chat: async (text, source, auto_speak) => {
      const turn_id = rid("t");
      log(`POST /api/chat "${String(text).slice(0, 40)}" source=${source} auto_speak=${auto_speak}`);
      emit("chat_user", { turn_id, text, source });
      const reply = "Let me look at the desk. There is a white mug, a green book, a pen and a " +
                    "bottle on it, and the crate lid is shut. I will open it.";
      const words = reply.split(" ");
      words.forEach((word, i) => {
        later(90 * i, () => emit("chat_delta", { turn_id, text: (i ? " " : "") + word }));
      });
      later(90 * words.length + 120, () => {
        emit("chat_agent", { turn_id, text: reply, ms: 1200 + words.length * 90,
                             usage: { prompt: 812, completion: words.length * 2, total: 812 + words.length * 2 } });
      });
      later(180, () => emit("tool_call", { turn_id, id: rid("c"), name: "look_around",
                                           args: { yaw: 0.3, pitch: -0.2, fov: 60 } }));
      later(1500, () => emit("tool_result", { turn_id, id: "last", name: "look_around", ok: true,
                                              summary: "a desk with a mug, a book, a pen; a crate with a shut lid" }));
      later(1700, () => speak(reply, auto_speak !== false));
      return ok({ turn_id, reply, steps: [{ name: "look_around", args: {}, ok: true, summary: "desk" }], spoken: true });
    },
    speak: async ({ text, voice, lang, play }) => {
      log(`POST /api/speak "${String(text).slice(0, 40)}" voice=${voice}`);
      if (play !== false) { speak(text, true); }
      return ok({ wav_url: `/api/media/mock_speak_${rid()}.wav`, ms: 2400, bytes: 115200 });
    },
    interrupt: async () => {
      log("POST /api/interrupt");
      emit("note", { text: "interrupt: playback flushed", kind: "hint" });
      return ok({ ok: true });
    },
    asr: async (bytes) => {
      const kb = ((bytes && bytes.byteLength) || 0) / 1024;
      log(`POST /api/asr ${kb.toFixed(1)} kB of 16 kHz wav`);
      return ok({ text: "what is on the desk right now", ms: 812 });
    },
    vision: async ({ image_b64, question }) => {
      log(`POST /api/vision ${Math.round(((image_b64 || "").length * 3) / 4) / 1024} kB: ${question}`);
      return ok({ text: "A desk with a white mug, a green book and a pen." });
    },
    uploadFile: async (name, bytes) => {
      avatarStored = true;
      const mb = (((bytes && bytes.byteLength) || 0) / 1048576).toFixed(1);
      log(`PUT /api/file?name=${name} (${mb} MB)`);
      emit("avatar", { url: "/api/avatar", bytes: (bytes && bytes.byteLength) || 0 });
      return ok({ name, bytes: (bytes && bytes.byteLength) || 0 });
    },
    world: async () => ok(JSON.parse(JSON.stringify(snapshot))),
    patchWorld: async (ops, actor) => {
      log(`POST /api/world/patch actor=${actor} ops=${ops.map((o) => o.op).join(",")}`);
      snapshot.rev += 1;
      for (const op of ops) { applyToSnapshot(op); }
      emit("world_patch", { rev: snapshot.rev, ops });
      if (onPatchEcho) { onPatchEcho(ops); }
      return ok(JSON.parse(JSON.stringify(snapshot)));
    },
    loadWorld: async (body) => {
      log(`POST /api/world/load ${body.asset}/${body.variant} seed=${body.seed} props=${body.prop_count}`);
      snapshot.rev += 1;
      snapshot.level.seed = body.seed;
      snapshot.level.variant = body.variant;
      emit("world_init", JSON.parse(JSON.stringify(snapshot)));
      return ok({ ok: true, rev: snapshot.rev, glb_url: null, json_url: null, navmesh_url: null,
                  summary: { rooms: 1, doors: 1, lights: 1, markers: 2, objects: snapshot.objects.length } });
    },
    kits: async () => ok({
      kits: [
        { kit: "interior", assets: [
          { id: "interior/room", name: "room", variants: ["tavern", "cottage", "shop", "smithy", "chapel", "bedroom"],
            level: true, prop: false, layout: "single",
            params: { units: "m", up: "+Y", size: [12, 18], ceil: [2.4, 3.4] },
            doc: "a closed interior, one room per seed", tri_est: 42000 },
          { id: "interior/corridor", name: "corridor", variants: ["plain", "ruined"], level: true, prop: false,
            layout: "linear", params: { units: "m", up: "+Y", length: [8, 40] },
            doc: "a long corridor with doors", tri_est: 18000 },
          { id: "dungeon/hall", name: "hall", variants: ["stone", "mossy"], level: true, prop: false,
            layout: "grid", params: { units: "m", up: "+Y", rooms: [3, 9] },
            doc: "cellular dungeon hall", tri_est: 61000 },
        ] },
        { kit: "items", assets: [
          { id: "items/tool", name: "tool", variants: ["mug", "pen", "book", "hammer", "key"],
            level: false, prop: true, params: { scale: [0.05, 0.4] }, doc: "hand tools", tri_est: 1200 },
          { id: "items/consumable", name: "consumable", variants: ["plant", "bottle", "can", "apple"],
            level: false, prop: true, params: { scale: [0.06, 0.3] }, doc: "consumables", tri_est: 900 },
          { id: "items/gear", name: "gear", variants: ["lamp", "crate", "radio"],
            level: false, prop: true, params: { scale: [0.1, 0.6] }, doc: "gear", tri_est: 2400 },
          { id: "items/resource", name: "resource", variants: ["book", "scrap", "ingot"],
            level: false, prop: true, params: {}, doc: "resources", tri_est: 700 },
        ] },
      ],
      levels: ["dungeon/hall", "interior/corridor", "interior/room"],
      styles: ["tavern", "workshop", "cellar"],
      world_kits: ["items/tool", "items/consumable", "items/gear", "items/resource"],
    }),
    assetPreview: async () => bad("the mock has no asset previews"),
    renderDone: async (render_id, image_b64, w, h) => {
      log(`POST /api/world/render_done ${render_id} ${w}x${h} ${Math.round(((image_b64 || "").length * 3) / 4 / 1024)} kB`);
      return ok({ ok: true, render_id });
    },
    logs: async () => ok([
      { ts: Date.now() / 1000 - 12, level: "INFO", msg: "mock hub ready" },
      { ts: Date.now() / 1000 - 3, level: "INFO", msg: "world rev " + snapshot.rev },
    ]),
    memory: async () => ok([]),
    postMemory: async () => ok({ id: rid("m") }),
  };

  function applyToSnapshot(op) {
    if (!op || !op.id) { return; }
    const obj = snapshot.objects.find((o) => o.id === op.id);
    if (!obj) { return; }
    if (op.op === "move" && Array.isArray(op.pos)) { obj.pos = op.pos.slice(); }
    if (op.op === "rotate") { obj.yaw = op.yaw ?? obj.yaw; }
    if (op.op === "hide") { obj.hidden = true; }
    if (op.op === "show") { obj.hidden = false; }
    if (op.op === "lift") { obj.attached_to = "avatar"; }
    if (op.op === "drop") { obj.attached_to = null; }
  }

  // ---------------------------------------------------------------- the speech tape
  function speak(text, withLipSync = true) {
    const turn_id = rid("s");
    const samples = synthesize(text, Math.floor(Math.random() * 1000) + 1);
    const chunks = toChunks(samples);
    emit("speech_start", { turn_id, rate: TTS_RATE, voice: config.voice_name, lang: "en", text });
    chunks.forEach((bytes, i) => {
      // 100 ms apart so the 150 ms jitter buffer is genuinely fed in time
      later(i * 100, () => emit("speech_chunk", {
        turn_id, seq: i, pcm_b64: bytesToB64(bytes), frames: bytes.byteLength / 2,
      }));
    });
    later(chunks.length * 100 + 120, () => {
      emit("speech_end", { turn_id, seq: chunks.length, wav_url: null, ms: Math.round(samples.length / TTS_RATE * 1000) });
    });
    if (withLipSync) {
      later(400, () => emit("expression", { name: "happy", weight: 0.75, hold_ms: 2600 }));
      later(1100, () => emit("gesture", { name: "wave", ms: 2200, loop: false }));
      later(3300, () => emit("motion", { name: "action_greeting", source: "mock", weight: 1 }));
      later(9000, () => emit("motion", { name: "action_pickingup", source: "mock" }));
      later(2400, () => emit("head_look", { target: "mug_1" }));
      later(3600, () => emit("expression", { name: "surprised", weight: 0.6, hold_ms: 1400 }));
      later(4600, () => emit("head_look", { target: "camera" }));
    }
    return { turn_id, seconds: samples.length / TTS_RATE };
  }

  // ---------------------------------------------------------------- the scripted session
  function playTape() {
    emit("hello", { client_id: rid("c"), ts: Date.now() / 1000, rev: snapshot.rev });
    later(60, () => emit("state", health()));
    later(120, () => emit("config", { quality: config.quality, avatar: { url: api.avatarUrl(), bytes: 0 },
                                      camera: snapshot.camera, brain: { model: config.brain_model, provider: "openrouter" } }));
    later(220, () => emit("world_init", JSON.parse(JSON.stringify(snapshot))));
    later(700, () => {
      emit("note", { text: "mock world loaded - drag the mug, then press n for the navmesh", kind: "hint" });
      emit("log", { ts: Date.now() / 1000, level: "INFO", msg: "mock: level interior/room/office rev " + snapshot.rev });
    });
    // a scripted body moment
    later(1500, () => emit("expression", { name: "relaxed", weight: 0.5, hold_ms: 1800 }));
    later(2100, () => speak("Hello. I can see the desk from here.", true));

    // an own-eyes request: main.js answers with a JPEG, the mock logs the POST
    later(5200, () => emit("render_request", {
      render_id: "r7",
      camera: { pos: [0.9, 1.25, 0.4], look: [1.1, 0.75, -0.9], fov: 60, width: 640, height: 360 },
      deadline: Date.now() / 1000 + 8,
    }));

    // world patches from the agent side
    later(7400, () => emit("world_patch", { rev: snapshot.rev + 1, ops: [
      { op: "move", id: "mug_1", pos: [0.72, 0.75, -0.7] },
      { op: "rotate", id: "mug_1", yaw: 2.1 },
    ] }));
    later(8200, () => emit("tool_call", { turn_id: "scripted", id: "c-open", name: "open_object", args: { id: "crate_lid" } }));
    later(8600, () => emit("world_patch", { rev: snapshot.rev + 2, ops: [{ op: "open", id: "crate_lid" }] }));
    later(8800, () => emit("tool_result", { turn_id: "scripted", id: "c-open", name: "open_object", ok: true, summary: "crate lid open" }));
    later(9800, () => emit("world_patch", { rev: snapshot.rev + 3, ops: [
      { op: "spawn", object: { id: "gear_9", label: "spare radio", asset: "items/gear", variant: "radio",
                               glb_url: null, pos: [0.1, 0.02, 1.2], yaw: 0.6, size: [0.2, 0.12, 0.14],
                               mass: 1.1, kind: "prop", state: {}, hidden: false } },
      { op: "light", id: "lamp_1", on: false, intensity: 0.4 },
    ] }));
    later(10400, () => emit("world_patch", { rev: snapshot.rev + 4, ops: [{ op: "gesture", name: "point", ms: 1800 }] }));
    later(11000, () => emit("note", { text: "the lamp is off; say something to bring it back", kind: "warn" }));
    later(12000, () => emit("avatar", { x: 0.9, y: 0, z: -0.4, yaw: -1.4, scale: 1, look: "user" }));
    later(12100, () => emit("world_patch", { rev: snapshot.rev + 5, ops: [{ op: "avatar", x: 0.9, y: 0, z: -0.4, yaw: -1.4 }] }));
    later(13000, () => emit("expression", { name: "sad", weight: 0.8, hold_ms: 2200 }));
    later(13600, () => emit("gesture", { name: "dance", ms: 2600, loop: false }));
    later(14200, () => emit("motion", { name: "dance_dab", source: "mock" }));
    later(15000, () => emit("speech_start", { turn_id: "replay-demo", rate: TTS_RATE, voice: "female", lang: "en", text: "a replayed line" }));

    // keep the body alive afterwards: a new sentence and gesture every 18 s
    let n = 0;
    const repeat = () => {
      n += 1;
      const lines = [
        "The mug is on the left of the desk now.",
        "I opened the crate and looked inside.",
        "Someone is moving things around in here.",
      ];
      speak(lines[n % lines.length], true);
      later(2600, () => emit("gesture", { name: ["think", "nod", "shrug", "bow", "point"][n % 5], ms: 1800, loop: false }));
      later(3400, () => emit("expression", { name: ["happy", "surprised", "relaxed", "neutral"][n % 4], weight: 0.7, hold_ms: 2000 }));
      later(4200, () => emit("head_look", { target: ["mug_1", "camera", "user", "crate_2"][n % 4] }));
      const t = later(18000, repeat);
      return t;
    };
    later(19000, repeat);
  }

  const stream = {
    lastEventId: 0,
    online: false,
    reconnects: 0,
    onEvent: () => {},
    onStatus: () => {},
    emit,
    start() {
      stream.online = true;
      stream.onStatus(true, "mock");
      listeners.push((type, data, id) => {
        stream.lastEventId = Number(id) || stream.lastEventId;
        stream.onEvent(type, data, id);
      });
      playTape();
      return stream;
    },
    stop() {
      for (const t of timers) { clearTimeout(t); }
      timers.length = 0;
      stream.online = false;
      stream.onStatus(false, "mock stopped");
    },
    // the mock also fakes a dropped connection once, to show the offline banner and the reconnect
    simulateDrop(ms = 26000) {
      later(ms, () => {
        stream.online = false;
        stream.onStatus(false, "mock drop");
        later(1400, () => {
          stream.online = true;
          stream.onStatus(true, "mock back");
          emit("note", { text: "stream reconnected (mock)", kind: "hint" });
        });
      });
    },
  };

  return { api, stream, snapshot, config, speak, health, log };
}
