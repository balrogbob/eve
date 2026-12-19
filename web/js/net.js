// net.js - the only place that talks HTTP. Two pieces:
//   EventStream  manual SSE reader over fetch, so reconnection can send Last-Event-ID with an
//                exponential backoff capped at 10 s (EventSource cannot control its own retry).
//   createApi()  one method per route in docs/CONTRACT.md. Nothing here throws: every call
//                resolves {ok, status, data, error} so a missing backend is a value, not an
//                unhandled rejection. Callers decide whether a failure deserves a toast.
//
// Units and paths follow the contract verbatim. No framework, ES2022 modules only.

const JSON_HEADERS = { Accept: "application/json" };

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function errTextOf(res, text) {
  if (!text) { return `${res.status} ${res.statusText || "error"}`; }
  try {
    const j = JSON.parse(text);
    if (j && typeof j.error === "string") { return j.error; }
  } catch (_) { /* not json, fall through */ }
  const flat = String(text).replace(/\s+/g, " ").trim();
  return flat.length > 220 ? `${flat.slice(0, 220)}...` : flat;
}

// one request, always resolved. status 0 means "never got an answer" (no backend, offline, abort).
export async function request(method, url, opts = {}) {
  const { body, headers, quiet } = opts;
  const init = { method, headers: Object.assign({}, headers || {}), cache: "no-store" };
  if (body instanceof ArrayBuffer || ArrayBuffer.isView(body) || typeof body === "string") {
    init.body = body;
  } else if (body !== undefined) {
    init.body = JSON.stringify(body);
    init.headers["Content-Type"] = "application/json";
  }
  let res;
  try {
    res = await fetch(url, init);
  } catch (e) {
    const message = (e && e.name === "AbortError") ? "aborted" : `cannot reach ${url}`;
    if (!quiet) { console.warn("[net]", method, url, message); }
    return { ok: false, status: 0, data: null, error: message };
  }
  const isJson = (res.headers.get("content-type") || "").includes("json");
  if (opts.binary) {
    if (!res.ok) {
      const text = await res.text().catch(() => "");
      return { ok: false, status: res.status, data: null, error: errTextOf(res, text) };
    }
    const bytes = await res.arrayBuffer().catch(() => null);
    if (!bytes) { return { ok: false, status: res.status, data: null, error: "empty body" }; }
    return { ok: true, status: res.status, data: bytes, error: null, type: res.headers.get("content-type") };
  }
  const text = await res.text().catch(() => "");
  if (!res.ok) {
    if (!quiet) { console.warn("[net]", method, url, res.status, errTextOf(res, text)); }
    return { ok: false, status: res.status, data: null, error: errTextOf(res, text) };
  }
  if (isJson) {
    try { return { ok: true, status: res.status, data: JSON.parse(text), error: null }; }
    catch (e) { return { ok: false, status: res.status, data: null, error: "bad json from " + url }; }
  }
  return { ok: true, status: res.status, data: text, error: null };
}

export const getJson = (url, opts) => request("GET", url, opts);
export const getText = (url, opts) =>
  request("GET", url, Object.assign({ headers: { Accept: "text/plain, application/json" } }, opts));
export const getBytes = (url, opts) =>
  request("GET", url, Object.assign({ binary: true }, opts));

