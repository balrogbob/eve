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
  // motion is optional: without it the drawer still builds, it just has nothing to fill
  const motion = ctx.motion || {
    enabled: false, reason: "no motion module", bodies: [], clips: [], weight: 0, idleClips: [],
    categories: new Map(), postureClips: new Map(), body: null,
    describe: () => "motion unavailable", setWeight: () => 0, play: () => false, stop: () => false,
    startIdle: () => false, setPosture: () => null, setBody: () => null, clipMeta: () => null,
    hasClip: () => false, clipNames: () => [],
  };
  const onQualityChange = ctx.onQualityChange || (() => {});
  const onConfigSaved = ctx.onConfigSaved || (() => {});
  const body = ui.dom.drawerBody;
  const fields = new Map();
  const controls = {};
  let assetSelect = null;      // level-capable asset ids, filled from GET /api/assets/kits
  let variantSelect = null;    // legal variants of the selected asset
  let motionClip = null;       // the clip dropdown, grouped by category
  let motionIdle = null;       // which idle loop is the base layer
  let motionPosture = null;    // sit / kneel / lie
  let motionBodySel = null;    // the rigs in web/animations/bodies.json
  let motionBlend = null;      // the one global blend weight the mixer reads
  let motionStatus = null;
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
      add("context", "brain_context", input("number", "brain_context", { min: "0", step: "1024" }, "int")),
      add("output tokens", "brain_max_tokens",
        input("number", "brain_max_tokens", { min: "0", step: "512" }, "int")),
      add("thinking cap", "brain_reasoning_cap",
        input("number", "brain_reasoning_cap", { min: "0", step: "512" }, "int")),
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

    // ---- motion: the converted clip pack in web/animations/, layered on the rig.
    // avatar_motion, motion_idle, motion_blend and avatar_body are config keys that save through
    // the normal Apply path; the clip dropdown, posture picker and Play/Stop are live only.
    motionClip = el("select", { id: "motion-clip" });
    motionIdle = select("motion_idle", []);
    motionPosture = el("select", { id: "motion-posture" });
    motionBodySel = select("avatar_body", []);
    motionBlend = input("range", "motion_blend", { min: "0", max: "1", step: "0.05" }, "float");
    const blendOut = el("span", { class: "val", text: "auto" });
    const playBtn = el("button", { class: "mini", type: "button", text: "play" });
    const stopBtn = el("button", { class: "mini", type: "button", text: "stop" });
    motionStatus = el("div", { class: "hint", id: "motion-status", text: "motion: not loaded" });
    motionBlend.addEventListener("input", () => {
      const setting = Number(motionBlend.value);
      const w = motion.setBlend(setting);
      // 0 is not "off", it is "decide per rig", so say what is actually in force
      blendOut.textContent = setting > 0 ? w.toFixed(2) : `auto ${w.toFixed(2)}`;
      if (motionStatus) { motionStatus.textContent = motion.describe(); }
    });
    playBtn.addEventListener("click", () => {
      const name = String(motionClip.value || "");
      if (!name) { return; }
      const meta = motion.clipMeta(name) || {};
      const ok = motion.play(name, { weight: motion.weight, restart: true });
      ui.activity(`drawer motion ${name}${ok ? "" : " (not in the pack)"}`, ok ? "body" : "warn");
      if (meta.expression) { avatar.setExpression(meta.expression, 1, Math.min(4000, meta.duration_ms || 1200)); }
      window.setTimeout(() => { if (motionStatus) { motionStatus.textContent = motion.describe(); } }, 700);
    });
    stopBtn.addEventListener("click", () => {
      motion.stop();
      ui.activity("motion: one-shot layers faded out", "body");
      if (motionStatus) { motionStatus.textContent = motion.describe(); }
    });
    motionIdle.addEventListener("change", () => {
      const clip = String(motionIdle.value || "");
      motion.setIdle(clip);
      ui.activity(clip ? `motion base clip ${clip}` : "motion base clip cleared", "body");
      if (motionStatus) { motionStatus.textContent = motion.describe(); }
    });
    motionPosture.addEventListener("change", () => {
      const want = String(motionPosture.value || "");
      motion.setPosture(want || null);
      ui.activity(want ? `motion posture ${want} (${motion.postureClips.get(want) || "no clip"})`
                       : "motion posture cleared", "body");
      if (motionStatus) { motionStatus.textContent = motion.describe(); }
    });
    motionBodySel.addEventListener("change", () => controls.chooseBody(String(motionBodySel.value || "")));
    group("motion", [
      check("avatar_motion", "let her body play the motion pack clips"),
      el("div", { class: "f" }, [el("label", { text: "clip" }),
        el("div", { class: "pair" }, [motionClip, playBtn, stopBtn])]),
      el("div", { class: "f" }, [el("label", { text: "blend" }),
        el("div", { class: "pair" }, [motionBlend, blendOut])],
        "0 = automatic: full strength on a pack rig, less on a stock VRM"),
      el("div", { class: "f" }, [el("label", { text: "idle clip" }), motionIdle],
        "what plays while she stands still; empty means no base clip"),
      el("div", { class: "f" }, [el("label", { text: "posture now" }), motionPosture]),
      el("div", { class: "f" }, [el("label", { text: "body" }), motionBodySel],
        "saved as avatar_body so the next launch wears the same rig"),
      el("div", { class: "f wide" }, [motionStatus]),
    ]);
    // input() and select() alone do not join `fields` (only add(), check() and the explicit sets
    // below do), so these three dynamic controls would never sync from config or be collected
    fields.set("motion_idle", { node: motionIdle, label: "idle clip", row: null });
    fields.set("motion_blend", { node: motionBlend, label: "blend", row: null });
    fields.set("avatar_body", { node: motionBodySel, label: "body", row: null });

    // ---- skills: folders of markdown under data/skills that Eve reads on demand
    const skillsDirLine = el("div", { class: "hint", id: "skills-dir", text: "skills dir unknown" });
    const skillList = el("div", { class: "kitlist wide", id: "skill-list" });
    const skillProgress = el("div", { class: "hint", id: "skill-progress", text: "no upload in progress" });
    const skillPreview = el("pre", { class: "preview", id: "skill-preview", text: "nothing previewed" });
    const folderInput = el("input", { type: "file", id: "skill-folder", multiple: "" });
    folderInput.setAttribute("webkitdirectory", "");
    folderInput.setAttribute("directory", "");
    const zipInput = el("input", { type: "file", id: "skill-zip", accept: ".zip,application/zip" });
    const rescanBtn = el("button", { class: "mini", type: "button", text: "rescan" });
    rescanBtn.addEventListener("click", () => controls.refreshSkills(true));
    folderInput.addEventListener("change", () => controls.uploadFiles(folderInput.files));
    zipInput.addEventListener("change", () => controls.uploadZip(zipInput.files && zipInput.files[0]));
    // two ways in that do not need a file dialog, and that run the same upload code: type the
    // document (a folder of files, one PUT each) or point at a zip this host already serves
    const quickName = el("input", { type: "text", id: "skill-name", placeholder: "folder name" });
    const quickDoc = el("textarea", { id: "skill-doc", rows: "5", placeholder: "---\nname: my skill\ndescription: what it is for\n---\n\nthe body Eve reads" });
    const quickExtraPath = el("input", { type: "text", id: "skill-extra-path", placeholder: "guides/guide.md" });
    const quickExtraBody = el("textarea", { id: "skill-extra-body", rows: "2", placeholder: "an optional second file" });
    const quickBtn = el("button", { class: "mini wide", type: "button", text: "install as files" });
    const zipUrlInput = el("input", { type: "text", id: "skill-zip-url", placeholder: "./samples/skill.zip" });
    const zipUrlBtn = el("button", { class: "mini", type: "button", text: "install from url" });
    quickBtn.addEventListener("click", () => {
      const folder = String(quickName.value || "").trim() || "typed-skill";
      const files = [fileLike(`${folder}/._DS_Store`, "._DS_Store", "mac junk that must be skipped"),
                     fileLike(`${folder}/SKILL.md`, "SKILL.md", quickDoc.value)];
      const extraPath = String(quickExtraPath.value || "").trim();
      if (extraPath && quickExtraBody.value) { files.push(fileLike(`${folder}/${extraPath}`, extraPath, quickExtraBody.value)); }
      controls.uploadFiles(files);
    });
    zipUrlBtn.addEventListener("click", async () => {
      const url = String(zipUrlInput.value || "").trim();
      if (!url) { ui.toast("name a zip this host serves first", "warn", 3500); return; }
      try {
        const resp = await fetch(url);
        if (!resp.ok) { throw new Error(`http ${resp.status}`); }
        const bytes = await resp.arrayBuffer();
        await controls.uploadZip({ name: url.split("/").pop(), arrayBuffer: async () => bytes });
      } catch (e) {
        ui.activity(`could not fetch ${url}: ${e.message}`, "warn");
        ui.toast(`could not fetch the zip: ${e.message}`, "error", 6000);
      }
    });
    group("skills", [
      check("skills_enabled", "let Eve load skill folders from data/skills"),
      check("skills_in_prompt", "list the installed skills, one line each, in every prompt"),
      el("div", { class: "f" }, [el("label", { text: "install a folder" }), folderInput],
        "every file is uploaded; a skill needs SKILL.md or a README before it is loadable"),
      el("div", { class: "f" }, [el("label", { text: "install a zip" }), zipInput],
        "one request; a zip that wraps everything in one folder takes that folder's name"),
      el("div", { class: "f" }, [el("label", { text: "type it instead" }), quickName]),
      el("div", { class: "f" }, [el("label", { text: "SKILL.md" }), quickDoc]),
      el("div", { class: "f" }, [el("label", { text: "extra file" }), quickExtraPath]),
      el("div", { class: "f" }, [el("label", { text: "its text" }), quickExtraBody]),
      el("div", { class: "f wide" }, [quickBtn],
        "same code as a folder upload; a ._junk entry is included so you can watch it get skipped"),
      el("div", { class: "f" }, [el("label", { text: "zip url" }),
        el("div", { class: "pair" }, [zipUrlInput, zipUrlBtn])],
        "fetches the bytes and posts them as one zip, no file dialog needed"),
      el("div", { class: "f wide" }, [el("label", { text: "installed" }),
        el("div", { class: "pair" }, [rescanBtn, skillsDirLine])]),
      el("div", { class: "f wide" }, [skillList]),
      el("div", { class: "f wide" }, [skillProgress]),
      el("div", { class: "f wide" }, [el("label", { text: "document" }), skillPreview]),
    ]);
    controls.skillDom = { list: skillList, progress: skillProgress, preview: skillPreview, dir: skillsDirLine };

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
    // the drawer footer ships in index.html and had no handler at all: Apply never posted, so every
    // change that was not a quality autosave or an explicit upload only ever lived in this tab
    const btnApply = document.getElementById("btn-apply");
    if (btnApply) {
      btnApply.addEventListener("click", () => {
        const patch = controls.collect();
        ui.activity(`POST /api config with ${Object.keys(patch).sort().join(", ")}`, "info");
        controls.save(patch);
      });
    }
    const btnRestart = document.getElementById("btn-restart-omni");
    if (btnRestart) {
      btnRestart.addEventListener("click", async () => {
        btnRestart.disabled = true;
        ui.activity("POST /api/omni/restart ...", "info");
        const res = await api.restartOmni();
        btnRestart.disabled = false;
        ui.activity(res.ok ? "omni restarted" : `omni restart failed: ${res.error}`, res.ok ? "info" : "warn");
        ui.toast(res.ok ? "omni restarted" : `restart failed: ${res.error}`, res.ok ? "hint" : "error", 5000);
        if (res.ok && res.data) { ui.setHealth(res.data); }
      });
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
        if (["omni_base_url", "brain_base_url", "mic_device", "output_device",
             "avatar_body", "motion_idle"].includes(key)) { patch[key] = ""; }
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
    }
    if (location.search.includes("debug=1")) {
      // the answer is the interesting part: which keys the server actually took
      document.title = res.ok
        ? `POST /api/config ok: changed=[${(res.data && res.data.changed || []).join(",")}]`
        : `POST /api/config FAILED ${res.status || "?"}: ${res.error}`;
    }
    if (!res.ok) { return res; }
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

  // ---------------------------------------------------------------- motion drawer
  function fillMotionClips() {
    if (!motionClip) { return; }
    motionClip.textContent = "";
    const cats = [...(motion.categories || new Map())].sort((a, b) => String(a[0]).localeCompare(String(b[0])));
    for (const [cat, clips] of cats) {
      const optgroup = el("optgroup", { label: cat });
      for (const clip of clips) {
        const seconds = ((Number(clip.duration_ms) || 0) / 1000).toFixed(1);
        const option = el("option", { value: String(clip.name), text: `${clip.name}  ${seconds}s${clip.loop ? " loop" : ""}` });
        const bits = [`${clip.joints || "?"} joints`, `root motion ${clip.root_motion_m ?? 0} m`];
        if (clip.speed) { bits.push(`${clip.speed} m/s`); }
        if (clip.posture) { bits.push(`posture ${clip.posture}`); }
        if (clip.tools && Object.keys(clip.tools).length) { bits.push(`tools ${Object.keys(clip.tools).join(", ")}`); }
        option.title = `${cat}: ${bits.join(" | ")}`;
        optgroup.appendChild(option);
      }
      motionClip.appendChild(optgroup);
    }
    if (!motionClip.options.length) {
      motionClip.appendChild(el("option", { value: "", text: "(no animation pack)" }));
    }
    if (motionIdle) {
      motionIdle.textContent = "";
      motionIdle.appendChild(el("option", { value: "", text: "(no base clip)" }));
      const idles = motion.idleClips || [];
      for (const name of idles) {
        motionIdle.appendChild(el("option", { value: name, text: `${name}  (idle)` }));
      }
      for (const [posture, name] of motion.postureClips || []) {
        motionIdle.appendChild(el("option", { value: name, text: `${name}  (posture: ${posture})` }));
      }
      const wantIdle = state.config.motion_idle !== undefined ? String(state.config.motion_idle) : String(motion.idle || "");
      if ([...motionIdle.options].some((o) => o.value === wantIdle)) { motionIdle.value = wantIdle; }
      motionIdle.title = `${idles.length} idle loops and ${(motion.postureClips || new Map()).size} posture loops; ` +
        "empty means she stands on procedural animation alone";
    }
    if (motionPosture) {
      motionPosture.textContent = "";
      motionPosture.appendChild(el("option", { value: "", text: "standing" }));
      for (const [name, clip] of motion.postureClips || []) {
        motionPosture.appendChild(el("option", { value: name, text: `${name} (${clip})` }));
      }
      motionPosture.value = motion.posture || "";
    }
    controls.syncMotionWeight(motion.weight);
    if (motionStatus) { motionStatus.textContent = motion.describe(); }
  }

  // the slider holds the config value (0 = automatic); the read-out says what that means here
  controls.syncMotionWeight = function syncMotionWeight(w) {
    if (!motionBlend) { return; }
    const setting = Number(motion.blendSetting !== undefined ? motion.blendSetting : (Number(w) || 0));
    motionBlend.value = String(Math.max(0, Math.min(1, setting)));
    const out = motionBlend.parentElement && motionBlend.parentElement.querySelector(".val");
    if (out) {
      out.textContent = setting > 0 ? (Number(w) || 0).toFixed(2) : `auto ${(Number(w) || 0).toFixed(2)}`;
    }
  };

  controls.motionReport = function motionReport() {
    if (motionStatus) { motionStatus.textContent = motion.describe(); }
    return motion.state ? motion.state() : {};
  };

  // called once the manifest has arrived: until then the dropdowns have nothing to offer
  controls.refreshMotion = function refreshMotion() {
    fillMotionClips();
    controls.refreshBodies();
    return motion.clips.length;
  };

  controls.refreshBodies = function refreshBodies() {
    if (!motionBodySel) { return []; }
    const current = state.config.avatar_body !== undefined ? String(state.config.avatar_body)
      : (motion.body ? motion.body.name : "");
    const tuned = (motion.bodies || []).filter((b) => b.tuned_for_motion).length;
    motionBodySel.textContent = "";
    motionBodySel.appendChild(el("option", { value: "", text: "(uploaded avatar at /api/avatar)" }));
    for (const b of motion.bodies || []) {
      const option = el("option", {
        value: b.name,
        text: `${b.name}${b.tuned_for_motion ? "  - authored for the clips" : "  - stock VRM, dial the blend down"}`,
      });
      option.title = `${b.url} | ${((Number(b.bytes) || 0) / 1048576).toFixed(1)} MB | ` +
        `${b.tuned_for_motion ? "the clips were converted against this skeleton, so they land as authored"
                              : "a stock rig: same bone axes, different bind, so the blend is the safety"}; ` +
        `clip values are absolute in the source bind`;
      motionBodySel.appendChild(option);
    }
    if ([...motionBodySel.options].some((o) => o.value === current)) { motionBodySel.value = current; }
    motionBodySel.title = `${(motion.bodies || []).length} bodies from /animations/bodies.json ` +
      `(${tuned} of them authored for the clip pack)`;
    return motion.bodies;
  };

  // empty name means "go back to whatever the user uploaded at /api/avatar"
  controls.chooseBody = async function chooseBody(name) {
    const wanted = String(name || "");
    const record = wanted ? (motion.bodies || []).find((b) => b.name === wanted) : null;
    if (wanted && !record) { ui.activity(`no body named "${wanted}"`, "warn"); return null; }
    motion.setBody(record);
    if (motionBodySel && motionBodySel.value !== wanted) { motionBodySel.value = wanted; }
    state.config.avatar_body = wanted;
    try { localStorage.setItem("eve.motion.body", wanted); } catch (e) { /* private mode */ }
    const saved = await api.postConfig({ avatar_body: wanted });
    if (!saved.ok) {
      ui.activity(`POST /api/config avatar_body="${wanted}" refused (${saved.error}): kept locally for now`, "info");
    }
    if (record) {
      ui.toast(`loading ${record.name} (${((Number(record.bytes) || 0) / 1048576).toFixed(1)} MB)`, "hint", 4000);
      await avatar.loadUrl(record.url, record.name);
    } else {
      ui.toast("loading the uploaded avatar", "hint", 3000);
      await avatar.loadUrl(api.avatarUrl());
    }
    fillMotionClips();
    controls.refreshBodies();
    ui.activity(`motion after body change: ${motion.describe()}`, "body");
    return record;
  };

  // ---------------------------------------------------------------- skills drawer
  function skillRow(entry) {
    const extras = Array.isArray(entry.extras) ? entry.extras : [];
    const head = el("div", { class: "kit-head" }, [
      el("span", { class: "kit-name", text: entry.title || entry.name }),
      el("span", { class: "kit-tag", text: `${entry.files || 0} file(s)` }),
      el("span", { class: "kit-tag", text: `${((Number(entry.bytes) || 0) / 1024).toFixed(1)} KB` }),
    ]);
    const desc = el("div", { class: "kit-desc", text: entry.description || "no description" });
    if (entry.use_when) { desc.title = `use when: ${entry.use_when}`; }
    const actions = el("div", { class: "pair" });
    const previewBtn = el("button", { class: "mini", type: "button", text: "read" });
    previewBtn.addEventListener("click", () => controls.previewSkill(entry.name));
    let armed = false;
    const delBtn = el("button", { class: "mini danger", type: "button", text: "delete" });
    delBtn.addEventListener("click", () => {
      if (!armed) { armed = true; delBtn.textContent = "sure?"; return; }
      controls.deleteSkill(entry.name);
    });
    actions.appendChild(previewBtn);
    actions.appendChild(delBtn);
    const files = el("details", {}, [
      el("summary", { text: `${extras.length} extra file(s)`, title: entry.path || entry.name }),
      el("pre", { class: "preview small", text: extras.length ? extras.join("\n") : "(the document only)" }),
    ]);
    const row = el("div", { class: "kit-row", title: `${entry.name} - ${entry.document || "?"}` },
                  [head, desc, files, actions]);
    if (entry.error) { row.appendChild(el("div", { class: "hint", text: `error: ${entry.error}` })); }
    return row;
  }

  controls.renderSkills = function renderSkills(payload) {
    const dom = controls.skillDom;
    if (!dom || !dom.list) { return; }
    const skills = (payload && Array.isArray(payload.skills)) ? payload.skills : [];
    state.skills = skills;
    dom.list.textContent = "";
    for (const entry of skills) { dom.list.appendChild(skillRow(entry)); }
    if (!skills.length) {
      dom.list.appendChild(el("div", { class: "hint", text: "no skills installed: upload a folder with a SKILL.md, or a zip" }));
    }
    if (dom.dir) {
      dom.dir.textContent = `${skills.length} skill(s) in ${payload && payload.dir ? payload.dir : "data/skills"}` +
        `${payload && payload.enabled === false ? " (disabled by skills_enabled)" : ""}`;
    }
    if (ui.setSkillCount) { ui.setSkillCount(skills.length); }
    return skills.length;
  };

  controls.refreshSkills = async function refreshSkills(verbose = false) {
    const res = await api.skills();
    if (!res.ok || !res.data) {
      const dom = controls.skillDom;
      if (dom && dom.list) {
        dom.list.textContent = "";
        dom.list.appendChild(el("div", { class: "hint", text: `GET /api/skills failed: ${res.error}` }));
      }
      if (verbose) { ui.toast(`skills unavailable: ${res.error}`, "warn", 5000); }
      ui.activity(`GET /api/skills failed: ${res.error}`, "warn");
      return null;
    }
    controls.renderSkills(res.data);
    if (verbose) { ui.toast(`${(res.data.skills || []).length} skill(s) found`, "hint", 3000); }
    return res.data;
  };

  controls.previewSkill = async function previewSkill(name) {
    const res = await api.skill(name);
    const dom = controls.skillDom;
    if (!dom || !dom.preview) { return null; }
    if (!res.ok || !res.data) {
      dom.preview.textContent = `GET /api/skill/${name} failed: ${res.error}`;
      ui.activity(`skill preview failed: ${res.error}`, "warn");
      return null;
    }
    dom.preview.textContent = res.data.body || "(empty)";
    dom.preview.title = `${res.data.name} (${(res.data.body || "").length} chars)`;
    ui.activity(`read skill ${res.data.name}: ${(res.data.body || "").length} chars`, "info");
    return res.data;
  };

  controls.deleteSkill = async function deleteSkill(name) {
    const res = await api.deleteSkill(name);
    if (!res.ok) {
      const why = res.status === 404 ? "no such skill" : res.error;
      ui.activity(`DELETE /api/skill/${name} -> ${res.status || "?"}: ${why}`, "warn");
      ui.toast(`could not remove ${name}: ${why}`, "warn", 5000);
      return false;
    }
    ui.activity(`removed skill ${res.data.removed || name}`, "info");
    ui.toast(`removed skill ${res.data.removed || name}`, "hint", 4000);
    await controls.refreshSkills();
    return true;
  };

  // something File-shaped enough for uploadFiles, built from text typed into the drawer
  function fileLike(relativePath, name, text) {
    const bytes = new TextEncoder().encode(String(text == null ? "" : text));
    return {
      name: String(name || relativePath),
      webkitRelativePath: String(relativePath),
      size: bytes.byteLength,
      arrayBuffer: async () => bytes.slice(0),
    };
  }

  function junkFile(name, rel) {
    const base = String(name || "").split(/[\\/]/).pop();
    const path = String(rel || "").replace(/\\/g, "/");
    return base.startsWith("._") || base === ".DS_Store" || path.includes("__MACOSX") ||
      path.startsWith(".git/") || path.includes("/.git/");
  }

  // one folder = one skill: the first path segment names it, every file goes up as its own PUT and
  // the server only calls it loadable once SKILL.md or a README has landed
  controls.uploadFiles = async function uploadFiles(fileList) {
    const all = [...(fileList || [])];
    const files = all.filter((f) => !junkFile(f.name, f.webkitRelativePath || f.name));
    const skipped = all.length - files.length;
    if (!files.length) {
      if (controls.skillDom) { controls.skillDom.progress.textContent = "nothing to upload"; }
      ui.toast("no usable files: a skill needs SKILL.md or a README", "warn", 5000);
      return null;
    }
    const first = String(files[0].webkitRelativePath || files[0].name).replace(/\\/g, "/");
    const rawName = (first.includes("/") ? first.split("/")[0] : files[0].name.replace(/\.[^.]+$/, "")).trim() || "skill";
    // the PUT route validates the folder name with the upload rule, which has no spaces, while the
    // zip route uses the skill rule, which does: normalise here so a folder still installs
    const folderName = rawName.replace(/[^\w.\- ]+/g, "-").replace(/[ .\-]+$/, "").replace(/^[ .\-]+/, "") || "skill";
    if (folderName !== rawName) {
      ui.activity(`skill folder "${rawName}" sent as "${folderName}" (the file-upload name rule)`, "info");
    }
    const dom = controls.skillDom;
    if (dom) { dom.progress.textContent = `uploading ${folderName}: 0 of ${files.length}`; }
    ui.activity(`installing skill "${folderName}" from ${files.length} file(s)${skipped ? `, skipping ${skipped} mac/junk file(s)` : ""}`, "info");
    let loadable = false;
    let lastSkills = null;
    const failures = [];
    for (let i = 0; i < files.length; i++) {
      const file = files[i];
      const rel = String(file.webkitRelativePath || file.name).replace(/\\/g, "/");
      const inside = rel.startsWith(`${folderName}/`) ? rel.slice(folderName.length + 1) : file.name;
      const bytes = await file.arrayBuffer();
      const res = await api.putSkill(folderName, inside, bytes);
      if (res.ok && res.data) {
        loadable = !!res.data.loadable;
        lastSkills = res.data.skills || lastSkills;
      } else {
        failures.push(`${inside}: ${res.error}`);
      }
      if (dom) {
        dom.progress.textContent = `${i + 1} of ${files.length} files, ` +
          (loadable ? "skill is loadable" : "still no SKILL.md or README");
      }
      if (lastSkills && dom && dom.list) { controls.renderSkills({ skills: lastSkills, dir: dom.dir ? dom.dir.textContent : "" }); }
    }
    if (dom && dom.list && lastSkills) { controls.renderSkills({ skills: lastSkills }); }
    if (failures.length) {
      const text = `${failures.length} file(s) refused: ${failures.slice(0, 3).join("; ")}`;
      if (dom) { dom.progress.textContent = `${files.length} sent, ${text}`; }
      ui.activity(`skill ${folderName}: ${text}`, "warn");
      ui.toast(text, "warn", 8000);
    } else {
      ui.activity(`skill ${folderName} installed (${files.length} files, loadable ${loadable ? "yes" : "no"})`, "info");
      ui.toast(`skill ${folderName} ${loadable ? "installed" : "uploaded but still not loadable"}`, loadable ? "hint" : "warn", 5000);
    }
    await controls.refreshSkills();
    return { folderName, files: files.length, loadable, failures };
  };

  controls.uploadZip = async function uploadZip(file) {
    if (!file) { return null; }
    const dom = controls.skillDom;
    const bytes = await file.arrayBuffer();
    if (dom) { dom.progress.textContent = `uploading ${file.name} (${(bytes.byteLength / 1024).toFixed(0)} KB) as one zip...`; }
    const stem = String(file.name || "").replace(/\.zip$/i, "");
    const res = await api.zipSkill(bytes, stem);
    if (!res.ok) {
      const why = res.error || `http ${res.status}`;
      if (dom) { dom.progress.textContent = `${file.name}: ${why}`; }
      ui.activity(`POST /api/skills/zip failed: ${why}`, "warn");
      ui.toast(`zip install failed: ${why}`, "error", 8000);
      return res;
    }
    if (dom) { dom.progress.textContent = `installed ${res.data.name} from ${file.name}`; }
    ui.activity(`installed skill ${res.data.name} from ${file.name}`, "info");
    ui.toast(`skill ${res.data.name} installed`, "hint", 4000);
    await controls.refreshSkills();
    return res;
  };

  controls.state = state;
  controls.fields = fields;
  build();
  fillMotionClips();
  controls.refreshBodies();
  controls.refreshSkills();
  return controls;
}
