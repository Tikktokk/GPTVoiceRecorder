// Service worker: relays content-script reports to the loopback bridge.
// bridge.json (port + per-boot token) is written into this directory at container init.
let cfgPromise = null;

function config() {
  if (!cfgPromise) {
    cfgPromise = fetch(chrome.runtime.getURL("bridge.json")).then((r) => r.json());
  }
  return cfgPromise;
}

async function bridge(path, init) {
  const c = await config();
  const res = await fetch(`http://127.0.0.1:${c.port}${path}`, {
    ...init,
    headers: { "X-Voicerec-Token": c.token, "Content-Type": "application/json" },
    cache: "no-store",
    credentials: "omit",
  });
  if (!res.ok) throw new Error(`bridge ${res.status}`);
  return res.json();
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (sender.id !== chrome.runtime.id || !msg || typeof msg.type !== "string") return false;
  (async () => {
    if (msg.type === "profile") return bridge("/control/profile", { method: "GET" });
    if (msg.type === "report") {
      return bridge("/control/report", { method: "POST", body: JSON.stringify(msg.report) });
    }
    return { error: "unknown message" };
  })()
    .then(sendResponse)
    .catch((e) => sendResponse({ error: String(e && e.message ? e.message : e) }));
  return true; // async response
});
