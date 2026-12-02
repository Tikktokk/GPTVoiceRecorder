// Content script: observes only the *visible* Voice controls and blocking states
// described by the server-side UI profile. It sends state flags, never page text,
// and clicks a control only when exactly one visible element matches.
(() => {
  const POLL_MS = 500;
  let profile = null;
  let handled = null; // last command id executed
  let pendingAck = null; // ack to deliver with the next report

  const visible = (el) => {
    if (!(el instanceof Element)) return false;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== "hidden" && cs.display !== "none" &&
      !el.disabled && el.getAttribute("aria-hidden") !== "true";
  };
  const label = (el) =>
    (el.getAttribute("aria-label") || el.getAttribute("title") || el.textContent || "")
      .replace(/\s+/g, " ").trim().toLowerCase().slice(0, 120);
  const regexes = (list) => (list || []).map((p) => new RegExp(p, "i"));
  const controls = () => Array.from(document.querySelectorAll('button,[role="button"]')).filter(visible);
  const matching = (patterns) => {
    const rs = regexes(patterns);
    return controls().filter((el) => rs.some((r) => r.test(label(el))));
  };

  function blockingStates() {
    const found = [];
    let text = null;
    for (const b of profile.blocking || []) {
      let hit = (b.selectors || []).some((s) => Array.from(document.querySelectorAll(s)).some(visible));
      if (!hit && b.text) {
        const rs = regexes(b.text);
        if (b.buttons_only) {
          hit = controls().some((el) => rs.some((r) => r.test(label(el))));
        } else {
          if (text === null) text = (document.body ? document.body.innerText : "").slice(0, 50000);
          hit = rs.some((r) => r.test(text));
        }
      }
      if (hit) found.push(b.name);
    }
    return found;
  }

  function state() {
    const here = location.origin + location.pathname;
    const urlOk = regexes(profile.url_patterns).some((r) => r.test(here));
    const starts = matching(profile.start_labels);
    const ends = matching(profile.end_labels);
    const ambiguous = [];
    if (starts.length > 1) ambiguous.push("start");
    if (ends.length > 1) ambiguous.push("end");
    if (starts.length && ends.length) ambiguous.push("start_and_end_visible");
    const voice = ends.length === 1 && !starts.length ? "active" : starts.length === 1 && !ends.length ? "idle" : "unknown";
    return {
      profile: profile.name, version: "0.1.0", url_ok: urlOk, voice,
      start_visible: starts.length === 1, end_visible: ends.length === 1,
      blocking: urlOk ? blockingStates() : [], ambiguous,
    };
  }

  function execute(cmd) {
    const patterns = cmd.command === "start_voice" ? profile.start_labels
      : cmd.command === "end_voice" ? profile.end_labels : null;
    if (!patterns) return { id: cmd.id, result: "unknown_command" };
    const s = state();
    if (!s.url_ok) return { id: cmd.id, result: "unexpected_page" };
    if (s.blocking.length) return { id: cmd.id, result: "blocked" };
    const els = matching(patterns);
    if (els.length === 0) return { id: cmd.id, result: "not_found" };
    if (els.length > 1) return { id: cmd.id, result: "ambiguous" };
    els[0].click();
    return { id: cmd.id, result: "clicked" };
  }

  async function tick() {
    if (!profile) {
      const p = await chrome.runtime.sendMessage({ type: "profile" });
      if (!p || p.error || !Array.isArray(p.start_labels)) return;
      profile = p;
    }
    const report = state();
    if (pendingAck) report.ack = pendingAck;
    const resp = await chrome.runtime.sendMessage({ type: "report", report });
    if (!resp || resp.error) return;
    if (report.ack) pendingAck = null;
    const cmd = resp.command;
    if (cmd && typeof cmd.id === "string" && cmd.id !== handled) {
      handled = cmd.id;
      pendingAck = execute(cmd);
    }
  }

  let busy = false;
  setInterval(() => {
    if (busy) return;
    busy = true;
    tick().catch(() => {}).finally(() => { busy = false; });
  }, POLL_MS);
})();
