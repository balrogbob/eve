// mic.js - push to talk.
//
// An AudioWorklet (built from an inline Blob URL, so there is no extra file to serve) hands the
// captured float32 blocks to the main thread; holding them in memory while the button is down
// keeps the capture honest. On release the blocks are concatenated, decimated to 16 kHz mono,
// wrapped in a WAV header in JS and POSTed to /api/asr as raw bytes. The recognised text is
// dropped into the chat input so it can be edited first, unless auto-send is on.
//
// Space held down is push to talk; clicking the button toggles a latch so you can type while
// talking. A getUserMedia failure is a toast, never an unhandled rejection.

import { bytesToB64 } from "./net.js";

const TARGET_RATE = 16000;
const MIN_SECONDS = 0.28;

const WORKLET_SOURCE = `
class EveCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this._live = true;
    this.port.onmessage = (ev) => {
      const msg = ev.data || {};
      if (msg.type === 'stop') { this._live = false; }
      if (msg.type === 'sync') { this.port.postMessage({ type: 'ready', time: currentTime }); }
    };
  }
  process(inputs) {
    const input = inputs[0];
    if (!this._live) { return true; }
    if (input && input[0] && input[0].length) {
      const copy = new Float32Array(input[0].length);
      copy.set(input[0]);
      this.port.postMessage({ type: 'pcm', data: copy, rate: sampleRate }, [copy.buffer]);
    }
    return true;
  }
}
registerProcessor('eve-capture', EveCapture);
`;

function num(v, f) { const n = Number(v); return Number.isFinite(n) ? n : f; }

// decimate to 16 kHz mono with a simple linear interpolation: good enough for ASR
export function decimate(float32, fromRate, toRate = TARGET_RATE) {
  if (!float32.length || fromRate === toRate) { return float32; }
  const ratio = fromRate / toRate;
  const out = new Float32Array(Math.max(1, Math.floor(float32.length / ratio)));
  for (let i = 0; i < out.length; i++) {
    const src = i * ratio;
    const i0 = Math.floor(src);
    const i1 = Math.min(float32.length - 1, i0 + 1);
    const frac = src - i0;
    out[i] = float32[i0] * (1 - frac) + float32[i1] * frac;
  }
  return out;
}

export function encodeWav(samples, sampleRate = TARGET_RATE) {
  const bytes = samples.length * 2;
  const buffer = new ArrayBuffer(44 + bytes);
  const view = new DataView(buffer);
  const ascii = (offset, text) => {
    for (let i = 0; i < text.length; i++) { view.setUint8(offset + i, text.charCodeAt(i)); }
  };
  ascii(0, "RIFF");
  view.setUint32(4, 36 + bytes, true);
  ascii(8, "WAVE");
  ascii(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);          // PCM
  view.setUint16(22, 1, true);          // mono
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  ascii(36, "data");
  view.setUint32(40, bytes, true);
  let clip = 0;
  for (let i = 0; i < samples.length; i++) {
    const v = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(44 + i * 2, Math.round(v * 32767), true);
    clip = Math.max(clip, Math.abs(v));
  }
  return { bytes: new Uint8Array(buffer), peak: clip };
}

