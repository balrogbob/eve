// controls.js - the engine controls drawer.
//
// Every control the contract asks for, in the contract's groups: omni base url, brain provider
// plus base url plus api key plus a model picker fed by GET /api/models (with refresh and a
// manual entry field), the whole quality group with the low/medium/high/ultra preset row, the
// VRM picker (file input, drag-drop to PUT /api/file?name=avatar.vrm, and "use stored avatar"),
// the world group fed by GET /api/assets/kits, the audio group (devices from GET /api/health plus
// the browser's own list, TTS voice, VAD slider), and the agency group. Writes go through
// POST /api/config; the server stays authoritative, so syncFromConfig() re-reads the drawer after
// a config event but never overwrites a field the user is editing.

import { QUALITY_DEFAULTS, QUALITY_PRESETS, normalizeQuality } from "./renderer.js";

const TONE_OPTIONS = ["aces", "agx", "neutral", "reinhard", "cineon", "linear", "none"];

function el(tag, attrs = {}, kids) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) { continue; }
    if (k === "class") { node.className = v; }
    else if (k === "text") { node.textContent = String(v); }
    else { node.setAttribute(k, String(v)); }
  }
  for (const kid of [].concat(kids || [])) {
    if (kid === null || kid === undefined) { continue; }
    node.appendChild(typeof kid === "string" ? document.createTextNode(kid) : kid);
  }
  return node;
}

