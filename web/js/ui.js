// ui.js - every DOM surface except the engine drawer: chat log with collapsible tool rows and
// latency chips, the activity/log feed, toasts, the world inspector list, the status bar, the
// offline banner, the "Eve is looking" pill and the help overlay. It renders; it owns no state
// beyond what is on screen, and it never talks to the network. main.js feeds it events and gets
// user intent back through the handlers passed to createUi().

const MAX_ROWS = 220;

function h(tag, attrs, kids) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) { continue; }
      if (k === "class") { node.className = v; }
      else if (k === "text") { node.textContent = String(v); }
      else if (k.startsWith("data-")) { node.setAttribute(k, v); }
      else { node.setAttribute(k, v); }
    }
  }
  if (kids) {
    for (const kid of [].concat(kids)) {
      if (kid === null || kid === undefined) { continue; }
      node.appendChild(typeof kid === "string" ? document.createTextNode(kid) : kid);
    }
  }
  return node;
}

function fmtPos(p) {
  if (!Array.isArray(p) || p.length < 3) { return "-"; }
  const n = (x) => (Math.abs(x) >= 100 ? x.toFixed(1) : x.toFixed(2));
  return `${n(p[0])}, ${n(p[1])}, ${n(p[2])}`;
}

function clockOf(ts) {
  const d = new Date((typeof ts === "number" ? ts : Date.now() / 1000) * 1000);
  const p = (x) => String(x).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function trim(node) {
  while (node.childElementCount > MAX_ROWS) { node.removeChild(node.firstElementChild); }
}

function scrollIfNearBottom(node, fn) {
  const near = node.scrollHeight - node.scrollTop - node.clientHeight < 120;
  fn();
  if (near) { node.scrollTop = node.scrollHeight; }
}

export function createUi(handlers = {}) {
  const on = (name) => {
    const fn = handlers[name];
    return typeof fn === "function" ? fn : () => {};
  };
  const $ = (id) => document.getElementById(id);
  const dom = {
    app: $("app"),
    canvas: $("viewport"),
    chatLog: $("chat-log"),
    actFeed: $("act-feed"),
    chatInput: $("chat-input"),
    chatForm: $("chat-form"),
    btnSend: $("btn-send"),
    btnMic: $("btn-mic"),
    micLabel: $("mic-label"),
    micMeter: $("mic-meter") ? $("mic-meter").querySelector("i") : null,
    micSend: $("mic-send"),
    btnInterrupt: $("btn-interrupt"),
    btnActToggle: $("btn-act-toggle"),
    objList: $("obj-list"),
    objDetail: $("obj-detail"),
    detId: $("det-id"),
    detPos: $("det-pos"),
    detSurface: $("det-surface"),
    worldRev: $("world-rev"),
    btnNavmesh: $("btn-navmesh"),
    btnGrid: $("btn-grid"),
    statusbar: $("statusbar"),
    fpsChip: $("fps-chip"),
    camModes: $("cam-modes"),
    btnDrawer: $("btn-drawer"),
    btnDrawerClose: $("btn-drawer-close"),
    drawer: $("drawer"),
    drawerBody: $("drawer-body"),
    toasts: $("toasts"),
    offline: $("offline-banner"),
    looking: $("looking"),
    help: $("help-overlay"),
    btnHelp: $("btn-help"),
    brandDot: $("brand-dot"),
    brandSub: $("brand-sub"),
  };

  const agentRows = new Map(); // turn_id -> {node, body, started}
  const toolRows = new Map();  // tool id -> {node, summary, pre, started}
  let typingRow = null;
  let micArmed = false;
  let micToggle = false;
  let toastTimer = 0;

  const ui = { dom, h, agentRows, toolRows };

  // ---------------------------------------------------------------- toasts and notes
  ui.toast = function toast(text, kind = "hint", ms = 4200) {
    if (!dom.toasts || !text) { return; }
    const node = h("div", { class: `toast ${kind}`, text: String(text) });
    dom.toasts.appendChild(node);
    const kill = () => {
      if (node.parentNode) { node.remove(); }
    };
    setTimeout(kill, Math.max(600, ms));
    while (dom.toasts.childElementCount > 5) { dom.toasts.firstElementChild.remove(); }
    return kill;
  };

  ui.note = (data) => ui.toast(String(data && data.text || ""), (data && data.kind) || "hint", 5200);

  // ---------------------------------------------------------------- chat
  function showTyping() {
    if (typingRow || !dom.chatLog) { return; }
    typingRow = h("div", { class: "msg agent" }, [
      h("div", { class: "who" }, [h("span", { text: "eve" }), h("span", { class: "typing" }, [h("i"), h("i"), h("i")])]),
    ]);
    scrollIfNearBottom(dom.chatLog, () => dom.chatLog.appendChild(typingRow));
  }
  function hideTyping() {
    if (typingRow) { typingRow.remove(); typingRow = null; }
  }
  ui.typing = (flag) => (flag ? showTyping() : hideTyping());

  ui.chatUser = (data) => {
    hideTyping();
    const src = data && data.source ? ` (${data.source})` : "";
    const row = h("div", { class: "msg user" }, [
      h("div", { class: "who" }, [h("span", { text: "you" + src }), h("span", { class: "tag", text: clockOf() })]),
      h("div", { class: "body", text: String((data && data.text) || "") }),
    ]);
    scrollIfNearBottom(dom.chatLog, () => {
      // an in-flight agent reply belongs above the new question
      dom.chatLog.appendChild(row);
    });
    trim(dom.chatLog);
  };

  ui.chatDelta = (data) => {
    const id = (data && data.turn_id) || "_";
    let row = agentRows.get(id);
    if (!row) {
      showTyping();
      row = h("div", { class: "msg agent", data: "", "data-turn": id }, [
        h("div", { class: "who" }, [
          h("span", { text: "eve" }),
          h("span", { class: "tag latency", text: "" }),
        ]),
        h("div", { class: "body", text: "" }),
      ]);
      agentRows.set(id, row);
      const body = row.querySelector(".body");
      scrollIfNearBottom(dom.chatLog, () => {
        if (typingRow && typingRow.parentNode) { dom.chatLog.insertBefore(row, typingRow); }
        else { dom.chatLog.appendChild(row); }
      });
      row._body = body;
    }
    row._body.textContent += String((data && data.text) || "");
    hideTyping();
    trim(dom.chatLog);
  };

  ui.chatAgent = (data) => {
    hideTyping();
    const id = (data && data.turn_id) || "_";
    let row = agentRows.get(id);
    const text = String((data && data.text) || "");
    if (!row) {
      ui.chatDelta({ turn_id: id, text: "" });
      row = agentRows.get(id);
    }
    if (text) { row._body.textContent = text; }
    const lat = row.querySelector(".latency");
    if (lat && typeof data.ms === "number") {
      lat.textContent = `${Math.round(data.ms)} ms`;
      lat.classList.add("chip");
    }
    if (data.usage) {
      const used = data.usage;
      const bits = ["prompt", "completion", "total"].filter((k) => used[k] !== undefined);
      if (bits.length) {
        const chip = h("span", { class: "tag", text: bits.map((k) => `${k[0]}${used[k]}`).join(" ") });
        row.querySelector(".who").appendChild(chip);
      }
    }
    agentRows.delete(id);
  };

  // speech_end adds a replay control under the agent row of that turn
  ui.replay = (data) => {
    if (!data || !data.wav_url) { return; }
    const id = data.turn_id || "_";
    const row = agentRows.get(id) || (dom.chatLog && dom.chatLog.lastElementChild);
    const url = data.wav_url.startsWith("/") || data.wav_url.startsWith("http") ? data.wav_url : "/" + data.wav_url;
    const btn = h("button", { class: "mini", type: "button", text: `replay ${Math.round((data.ms || 0) / 100) / 10}s` });
    btn.addEventListener("click", () => on("replay")(url));
    const wrap = h("div", { class: "replay" }, [btn]);
    if (row && row.querySelector) {
      const into = row.querySelector(".body") || row;
      into.appendChild(wrap);
    }
  };

  // ---------------------------------------------------------------- tool calls
  ui.toolCall = (data) => {
    const id = (data && data.id) || `t${Date.now()}`;
    const args = data && data.args !== undefined ? safeStringify(data.args) : "";
    const node = h("details", { class: "tool", "data-tool": id }, [
      h("summary", {}, [
        h("span", { class: "name", text: String((data && data.name) || "tool") }),
        h("span", { class: "tag", text: "running" }),
        h("span", { class: "chip latency", text: "..." }),
      ]),
      h("pre", { text: args ? `args\n${args}` : "args: (none)" }),
    ]);
    toolRows.set(id, { node, started: performance.now() });
    scrollIfNearBottom(dom.chatLog, () => {
      if (typingRow && typingRow.parentNode) { dom.chatLog.insertBefore(node, typingRow); }
      else { dom.chatLog.appendChild(node); }
    });
    trim(dom.chatLog);
    ui.activity(`tool ${data && data.name} called`, "tool");
  };

  ui.toolResult = (data) => {
    const id = (data && data.id) || "";
    const name = String((data && data.name) || "tool");
    let row = toolRows.get(id);
    if (!row && !id) {
      // a server that does not echo the call id: close the running row of the same name instead of
      // opening a second blank one, which is what made every tool look like it never finished
      for (const [key, candidate] of toolRows) {
        const label = candidate.node.querySelector(".name");
        if (label && label.textContent === name) { row = candidate; toolRows.delete(key); break; }
      }
    }
    if (!row) {
      ui.toolCall({ id, name, args: {} });
      row = toolRows.get(id);
    }
    const ok = data && data.ok !== false;
    const head = row.node.querySelector("summary");
    head.querySelectorAll(".tag")[0].textContent = ok ? "ok" : "failed";
    head.querySelectorAll(".tag")[0].className = `tag ${ok ? "ok" : "fail"}`;
    const lat = head.querySelector(".latency");
    lat.textContent = `${Math.round(performance.now() - row.started)} ms`;
    const pre = row.node.querySelector("pre");
    const summary = data && data.summary !== undefined ? safeStringify(data.summary) : "";
    pre.textContent = `${pre.textContent}\n\nresult ${ok ? "ok" : "failed"}\n${summary || "(empty)"}`;
    toolRows.delete(id);
    ui.activity(`tool ${data && data.name} ${ok ? "ok" : "failed"}`, ok ? "tool" : "warn");
  };

  // ---------------------------------------------------------------- activity feed and logs
  ui.activity = (text, kind = "info") => {
    if (!dom.actFeed) { return; }
    const line = h("div", { class: `toast ${kind === "warn" ? "warn" : kind === "error" ? "error" : "hint"}`,
                            style: "box-shadow:none;border-left-width:2px;padding:4px 8px;background:transparent" }, [
      h("span", { class: "tag", text: clockOf() }), " ", text,
    ]);
    scrollIfNearBottom(dom.actFeed, () => dom.actFeed.appendChild(line));
    trim(dom.actFeed);
  };

  ui.log = (entry) => {
    if (!dom.actFeed) { return; }
    const lvl = String((entry && entry.level) || "INFO").toLowerCase();
    const cls = lvl === "error" ? "error" : lvl === "warning" || lvl === "warn" ? "warn" : "hint";
    const line = h("div", { class: `toast ${cls}`, style: "box-shadow:none;border-left-width:2px;padding:3px 8px;background:transparent;font:10.5px/1.5 var(--mono)" }, [
      h("span", { class: "tag", text: clockOf(entry && entry.ts) }), " ",
      h("span", { text: `${(entry && entry.level) || ""} ${(entry && entry.msg) || ""}` }),
    ]);
    scrollIfNearBottom(dom.actFeed, () => dom.actFeed.appendChild(line));
    trim(dom.actFeed);
  };

  // ---------------------------------------------------------------- status bar
  const statNodes = new Map();
  if (dom.statusbar) {
    for (const el of dom.statusbar.querySelectorAll(".stat")) { statNodes.set(el.getAttribute("data-k"), el); }
  }
  // one status-bar slot: "omni ready" with the value in a brighter face, tinted by cls
  ui.stat = (key, value, cls = "") => {
    const el = statNodes.get(key);
    if (!el) { return; }
    el.className = `stat ${cls}${key === "gpu" ? " grow" : ""}`.replace(/\s+/g, " ").trim();
    el.textContent = "";
    el.append(`${key} `);
    el.appendChild(h("b", { text: String(value === null || value === undefined ? "--" : value) }));
  };
  ui.setHealth = (health) => {
    if (!health) { return; }
    const omni = health.omni || {};
    const omniReady = ["ready", "ok", "up", "running"].includes(String(omni.state || "").toLowerCase());
    ui.stat("omni", `${omni.state || "unknown"}${omni.url ? " " + String(omni.url).replace(/^https?:\/\//, "") : ""}`,
            omniReady ? "ok" : "warn");
    const brain = health.brain || {};
    ui.stat("brain", `${brain.provider || "unset"}${brain.model ? " " + brain.model : ""}`,
            brain.ok ? "ok" : "bad");
    const audio = health.audio || {};
    ui.stat("audio", `${audio.backend || "none"}${audio.built ? "" : " (not built)"}`, audio.built ? "ok" : "warn");
    const world = health.world || {};
    ui.stat("world", `rev ${world.rev ?? "-"} / ${world.objects ?? 0} obj`, world.built ? "ok" : "warn");
    const body = health.body || {};
    const motionState = body.motion || {};
    ui.stat("body", `${body.clients ?? "?"} client(s) / ${body.avatar ? "vrm" : "capsule"}` +
            `${motionState.clips ? ` / ${motionState.clips} clips` : ""}`,
            body.clients ? "ok" : "warn");
    const skills = health.skills || null;
    if (skills) {
      ui.stat("skills", `${skills.skills ?? (skills.names || []).length ?? 0} skill(s)`,
              skills.enabled === false ? "warn" : "ok");
      if (skills.names && skills.names.length) {
        const cell = document.querySelector('#statusbar [data-k="skills"]');
        if (cell) { cell.title = `${skills.names.join(", ")}\n${skills.dir || ""}`; }
      }
    } else {
      ui.stat("skills", "this server has no /api/skills", "warn");
    }
    const gpu = health.gpu || health.vram || {};
    if (gpu.name || gpu.vram_total_mb) {
      ui.stat("gpu", `${gpu.name || "gpu"} ${gpu.vram_used_mb ?? "?"}/${gpu.vram_total_mb ?? "?"} MB`);
    }
    ui.setClientId(ui.clientId);
  };

  ui.setFps = (fps, ms, tris) => {
    if (dom.fpsChip) {
      dom.fpsChip.textContent = `${fps} fps${ms ? " " + ms.toFixed(1) : ""}ms` +
        `${tris !== undefined ? " " + (tris / 1000).toFixed(0) + "k tri" : ""}`;
    }
  };
  ui.setClientId = (id) => {
    ui.clientId = id;
    ui.stat("client", id ? String(id).slice(0, 8) : "connecting", id ? "ok" : "warn");
  };
  ui.setAvatar = (text, cls = "") => ui.stat("avatar", text, cls);
  ui.setSkillCount = (n) => ui.stat("skills", `${n} skill(s)`, "ok");
  ui.setRev = (rev) => { if (dom.worldRev) { dom.worldRev.textContent = `rev ${rev}`; } };

  ui.setOffline = (flag, note) => {
    if (!dom.offline) { return; }
    dom.offline.hidden = !flag;
    if (flag && note) { dom.offline.textContent = note; }
  };

  ui.setLooking = (flag) => { if (dom.looking) { dom.looking.hidden = !flag; } };

  ui.setBrand = (text, mode) => {
    if (dom.brandSub) { dom.brandSub.textContent = text; }
    if (dom.brandDot) {
      dom.brandDot.className = `dot${mode ? " " + mode : ""}`;
    }
  };

  // ---------------------------------------------------------------- world inspector
  let selectedId = null;
  ui.renderObjects = (list, surfaces) => {
    if (!dom.objList) { return; }
    const frag = document.createDocumentFragment();
    for (const item of list) {
      const cls = `obj${item.id === selectedId ? " sel" : ""}${item.hidden ? " hidden-obj" : ""}`;
      const row = h("div", {
        class: cls, data: "", "data-id": item.id,
        title: `${item.id} (${item.kind || "prop"})` +
          `${item.hidden ? " hidden" : ""}${item.attached_to ? ` held by ${item.attached_to}` : ""}` +
          `${item.on_surface ? ` resting on ${item.on_surface}` : ""}`,
      }, [
        h("span", { class: "label", text: item.label || item.id }),
        h("span", { class: "kind", text: item.attached_to ? "held" : (item.kind || "") }),
        h("span", { class: "pos", text: `${fmtPos(item.pos)}  yaw ${(item.yaw || 0).toFixed(2)}  ${item.id}` }),
      ]);
      row.addEventListener("click", () => {
        selectedId = item.id;
        ui.renderObjects(list, surfaces);
        on("select")(item.id);
      });
      frag.appendChild(row);
    }
    if (!list.length) { frag.appendChild(h("div", { class: "tag", text: "no objects" })); }
    dom.objList.textContent = "";
    dom.objList.appendChild(frag);
    if (dom.detSurface) {
      const want = dom.detSurface.value;
      dom.detSurface.textContent = "";
      dom.detSurface.appendChild(h("option", { value: "", text: "(none)" }));
      for (const s of surfaces || []) {
        dom.detSurface.appendChild(h("option", { value: s.id, text: s.label || s.id }));
      }
      if (want) { dom.detSurface.value = want; }
    }
  };

  ui.setSelected = (obj) => {
    selectedId = obj ? obj.id : null;
    if (dom.detId) { dom.detId.textContent = obj ? `${obj.id}` : "none"; }
    if (dom.detPos) { dom.detPos.textContent = obj ? fmtPos(obj.pos) : "-"; }
    for (const btn of dom.objDetail.querySelectorAll("[data-act]")) { btn.disabled = !obj; }
  };

  ui.selection = () => selectedId;

  // ---------------------------------------------------------------- input, mic, buttons
  if (dom.chatForm) {
    dom.chatForm.addEventListener("submit", (ev) => {
      ev.preventDefault();
      const text = (dom.chatInput.value || "").trim();
      if (!text) { return; }
      dom.chatInput.value = "";
      dom.chatInput.style.height = "auto";
      on("send")(text);
    });
  }
  if (dom.chatInput) {
    dom.chatInput.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && !ev.shiftKey) {
        ev.preventDefault();
        dom.chatForm.dispatchEvent(new Event("submit", { cancelable: true, bubbles: true }));
      }
      ev.stopPropagation(); // keep space-to-talk from firing while typing
    });
    dom.chatInput.addEventListener("input", () => {
      dom.chatInput.style.height = "auto";
      dom.chatInput.style.height = `${Math.min(120, dom.chatInput.scrollHeight)}px`;
    });
  }

  ui.chatText = () => (dom.chatInput ? dom.chatInput.value : "");
  ui.setChatText = (text, append) => {
    if (!dom.chatInput) { return; }
    dom.chatInput.value = append && dom.chatInput.value.trim()
      ? `${dom.chatInput.value.replace(/\s+$/, "")} ${text}`
      : text;
    dom.chatInput.dispatchEvent(new Event("input"));
  };
  ui.focusChat = () => { if (dom.chatInput) { dom.chatInput.focus(); } };
  ui.autoSendMic = () => !!(dom.micSend && dom.micSend.checked);

  ui.setMicLevel = (level) => {
    if (dom.micMeter) { dom.micMeter.style.width = `${Math.max(0, Math.min(100, level * 100))}%`; }
  };
  ui.setMicState = (state) => {
    micArmed = state === "armed" || state === "pending";
    if (!dom.btnMic) { return; }
    dom.btnMic.classList.toggle("armed", state === "armed");
    dom.btnMic.classList.toggle("pending", state === "pending");
    const label = state === "armed" ? "listening" : state === "pending" ? "sending..." :
      micToggle ? "talk (toggled)" : "hold to talk";
    if (dom.micLabel) { dom.micLabel.textContent = label; }
  };
  if (dom.btnMic) {
    dom.btnMic.addEventListener("pointerdown", (ev) => {
      ev.preventDefault();
      micToggle = !micToggle;
      on("mic")(micToggle ? "down" : "up", true);
      ui.setMicState(micToggle ? "armed" : "idle");
    });
  }
  ui.micSpaceDown = () => { if (!micArmed) { on("mic")("down", false); } };
  ui.micSpaceUp = () => { if (micArmed) { on("mic")("up", false); } };

  if (dom.btnInterrupt) { dom.btnInterrupt.addEventListener("click", () => on("interrupt")()); }
  if (dom.btnActToggle) {
    dom.btnActToggle.addEventListener("click", () => {
      const hidden = dom.actFeed.hidden;
      dom.actFeed.hidden = !hidden;
      dom.btnActToggle.classList.toggle("on", hidden);
    });
  }
  if (dom.btnNavmesh) { dom.btnNavmesh.addEventListener("click", () => on("navmesh")()); }
  if (dom.btnGrid) { dom.btnGrid.addEventListener("click", () => on("grid")()); }
  if (dom.camModes) {
    for (const btn of dom.camModes.querySelectorAll("[data-cam]")) {
      btn.addEventListener("click", () => ui.setCameraMode(btn.getAttribute("data-cam")));
    }
  }
  ui.setCameraMode = (mode) => {
    for (const btn of dom.camModes ? dom.camModes.querySelectorAll("[data-cam]") : []) {
      btn.classList.toggle("on", btn.getAttribute("data-cam") === mode);
    }
    on("cammode")(mode);
  };
  if (dom.objDetail) {
    for (const btn of dom.objDetail.querySelectorAll("[data-act]")) {
      btn.addEventListener("click", () => {
        if (!selectedId) { return; }
        on("objectAction")(selectedId, btn.getAttribute("data-act"));
      });
    }
  }
  if (dom.detSurface) {
    dom.detSurface.addEventListener("change", () => {
      if (selectedId && dom.detSurface.value) {
        on("objectAction")(selectedId, "place", dom.detSurface.value);
      }
    });
  }

  // ---------------------------------------------------------------- drawer and help
  let drawerOpen = false;
  ui.drawerOpen = () => drawerOpen;
  ui.setDrawer = (flag) => {
    drawerOpen = !!flag;
    if (dom.drawer) {
      dom.drawer.classList.toggle("open", drawerOpen);
      dom.drawer.setAttribute("aria-hidden", drawerOpen ? "false" : "true");
    }
    if (dom.btnDrawer) { dom.btnDrawer.classList.toggle("on", drawerOpen); }
    on("drawer")(drawerOpen);
  };
  if (dom.btnDrawer) { dom.btnDrawer.addEventListener("click", () => ui.setDrawer(!drawerOpen)); }
  if (dom.btnDrawerClose) { dom.btnDrawerClose.addEventListener("click", () => ui.setDrawer(false)); }

  let helpOpen = false;
  ui.setHelp = (flag) => {
    helpOpen = !!flag;
    if (dom.help) { dom.help.hidden = !helpOpen; }
  };
  if (dom.btnHelp) { dom.btnHelp.addEventListener("click", () => ui.setHelp(!helpOpen)); }

  ui.buttonState = (id, on_, label) => {
    const el = $(id);
    if (!el) { return; }
    el.classList.toggle("on", !!on_);
    if (label) { el.textContent = label; }
  };

  return ui;
}

function safeStringify(value) {
  if (value === null || value === undefined) { return ""; }
  if (typeof value === "string") { return value; }
  try { return JSON.stringify(value, null, 1); }
  catch (e) { return String(value); }
}