// every route the page uses, in contract order
export function createApi(base = "") {
  const u = (path) => base + path;
  const api = {
    base,
    // status and config
    health: (opts) => getJson(u("/api/health"), Object.assign({ quiet: true }, opts)),
    config: (opts) => getJson(u("/api/config"), opts),
    postConfig: (patch) => request("POST", u("/api/config"), { body: patch }),
    setKey: (key) => request("POST", u("/api/config/key"), { body: { key } }),
    providers: () => getJson(u("/api/providers")),
    models: () => getJson(u("/api/models")),
    restartOmni: () => request("POST", u("/api/omni/restart"), { body: {} }),
    stopOmni: () => request("POST", u("/api/omni/stop"), { body: {} }),
    // talking and senses
    chat: (text, source = "ui", auto_speak = true) =>
      request("POST", u("/api/chat"), { body: { text, source, auto_speak } }),
    speak: (text, voice, lang, play = true) =>
      request("POST", u("/api/speak"), { body: { text, voice, lang, play } }),
    interrupt: (turn_id = null) => request("POST", u("/api/interrupt"), { body: { turn_id } }),
    asr: (wavBytes) =>
      request("POST", u("/api/asr"), {
        body: wavBytes,
        headers: { "Content-Type": "audio/wav", Accept: "application/json" },
      }),
    vision: (image_b64, question, context = "world") =>
      request("POST", u("/api/vision"), { body: { image_b64, question, context } }),
    uploadFile: (name, bytes) =>
      request("PUT", u(`/api/file?name=${encodeURIComponent(name)}`), {
        body: bytes,
        headers: { "Content-Type": "application/octet-stream" },
      }),
    avatarUrl: () => u("/api/avatar"),
    // world
    world: (opts) => getJson(u("/api/world"), Object.assign({ quiet: true }, opts)),
    patchWorld: (ops, actor = "user") => request("POST", u("/api/world/patch"), { body: { ops, actor } }),
    loadWorld: (body) => request("POST", u("/api/world/load"), { body }),
    levelGlbUrl: () => u("/api/world/level.glb"),
    levelJsonUrl: () => u("/api/world/level.json"),
    navmeshUrl: () => u("/api/world/navmesh.obj"),
    kits: () => getJson(u("/api/assets/kits")),
    // skills: folders of markdown under data/skills, installed from the drawer
    skills: (opts) => getJson(u("/api/skills"), Object.assign({ quiet: true }, opts)),
    skill: (name) => getJson(u(`/api/skill/${encodeURIComponent(name)}`)),
    putSkill: (name, path, bytes) =>
      request("PUT", u(`/api/skill?name=${encodeURIComponent(name)}&path=${encodeURIComponent(path)}`), {
        body: bytes,
        headers: { "Content-Type": "text/markdown; charset=utf-8" },
      }),
    zipSkill: (bytes, name = "") =>
      request("POST", u(`/api/skills/zip${name ? `?name=${encodeURIComponent(name)}` : ""}`), {
        body: bytes,
        headers: { "Content-Type": "application/zip" },
      }),
    deleteSkill: (name) => request("DELETE", u(`/api/skill/${encodeURIComponent(name)}`)),
    bodies: () => getJson(u("/api/bodies"), { quiet: true }),
    assetPreview: (body) => request("POST", u("/api/assets/preview"), { body, binary: true }),
    renderDone: (render_id, image_b64, w, h) =>
      request("POST", u("/api/world/render_done"), { body: { render_id, image_b64, w, h } }),
    // logs and memory
    logs: (limit = 200, since = "") =>
      getJson(u(`/api/logs?limit=${limit}${since ? "&since=" + encodeURIComponent(since) : ""}`), { quiet: true }),
    memory: (q = "", k = 8) => getJson(u(`/api/memory?q=${encodeURIComponent(q)}&k=${k}`)),
    postMemory: (text, tags = []) => request("POST", u("/api/memory"), { body: { text, tags } }),
    // the SSE endpoint
    streamUrl: () => u("/api/events"),
  };
  return api;
}

// ---------------------------------------------------------------- the SSE reader
export class EventStream {
  constructor(url, { onEvent, onStatus, maxBackoffMs = 10000 } = {}) {
    this.url = url;
    this.onEvent = onEvent || (() => {});
    this.onStatus = onStatus || (() => {});
    this.maxBackoffMs = maxBackoffMs;
    this.lastEventId = null;
    this.online = false;
    this.reconnects = 0;
    this._closed = false;
    this._ctrl = null;
    this._run = this._run.bind(this);
  }

  start() {
    this._closed = false;
    if (!this._loop) { this._loop = this._run(); }
    return this;
  }

  stop() {
    this._closed = true;
    if (this._ctrl) { this._ctrl.abort(); }
    this._setStatus(false, "stopped");
  }

  _setStatus(online, note) {
    if (online === this.online && note === undefined) { return; }
    this.online = online;
    try { this.onStatus(online, note || ""); } catch (e) { console.warn("[net] onStatus", e); }
  }

  async _run() {
    let tries = 0;
    while (!this._closed) {
      const lived = await this._once();
      if (this._closed) { break; }
      if (lived) { tries = 0; }
      else { tries += 1; this.reconnects += 1; }
      this._setStatus(false, lived ? "closed" : "unreachable");
      const cap = this.maxBackoffMs;
      const base = Math.min(cap, 400 * Math.pow(2, Math.min(tries, 8)));
      const wait = Math.min(cap, Math.max(250, base * (0.7 + Math.random() * 0.6)));
      await sleep(wait);
    }
  }