export function createControls(ctx) {
  const { api, ui, engine, avatar, world, level, mic } = ctx;
  const onQualityChange = ctx.onQualityChange || (() => {});
  const onConfigSaved = ctx.onConfigSaved || (() => {});
  const body = ui.dom.drawerBody;
  const fields = new Map();
  const controls = {};
  let assetSelect = null;      // level-capable asset ids, filled from GET /api/assets/kits
  let variantSelect = null;    // legal variants of the selected asset
  const state = {
    config: {},
    kits: null,
    levels: [],               // level-capable asset ids, sorted, from GET /api/assets/kits
    byId: new Map(),          // asset id -> catalogue entry
    propIds: [],              // assets the world may scatter as manipulable props
    models: [],
    dirty: new Set(),
    devices: { input: [], output: [] },
  };

  function focused(node) {
    const active = document.activeElement;
    return !!(active && node && (active === node || node.contains(active)));
  }

  function add(labelText, key, node, hint) {
    const row = el("div", { class: "f" }, [el("label", { text: labelText, for: key || "" }), node]);
    if (hint) { row.appendChild(el("span", { class: "hint", text: hint })); }
    fields.set(key, { node, label: labelText, row });
    return row;
  }

  function input(kind, key, attrs = {}, valueKind) {
    const node = el("input",
                    Object.assign({ type: kind === "range" ? "range" : kind, id: `cfg-${key}`, "data-key": key }, attrs));
    if (valueKind) { node.dataset.kind = valueKind; }
    return node;
  }

  function select(key, options, attrs = {}) {
    const node = el("select", Object.assign({ id: `cfg-${key}`, "data-key": key }, attrs));
    for (const [value, label] of options) {
      node.appendChild(el("option", { value, text: label === undefined ? value : label }));
    }
    return node;
  }

  function check(key, label) {
    const box = el("input", { type: "checkbox", id: `cfg-${key}`, "data-key": key });
    const row = el("div", { class: "f inline" }, [box, el("label", { text: label, for: `cfg-${key}` })]);
    fields.set(key, { node: box, label, row });
    return row;
  }

  function group(title, kids) {
    const fs = el("fieldset", {}, [el("legend", { text: title })].concat(kids));
    body.appendChild(fs);
    return fs;
  }

  // ---------------------------------------------------------------- value plumbing
  function setValue(key, value) {
    const f = fields.get(key);
    if (!f) { return; }
    if (focused(f.node)) { return; }               // do not fight the user's fingers
    const node = f.node;
    if (node.type === "checkbox") { node.checked = !!value; }
    else if (node.tagName === "SELECT") { node.value = String(value ?? ""); }
    else { node.value = value === null || value === undefined ? "" : String(value); }
    if (node.dataset.echo) { node.dataset.echo = String(value ?? ""); }
  }

  function getValue(key) {
    const f = fields.get(key);
    if (!f) { return undefined; }
    const node = f.node;
    if (node.type === "checkbox") { return !!node.checked; }
    if (node.dataset.kind === "int") { return Math.round(Number(node.value || 0)); }
    if (node.dataset.kind === "float") { return Number(node.value || 0); }
    return node.value;
  }

  function readQualityFromDrawer() {
    const q = {};
    for (const key of Object.keys(QUALITY_DEFAULTS)) {
      const f = fields.get(key);
      if (!f) { continue; }
      q[key] = f.node.type === "checkbox" ? f.node.checked
        : (f.node.dataset.kind === "int" ? Math.round(Number(f.node.value || 0)) : Number(f.node.value));
      if (key === "background" || key === "tone_mapping") { q[key] = f.node.value; }
    }
    return normalizeQuality(q);
  }

  function writeQualityToDrawer(q) {
    for (const key of Object.keys(QUALITY_DEFAULTS)) {
      const f = fields.get(key);
      if (!f) { continue; }
      setValue(key, q[key]);
    }
  }

  // ---------------------------------------------------------------- build the drawer
  function build() {
    body.textContent = "";
    fields.clear();

    // ---- omni (the local body model)
    group("body (omni)", [
      add("base url", "omni_base_url", input("text", "omni_base_url", { placeholder: "http://127.0.0.1:9931/v1" }),
          "takes effect after Restart omni"),
      add("model", "omni_model", input("text", "omni_model")),
      add("port", "omni_port", input("number", "omni_port", { min: "1", max: "65535" }, "int")),
      add("device", "omni_device", input("text", "omni_device", { placeholder: "Vulkan0" })),
      add("context", "omni_ctx", input("number", "omni_ctx", { min: "512", max: "262144", step: "512" }, "int")),
    ]);

    // ---- brain
    const providerSelect = select("brain_provider", [
      ["openrouter", "openrouter"], ["openai", "openai"], ["zai", "zai"], ["opencode", "opencode"],
      ["custom", "custom"],
    ]);
    fields.set("brain_provider", { node: providerSelect, label: "provider", row: null });
    const modelSelect = select("brain_model", [["", "(none loaded)"]]);
    modelSelect.id = "cfg-brain_model";
    fields.set("brain_model", { node: modelSelect, label: "model", row: null });
    const modelManual = input("text", "brain_model_manual", { placeholder: "or type a model id" });
    modelManual.dataset.key = "brain_model";
    fields.set("brain_model_manual", { node: modelManual, label: "model (manual)", row: null });
    const refreshBtn = el("button", { class: "mini", type: "button", text: "refresh models" });
    refreshBtn.addEventListener("click", () => controls.refreshModels(true));
    const modelRow = el("div", { class: "f" }, [el("label", { text: "model" }),
      el("div", { class: "pair" }, [modelSelect, refreshBtn])]);
    const keyInput = input("password", "brain_api_key", { placeholder: "(unchanged)" });
    const keyBtn = el("button", { class: "mini", type: "button", text: "set key" });
    keyBtn.addEventListener("click", async () => {
      const value = keyInput.value.trim();
      if (!value) { ui.toast("type an api key first", "warn"); return; }
      const res = await api.setKey(value);
      if (res.ok) {
        keyInput.value = "";
        keyInput.placeholder = "(stored)";
        ui.toast("brain api key stored", "hint");
        controls.refreshModels(true);
      } else { ui.toast(`could not store the key: ${res.error}`, "error"); }
    });
    group("brain (remote)", [
      add("provider", "brain_provider", providerSelect),
      add("base url", "brain_base_url", input("text", "brain_base_url", { placeholder: "https://..." })),
      el("div", { class: "f" }, [el("label", { text: "api key" }), el("div", { class: "pair" }, [keyInput, keyBtn])]),
      modelRow,
      add("manual id", "brain_model_manual", modelManual),
      add("max msgs", "brain_max_msgs", input("number", "brain_max_msgs", { min: "2", max: "200" }, "int")),
      add("temperature", "brain_temperature",
        input("range", "brain_temperature", { min: "0", max: "2", step: "0.05" }, "float")),
    ]);

    // ---- quality
    const presetRow = el("div", { class: "f wide" }, [
      el("label", { text: "preset" }),
      el("div", { class: "presets" }, ["low", "medium", "high", "ultra"].map((name) => {
        const btn = el("button", { class: "mini", type: "button", text: name, "data-preset": name });
        btn.addEventListener("click", () => applyPreset(name));
        return btn;
      })),
    ]);
    const q = engine.quality;
    const rangeField = (label, key, min, max, step, kind) => {
      const node = input("range", key, { min, max, step });
      node.dataset.kind = kind;
      const readout = el("span", { class: "val", text: String(q[key]) });
      node.addEventListener("input", () => {
        readout.textContent = String(node.value);
        liveQuality();
      });
      const row = el("div", { class: "f" }, [el("label", { text: label, for: `cfg-${key}` }),
                                             el("div", { class: "pair" }, [node, readout])]);
      fields.set(key, { node, label, row, readout });
      return row;
    };
    const qualityKids = [
      presetRow,
      rangeField("pixel ratio cap", "pixel_ratio_cap", "0.5", "3", "0.05", "float"),
      rangeField("resolution scale", "resolution_scale", "0.4", "1.5", "0.05", "float"),
      rangeField("fps cap", "fps_cap", "0", "120", "1", "int"),
      check("shadows", "shadows"),
      add("shadow map", "shadow_map", select("shadow_map", [["512", "512"], ["1024", "1024"], ["2048", "2048"], ["4096", "4096"]])),
      add("msaa", "msaa", select("msaa", [["0", "0 (off)"], ["2", "2"], ["4", "4"], ["8", "8"]])),
      add("tone mapping", "tone_mapping", select("tone_mapping", TONE_OPTIONS.map((t) => [t, t]))),
      check("bloom", "bloom"),
      check("outline", "outline"),
      check("spring bones", "spring_bones"),
      rangeField("anisotropy", "anisotropy", "1", "16", "1", "int"),
      add("background", "background", input("text", "background", { placeholder: "#0c0c10", pattern: "#[0-9a-fA-F]{3,8}" })),
      check("fog", "fog"),
      check("navmesh visible", "navmesh_visible"),
      check("show grid", "show_grid"),
    ];
    for (const key of ["shadows", "bloom", "outline", "spring_bones", "fog", "navmesh_visible", "show_grid"]) {
      const f = fields.get(key);
      if (f) { f.node.addEventListener("change", () => liveQuality()); }
    }
    for (const key of ["shadow_map", "msaa", "tone_mapping", "background"]) {
      const f = fields.get(key);
      if (f) { f.node.addEventListener("change", () => liveQuality()); }
    }
    group("quality", qualityKids);

    // ---- avatar / vrm
    const fileInput = el("input", { type: "file", id: "vrm-file", accept: ".vrm,application/octet-stream" });
    fileInput.addEventListener("change", () => {
      const file = fileInput.files && fileInput.files[0];
      if (file) { controls.uploadVrm(file); }
    });
    const drop = el("div", { class: "drop", text: "drop a .vrm here, or choose one below" });
    drop.addEventListener("dragover", (ev) => { ev.preventDefault(); drop.classList.add("over"); });
    drop.addEventListener("dragleave", () => drop.classList.remove("over"));
    drop.addEventListener("drop", (ev) => {
      ev.preventDefault();
      drop.classList.remove("over");
      const file = ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files[0];
      if (file) { controls.uploadVrm(file); }
    });
    const storedUrl = el("input", { type: "text", id: "vrm-url", placeholder: "/api/avatar or ./samples/xxx.vrm" });
    const useStored = el("button", { class: "mini", type: "button", text: "use stored avatar" });
    useStored.addEventListener("click", () => avatar.loadUrl(api.avatarUrl()));
    const useUrl = el("button", { class: "mini", type: "button", text: "load url" });
    useUrl.addEventListener("click", () => {
      const url = storedUrl.value.trim();
      if (url) { avatar.loadUrl(url); }
    });
    const samplesBox = el("div", { class: "kitlist", id: "vrm-samples" });
    const avatarInfo = el("div", { class: "hint", id: "vrm-info", text: "no avatar: drawing the placeholder capsule" });
    group("avatar (vrm)", [
      el("div", { class: "f wide" }, [drop]),
      el("div", { class: "f wide" }, [fileInput]),
      el("div", { class: "f" }, [el("label", { text: "stored / url" }),
        el("div", { class: "pair" }, [storedUrl, useStored, useUrl])]),
      el("div", { class: "f wide" }, [el("label", { text: "samples" }), samplesBox]),
      el("div", { class: "f wide" }, [avatarInfo]),
    ]);

    // ---- world
    assetSelect = select("world_asset", []);
    variantSelect = select("world_variant", []);
    assetSelect.addEventListener("change", () => {
      fillVariants(String(assetSelect.value || ""), "");
      state.dirty.add("world_asset");
    });
    const kitList = el("div", { class: "kitlist", id: "kit-list", text: "loading kits..." });
    const worldKids = [
      el("div", { class: "f" }, [el("label", { text: "asset" }), assetSelect]),
      el("div", { class: "f" }, [el("label", { text: "variant" }), variantSelect]),
      add("seed", "world_seed", input("number", "world_seed", { min: "0", max: "999999" }, "int")),
      add("prop count", "world_prop_count", input("number", "world_prop_count", { min: "0", max: "64" }, "int")),
      add("prop kits", "world_props", input("text", "world_props", { placeholder: "items/tool,items/consumable" })),
      check("world_encounters", "encounters"),
      el("div", { class: "f wide" }, [el("label", { text: "kits from the server" }), kitList]),
    ];
    const loadBtn = el("button", { class: "wide", type: "button", text: "Load world (can take seconds)" });
    loadBtn.addEventListener("click", () => controls.loadWorld(loadBtn));
    worldKids.push(el("div", { class: "f wide" }, [loadBtn]));
    fields.set("world_asset", { node: assetSelect, label: "asset", row: null });
    fields.set("world_variant", { node: variantSelect, label: "variant", row: null });
    group("world", worldKids);

    // ---- audio
    const micSelect = select("mic_device", [["", "system default"]]);
    const outSelect = select("output_device", [["", "system default"]]);
    const voiceSelect = select("voice_name", [["female", "female"], ["male", "male"]]);
    fields.set("mic_device", { node: micSelect, label: "microphone", row: null });
    fields.set("output_device", { node: outSelect, label: "output", row: null });
    fields.set("voice_name", { node: voiceSelect, label: "tts voice", row: null });
    const audioKids = [
      el("div", { class: "f" }, [el("label", { text: "microphone" }),
        el("div", { class: "pair" }, [micSelect, (() => {
          const b = el("button", { class: "mini", type: "button", text: "rescan" });
          b.addEventListener("click", () => controls.refreshDevices());
          return b;
        })()])]),
      el("div", { class: "f" }, [el("label", { text: "output" }), outSelect]),
      el("div", { class: "f" }, [el("label", { text: "tts voice" }), voiceSelect]),
      add("tts lang", "voice_lang", input("text", "voice_lang", { placeholder: "en" })),
      add("asr lang", "asr_lang", input("text", "asr_lang", { placeholder: "English" })),
      add("vad gain", "vad_gain", input("range", "vad_gain", { min: "0", max: "30", step: "0.5" }, "float")),
      add("barge gain", "barge_gain", input("range", "barge_gain", { min: "0", max: "40", step: "0.5" }, "float")),
      add("max utterance s", "max_utter_s", input("number", "max_utter_s", { min: "2", max: "120" }, "int")),
      check("loopback_enabled", "also listen to desktop audio"),
    ];
    group("audio", audioKids);

    // ---- agency and sight
    group("agency and sight", [
      add("action policy", "action_policy", select("action_policy", [["ask", "ask"], ["auto", "auto"], ["off", "off"]])),
      add("screen watch s", "screen_watch_s", input("range", "screen_watch_s", { min: "0", max: "120", step: "1" }, "float")),
      check("auto_speak", "read replies aloud (auto speak)"),
      check("barge_in", "let the mic interrupt speech"),
      add("vision max width", "vision_max_w", input("number", "vision_max_w", { min: "320", max: "3840" }, "int")),
      add("log level", "log_level", select("log_level", [["DEBUG", "DEBUG"], ["INFO", "INFO"], ["WARNING", "WARNING"], ["ERROR", "ERROR"]])),
    ]);

    for (const [, f] of fields) {
      const node = f.node;
      const mark = () => { state.dirty.add(node.dataset.key || node.id); };
      node.addEventListener("change", mark);
      node.addEventListener("input", mark);
    }
    return controls;
  }

  function applyPreset(name) {
    const preset = QUALITY_PRESETS[name];
    if (!preset) { return; }
    const next = normalizeQuality(Object.assign({}, engine.quality, preset));
    writeQualityToDrawer(next);
    onQualityChange(next, { preset: name });
    ui.toast(`quality preset: ${name}`, "hint", 2600);
    state.dirty.add("quality");
  }

  let liveTimer = 0;
  function liveQuality() {
    const q = readQualityFromDrawer();
    onQualityChange(q, { source: "drawer" });
    clearTimeout(liveTimer);
    liveTimer = setTimeout(() => {
      controls.save({ quality: q }, { quiet: true });
    }, 700);
  }

  // ---------------------------------------------------------------- config round trips
  controls.syncFromConfig = function syncFromConfig(cfg = {}) {
    state.config = Object.assign({}, state.config, cfg);
    for (const [key, f] of fields) {
      if (key === "quality") { continue; }
      if (cfg[key] === undefined) { continue; }
      setValue(key, cfg[key]);
      if (f.readout) { f.readout.textContent = String(cfg[key]); }
    }
    if (cfg.quality) { writeQualityToDrawer(normalizeQuality(cfg.quality)); }
    // a config event can move world_asset under the user: rebuild the legal variant list with it
    if (cfg.world_asset && assetSelect && String(cfg.world_asset) !== String(assetSelect.value)) {
      if (!focused(assetSelect)) {
        const has = [...assetSelect.options].some((o) => o.value === String(cfg.world_asset));
        if (has) { assetSelect.value = String(cfg.world_asset); }
        fillVariants(String(assetSelect.value || ""), cfg.world_variant ? String(cfg.world_variant) : "");
      }
    } else if (cfg.world_variant && variantSelect && !focused(variantSelect)) {
      const legal = [...variantSelect.options].some((o) => o.value === String(cfg.world_variant));
      if (legal) { variantSelect.value = String(cfg.world_variant); }
    }
    if (cfg.brain_api_key) {
      const keyInput = fields.get("brain_api_key");
      if (keyInput && !focused(keyInput.node)) { keyInput.node.placeholder = `stored ${cfg.brain_api_key}`; }
    }
    state.dirty.clear();
    return controls;
  };

  controls.syncQuality = (q) => writeQualityToDrawer(normalizeQuality(q));

  controls.collect = function collect() {
    const patch = {};
    for (const [key, f] of fields) {
      if (!key || key.startsWith("brain_model_manual")) { continue; }
      const value = getValue(key);
      if (value === undefined || value === "") {
        if (["omni_base_url", "brain_base_url", "mic_device", "output_device"].includes(key)) { patch[key] = ""; }
        continue;
      }
      patch[key] = value;
    }
    if (fields.has("brain_model_manual")) {
      const manual = String(getValue("brain_model_manual") || "").trim();
      if (manual) { patch.brain_model = manual; }
    }
    patch.quality = readQualityFromDrawer();
    return patch;
  };

  controls.save = async function save(patch, opts = {}) {
    const res = await api.postConfig(patch);
    if (!res.ok) {
      if (!opts.quiet) { ui.toast(`config not saved: ${res.error}`, "error", 6000); }
      return res;
    }
    state.dirty.clear();
    if (res.data && res.data.restart_needed) {
      ui.toast("omni settings changed: press Restart omni to apply", "warn", 8000);
    }
    if (res.data && res.data.quality) { controls.syncFromConfig(res.data); }
    onConfigSaved(res.data || patch);
    if (!opts.quiet) { ui.toast("config applied", "hint", 2200); }
    return res;
  };

  controls.applyAll = function applyAll() {
    const patch = controls.collect();
    return controls.save(patch);
  };

  // ---------------------------------------------------------------- async fillers
  controls.refreshModels = async function refreshModels(verbose = false) {
    const res = await api.models();
    const list = (res.ok && Array.isArray(res.data)) ? res.data
      : (res.data && Array.isArray(res.data.models)) ? res.data.models : [];
    state.models = list;
    const node = fields.get("brain_model").node;
    const current = String(state.config.brain_model || "");
    node.textContent = "";
    node.appendChild(el("option", { value: "", text: list.length ? "(pick one)" : "(none available)" }));
    for (const item of list) {
      const id = typeof item === "string" ? item : (item.id || "");
      if (!id) { continue; }
      const label = typeof item === "string" ? item
        : `${item.label || id}${item.context ? ` ctx ${item.context}` : ""}${item.tool_calling ? " tools" : ""}`;
      node.appendChild(el("option", { value: id, text: label }));
    }
    if (current) { node.value = current; }
    if (verbose) {
      if (!res.ok) { ui.toast(`models: ${res.error}`, "warn", 6000); }
      else { ui.toast(`${list.length} models from the brain`, "hint", 3000); }
    }
    return list;
  };

  // the two selects in the world group: asset ids that can be built as a level, then only the
  // variants that asset actually accepts (a variant the server does not know is a POST /api/
  // world/load 400, so it must never be offered)
  // Procibattle params look like {units:"m", size:{default:0, choices:[], doc:"the side in metres"}}
  function fmtParams(params) {
    if (!params || typeof params !== "object") { return ""; }
    const bits = [];
    for (const [key, value] of Object.entries(params)) {
      if (value && typeof value === "object" && !Array.isArray(value)) {
        const shown = value.default !== undefined ? value.default
          : (value.choices !== undefined ? [].concat(value.choices).join("/") : "");
        bits.push(`${key}=${shown}`);
      } else {
        bits.push(`${key}=${Array.isArray(value) ? value.join("/") : value}`);
      }
    }
    return bits.join(", ");
  }

  function fmtParamDocs(params) {
    if (!params || typeof params !== "object") { return ""; }
    const docs = [];
    for (const [key, value] of Object.entries(params)) {
      if (value && typeof value === "object" && value.doc) { docs.push(`${key}: ${value.doc}`); }
    }
    const text = docs.join(" | ");
    return text.length > 320 ? `${text.slice(0, 320)}...` : text;
  }

  function fillVariants(assetId, want) {
    if (!variantSelect) { return; }
    const entry = state.byId.get(assetId);
    const raw = entry && Array.isArray(entry.variants) ? entry.variants : [];
    const variants = raw.map((v) => String(v)).filter((v) => !!v);
    variantSelect.textContent = "";
    if (!variants.length) {
      variantSelect.appendChild(el("option", { value: "", text: "(no variant)" }));
      variantSelect.title = entry && entry.doc ? String(entry.doc) : "this asset takes no variant";
      return;
    }
    for (const v of variants) { variantSelect.appendChild(el("option", { value: v, text: v })); }
    const chosen = variants.includes(String(want || "")) ? String(want) : variants[0];
    variantSelect.value = chosen;
    variantSelect.title = `legal variants of ${assetId}: ${variants.join(", ")}` +
      (entry && entry.doc ? ` | ${entry.doc}` : "");
  }

  function fillAssets(wantAsset, wantVariant) {
    if (!assetSelect) { return; }
    const ids = state.levels.length ? state.levels : [...state.byId.keys()].sort();
    const previous = String(assetSelect.value || "");
    assetSelect.textContent = "";
    for (const id of ids) {
      const entry = state.byId.get(id) || {};
      const option = el("option", { value: id, text: id });
      const bits = [];
      if (entry.name && entry.name !== id) { bits.push(`name: ${entry.name}`); }
      if (entry.variants && entry.variants.length) { bits.push(`variants: ${entry.variants.join(", ")}`); }
      const p = fmtParams(entry.params);
      if (p) { bits.push(`params: ${p}`); }
      if (entry.tri_est) { bits.push(`~${entry.tri_est} triangles`); }
      if (entry.doc) { bits.push(String(entry.doc)); }
      const docs = fmtParamDocs(entry.params);
      if (docs) { bits.push(docs); }
      option.title = bits.join(" | ");
      assetSelect.appendChild(option);
    }
    if (!assetSelect.options.length) { return; }
    const wanted = [String(wantAsset || ""), previous].find((v) => v && [...assetSelect.options].some((o) => o.value === v)) ||
      assetSelect.options[0].value;
    assetSelect.value = wanted;
    fillVariants(wanted, wantVariant);
    state.dirty.delete("world_asset");
    state.dirty.delete("world_variant");
  }

  // main.js calls this with the built level from the snapshot so the drawer shows the truth
  controls.preselectWorld = function preselectWorld(asset, variant) {
    if (asset) { state.config.world_asset = asset; }
    if (variant) { state.config.world_variant = variant; }
    fillAssets(String(asset || state.config.world_asset || ""), String(variant || state.config.world_variant || ""));
    return controls;
  };

  controls.worldChoice = function worldChoice() {
    const asset = String(assetSelect ? assetSelect.value : state.config.world_asset || "");
    const entry = state.byId.get(asset);
    const legal = entry && Array.isArray(entry.variants) ? entry.variants.map(String) : [];
    let variant = String(variantSelect ? variantSelect.value : state.config.world_variant || "");
    const asked = variant;
    let corrected = false;
    if (legal.length && !legal.includes(variant)) {
      variant = legal[0];
      corrected = true;
      if (variantSelect) { variantSelect.value = variant; }
      ui.activity(`"${asset}" has no variant "${asked}"; using ${variant}`, "warn");
    }
    return { asset, variant, asked, corrected, legal };
  };

  controls.refreshKits = async function refreshKits() {
    const res = await api.kits();
    const listBox = document.getElementById("kit-list");
    if (!res.ok || !res.data) {
      if (listBox) { listBox.textContent = `kits unavailable: ${res.error}`; }
      ui.activity(`GET /api/assets/kits failed: ${res.error}`, "warn");
      ui.toast(`kits unavailable: ${res.error}`, "warn", 6000);
      return [];
    }
    const data = res.data;
    state.kits = data;
    state.byId = new Map();
    const kits = Array.isArray(data.kits) ? data.kits : [];
    for (const kit of kits) {
      for (const asset of kit.assets || []) {
        if (asset && asset.id) { state.byId.set(String(asset.id), Object.assign({ kit: kit.kit }, asset)); }
      }
    }
    // level-capable ids: the server's levels list is authoritative; derive it if it is absent
    let levels = Array.isArray(data.levels) ? data.levels.map((x) => String(x)) : [];
    if (!levels.length) {
      levels = [...state.byId.values()]
        .filter((a) => a.level === true || (a.level === undefined && a.prop !== true))
        .map((a) => String(a.id));
    }
    state.levels = [...new Set(levels)].sort();
    // prop kits: entries the server marks prop-capable. world_kits holds kit *names*, so entries
    // whose kit is named there come first, then the rest alphabetically.
    const worldKits = Array.isArray(data.world_kits) ? data.world_kits.map((x) => String(x)) : [];
    const propEntries = [...state.byId.values()].filter((a) => a.prop === true);
    propEntries.sort((a, b) => {
      const rank = (e) => (worldKits.includes(String(e.kit)) ? 0 : 1);
      return rank(a) - rank(b) || String(a.id).localeCompare(String(b.id));
    });
    state.propIds = propEntries.map((a) => String(a.id));
    const propIds = state.propIds;

    fillAssets(String(state.config.world_asset || ""), String(state.config.world_variant || ""));
    const propsField = fields.get("world_props");
    if (propsField) {
      // the field keeps the user's own list; the catalogue only fills the placeholder and the tip
      const sample = propIds.slice(0, 8);
      propsField.node.placeholder = sample.length ? `${sample.join(",")}${propIds.length > sample.length ? ` (+${propIds.length - sample.length} more)` : ""}` : "items/tool";
      propsField.node.title = propIds.length
        ? `${propIds.length} prop-capable asset(s): ${propIds.slice(0, 40).join(", ")}${propIds.length > 40 ? " ..." : ""}`
        : "comma separated asset ids the world may scatter as props";
    }

    if (listBox) {
      listBox.textContent = "";
      for (const kit of kits) {
        for (const asset of kit.assets || []) {
          if (!asset || !asset.id) { continue; }
          const tags = [asset.level ? "level" : "", asset.prop ? "prop" : "",
                        asset.tri_est ? `~${asset.tri_est} tri` : ""].filter(Boolean).join(" ");
          const variants = Array.isArray(asset.variants) ? asset.variants : [];
          const row = el("div", { text: `${asset.id}${variants.length ? ` (${variants.join(",")})` : ""}${tags ? `  [${tags}]` : ""}` });
          const bits = [];
          if (asset.name) { bits.push(`name: ${asset.name}`); }
          const p = fmtParams(asset.params);
          if (p) { bits.push(`params: ${p}`); }
          const docs = fmtParamDocs(asset.params);
          if (docs) { bits.push(docs); }
          if (asset.doc) { bits.push(String(asset.doc)); }
          row.title = bits.filter(Boolean).join(" | ") || String(asset.id);
          row.addEventListener("click", () => {
            const id = String(asset.id);
            if (state.levels.includes(id)) {
              assetSelect.value = id;
              fillVariants(id, "");
              ui.toast(`picked ${id} (${variantSelect.value || "no variant"}) - press Load world`, "hint", 4000);
            } else {
              const field = fields.get("world_props");
              if (field && !String(field.node.value || "").split(",").map((s) => s.trim()).includes(id)) {
                field.node.value = `${field.node.value || ""}${field.node.value ? "," : ""}${id}`;
              }
              ui.toast(`${id} is a prop asset: added to the prop kits field`, "hint", 4000);
            }
            state.dirty.add("world_asset");
          });
          listBox.appendChild(row);
        }
      }
      if (!kits.length) { listBox.textContent = "the catalogue is empty"; }
      listBox.title = `${state.levels.length} level assets, ${propIds.length} prop assets`;
    }
    ui.activity(`kits: ${state.levels.length} level asset(s)${state.levels.length <= 8 ? ` (${state.levels.join(", ")})` : ""}, ` +
                `${propIds.length} prop asset(s)`, "info");
    return state.levels;
  };

  controls.refreshDevices = async function refreshDevices() {
    const [health, browser] = await Promise.all([api.health(), mic ? mic.devices() : Promise.resolve([])]);
    const inputs = [];
    const outputs = [];
    const loops = [];
    const audio = health.ok && health.data ? (health.data.audio || {}) : {};
    const devices = audio.devices || {};
    const push = (list, id, label) => { if (id || label) { list.push({ id: String(id || label), label: String(label || id) }); } };
    // the server reports native devices under audio.devices.capture / .playback / .loopback;
    // older builds used flat audio.mic / audio.output lists, so accept both
    for (const d of [].concat(devices.capture || audio.mic || [])) { push(inputs, d.id || d, d.name || d.label || d); }
    for (const d of [].concat(devices.playback || audio.output || [])) { push(outputs, d.id || d, d.name || d.label || d); }
    for (const d of [].concat(devices.loopback || audio.loopback || [])) { push(loops, d.id || d, d.name || d.label || d); }
    for (const d of browser) { push(inputs, d.deviceId || d.id, d.label); }
    state.devices = { input: inputs, output: outputs, loopback: loops };
    const fill = (key, list) => {
      const node = fields.get(key).node;
      const current = String(node.value || state.config[key] || "");
      node.textContent = "";
      node.appendChild(el("option", { value: "", text: "system default" }));
      const seen = new Set([""]);
      for (const item of list) {
        if (seen.has(item.id)) { continue; }
        seen.add(item.id);
        const option = el("option", { value: item.id, text: item.label });
        node.appendChild(option);
        // the server also accepts a name substring, so offer that as the value when the id is huge
        if (item.label && !seen.has(item.label)) {
          seen.add(item.label);
          node.appendChild(el("option", { value: item.label, text: `${item.label} (by name)` }));
        }
      }
      if (current) { node.value = current; }
      node.title = `${list.length} device(s) from /api/health${browser.length ? ` plus ${browser.length} from the browser` : ""}`;
    };
    fill("mic_device", inputs);
    fill("output_device", outputs);
    const loopField = fields.get("loopback_device");
    if (loopField) {
      loopField.node.textContent = "";
      loopField.node.appendChild(el("option", { value: "", text: "system default" }));
      for (const item of loops) { loopField.node.appendChild(el("option", { value: item.id, text: item.label })); }
    }
    return state.devices;
  };

  controls.refreshSamples = async function refreshSamples() {
    const box = document.getElementById("vrm-samples");
    if (!box) { return []; }
    let manifest = null;
    try {
      const res = await fetch("./samples/manifest.json", { cache: "no-store" });
      if (res.ok) { manifest = await res.json(); }
    } catch (e) { /* no manifest: that is fine */ }
    const list = manifest && Array.isArray(manifest.vrm) ? manifest.vrm : [];
    box.textContent = "";
    if (!list.length) {
      box.appendChild(el("div", { text: "no samples on disk - run scripts/fetch_assets.ps1" }));
      return [];
    }
    for (const item of list) {
      const row = el("div", { text: `${item.name} (${(item.bytes / 1048576).toFixed(1)} MB)` });
      row.addEventListener("click", () => controls.loadSample(item.url, item.name));
      box.appendChild(row);
    }
    return list;
  };

  controls.loadSample = function loadSample(url, name) {
    const urlField = document.getElementById("vrm-url");
    if (urlField) { urlField.value = url; }
    return avatar.loadUrl(url, name);
  };

  controls.uploadVrm = async function uploadVrm(file) {
    if (!/\.vrm$/i.test(file.name)) {
      ui.toast("that is not a .vrm file", "warn");
      return false;
    }
    ui.toast(`uploading ${file.name} (${(file.size / 1048576).toFixed(1)} MB)`, "hint", 3000);
    let bytes;
    try { bytes = await file.arrayBuffer(); }
    catch (e) { ui.toast(`could not read ${file.name}`, "error"); return false; }
    // show it right away, then try to store it server side
    await avatar.loadBytes(bytes, file.name);
    const info = document.getElementById("vrm-info");
    if (info) {
      info.textContent = `${file.name}, ${(file.size / 1048576).toFixed(1)} MB, VRM ${avatar.spec}` +
        (avatar.meta && avatar.meta.author ? `, by ${avatar.meta.author}` : "");
    }
    const res = await api.uploadFile("avatar.vrm", bytes);
    if (!res.ok) {
      ui.toast(`avatar shows locally but was not stored: ${res.error}`, "warn", 7000);
    } else {
      ui.toast(`avatar stored at ${api.avatarUrl()}`, "hint", 4000);
      if (info) { info.textContent += `; stored at ${api.avatarUrl()}`; }
    }
    return true;
  };

  controls.loadWorld = async function loadWorld(btn) {
    const choice = controls.worldChoice();
    const patch = controls.collect();
    const body = {
      asset: choice.asset,
      variant: choice.variant,
      seed: patch.world_seed,
      difficulty: "normal",
      encounters: !!patch.world_encounters,
      prop_count: patch.world_prop_count,
    };
    // The contract's props array is only sent when the user actually changed the kit list: the
    // server already reads world_prop_kits from config, and a build that is handed a props array
    // it does not recognise scatters nothing (verified live: the same asset/variant/seed gives 8
    // props without the key and 0 with it). If it was changed we send it and let the empty build
    // speak for itself, which is what adoptWorld warns about.
    const stored = String(state.config.world_props || "").replace(/\s+/g, "");
    const wanted = String(patch.world_props || "").replace(/\s+/g, "");
    const props = wanted.split(",").map((s) => s.trim()).filter(Boolean);
    if (wanted && wanted !== stored) { body.props = props; }
    ui.activity(`POST /api/world/load ${body.asset}/${body.variant} seed=${body.seed} ` +
                `props=${body.prop_count}${body.props ? ` from [${body.props.join(", ")}]` : " (server kits)"}`, "world");
    if (btn) { btn.disabled = true; btn.textContent = "building..."; }
    const saved = await api.postConfig({
      world_asset: body.asset, world_variant: body.variant, world_seed: body.seed,
      world_props: String(patch.world_props || ""), world_prop_count: body.prop_count,
      world_encounters: !!body.encounters,
    });
    if (!saved.ok) {
      ui.activity(`POST /api/config (world keys) failed: ${saved.error}`, "warn");
      ui.toast(`world settings not saved: ${saved.error}`, "warn", 6000);
    }
    const res = await api.loadWorld(body);
    if (btn) { btn.disabled = false; btn.textContent = "Load world (can take seconds)"; }
    // {"error": "..."} can arrive with 400/500/502 or with a 200, and ok:false is a refusal too.
    // Whatever it is, say so loudly and leave the running scene alone.
    const payload = res.data || {};
    const why = res.error || payload.error || (payload.ok === false ? "the server refused the build" : "") ||
      (res.ok ? "" : `http ${res.status}`);
    if (!res.ok || why) {
      const message = why || `http ${res.status || "?"}`;
      ui.activity(`world load FAILED (${res.status || "?"}): ${message}`, "error");
      ui.toast(`world load failed: ${message}`, "error", 10000);
      return { ok: false, status: res.status, data: res.data, error: message };
    }
    const summary = payload.summary || {};
    ui.activity(`world built: rev ${payload.rev ?? "?"}, rooms ${summary.rooms ?? "?"}, doors ${summary.doors ?? "?"}, ` +
                `lights ${summary.lights ?? "?"}, markers ${summary.markers ?? "?"}, objects ${summary.objects ?? "?"}`, "world");
    ui.toast(`world built: ${body.asset}/${body.variant} rev ${payload.rev ?? "?"}`, "hint", 5000);
    if (ctx.onWorldLoaded) { ctx.onWorldLoaded(payload); }
    return res;
  };

  controls.state = state;
  controls.fields = fields;
  build();
  return controls;
}
