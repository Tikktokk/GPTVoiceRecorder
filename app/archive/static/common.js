// Shared page helpers: show UTC timestamps in the viewer's local time.
document.addEventListener("DOMContentLoaded", () => {
  for (const el of document.querySelectorAll("time[data-utc]")) {
    const d = new Date(el.dataset.utc);
    if (!isNaN(d)) {
      el.textContent = d.toLocaleString(undefined, {
        year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
      });
      el.title = el.dataset.utc;
    }
  }
});