export function createMic({ api, ui = null, device = "" } = {}) {
  const mic = {
    active: false,
    latched: false,
    sending: false,
    error: null,
    lastText: "",
    seconds: 0,
    peak: 0,
    inRate: 0,
  };

  let ctx = null;
  let stream = null;
  let node = null;
  let source = null;
  let sink = null;
  let blocks = [];
  let blockSamples = 0;
  let level = 0;
  let startedAt = 0;

  async function ensureContext() {
    if (ctx) { return ctx; }
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) { throw new Error("this browser has no Web Audio"); }
    ctx = new AC({ latencyHint: "interactive" });
    if (!ctx.audioWorklet) { throw new Error("this browser has no AudioWorklet"); }
    const url = URL.createObjectURL(new Blob([WORKLET_SOURCE], { type: "application/javascript" }));
    try {
      await ctx.audioWorklet.addModule(url);
    } finally {
      setTimeout(() => URL.revokeObjectURL(url), 2000);
    }
    sink = ctx.createGain();
    sink.gain.value = 0;              // monitored nowhere: this is capture only
    sink.connect(ctx.destination);
    return ctx;
  }

  mic.devices = async function devices() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) { return []; }
    try {
      const all = await navigator.mediaDevices.enumerateDevices();
      return all.filter((d) => d.kind === "audioinput")
        .map((d) => ({ id: d.deviceId, label: d.label || "microphone" }));
    } catch (e) {
      return [];
    }
  };

  mic.open = async function open() {
    if (mic.active) { return true; }
    mic.error = null;
    try {
      await ensureContext();
      if (ctx.state === "suspended") { await ctx.resume(); }
      const wanted = device ? { exact: device } : undefined;
      const constraints = {
        audio: {
          channelCount: 1,
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
          deviceId: wanted,
        },
        video: false,
      };
      stream = await navigator.mediaDevices.getUserMedia(constraints);
    } catch (e) {
      mic.error = (e && e.name) || "error";
      const why = mic.error === "NotAllowedError" ? "the microphone permission was refused"
        : mic.error === "NotFoundError" ? "no microphone was found"
        : mic.error === "OverconstrainedError" ? "the chosen microphone is gone"
        : (e && e.message) || "microphone capture failed";
      if (ui) { ui.toast(`mic: ${why}`, "error", 6500); }
      mic.active = false;
      if (ui) { ui.setMicState("idle"); }
      return false;
    }
    blocks = [];
    blockSamples = 0;
    mic.seconds = 0;
    mic.peak = 0;
    source = ctx.createMediaStreamSource(stream);
    node = new AudioWorkletNode(ctx, "eve-capture");
    node.port.onmessage = (ev) => {
      const msg = ev.data || {};
      if (msg.type !== "pcm") { return; }
      const data = msg.data;
      mic.inRate = msg.rate || ctx.sampleRate;
      blocks.push(data);
      blockSamples += data.length;
      mic.seconds = blockSamples / mic.inRate;
      let sq = 0;
      for (let i = 0; i < data.length; i++) { sq += data[i] * data[i]; }
      const rms = Math.sqrt(sq / Math.max(1, data.length));
      level = Math.max(0, Math.min(1, rms * 6));
      if (ui) { ui.setMicLevel(level); }
    };
    source.connect(node);
    node.connect(sink);
    mic.active = true;
    startedAt = performance.now();
    if (ui) { ui.setMicState("armed"); }
    return true;
  };

  mic.close = function close() {
    if (node) {
      try {
        node.port.postMessage({ type: "stop" });
        node.disconnect();
      } catch (e) { /* gone */ }
      node = null;
    }
    if (source) { try { source.disconnect(); } catch (e) { /* gone */ } source = null; }
    if (stream) { for (const t of stream.getTracks()) { t.stop(); } stream = null; }
    mic.active = false;
    if (ui) { ui.setMicLevel(0); ui.setMicState("idle"); }
  };

  // send what was captured: decimate, wrap in a WAV, POST /api/asr
  mic.send = async function send() {
    if (!blocks.length || mic.sending) { mic.close(); return null; }
    const rate = mic.inRate || ctx.sampleRate;
    const total = blockSamples;
    const joined = new Float32Array(total);
    let at = 0;
    for (const b of blocks) { joined.set(b, at); at += b.length; }
    blocks = [];
    blockSamples = 0;
    const seconds = total / rate;
    mic.seconds = seconds;
    if (seconds < MIN_SECONDS) {
      mic.close();
      if (ui) { ui.toast(`that was too short to recognise (${seconds.toFixed(2)} s)`, "warn", 3800); }
      return null;
    }
    mic.sending = true;
    if (ui) { ui.setMicState("pending"); }
    const mono = decimate(joined, rate, TARGET_RATE);
    const wav = encodeWav(mono, TARGET_RATE);
    mic.peak = wav.peak;
    const res = await api.asr(wav.bytes);
    mic.sending = false;
    mic.close();
    if (!res.ok) {
      if (ui) {
        ui.toast(`speech recognition failed: ${res.error || "backend down"}`,
                 res.status === 0 ? "warn" : "error", 6500);
      }
      return null;
    }
    const text = String((res.data && res.data.text) || "").trim();
    if (!text) {
      if (ui) { ui.toast("nothing was recognised", "warn", 3500); }
      return null;
    }
    mic.lastText = text;
    if (ui) {
      if (ui.autoSendMic()) {
        ui.toast(`sent: ${text}`, "hint", 2600);
        ui.setChatText(text, false);
        ui.dom.chatInput.dispatchEvent(new Event("input"));
        const form = ui.dom.chatForm;
        if (form) { form.requestSubmit ? form.requestSubmit() : form.dispatchEvent(new Event("submit")); }
      } else {
        ui.setChatText(text, true);
        ui.focusChat();
      }
      ui.activity(`asr ${Math.round((res.data && res.data.ms) || (performance.now() - startedAt))} ms: ${text}`, "voice");
    }
    return text;
  };

  // push to talk: press and hold. A quick click latches instead.
  mic.down = async function down() {
    mic.latched = false;
    await mic.open();
  };
  mic.up = function up() {
    if (!mic.active) { return; }
    mic.send();
  };
  mic.toggle = async function toggle() {
    if (mic.active) { mic.latched = false; mic.up(); }
    else { mic.latched = true; await mic.open(); }
  };
  mic.level = () => level;
  mic.setDevice = (id) => { device = id || ""; };
  mic.deviceId = () => device;
  mic.state = () => ({ active: mic.active, seconds: mic.seconds, samples: blockSamples,
                       inRate: mic.inRate, error: mic.error, sending: mic.sending,
                       wav: blockSamples ? Math.floor(blockSamples / Math.max(1, mic.inRate / TARGET_RATE)) * 2 + 44 : 0 });
  return mic;
}

export { bytesToB64 };
