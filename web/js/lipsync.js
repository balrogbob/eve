// lipsync.js - plays the agent's speech and drives the mouth from the sound that is actually
// coming out of the speaker.
//
// speech arrives as SSE speech_start {turn_id, rate:24000, voice, lang, text},
//              speech_chunk {turn_id, seq, pcm_b64, frames} (s16le mono 24 kHz, ~120 ms each)
//              speech_end   {turn_id, seq, wav_url, ms}
// chunks land in a jitter buffer (about 150 ms of slack) and are then scheduled back to back as
// AudioBufferSourceNodes, so the seams are inaudible. Every source passes through an
// AnalyserNode; each frame we take three band energies plus RMS and a voicing estimate and map
// them onto the VRM1 visemes aa / ih / ou / ee / oh with a fast attack and a slower release, and
// a closed mouth when nothing is voiced. That means the mouth shape follows real TTS formants
// instead of bouncing randomly.
//
// avatar.js pulls getVisemes() once per rendered frame; this module never touches the scene.

import { b64ToBytes } from "./net.js";

const JITTER_S = 0.15;
const LEAD_S = 0.02;

export function createLipsync({ ui = null } = {}) {
  const state = {
    ctx: null,
    analyser: null,
    gain: null,
    master: null,
    turn: null,
    rate: 24000,
    voice: "",
    text: "",
    playing: false,
    pending: [],        // [{seq, data:Float32Array}]
    nextSeq: 0,
    nextStart: 0,
    sources: [],
    startedAt: 0,
    wavUrl: null,
    frames: 0,
    chunks: 0,
    freq: null,
    time: null,
    bands: [0, 0, 0],
    rms: 0,
    voiced: 0,
    level: 0,
  };

  const visemes = { aa: 0, ih: 0, ou: 0, ee: 0, oh: 0, open: 0, voiced: 0, level: 0 };
  const api = {};
  let pendingResolve = null;
  const listeners = { start: [], end: [] };

  function ensure() {
    if (state.ctx) { return state.ctx; }
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) {
      if (ui) { ui.toast("this browser has no Web Audio, lip-sync is off", "warn", 6000); }
      return null;
    }
    const ctx = new AC({ latencyHint: "interactive" });
    const master = ctx.createGain();
    master.gain.value = 1;
    const gain = ctx.createGain();
    gain.gain.value = 1;
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 1024;
    analyser.smoothingTimeConstant = 0.55;
    analyser.minDecibels = -95;
    analyser.maxDecibels = -12;
    // source -> analyser (a pass-through tap) -> gain -> destination
    analyser.connect(gain);
    gain.connect(master);
    master.connect(ctx.destination);
    state.ctx = ctx;
    state.analyser = analyser;
    state.gain = gain;
    state.master = master;
    state.freq = new Uint8Array(analyser.frequencyBinCount);
    state.time = new Float32Array(analyser.fftSize);
    state.nextStart = ctx.currentTime;
    return ctx;
  }

  function resume() {
    const ctx = ensure();
    if (ctx && ctx.state === "suspended") {
      ctx.resume().catch(() => {
        if (ui) { ui.toast("click anywhere once to let Eve make sound", "warn", 5000); }
      });
    }
    return ctx;
  }
  // the browser only lets the audio clock run after a gesture
  for (const ev of ["pointerdown", "keydown"]) {
    window.addEventListener(ev, () => { if (state.ctx && state.ctx.state === "suspended") { resume(); } }, { passive: true });
  }

  function s16toFloat(bytes) {
    const view = new DataView(bytes.buffer, bytes.byteOffset, Math.floor(bytes.byteLength / 2) * 2);
    const n = Math.floor(bytes.byteLength / 2);
    const out = new Float32Array(n);
    for (let i = 0; i < n; i++) {
      out[i] = view.getInt16(i * 2, true) / 32768;
    }
    return out;
  }

  function insertSorted(chunk) {
    const list = state.pending;
    let i = list.length;
    while (i > 0 && list[i - 1].seq > chunk.seq) { i -= 1; }
    list.splice(i, 0, chunk);
  }

  // ---------------------------------------------------------------- the public stream API
  api.speechStart = function speechStart(meta = {}) {
    resume();
    if (state.turn && state.turn !== meta.turn_id) { flushSources(); }
    state.turn = meta.turn_id || "_";
    state.rate = Number(meta.rate) || 24000;
    state.voice = meta.voice || "";
    state.lang = meta.lang || "";
    state.text = meta.text || "";
    state.pending = [];
    state.nextSeq = 0;
    state.startedAt = performance.now();
    state.playing = true;
    state.chunks = 0;
    state.frames = 0;
    if (state.ctx) { state.nextStart = Math.max(state.ctx.currentTime, state.nextStart); }
    fire("start", meta);
  };

  api.speechChunk = function speechChunk(data = {}) {
    if (!ensure()) { return; }
    const seq = Number.isFinite(data.seq) ? data.seq : state.nextSeq;
    state.nextSeq = seq + 1;
    const bytes = b64ToBytes(data.pcm_b64);
    if (!bytes.length) { return; }
    insertSorted({ seq, data: s16toFloat(bytes) });
    state.chunks += 1;
    schedule();
  };

  api.speechEnd = function speechEnd(data = {}) {
    state.wavUrl = data.wav_url || null;
    state.turn = null;
    schedule(true);
    const ms = Number.isFinite(data.ms) ? data.ms : (state.ctx ? (state.nextStart - state.ctx.currentTime) * 1000 : 0);
    fire("end", Object.assign({ ms }, data));
  };

  // an interrupt: drop everything queued and silence what is playing
  api.flush = function flush() {
    state.pending = [];
    state.turn = null;
    flushSources();
  };

  function flushSources() {
    for (const src of state.sources) {
      try { src.onended = null; src.stop(); } catch (e) { /* already done */ }
    }
    state.sources = [];
    if (state.ctx) { state.nextStart = state.ctx.currentTime; }
    state.playing = false;
  }

  // replay speech_end.wav_url through the same analyser so the mouth moves again
  api.replay = async function replay(url) {
    const ctx = resume();
    if (!ctx || !url) { return false; }
    let bytes;
    try {
      const res = await fetch(url, { cache: "no-store" });
      if (!res.ok) { throw new Error(`http ${res.status}`); }
      bytes = await res.arrayBuffer();
    } catch (e) {
      if (ui) { ui.toast(`could not load ${url}: ${e.message}`, "error"); }
      return false;
    }
    let buffer;
    try {
      buffer = await ctx.decodeAudioData(bytes.slice(0));
    } catch (e) {
      if (ui) { ui.toast("that audio file could not be decoded", "error"); }
      return false;
    }
    state.pending = [];
    state.nextStart = ctx.currentTime;
    playBuffer(buffer);
    state.playing = true;
    return true;
  };

  // a locally generated test utterance, used by ?mock=1 so lip-sync can be seen without a backend
  api.playTone = function playTone({ seconds = 1.2, rate = 24000, seed = 1 } = {}) {
    const ctx = resume();
    if (!ctx) { return null; }
    const n = Math.floor(seconds * rate);
    const buffer = ctx.createBuffer(1, n, rate);
    const data = buffer.getChannelData(0);
    let phase = 0;
    let rnd = seed * 9301;
    const rand = () => {
      rnd = (rnd * 9301 + 49297) % 233280;
      return rnd / 233280;
    };
    // a small "spoken-like" burst: three syllables, each a swept two-formant buzz plus noise
    const syllables = Math.max(1, Math.round(seconds / 0.34));
    for (let s = 0; s < syllables; s++) {
      const start = Math.floor((s / syllables) * n);
      const len = Math.floor(n / syllables * 0.8);
      const f0 = 120 + rand() * 60;
      const f1 = 300 + rand() * 900;
      const f2 = f1 + 500 + rand() * 1400;
      for (let i = 0; i < len && start + i < n; i++) {
        const t = i / rate;
        const env = Math.sin((Math.PI * i) / len);
        const vib = 1 + 0.02 * Math.sin(2 * Math.PI * 5 * t);
        phase += (2 * Math.PI * f0 * vib) / rate;
        let v = 0.55 * Math.sin(phase) + 0.22 * Math.sin(2 * phase) + 0.1 * Math.sin(3 * phase);
        v += 0.12 * Math.sin(2 * Math.PI * f1 * t) + 0.08 * Math.sin(2 * Math.PI * f2 * t);
        v += (rand() - 0.5) * 0.06;
        data[start + i] = v * env * 0.5;
      }
    }
    state.pending = [];
    state.nextStart = ctx.currentTime;
    playBuffer(buffer);
    state.playing = true;
    return buffer.duration;
  };

  // ---------------------------------------------------------------- scheduling
  function bufferedAhead() {
    if (!state.ctx) { return 0; }
    return state.nextStart - state.ctx.currentTime;
  }

  function schedule(force = false) {
    const ctx = state.ctx;
    if (!ctx || !state.pending.length) {
      if (force && ctx && !state.sources.length) { state.playing = false; }
      return;
    }
    // wait for the jitter buffer unless we are flushing the tail
    const have = state.pending.reduce((sum, c) => sum + c.data.length / state.rate, 0);
    if (!force && !state.turn && have < JITTER_S) { /* drain anyway */ }
    if (!force && state.turn && have < JITTER_S && bufferedAhead() < JITTER_S) { return; }
    while (state.pending.length) {
      const chunk = state.pending.shift();
      const len = chunk.data.length;
      const buffer = ctx.createBuffer(1, len, state.rate);
      buffer.copyToChannel(chunk.data, 0);
      state.frames += len;
      playBuffer(buffer);
    }
  }

  function playBuffer(buffer) {
    const ctx = state.ctx;
    const src = ctx.createBufferSource();
    src.buffer = buffer;
    src.connect(state.analyser);
    const when = Math.max(ctx.currentTime + LEAD_S, state.nextStart);
    state.nextStart = when + buffer.duration;
    src.onended = () => {
      const i = state.sources.indexOf(src);
      if (i >= 0) { state.sources.splice(i, 1); }
      if (!state.sources.length && !state.pending.length && !state.turn) { state.playing = false; }
      try { src.disconnect(); } catch (e) { /* ignore */ }
    };
    src.start(when);
    state.sources.push(src);
  }

  // ---------------------------------------------------------------- per frame analysis
  function bandEnergy(loHz, hiHz) {
    const nyquist = state.ctx.sampleRate / 2;
    const bins = state.analyser.frequencyBinCount;
    const lo = Math.max(0, Math.floor((loHz / nyquist) * bins));
    const hi = Math.min(bins - 1, Math.ceil((hiHz / nyquist) * bins));
    let sum = 0;
    let count = 0;
    for (let i = lo; i <= hi; i++) {
      const db = state.freq[i];
      sum += db * db;
      count += 1;
    }
    if (!count) { return 0; }
    return Math.sqrt(sum / count) / 255;
  }

  function spectralFlatness() {
    const nyquist = state.ctx.sampleRate / 2;
    const bins = state.analyser.frequencyBinCount;
    const lo = Math.max(1, Math.floor((70 / nyquist) * bins));
    const hi = Math.min(bins - 1, Math.ceil((4200 / nyquist) * bins));
    let logSum = 0;
    let linSum = 0;
    let n = 0;
    for (let i = lo; i <= hi; i++) {
      const v = Math.max(1e-5, state.freq[i] / 255);
      logSum += Math.log(v);
      linSum += v;
      n += 1;
    }
    if (!n) { return 1; }
    const geo = Math.exp(logSum / n);
    const ari = linSum / n;
    return ari > 1e-6 ? clamp01(geo / ari) : 1;
  }

  function clamp01(v) { return v < 0 ? 0 : v > 1 ? 1 : v; }

  function analyse() {
    if (!state.ctx || !state.analyser) { return false; }
    state.analyser.getByteFrequencyData(state.freq);
    state.analyser.getFloatTimeDomainData(state.time);
    let sq = 0;
    let zc = 0;
    let prev = 0;
    for (let i = 0; i < state.time.length; i++) {
      const v = state.time[i];
      sq += v * v;
      if ((v > 0 && prev <= 0) || (v <= 0 && prev > 0)) { zc += 1; }
      prev = v;
    }
    const rms = Math.sqrt(sq / state.time.length);
    const zcr = zc / state.time.length;
    const flat = spectralFlatness();
    state.bands[0] = bandEnergy(70, 420);
    state.bands[1] = bandEnergy(420, 1300);
    state.bands[2] = bandEnergy(1300, 4200);
    state.rms = rms;
    // voiced: tonal (low flatness), reasonably loud, and not hissy
    const tonal = clamp01((0.42 - flat) / 0.34);
    const loud = clamp01((rms - 0.012) / 0.055);
    const hiss = clamp01((zcr - 0.16) / 0.22);
    state.voiced = clamp01(0.72 * tonal + 0.28 * loud * (1 - hiss));
    state.level = clamp01(rms / 0.22);
    return true;
  }

  function smooth(current, target, attack, release, dt) {
    const rate = target > current ? attack : release;
    return current + (target - current) * (1 - Math.exp(-rate * dt));
  }

  api.update = function update(dt) {
    const step = Math.min(0.05, Math.max(0.001, dt));
    if (!analyse()) { return visemes; }
    const [b1, b2, b3] = state.bands;
    const total = Math.max(1e-5, b1 + b2 + b3);
    const r1 = b1 / total;
    const r2 = b2 / total;
    const r3 = b3 / total;
    const on = clamp01(state.voiced * 1.25);
    const open = clamp01((state.level * 0.75 + state.voiced * 0.55) * (state.rms > 0.004 ? 1 : 0.2));

    // which shape the sound is closest to, from where the energy sits
    const aa = clamp01((r1 * 0.55 + r2 * 0.45) * 1.15 - 0.18) * (0.55 + 0.45 * open);
    const ee = clamp01((r3 * 1.35 + r2 * 0.35) * 1.2 - 0.42);
    const ih = clamp01((r2 * 1.45 - r1 * 0.35 - r3 * 0.25) * 1.35 - 0.16);
    const ou = clamp01((r1 * 1.5 - r3 * 0.95 - 0.12)) * (1 - 0.5 * ee);
    const oh = clamp01((r1 * 0.85 + r2 * 0.75 - r3 * 0.4 - 0.12)) * (0.6 + 0.4 * open);

    const A = 46;   // attack, roughly 20 ms to reach most of a target
    const R = 11;   // release, roughly 90 ms to fall away
    visemes.aa = smooth(visemes.aa, aa * on, A, R, step);
    visemes.ih = smooth(visemes.ih, ih * on, A, R, step);
    visemes.ou = smooth(visemes.ou, ou * on, A * 0.9, R * 0.9, step);
    visemes.ee = smooth(visemes.ee, ee * on, A, R, step);
    visemes.oh = smooth(visemes.oh, oh * on, A, R, step);
    visemes.open = smooth(visemes.open, open * on, A, R * 0.85, step);
    visemes.voiced = smooth(visemes.voiced, state.voiced, A, R * 1.4, step);
    visemes.level = smooth(visemes.level, state.level, A, R, step);
    // never let two visemes fight past unity: renormalise the loudest winner
    const sum = visemes.aa + visemes.ih + visemes.ou + visemes.ee + visemes.oh;
    if (sum > 1.35) {
      const k = 1.35 / sum;
      for (const key of ["aa", "ih", "ou", "ee", "oh"]) { visemes[key] *= k; }
    }
    return visemes;
  };

  api.reset = function reset() {
    for (const key of Object.keys(visemes)) { visemes[key] = 0; }
  };

  api.getVisemes = () => visemes;
  api.isSpeaking = () => !!(state.playing || state.sources.length || state.pending.length);
  api.getState = () => ({
    turn: state.turn,
    rate: state.rate,
    voice: state.voice,
    text: state.text,
    chunks: state.chunks,
    frames: state.frames,
    ahead: bufferedAhead(),
    queued: state.pending.length,
    sources: state.sources.length,
    playing: api.isSpeaking(),
    sampleRate: state.ctx ? state.ctx.sampleRate : 0,
    outRate: state.ctx ? state.ctx.sampleRate : 0,
  });
  api.context = () => state.ctx;
  api.resume = resume;
  api.setVolume = (v) => { if (state.gain) { state.gain.gain.value = clamp01(num(v, 1)); } };
  api.wavUrl = () => state.wavUrl;

  function fire(kind, data) {
    for (const fn of listeners[kind]) {
      try { fn(data); } catch (e) { console.warn("[lipsync]", kind, e); }
    }
  }
  api.on = function on(kind, fn) {
    if (listeners[kind]) { listeners[kind].push(fn); }
    return api;
  };

  // set a promise that resolves once the current utterance has finished (used by the mock tape)
  api.whenQuiet = function whenQuiet() {
    if (!api.isSpeaking()) { return Promise.resolve(); }
    if (pendingResolve) { return pendingResolve; }
    pendingResolve = new Promise((resolve) => {
      const tick = () => {
        if (!api.isSpeaking()) {
          pendingResolve = null;
          resolve();
          return;
        }
        requestAnimationFrame(tick);
      };
      requestAnimationFrame(tick);
    });
    return pendingResolve;
  };

  function num(v, f) { const n = Number(v); return Number.isFinite(n) ? n : f; }

  return api;
}