  // reads one connection to completion. returns true when it had delivered at least one event.
  async _once() {
    const ctrl = new AbortController();
    this._ctrl = ctrl;
    const headers = { Accept: "text/event-stream" };
    if (this.lastEventId !== null) { headers["Last-Event-ID"] = String(this.lastEventId); }
    let res;
    try {
      res = await fetch(this.url, { headers, cache: "no-store", signal: ctrl.signal });
    } catch (e) {
      if (e && e.name === "AbortError") { return false; }
      console.warn("[net] stream connect failed", e && e.message);
      return false;
    }
    if (!res.ok || !res.body) {
      console.warn("[net] stream http", res.status);
      return false;
    }
    this._setStatus(true);
    const reader = res.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buf = "";
    let delivered = 0;
    let block = emptyBlock();
    for (;;) {
      let chunk;
      try {
        chunk = await reader.read();
      } catch (e) {
        if (!(e && e.name === "AbortError")) { console.warn("[net] stream read failed", e && e.message); }
        return delivered > 0;
      }
      if (chunk.done) { break; }
      buf += decoder.decode(chunk.value, { stream: true });
      let nl;
      while ((nl = buf.indexOf("\n")) >= 0) {
        const raw = buf.slice(0, nl).replace(/\r$/, "");
        buf = buf.slice(nl + 1);
        if (raw === "") {
          const evt = finishBlock(block);
          block = emptyBlock();
          if (evt) {
            delivered += 1;
            if (evt.id !== undefined && evt.id !== "") { this.lastEventId = evt.id; }
            if (evt.type !== "ping") { this._dispatch(evt); }
          }
          continue;
        }
        if (raw.startsWith(":")) { continue; } // comment / keep-alive
        const colon = raw.indexOf(":");
        const field = colon < 0 ? raw : raw.slice(0, colon);
        let value = colon < 0 ? "" : raw.slice(colon + 1);
        if (value.startsWith(" ")) { value = value.slice(1); }
        if (field === "event") { block.type = value; }
        else if (field === "data") { block.data.push(value); }
        else if (field === "id") { block.id = value; }
        else if (field === "retry") {
          const ms = parseInt(value, 10);
          if (Number.isFinite(ms)) { this.maxBackoffMs = Math.min(10000, Math.max(100, ms)); }
        }
      }
    }
    return delivered > 0;
  }

  _dispatch(evt) {
    let data = null;
    if (evt.data.length) {
      const text = evt.data.join("\n");
      try { data = JSON.parse(text); }
      catch (e) {
        console.warn("[net] event", evt.type, "is not json");
        data = { raw: text };
      }
    }
    try {
      this.onEvent(evt.type, data || {}, evt.id);
    } catch (e) {
      console.error("[net] handler for", evt.type, e);
    }
  }
}

function emptyBlock() { return { type: "", data: [], id: undefined }; }

function finishBlock(block) {
  if (!block.data.length && !block.type) { return null; }
  return { type: block.type || "message", data: block.data, id: block.id };
}

// base64 helpers shared with the audio path
export function b64ToBytes(b64) {
  const clean = String(b64 || "").replace(/\s+/g, "");
  const len = clean.length;
  const pad = clean.endsWith("==") ? 2 : clean.endsWith("=") ? 1 : 0;
  const bytes = new Uint8Array(Math.floor((len * 3) / 4) - pad);
  let p = 0;
  const lut = b64Lut();
  let acc = 0;
  let bits = 0;
  for (let i = 0; i < len; i++) {
    const c = clean.charCodeAt(i);
    const v = c < lut.length ? lut[c] : -1;
    if (v < 0) { continue; }
    acc = (acc << 6) | v;
    bits += 6;
    if (bits >= 8) {
      bits -= 8;
      if (p < bytes.length) { bytes[p++] = (acc >> bits) & 0xff; }
    }
  }
  return bytes.subarray(0, p);
}

let _lut = null;
function b64Lut() {
  if (_lut) { return _lut; }
  const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  _lut = new Int16Array(128).fill(-1);
  for (let i = 0; i < alphabet.length; i++) { _lut[alphabet.charCodeAt(i)] = i; }
  return _lut;
}

export function bytesToB64(bytes) {
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}
