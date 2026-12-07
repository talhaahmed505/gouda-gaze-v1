"""
Fake Amcrest camera HTTP API for testing Gouda Gaze without real hardware.

Standard library only (runs on a plain python:3.12-slim image).

The picture is gouda-heart.jpg. The looper container (looper.sh) pre-renders a
grid of views across it and streams the one this API selects, so:
  - pan/tilt (ptz.cgi start/stop Up/Down/Left/Right) moves the view while held
  - GotoPreset re-centres it
  - the privacy mask (LeLensMask) turns the video black
  - Encode setConfig (resolution, FPS, bitrate, CBR/VBR) restarts the encoder
  - snapshot.cgi returns the current view
State goes to files in STATE_DIR that looper.sh reads: view, encode, osd.

  serve            start the camera API on :8080 and the admin API on 127.0.0.1:8081
  mode [NAME]      show or set the failure mode through the admin API

Failure modes:
  ok       normal responses
  error    every camera endpoint returns HTTP 500
  timeout  every camera endpoint stalls for TIMEOUT_SECONDS before answering
  expire   drop all RPC2 sessions once; the next RPC2 call gets error 268632079
           and the app has to log in again. Switches back to ok by itself.

Every request is logged to stdout as one line:
  YYYY-MM-DD HH:MM:SS | METHOD path status | client_ip | Nms | mode=NAME
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

API_PORT        = int(os.environ.get("API_PORT", "8080"))
ADMIN_PORT      = int(os.environ.get("ADMIN_PORT", "8081"))
SOURCE_IMAGE    = Path(os.environ.get("SOURCE_IMAGE", "/app/gouda-heart.jpg"))
STATE_DIR       = Path(os.environ.get("STATE_DIR", "/state"))
VIEWS_DIR       = Path(os.environ.get("VIEWS_DIR", "/views"))
VIEW_COLS       = int(os.environ.get("VIEW_COLS", "9"))
VIEW_ROWS       = int(os.environ.get("VIEW_ROWS", "19"))
STEP_SECONDS    = 0.3    # one grid step per this long at PTZ speed 1
MAX_MOVE        = 10.0   # stop a move by itself if no stop arrives
TIMEOUT_SECONDS = float(os.environ.get("TIMEOUT_SECONDS", "30"))
MODES           = ("ok", "error", "timeout", "expire")
SESSION_EXPIRED = 268632079

logging.basicConfig(
    stream=sys.stdout,
    level=logging.INFO,
    format="%(asctime)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("fake-camera")

# ── Camera state ──────────────────────────────────────────
_lock      = threading.Lock()
_mode      = "ok"
_sessions: set[str] = set()
_lens_mask = [{"Enable": False}]
_encode    = {
    "resolution":     "1920x1080",
    "Width":          "1920",
    "Height":         "1080",
    "FPS":            "15",
    "BitRate":        "2048",
    "BitRateControl": "VBR",
}
HOME       = (VIEW_COLS // 2, VIEW_ROWS // 2)
_pan, _tilt = HOME
_moving: tuple[int, int] | None = None   # (dx, dy) while a direction is held
_move_interval = STEP_SECONDS
_move_deadline = 0.0
MOVES = {"Up": (0, -1), "Down": (0, 1), "Left": (-1, 0), "Right": (1, 0)}


def _write(name: str, text: str) -> None:
    tmp = STATE_DIR / f".{name}.tmp"
    tmp.write_text(text)
    tmp.replace(STATE_DIR / name)   # atomic, so the looper never reads half a file


def write_state() -> None:
    """Publish view, encoder settings and on-screen text for looper.sh."""
    with _lock:
        privacy = bool(_lens_mask and _lens_mask[0].get("Enable"))
        view = "privacy" if privacy else f"{_pan}_{_tilt}"
        e = dict(_encode)
        pan, tilt = _pan, _tilt
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        _write("view", view)
        _write("encode", f"{e['resolution']} {e['FPS']} {e['BitRate']} {e['BitRateControl']}")
        _write("osd", f"FAKECAM  {e['resolution']}  {e['FPS']}fps  {e['BitRate']}kbps {e['BitRateControl']}"
                      f"  P{pan - HOME[0]:+d} T{HOME[1] - tilt:+d}" + ("  PRIVACY" if privacy else ""))
    except OSError as e:
        log.info(f"state write failed: {e}")


def _ptz_ticker() -> None:
    """Move the view one step at a time while a direction is held."""
    global _pan, _tilt, _moving
    while True:
        with _lock:
            moving, interval = _moving, _move_interval
            if moving and time.monotonic() > _move_deadline:
                _moving = moving = None
            if moving:
                pan  = min(max(_pan + moving[0], 0), VIEW_COLS - 1)
                tilt = min(max(_tilt + moving[1], 0), VIEW_ROWS - 1)
                changed = (pan, tilt) != (_pan, _tilt)
                _pan, _tilt = pan, tilt
        if moving and changed:
            write_state()
        time.sleep(interval if moving else 0.05)


def get_mode() -> str:
    with _lock:
        return _mode


def set_mode(name: str) -> None:
    global _mode
    with _lock:
        _mode = name
        if name == "expire":
            _sessions.clear()
    log.info(f"MODE set to {name}")


class _Handler(BaseHTTPRequestHandler):
    server_version = "FakeAmcrest/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # silence default stderr logging
        pass

    def _send(self, status: int, body: bytes | str, ctype: str = "text/plain") -> None:
        if isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self._status = status

    def _json(self, status: int, obj: dict) -> None:
        self._send(status, json.dumps(obj), "application/json")

    def _body_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw or b"{}")
        except ValueError:
            return {}

    def _run(self, method: str) -> None:
        start = time.monotonic()
        self._status = 0
        try:
            self.dispatch(method)
        except Exception as e:  # keep the server alive, report as 500
            log.info(f"handler error: {e!r}")
            if not self._status:
                self._send(500, "Error")
        finally:
            ms = round((time.monotonic() - start) * 1000)
            log.info(f"{method} {self.path} {self._status} | {self.client_address[0]} | {ms}ms | mode={get_mode()}")

    def do_GET(self):
        self._run("GET")

    def do_POST(self):
        self._run("POST")


class CameraHandler(_Handler):
    def dispatch(self, method: str) -> None:
        mode = get_mode()
        if mode == "timeout":
            time.sleep(TIMEOUT_SECONDS)
        url = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(url.query)

        if mode == "error":
            if method == "POST":
                self._body_json()
            if url.path.startswith("/RPC2"):
                return self._json(500, {"result": False, "error": {"code": 500, "message": "fake camera failure"}})
            return self._send(500, "Error")

        if method == "POST" and url.path == "/RPC2_Login":
            return self.rpc2_login(self._body_json())
        if method == "POST" and url.path == "/RPC2":
            return self.rpc2(self._body_json())
        if method == "GET" and url.path == "/cgi-bin/ptz.cgi":
            return self.ptz(query)
        if method == "GET" and url.path == "/cgi-bin/snapshot.cgi":
            return self.snapshot()
        if method == "GET" and url.path == "/cgi-bin/configManager.cgi":
            return self.config_manager(query)
        if method == "GET" and url.path == "/":
            return self._send(200, "fake camera ok\n")
        return self._send(404, "Not Found")

    # RPC2 login: step 1 hands out a challenge, step 2 (has a password) issues the session.
    def rpc2_login(self, req: dict) -> None:
        password = (req.get("params") or {}).get("password", "")
        if not password:
            return self._json(200, {
                "error": {"code": 268632079, "message": "Component error: login challenge!"},
                "id": req.get("id", 1),
                "params": {
                    "authorization": secrets.token_hex(20),
                    "encryption": "Default",
                    "random": str(secrets.randbelow(10**10)),
                    "realm": "Login to FAKECAM0001",
                },
                "result": False,
                "session": secrets.token_hex(16),
            })
        session = req.get("session") or secrets.token_hex(16)
        with _lock:
            _sessions.add(session)
        return self._json(200, {"id": req.get("id", 2), "params": None, "result": True, "session": session})

    def rpc2(self, req: dict) -> None:
        global _mode, _lens_mask
        with _lock:
            valid = req.get("session") in _sessions
            if _mode == "expire":
                _mode = "ok"
        if not valid:
            return self._json(200, {
                "error": {"code": SESSION_EXPIRED, "message": "Invalid session"},
                "id": req.get("id", 1), "result": False, "session": req.get("session"),
            })
        method = req.get("method")
        params = req.get("params") or {}
        if method == "configManager.getConfig" and params.get("name") == "LeLensMask":
            with _lock:
                table = json.loads(json.dumps(_lens_mask))
            return self._json(200, {"id": req.get("id", 1), "params": {"table": table}, "result": True, "session": req["session"]})
        if method == "configManager.setConfig" and params.get("name") == "LeLensMask":
            table = params.get("table")
            if isinstance(table, list) and table:
                with _lock:
                    _lens_mask = table
                log.info(f"LeLensMask set to {table}")
                write_state()
            return self._json(200, {"id": req.get("id", 1), "params": None, "result": True, "session": req["session"]})
        return self._json(200, {"error": {"code": 268959743, "message": "Unknown method"}, "id": req.get("id", 1), "result": False})

    def ptz(self, query: dict) -> None:
        global _pan, _tilt, _moving, _move_interval, _move_deadline
        action = (query.get("action") or [""])[0]
        code   = (query.get("code") or [""])[0]
        try:
            speed = max(1, int((query.get("arg2") or query.get("arg1") or ["1"])[0]))
        except ValueError:
            speed = 1
        if action not in ("start", "stop"):
            return self._send(400, "Error\r\nBad Request!\r\n")
        with _lock:
            if code == "GotoPreset":
                _moving = None
                _pan, _tilt = HOME
            elif action == "start" and code in MOVES:
                _moving = MOVES[code]
                _move_interval = STEP_SECONDS / speed
                _move_deadline = time.monotonic() + MAX_MOVE
            elif action == "stop":
                _moving = None
            pan, tilt = _pan, _tilt
        if code == "GotoPreset" or action == "stop":
            write_state()
            log.info(f"PTZ {action} {code}: view at pan {pan}, tilt {tilt}")
        return self._send(200, "OK\r\n")

    def snapshot(self) -> None:
        with _lock:
            privacy = bool(_lens_mask and _lens_mask[0].get("Enable"))
            view = "privacy" if privacy else f"{_pan}_{_tilt}"
        try:
            data = (VIEWS_DIR / f"{view}.jpg").read_bytes()
        except OSError:
            try:
                data = SOURCE_IMAGE.read_bytes()   # views not rendered yet
            except OSError:
                return self._send(503, "Snapshot not ready")
        if not data:
            return self._send(503, "Snapshot not ready")
        return self._send(200, data, "image/jpeg")

    def config_manager(self, query: dict) -> None:
        action = (query.get("action") or [""])[0]
        if action == "getConfig" and (query.get("name") or [""])[0] == "Encode":
            with _lock:
                lines = [f"table.Encode[0].MainFormat[0].Video.{k}={v}" for k, v in _encode.items()]
            return self._send(200, "\r\n".join(lines) + "\r\n")
        if action == "setConfig":
            prefix = "Encode[0].MainFormat[0].Video."
            changed = {k[len(prefix):]: v[0] for k, v in query.items() if k.startswith(prefix)}
            with _lock:
                _encode.update(changed)
            log.info(f"Encode set to {changed}")
            write_state()
            return self._send(200, "OK\r\n")
        return self._send(400, "Error\r\nBad Request!\r\n")


class AdminHandler(_Handler):
    def dispatch(self, method: str) -> None:
        url = urllib.parse.urlsplit(self.path)
        if url.path != "/mode":
            return self._send(404, "Not Found")
        name = (urllib.parse.parse_qs(url.query).get("set") or [""])[0]
        if name:
            if name not in MODES:
                return self._send(400, f"unknown mode {name!r}, use one of {', '.join(MODES)}\n")
            set_mode(name)
        return self._send(200, get_mode() + "\n")


def serve() -> None:
    write_state()
    threading.Thread(target=_ptz_ticker, daemon=True).start()
    admin = ThreadingHTTPServer(("127.0.0.1", ADMIN_PORT), AdminHandler)
    threading.Thread(target=admin.serve_forever, daemon=True).start()
    api = ThreadingHTTPServer(("0.0.0.0", API_PORT), CameraHandler)
    api.daemon_threads = True
    log.info(f"fake camera listening on :{API_PORT}, admin on 127.0.0.1:{ADMIN_PORT}")
    api.serve_forever()


def mode_cli(name: str | None) -> None:
    url = f"http://127.0.0.1:{ADMIN_PORT}/mode"
    if name:
        url += "?set=" + urllib.parse.quote(name)
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            print(r.read().decode().strip())
    except urllib.error.HTTPError as e:
        print(e.read().decode().strip())
        sys.exit(1)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "serve":
        serve()
    elif cmd == "mode":
        mode_cli(sys.argv[2] if len(sys.argv) > 2 else None)
    else:
        print(__doc__)
        sys.exit(2)
