// Entry page: one tap to start, audible status, heartbeats, viewer lifecycle.
// Status tones are synthesised here, on the phone, so they never enter the recording.
(() => {
  const $ = (id) => document.getElementById(id);
  const main = document.querySelector("main.recorder");
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const viewerPath = main.dataset.viewer;

  // One client id per tab (survives reloads in the same tab).
  let clientId = null;
  try { clientId = sessionStorage.getItem("vr-client"); } catch (_) {}
  if (!clientId) {
    const a = new Uint8Array(12);
    crypto.getRandomValues(a);
    clientId = "c" + Array.from(a, (b) => b.toString(16).padStart(2, "0")).join("");
    try { sessionStorage.setItem("vr-client", clientId); } catch (_) {}
  }

  let audio = null;          // AudioContext, unlocked by the Start tap
  let wakeLock = null;
  let heartbeat = null;
  let prev = null;           // previous status, for transition sounds
  let starting = false;
  let viewerIdleTimer = null;

  // ---------- sound ----------
  function unlockAudio() {
    if (!audio) {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (AC) audio = new AC();
    }
    if (audio && audio.state === "suspended") audio.resume();
  }
  function tone(freqs, dur = 0.14, gap = 0.06, gain = 0.18) {
    if (!audio) return;
    let t = audio.currentTime + 0.02;
    for (const f of freqs) {
      const o = audio.createOscillator(), g = audio.createGain();
      o.type = "sine"; o.frequency.value = f;
      g.gain.setValueAtTime(0, t);
      g.gain.linearRampToValueAtTime(gain, t + 0.01);
      g.gain.linearRampToValueAtTime(0, t + dur);
      o.connect(g).connect(audio.destination);
      o.start(t); o.stop(t + dur + 0.02);
      t += dur + gap;
    }
  }
  function say(text) {
    try {
      if (!("speechSynthesis" in window)) return;
      const u = new SpeechSynthesisUtterance(text);
      u.rate = 1.05; u.volume = 0.8;
      speechSynthesis.speak(u);
    } catch (_) {}
  }
  const sounds = {
    ready: () => { tone([660, 880]); setTimeout(() => say("Recording"), 450); },
    voice: () => tone([990], 0.09),
    armed: () => tone([440], 0.08),
    saved: () => { tone([880, 660, 880]); setTimeout(() => say("Saved"), 600); },
    problem: () => { tone([220, 220, 220], 0.2, 0.1, 0.22); setTimeout(() => say("Recording problem"), 900); },
  };

  // ---------- wake lock ----------
  async function lockScreen() {
    try {
      if ("wakeLock" in navigator && !wakeLock) {
        wakeLock = await navigator.wakeLock.request("screen");
        wakeLock.addEventListener("release", () => { wakeLock = null; });
      }
    } catch (_) { /* unsupported or denied: Auto-Lock setting applies (runbook) */ }
  }
  function releaseScreen() { if (wakeLock) { wakeLock.release().catch(() => {}); wakeLock = null; } }
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && heartbeat) lockScreen();
  });

  // ---------- viewer ----------
  function loadViewer() {
    const f = $("viewer");
    if (f.getAttribute("src") !== viewerPath) f.setAttribute("src", viewerPath);
    clearTimeout(viewerIdleTimer);
  }
  function unloadViewer() {
    // Releases the phone microphone and audio stream (no idle mic streaming).
    $("viewer").setAttribute("src", "about:blank");
  }

  // ---------- server calls ----------
  async function post(path, body) {
    const r = await fetch(path, {
      method: "POST", credentials: "same-origin", cache: "no-store",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
      body: JSON.stringify(body || {}),
    });
    if (r.status === 401) { location.href = "/login?next=/"; return null; }
    let data = null;
    try { data = await r.json(); } catch (_) {}
    if (!r.ok) throw Object.assign(new Error((data && data.message) || r.statusText), { status: r.status });
    return data;
  }
  function startHeartbeat() {
    if (heartbeat) return;
    const beat = () => post("/api/heartbeat", { client_id: clientId }).catch(() => {});
    beat();
    heartbeat = setInterval(beat, 3000);
  }
  function stopHeartbeat() { clearInterval(heartbeat); heartbeat = null; }

  // ---------- UI ----------
  const LABEL = {
    IDLE: "Ready", CONNECTING: "Connecting", ARMING: "Arming", ACTIVE: "Recording",
    STOPPING: "Stopping", FINALISING: "Saving", SAVED: "Saved", PARTIAL: "Partial", ERROR: "Error",
    UNAVAILABLE: "Offline",
  };
  const BUSY = new Set(["CONNECTING", "ARMING", "ACTIVE", "STOPPING", "FINALISING"]);
  const fmt = (s) => {
    s = Math.max(0, Math.floor(s));
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60;
    return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(x).padStart(2, "0");
  };

  function render(st) {
    const state = st.state || "UNAVAILABLE";
    const mine = st.lease && st.lease.client_id === clientId;
    const otherHolds = BUSY.has(state) && st.lease && !mine;
    const pill = $("state");
    pill.textContent = LABEL[state] || state;
    pill.className = "pill s-" + state.toLowerCase();
    $("start").disabled = starting || BUSY.has(state) || state === "UNAVAILABLE" || st.recovering;
    $("start").hidden = BUSY.has(state);
    $("stop").hidden = !BUSY.has(state) || state === "STOPPING" || state === "FINALISING";

    let detail = "", msg = "";
    const sess = st.session;
    if (state === "ACTIVE" && sess) {
      $("elapsed").textContent = fmt(sess.elapsed_s);
      const v = sess.voice || {};
      if (v.state === "awaiting_owner") detail = "Start Voice in the viewer below";
      else if (v.state === "active") detail = v.verified ? "Voice active" : "Voice active (browser mic in use)";
      if (sess.stop_armed) detail = "Say the stop command again to confirm";
      if (sess.detector === "failed") msg = "Hands-free stop unavailable — use Stop.";
    } else {
      $("elapsed").textContent = "";
    }
    if (state === "CONNECTING" && st.connect_problems && st.connect_problems.length) {
      msg = st.connect_problems.map((p) => p.split(": ").slice(1).join(": ") || p).join(" · ");
    }
    if (otherHolds) msg = "Another device is recording. Stop is still available here.";
    if (state === "SAVED" && st.last_result) {
      detail = "Saved " + fmt(st.last_result.duration_s || 0);
      if (st.last_result.voice_end_note) msg = st.last_result.voice_end_note;
    }
    if ((state === "PARTIAL" || state === "ERROR") && (st.last_result || st.last_error)) {
      const r = st.last_result || {};
      const e = st.last_error || {};
      detail = r.stop_reason_text || (e.reason || "").replace(/_/g, " ");
      // "code: explanation" -> explanation first, then what to do about it
      const what = e.detail ? (e.detail.split(": ").slice(1).join(": ") || e.detail) : "";
      msg = [what && what.charAt(0).toUpperCase() + what.slice(1) + ".", r.hint || e.hint]
        .filter(Boolean).join(" ");
    }
    if (st.recovering) msg = "Recovering an interrupted recording…";
    if (state === "UNAVAILABLE") msg = st.message || "Recorder service unavailable.";
    if (st.storage && st.storage.free_bytes && st.storage.free_bytes < 20e9 && !msg) {
      msg = "Low disk space: " + (st.storage.free_bytes / 1e9).toFixed(1) + " GB free.";
    }
    $("detail").textContent = detail;
    $("message").textContent = msg;
    $("stop").hidden = $("stop").hidden && !otherHolds;
  }

  function transitions(st) {
    const p = prev || {};
    const state = st.state;
    if (state === "ACTIVE" && p.state !== "ACTIVE") sounds.ready();
    const voiceNow = st.session && st.session.voice && st.session.voice.capture_seen;
    const voiceBefore = p.session && p.session.voice && p.session.voice.capture_seen;
    if (state === "ACTIVE" && voiceNow && !voiceBefore && p.state === "ACTIVE") sounds.voice();
    if (st.session && st.session.stop_armed && !(p.session && p.session.stop_armed)) sounds.armed();
    if (p.state && BUSY.has(p.state) && !BUSY.has(state)) {
      if (state === "SAVED") sounds.saved(); else sounds.problem();
      stopHeartbeat();
      releaseScreen();
      unloadViewer();
    }
    if (p.state === "ACTIVE" && st.session && st.session.detector === "failed" &&
        !(p.session && p.session.detector === "failed")) sounds.problem();
  }

  async function poll() {
    let st;
    try {
      const r = await fetch("/api/status", { credentials: "same-origin", cache: "no-store" });
      if (r.status === 401) { location.href = "/login?next=/"; return; }
      st = await r.json();
    } catch (_) {
      st = { state: "UNAVAILABLE" };
    }
    const mine = st.lease && st.lease.client_id === clientId;
    if (BUSY.has(st.state) && mine) { startHeartbeat(); loadViewer(); }
    transitions(st);
    render(st);
    prev = st;
  }

  $("start").addEventListener("click", async () => {
    unlockAudio();             // the user gesture that unlocks sound on iOS
    tone([520], 0.05, 0, 0.05);
    lockScreen();
    loadViewer();
    starting = true;
    $("start").disabled = true;
    $("message").textContent = "Connecting the viewer…";
    try {
      await post("/api/start", { client_id: clientId });
      startHeartbeat();
    } catch (e) {
      $("message").textContent = e.message;
      sounds.problem();
      viewerIdleTimer = setTimeout(unloadViewer, 120000);
    } finally {
      starting = false;
      poll();
    }
  });

  $("stop").addEventListener("click", async () => {
    unlockAudio();
    try { await post("/api/stop", {}); } catch (e) { $("message").textContent = e.message; }
    poll();
  });

  poll();
  setInterval(poll, 1000);
})();
