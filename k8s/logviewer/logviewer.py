"""
Gouda Gaze log viewer: a small read-only web page for the lab, no login.

  /             index
  /files/       the app's log files (directory listing), view or download each
  /loki/        every log stream in Loki, with line counts for the last hour
  /loki/view    lines from Loki for a LogQL selector, time range and text filter

Standard library only (runs on a plain python:3.12-slim image).
Settings come from the environment: LOG_DIR, LOKI_URL, PORT.
"""

from __future__ import annotations

import html
import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LOG_DIR  = Path(os.environ.get("LOG_DIR", "/logs"))
LOKI_URL = os.environ.get("LOKI_URL", "http://talha-loki.talha-monitoring.svc:3100").rstrip("/")
PORT     = int(os.environ.get("PORT", "8088"))

# What the Loki page lists: the app's own log files and the containers it relies on.
LOGGERS = [
    ("http",    "every request: method, path, status, user, IP, time taken"),
    ("auth",    "logins, failed logins, registrations, admin actions"),
    ("ptz",     "pan/tilt moves and presets"),
    ("privacy", "privacy mode on/off and camera sync"),
    ("app",     "general app events and camera errors"),
]
CONTAINERS = [
    ("talha-gouda/go2rtc",    "go2rtc: live video (RTSP in, WebRTC out)"),
    ("talha-camera/api",      "fake camera: HTTP API requests"),
    ("talha-camera/mediamtx", "fake camera: RTSP server"),
    ("talha-camera/looper",   "fake camera: video encoder"),
]

LINE_CHOICES  = ["100", "500", "2000", "all"]
SINCE_CHOICES = ["15m", "1h", "6h", "24h", "7d"]
LIMIT_CHOICES = ["100", "500", "2000", "5000"]

CSS = """
:root { --bg:#1c1c1c; --fg:#D4AA7D; --dim:#8a7660; --row:#242424; --err:#e57373; --warn:#e0b050; }
body { background:var(--bg); color:var(--fg); font-family:'Segoe UI',sans-serif; margin:0; padding:16px 24px; }
a { color:var(--fg); } a:visited { color:var(--fg); }
h1 { font-size:1rem; letter-spacing:5px; text-transform:uppercase; opacity:.8; margin:0 0 4px; }
h2 { font-size:.8rem; letter-spacing:2px; text-transform:uppercase; margin:24px 0 8px; }
nav { margin:6px 0 16px; font-size:.85rem; } nav a { margin-right:18px; }
table { border-collapse:collapse; font-size:.85rem; min-width:600px; }
th { text-align:left; font-size:.7rem; letter-spacing:1px; text-transform:uppercase; color:var(--dim); padding:4px 12px 4px 0; }
td { padding:4px 16px 4px 0; border-top:1px solid #2c2c2c; vertical-align:top; }
.num { text-align:right; font-variant-numeric:tabular-nums; }
form { display:flex; flex-wrap:wrap; gap:10px; align-items:center; font-size:.85rem; margin:8px 0 12px; }
input, select, button { background:#2a2a2a; color:var(--fg); border:1px solid #444; padding:4px 8px; font-size:.85rem; }
input[name=query] { width:420px; font-family:monospace; }
pre { background:#151515; padding:10px 12px; font-size:.78rem; line-height:1.35; white-space:pre-wrap;
      word-break:break-all; border:1px solid #2c2c2c; }
.meta { color:var(--dim); font-size:.8rem; }
.e { color:var(--err); } .w { color:var(--warn); }
.ts { color:var(--dim); } .lbl { color:#9db0c8; }
"""


def esc(s: object) -> str:
    return html.escape(str(s), quote=True)


def colour(line: str) -> str:
    """Escape a log line and tint errors and warnings."""
    e = esc(line)
    if any(k in line for k in ("| ERROR", "| CRITICAL", "level=error", " ERR ", "[error]")):
        return f'<span class="e">{e}</span>'
    if any(k in line for k in ("| WARNING", "level=warn", " WRN ", "[warn")):
        return f'<span class="w">{e}</span>'
    return e


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def page(title: str, body: str, refresh: int = 0) -> bytes:
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8">{meta}
<title>{esc(title)} - Gouda Gaze logs</title><style>{CSS}</style></head><body>
<h1>Gouda Gaze logs</h1>
<nav><a href="/">Home</a><a href="/files/">App log files</a><a href="/loki/">Loki streams</a>
<a href="http://44.41.5.110:1122" target="_blank">App</a><a href="http://44.41.5.120:30300" target="_blank">Grafana</a></nav>
{body}</body></html>""".encode()


def options(name: str, choices: list[str], current: str) -> str:
    opts = "".join(f'<option{" selected" if c == current else ""}>{esc(c)}</option>' for c in choices)
    return f'<select name="{name}" onchange="this.form.submit()">{opts}</select>'


def loki_get(path: str, params: dict) -> dict:
    url = f"{LOKI_URL}{path}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=20) as r:
        return json.load(r)


class Handler(BaseHTTPRequestHandler):
    server_version = "GoudaLogViewer/1.0"

    def log_message(self, fmt, *args):
        print(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} | {self.address_string()} | {fmt % args}", flush=True)

    def send(self, status: int, body: bytes, ctype: str = "text/html; charset=utf-8", extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        q = {k: v[-1] for k, v in urllib.parse.parse_qs(url.query).items()}
        try:
            if url.path == "/":
                return self.index()
            if url.path in ("/files", "/files/"):
                return self.file_list()
            if url.path.startswith("/files/"):
                return self.file_view(urllib.parse.unquote(url.path[len("/files/"):]), q)
            if url.path in ("/loki", "/loki/"):
                return self.loki_list()
            if url.path == "/loki/view":
                return self.loki_view(q)
            return self.send(404, page("Not found", "<p>Not found.</p>"))
        except Exception as e:  # show the error instead of a blank page
            return self.send(500, page("Error", f"<pre>{esc(repr(e))}</pre>"))

    # ── pages ────────────────────────────────────────────
    def index(self):
        body = f"""
