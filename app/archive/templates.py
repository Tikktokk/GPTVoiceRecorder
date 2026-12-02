"""Server-rendered HTML. Every dynamic value goes through esc(). No inline scripts (CSP)."""

from __future__ import annotations

from html import escape
from typing import Any, Dict, List, Optional


def esc(v: Any) -> str:
    return escape("" if v is None else str(v), quote=True)


def fmt_duration(s: Optional[float]) -> str:
    if s is None:
        return "—"
    s = int(round(s))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def fmt_bytes(n: Optional[int]) -> str:
    if not n:
        return "—"
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if n < 1000:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000.0
    return f"{n:.1f} PB"


def page(title: str, body: str, *, csrf: str = "", nav: bool = True, cls: str = "") -> str:
    navhtml = ""
    if nav:
        navhtml = (
            '<header class="top"><a class="brand" href="/">Voice Recorder</a>'
            '<nav><a href="/">Record</a><a href="/archive">Archive</a>'
            '<form method="post" action="/logout" class="inline">'
            f'<input type="hidden" name="csrf" value="{esc(csrf)}"><button class="link">Sign out</button>'
            "</form></nav></header>"
        )
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1, viewport-fit=cover\">"
        "<meta name=\"apple-mobile-web-app-capable\" content=\"yes\">"
        f"<meta name=\"csrf-token\" content=\"{esc(csrf)}\">"
        f"<title>{esc(title)}</title><link rel=\"stylesheet\" href=\"/static/style.css\">"
        "<script src=\"/static/common.js\" defer></script>"
        f"</head><body class=\"{esc(cls)}\">{navhtml}{body}</body></html>"
    )


def login_page(form_token: str, next_url: str, error: Optional[str], reauth: bool = False) -> str:
    title = "Confirm it's you" if reauth else "Sign in"
    action = "/reauth" if reauth else "/login"
    err = f'<p class="error" role="alert">{esc(error)}</p>' if error else ""
    body = (
        f'<main class="narrow"><h1>{esc(title)}</h1>{err}'
        f'<form method="post" action="{action}" class="stack">'
        f'<input type="hidden" name="form_token" value="{esc(form_token)}">'
        f'<input type="hidden" name="next" value="{esc(next_url)}">'
        '<label>Password<input type="password" name="password" autocomplete="current-password" '
        'required autofocus></label><button class="primary">Continue</button></form></main>'
    )
    return page(title, body, nav=False)


def entry_page(csrf: str, viewer_path: str, g0_banner: Optional[str]) -> str:
    banner = f'<div class="banner warn" role="note">{esc(g0_banner)}</div>' if g0_banner else ""
    body = f"""
<main class="recorder" data-viewer="{esc(viewer_path)}">
  {banner}
  <section class="bar" aria-live="polite">
    <div class="status">
      <span id="state" class="pill">…</span>
      <span id="detail" class="detail"></span>
    </div>
    <div class="actions">
      <span id="elapsed" class="elapsed"></span>
      <button id="start" class="primary" disabled>Start</button>
      <button id="stop" class="danger" hidden>Stop</button>
    </div>
  </section>
  <p id="message" class="message"></p>
  <div class="viewer-wrap"><iframe id="viewer" title="Remote browser" src="about:blank"
       allow="microphone; autoplay; fullscreen; screen-wake-lock"></iframe></div>
</main>
<script src="/static/recorder.js" defer></script>"""
    return page("Voice Recorder", body, csrf=csrf, cls="app")