<h2>App log files</h2>
<p><a href="/files/">/files/</a> &mdash; the files Gouda Gaze writes (<span class="meta">{esc(LOG_DIR)}</span>,
read-only from the app's volume): http, auth, ptz, privacy, app, app-error and rotated copies.</p>
<h2>Loki</h2>
<p><a href="/loki/">/loki/</a> &mdash; the same app logs searchable over 7 days, plus go2rtc and the fake camera
(<span class="meta">{esc(LOKI_URL)}</span>).</p>
<h2>Quick links</h2>
<ul>
<li><a href="/files/http.log?lines=500&refresh=5">http.log, live</a></li>
<li><a href="/files/auth.log?lines=all">auth.log, all</a></li>
<li><a href="/loki/view?query=%7Blogger%3D%22auth%22%7D&since=24h&filter=LOGIN_FAILURE">Failed logins, 24h (Loki)</a></li>
<li><a href="/loki/view?query=%7Bsource%3D%22logfile%22%2C+level%3D~%22ERROR%7CWARNING%22%7D&since=24h">App errors and warnings, 24h (Loki)</a></li>
<li><a href="/loki/view?query=%7Bnamespace%3D%22talha-camera%22%2C+container%3D%22api%22%7D&since=15m">Fake camera requests, 15m (Loki)</a></li>
<li><a href="/loki/view?query=%7Bnamespace%3D%22talha-gouda%22%2C+container%3D%22go2rtc%22%7D&since=6h">go2rtc, 6h (Loki)</a></li>
</ul>"""
        self.send(200, page("Home", body))

    def file_list(self):
        rows = []
        for f in sorted(LOG_DIR.iterdir(), key=lambda p: p.name):
            if not f.is_file():
                continue
            st = f.stat()
            name = urllib.parse.quote(f.name)
            mtime = datetime.fromtimestamp(st.st_mtime, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            rows.append(f'<tr><td><a href="/files/{name}">{esc(f.name)}</a></td>'
                        f'<td class="num">{human_size(st.st_size)}</td><td>{mtime} UTC</td>'
                        f'<td><a href="/files/{name}?lines=500&refresh=5">live</a> &nbsp; '
                        f'<a href="/files/{name}?raw=1">raw</a></td></tr>')
        body = (f'<h2>Index of {esc(LOG_DIR)}/</h2><table><tr><th>File</th><th class="num">Size</th>'
                f'<th>Modified</th><th></th></tr>{"".join(rows) or "<tr><td>(empty)</td></tr>"}</table>'
                '<p class="meta">Files rotate at 5 MB, keeping .1 to .3. Times are UTC.</p>')
        self.send(200, page("Files", body))

    def file_view(self, name: str, q: dict):
        allowed = {p.name for p in LOG_DIR.iterdir() if p.is_file()}
        if name not in allowed:   # only names from the listing, so no path tricks
            return self.send(404, page("Not found", f"<p>No such log file: {esc(name)}</p>"))
        path = LOG_DIR / name
        if q.get("raw"):
            return self.send(200, path.read_bytes(), "text/plain; charset=utf-8",
                             {"Content-Disposition": f'inline; filename="{name}"'})
        lines_opt = q.get("lines", "500") if q.get("lines", "500") in LINE_CHOICES else "500"
        refresh = int(q["refresh"]) if q.get("refresh", "").isdigit() else 0
        filt = q.get("filter", "")
        text = path.read_text(errors="replace").splitlines()
        if filt:
            text = [l for l in text if filt.lower() in l.lower()]
        total = len(text)
        if lines_opt != "all":
            text = text[-int(lines_opt):]
        refresh_opt = options("refresh", ["0", "5", "15", "60"], str(refresh))
        body = f"""<h2>{esc(name)}</h2>
<form method="get">
 lines {options("lines", LINE_CHOICES, lines_opt)}
 auto-refresh (s) {refresh_opt}
 filter <input name="filter" value="{esc(filt)}" placeholder="text, e.g. LOGIN_FAILURE"> <button>Apply</button>
 <a href="/files/{urllib.parse.quote(name)}?raw=1">raw</a>
</form>
<p class="meta">showing {len(text)} of {total} lines{' matching' if filt else ''}, oldest first; times UTC</p>
<pre>{chr(10).join(colour(l) for l in text) or "(no lines)"}</pre>
<script>window.scrollTo(0, document.body.scrollHeight);</script>"""
        self.send(200, page(name, body, refresh))

    def loki_list(self):
        counts = loki_get("/loki/api/v1/query", {
            "query": 'sum by (logger) (count_over_time({source="logfile"}[1h]))', "time": str(time.time())})
        file_counts = {r["metric"].get("logger", ""): int(float(r["value"][1])) for r in counts["data"]["result"]}
        counts = loki_get("/loki/api/v1/query", {
            "query": 'sum by (job) (count_over_time({source="stdout"}[1h]))', "time": str(time.time())})
        job_counts = {r["metric"].get("job", ""): int(float(r["value"][1])) for r in counts["data"]["result"]}

        def link(selector: str, since: str = "1h") -> str:
            return esc("/loki/view?" + urllib.parse.urlencode({"query": selector, "since": since}))

        rows_files = ""
        for lg, desc in LOGGERS:
            sel = '{logger="%s"}' % lg
            problems = '{logger="%s", level=~"ERROR|WARNING"}' % lg
            rows_files += (f'<tr><td><a href="{link(sel)}">{esc(lg)}</a></td><td>{esc(desc)}</td>'
                           f'<td class="num">{file_counts.get(lg, 0)}</td>'
                           f'<td><a href="{link(problems, "24h")}">errors + warnings, 24h</a></td></tr>')
        rows_ctr = ""
        for job, desc in CONTAINERS:
            sel = '{job="%s"}' % job
            rows_ctr += (f'<tr><td><a href="{link(sel)}">{esc(job.split("/")[1])}</a></td><td>{esc(desc)}</td>'
                         f'<td class="num">{job_counts.get(job, 0)}</td></tr>')
        body = f"""<h2>App log files</h2>
<table><tr><th>Logger</th><th>Contents</th><th class="num">Lines, last hour</th><th></th></tr>{rows_files}</table>
<h2>Supporting containers (stdout)</h2>
<table><tr><th>Container</th><th>Contents</th><th class="num">Lines, last hour</th></tr>{rows_ctr}</table>
<p class="meta">Kept 7 days. DEBUG lines from the app are not shipped; use <a href="/files/">/files/</a> for those.</p>"""
        self.send(200, page("Loki", body))

    def loki_view(self, q: dict):
        selector = q.get("query", '{source="logfile"}').strip() or '{source="logfile"}'
        since = q.get("since", "1h") if q.get("since", "1h") in SINCE_CHOICES else "1h"
        limit = q.get("limit", "500") if q.get("limit", "500") in LIMIT_CHOICES else "500"
        filt = q.get("filter", "")
        logql = selector + (f' |= {json.dumps(filt)}' if filt else "")
        error, entries = "", []
        try:
            data = loki_get("/loki/api/v1/query_range", {
                "query": logql, "since": since, "limit": limit, "direction": "backward"})["data"]["result"]
            for stream in data:
                lab = stream["stream"]
                tag = lab.get("logger") or lab.get("container") or lab.get("job", "")
                pod = lab.get("pod", "")
                for ts, line in stream["values"]:
                    entries.append((int(ts), tag, pod, line))
        except urllib.error.HTTPError as e:
            error = e.read().decode(errors="replace")
        except Exception as e:
            error = repr(e)
        entries.sort()
        shown = "\n".join(
            f'<span class="ts">{datetime.fromtimestamp(ts / 1e9, timezone.utc):%Y-%m-%d %H:%M:%S}</span> '
            f'<span class="lbl">[{esc(tag)}{" " + esc(pod) if pod and tag != pod else ""}]</span> {colour(line)}'
            for ts, tag, pod, line in entries)
        refresh = int(q["refresh"]) if q.get("refresh", "").isdigit() else 0
        body = f"""<h2>Loki</h2>
<form method="get">
 <input type="hidden" name="query" value="{esc(selector)}"><b>{esc(selector)}</b>
 since {options("since", SINCE_CHOICES, since)} limit {options("limit", LIMIT_CHOICES, limit)}
 auto-refresh (s) {options("refresh", ["0", "5", "15", "60"], str(refresh))}
 filter <input name="filter" value="{esc(filt)}" placeholder="text"> <button>Run</button>
</form>
<p class="meta">LogQL: {esc(logql)} &mdash; {len(entries)} lines (newest {limit} max), oldest first; times UTC</p>
{f'<pre class="e">{esc(error)}</pre>' if error else f'<pre>{shown or "(no lines)"}</pre>'}
<script>window.scrollTo(0, document.body.scrollHeight);</script>"""
        self.send(200, page("Loki", body, refresh))


if __name__ == "__main__":
    print(f"log viewer on :{PORT}, files from {LOG_DIR}, Loki at {LOKI_URL}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