def archive_page(csrf: str, items: List[Dict[str, Any]], storage: Dict[str, Any], notice: Optional[str]) -> str:
    rows = []
    for it in items:
        dl = " ".join(
            f'<a href="/archive/{esc(it["id"])}/download/{esc(f)}">{esc(f.split(".")[-1].upper())}</a>'
            for f in it["files"] if f != "manifest.json")
        rows.append(
            f'<tr><td><a href="/archive/{esc(it["id"])}"><time data-utc="{esc(it["started_utc"])}">'
            f'{esc(it["started_utc"])}</time></a></td>'
            f'<td>{fmt_duration(it["duration_s"])}</td>'
            f'<td><span class="pill s-{esc(it["status"])}">{esc(it["status"])}</span></td>'
            f'<td class="hide-sm">{esc(it["stop_reason"] or "")}</td>'
            f'<td class="hide-sm">{fmt_bytes(it["bytes"])}</td><td>{dl or "—"}</td></tr>')
    table = ("<table><thead><tr><th>Started</th><th>Length</th><th>Status</th>"
             "<th class=\"hide-sm\">Ended by</th><th class=\"hide-sm\">Size</th><th>Files</th></tr></thead>"
             f"<tbody>{''.join(rows)}</tbody></table>") if rows else '<p class="empty">No recordings yet.</p>'
    note = f'<p class="banner ok" role="status">{esc(notice)}</p>' if notice else ""
    body = (
        f'<main class="wide"><h1>Archive</h1>{note}'
        f'<p class="meta">{len(items)} recordings · {fmt_bytes(storage["used_bytes"])} used · '
        f'{fmt_bytes(storage["free_bytes"])} free (≈{esc(storage["pcm_hours_left"])} h at PCM size)</p>'
        f'{table}</main>')
    return page("Archive", body, csrf=csrf)


def detail_page(csrf: str, d: Dict[str, Any]) -> str:
    s, m = d["summary"], d["manifest"]
    sid = esc(s["id"])
    files = "".join(f'<li><a href="/archive/{sid}/download/{esc(f)}">{esc(f)}</a></li>' for f in s["files"])
    chunks = "".join(f'<li><a href="/archive/{sid}/download/{esc(c)}">{esc(c)}</a></li>'
                     for c in d["chunk_files"])
    problems = "".join(f"<li>{esc(p)}</li>" for p in (m.get("errors") or []))
    warnings = "".join(f"<li>{esc(p)}</li>" for p in (m.get("warnings") or [])[-10:])
    gaps = m.get("gaps") or []
    loss = m.get("loss") or {}
    audio = ""
    if "listening.opus" in s["files"] or "conversation.flac" in s["files"]:
        src = "listening.opus" if "listening.opus" in s["files"] else "conversation.flac"
        audio = f'<audio controls preload="metadata" src="/archive/{sid}/download/{src}"></audio>'
    body = f"""
<main class="wide">
  <p><a href="/archive">← Archive</a></p>
  <h1><time data-utc="{esc(s['started_utc'])}">{esc(s['started_utc'])}</time></h1>
  <p><span class="pill s-{esc(s['status'])}">{esc(s['status'])}</span>
     · {fmt_duration(s['duration_s'])} · ended by {esc(s['stop_reason'])} · target {esc(s['target'])}</p>
  {audio}
  <h2>Files</h2><ul>{files or '<li>No final files</li>'}</ul>
  <dl class="facts">
    <dt>Recorded</dt><dd>{esc(loss.get('recorded_s'))} s</dd>
    <dt>Wallclock</dt><dd>{esc(loss.get('wallclock_elapsed_s'))} s</dd>
    <dt>Unrecorded</dt><dd>{esc(loss.get('unrecorded_s'))} s</dd>
    <dt>Gap events</dt><dd>{len(gaps)}</dd>
    <dt>Channels</dt><dd>left = your microphone, right = assistant</dd>
  </dl>
  {'<h2>Problems</h2><ul class="problems">' + problems + '</ul>' if problems else ''}
  {'<details><summary>Warnings</summary><ul>' + warnings + '</ul></details>' if warnings else ''}
  {'<details><summary>Chunks (' + str(len(d['chunk_files'])) + ')</summary><ul>' + chunks + '</ul></details>' if chunks else ''}
  <h2>Delete</h2>
  <form method="post" action="/archive/{sid}/delete" class="stack danger-zone">
    <input type="hidden" name="csrf" value="{esc(csrf)}">
    <label class="check"><input type="checkbox" name="confirm" value="yes" required>
      Permanently delete this recording and all its files. This cannot be undone.</label>
    <button class="danger">Delete recording</button>
  </form>
</main>"""
    return page("Recording", body, csrf=csrf)


def message_page(title: str, text: str, csrf: str = "") -> str:
    return page(title, f'<main class="narrow"><h1>{esc(title)}</h1><p>{esc(text)}</p>'
                       '<p><a href="/">Back</a></p></main>', csrf=csrf)
