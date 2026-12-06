"""Hardened 127.0.0.1 HTTP/1.1 + SSE loopback server with one-time boot token & HttpOnly cookie."""

from __future__ import annotations

import http.cookies
import http.server
import json
import mimetypes
import os
import secrets
import socket
import socketserver
import threading
import urllib.parse
from typing import Callable, Optional

import cv2

from watchtower.engine import WatchtowerEngine
from watchtower.store import ROOT_DIR, SNIPS_DIR, get_logger
from watchtower.win_native import HOTKEY_OPTIONS, is_autostart_enabled, set_autostart_enabled

LOG = get_logger("watchtower.http")
UI_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")


class _HardenedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def server_bind(self) -> None:
        # Prevent port hijacking on Windows with SO_EXCLUSIVEADDRUSE, and skip slow getfqdn()!
        try:
            SO_EXCLUSIVEADDRUSE = -5  # Windows Winsock constant
            self.socket.setsockopt(socket.SOL_SOCKET, SO_EXCLUSIVEADDRUSE, 1)
        except Exception:
            pass
        self.socket.bind(self.server_address)
        host, port = self.socket.getsockname()[:2]
        self.server_name = host
        self.server_port = port


class WatchtowerHTTPServer:
    """Loopback-only HTTP/1.1 + SSE server powering the disposable pywebview dashboard."""

    def __init__(
        self,
        engine: WatchtowerEngine,
        on_reload_hotkeys: Optional[Callable[[], None]] = None,
        on_toggle_strip: Optional[Callable[[], None]] = None,
        on_autostart_script: str = "",
    ) -> None:
        self.engine = engine
        self._on_reload_hotkeys = on_reload_hotkeys
        self._on_toggle_strip = on_toggle_strip
        self._autostart_script = on_autostart_script
        self._session_cookie = secrets.token_urlsafe(32)
        self._boot_tokens: set[str] = set()
        self._token_lock = threading.Lock()
        self._httpd: Optional[_HardenedHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.port: int = 0

    def mint_boot_token(self) -> str:
        tok = secrets.token_urlsafe(24)
        with self._token_lock:
            self._boot_tokens.add(tok)
        return tok

    def start(self) -> int:
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return  # Keep logs clean

            def _expected_host(self) -> str:
                return f"127.0.0.1:{outer.port}"

            def _check_host(self) -> bool:
                return self.headers.get("Host", "") == self._expected_host()

            def _is_authed(self) -> bool:
                raw = self.headers.get("Cookie", "")
                if not raw:
                    return False
                c = http.cookies.SimpleCookie()
                try:
                    c.load(raw)
                except Exception:
                    return False
                m = c.get("wt_session")
                return bool(m and secrets.compare_digest(m.value, outer._session_cookie))

            def _send_bytes(
                self,
                status: int,
                data: bytes,
                ctype: str,
                extra_headers: Optional[dict] = None,
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def _send_json(self, status: int, obj: dict) -> None:
                raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
                self._send_bytes(status, raw, "application/json; charset=utf-8")

            def do_GET(self) -> None:
                if not self._check_host():
                    self._send_bytes(403, b"Forbidden", "text/plain")
                    return

                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                qs = urllib.parse.parse_qs(parsed.query)

                # One-time boot token exchange -> HttpOnly SameSite=Strict cookie -> redirect /
                if path == "/" and "boot" in qs:
                    tok = qs["boot"][0]
                    valid = False
                    with outer._token_lock:
                        if tok in outer._boot_tokens:
                            outer._boot_tokens.remove(tok)
                            valid = True
                    if not valid:
                        self._send_bytes(403, b"Invalid boot token", "text/plain")
                        return
                    self.send_response(302)
                    self.send_header(
                        "Set-Cookie",
                        f"wt_session={outer._session_cookie}; HttpOnly; SameSite=Strict; Path=/",
                    )
                    self.send_header("Location", "/")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                if not self._is_authed():
                    self._send_bytes(401, b"Unauthorized", "text/plain")
                    return

                # SSE live stream (up to 5 Hz)
                if path == "/events":
                    self._handle_sse()
                    return

                if path == "/api/state":
                    snap = dict(outer.engine.get_snapshot())
                    snap["hotkeys"] = list(HOTKEY_OPTIONS.keys())
                    snap["autostart"] = is_autostart_enabled()
                    self._send_json(200, snap)
                    return

                if path == "/api/history":
                    self._send_json(200, {"items": outer.engine.history.list_items(200)})
                    return

                if path.startswith("/preview/"):
                    cid = path[len("/preview/") :].replace(".jpg", "")
                    hwnd = outer.engine.resolve_client_hwnd(cid)
                    if not hwnd:
                        self._send_bytes(404, b"Not found", "text/plain")
                        return
                    jpg = outer.engine.capture.get_preview_jpeg(hwnd, max_w=480)
                    if not jpg:
                        self._send_bytes(204, b"", "image/jpeg")
                        return
                    self._send_bytes(200, jpg, "image/jpeg")
                    return

                if path.startswith("/frame/"):
                    fid = path[len("/frame/") :].replace(".png", "")
                    frozen = outer.engine.capture.get_frozen_frame(fid)
                    if frozen is None:
                        self._send_bytes(404, b"Expired", "text/plain")
                        return
                    ok, enc = cv2.imencode(".png", frozen[1][:, :, :3])
                    if not ok:
                        self._send_bytes(500, b"Encode error", "text/plain")
                        return
                    self._send_bytes(200, enc.tobytes(), "image/png")
                    return

                if path.startswith("/history/"):
                    aid = path[len("/history/") :].replace(".jpg", "")
                    p = outer.engine.history.get_snapshot_path(aid)
                    if not p:
                        self._send_bytes(404, b"No snapshot", "text/plain")
                        return
                    with open(p, "rb") as f:
                        self._send_bytes(200, f.read(), "image/jpeg")
                    return

                if path.startswith("/snips/"):
                    fn = os.path.basename(path[len("/snips/") :])
                    p = os.path.join(SNIPS_DIR, fn)
                    if not os.path.isfile(p):
                        self._send_bytes(404, b"Not found", "text/plain")
                        return
                    with open(p, "rb") as f:
                        self._send_bytes(200, f.read(), "image/png")
                    return

                # Static UI assets under watchtower/ui/
                rel = "index.html" if path in ("/", "") else path.lstrip("/")
                safe_path = os.path.normpath(os.path.join(UI_DIR, rel))
                if not safe_path.startswith(os.path.normpath(UI_DIR)) or not os.path.isfile(safe_path):
                    self._send_bytes(404, b"Not found", "text/plain")
                    return
                ctype, _ = mimetypes.guess_type(safe_path)
                with open(safe_path, "rb") as f:
                    self._send_bytes(200, f.read(), ctype or "application/octet-stream")

            def _handle_sse(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()

                last_ver = -1
                try:
                    while outer.engine._running:
                        ver, snap = outer.engine.wait_snapshot_change(last_ver, timeout=1.0)
                        if ver != last_ver:
                            last_ver = ver
                            payload = dict(snap)
                            payload["hotkeys"] = list(HOTKEY_OPTIONS.keys())
                            payload["autostart"] = is_autostart_enabled()
                            msg = f"data: {json.dumps(payload, separators=(',', ':'))}\n\n".encode("utf-8")
                            self.wfile.write(msg)
                            self.wfile.flush()
                        else:
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                except Exception:
                    pass

            def do_POST(self) -> None:
                if not self._check_host() or not self._is_authed():
                    self._send_bytes(403, b"Forbidden", "text/plain")
                    return
                # Strict Origin + JSON check blocks cross-origin CSRF from any browser tab
                origin = self.headers.get("Origin", "")
                if origin and origin != f"http://{self._expected_host()}":
                    self._send_bytes(403, b"Bad origin", "text/plain")
                    return
                ctype = self.headers.get("Content-Type", "")
                if "application/json" not in ctype.lower():
                    self._send_bytes(415, b"JSON required", "text/plain")
                    return

                length = min(1_000_000, int(self.headers.get("Content-Length", "0") or 0))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except Exception:
                    self._send_json(400, {"ok": False, "error": "Invalid JSON"})
                    return

                path = urllib.parse.urlparse(self.path).path
                res = outer._dispatch_post(path, body)
                self._send_json(200, res)

        self._httpd = _HardenedHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._httpd.server_port)
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="WatchtowerHTTP", daemon=True)
        self._thread.start()
        LOG.info("Watchtower loopback server listening on 127.0.0.1:%d", self.port)
        return self.port

    def _dispatch_post(self, path: str, body: dict) -> dict:
        eng = self.engine
        if path == "/api/focus":
            cid = str(body.get("client_id", ""))
            return {"ok": eng.focus_client_by_id(cid)}
        if path == "/api/mute":
            cid = str(body.get("client_id", ""))
            return {"ok": True, "muted": eng.toggle_mute_client(cid)}
        if path == "/api/snooze":
            cid = str(body.get("client_id", ""))
            mins = float(body.get("minutes", 5.0))
            return {"ok": eng.snooze_client(cid, mins)}
        if path == "/api/rename":
            return {"ok": eng.rename_client(str(body.get("client_id", "")), str(body.get("name", "")))}
        if path == "/api/reset-fuse":
            return {"ok": eng.reset_client_fuse(str(body.get("client_id", "")))}
        if path == "/api/clear-alerts":
            eng.clear_all_alerts()
            return {"ok": True}
        if path == "/api/toggle-monitoring":
            return {"ok": True, "monitoring": eng.toggle_monitoring()}
        if path == "/api/rules-open":
            eng.set_rules_page_open(bool(body.get("open", False)))
            return {"ok": True}
        if path == "/api/test-alert":
            return {
                "ok": eng.trigger_manual_test(
                    str(body.get("client_id", "")),
                    str(body.get("kind", "manual")),
                    str(body.get("title", "")),
                )
            }
        if path == "/api/test-sound":
            which = str(body.get("which", "regular"))
            if which == "seren":
                eng.sound.play_file(eng.cfg.seren_sound_file, eng.cfg.sound_volume, fallback=eng.sound.seren_wav)
            else:
                eng.sound.play_file(eng.cfg.sound_file, eng.cfg.sound_volume)
            return {"ok": True}
        if path == "/api/test-tts":
            eng.sound.speak(eng.cfg.tts_template.format(name="RS 1"))
            return {"ok": True}
        if path == "/api/settings":
            eng.update_config_patch(body)
            if ("jump_hotkey" in body or "wall_hotkey" in body) and self._on_reload_hotkeys:
                self._on_reload_hotkeys()
            if "strip_enabled" in body and self._on_toggle_strip:
                self._on_toggle_strip()
            return {"ok": True}
        if path == "/api/autostart":
            import sys

            want = bool(body.get("enabled", False))
            pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
            if not os.path.isfile(pyw):
                pyw = sys.executable
            script = self._autostart_script or os.path.join(ROOT_DIR, "watchtower", "core.pyw")
            ok = set_autostart_enabled(want, pyw, script)
            eng._publish_snapshot()
            return {"ok": ok, "enabled": is_autostart_enabled()}
        if path == "/api/freeze":
            cid = str(body.get("client_id", ""))
            hwnd = eng.resolve_client_hwnd(cid)
            if not hwnd:
                return {"ok": False, "error": "Client not found"}
            res = eng.capture.freeze_frame(hwnd)
            if not res:
                return {"ok": False, "error": "No frame captured yet for this client"}
            return {"ok": True, "frame_id": res[0], "width": res[1], "height": res[2]}
        if path == "/api/snip/test":
            return eng.test_snip_crop(
                str(body.get("frame_id", "")),
                int(body.get("x1", 0)),
                int(body.get("y1", 0)),
                int(body.get("x2", 0)),
                int(body.get("y2", 0)),
                str(body.get("color_mode", "gray")),
            )
        if path == "/api/snip/save":
            return eng.save_snip_from_frame(
                str(body.get("frame_id", "")),
                int(body.get("x1", 0)),
                int(body.get("y1", 0)),
                int(body.get("x2", 0)),
                int(body.get("y2", 0)),
                str(body.get("name", "Custom Snip")),
                str(body.get("color_mode", "gray")),
                str(body.get("trigger_on", "appears")),
                float(body.get("threshold", 0.82)),
                bool(body.get("lock_roi", False)),
            )
        if path == "/api/snip/update":
            return {
                "ok": eng.update_custom_snip(
                    str(body.get("snip_id", "")),
                    body.get("enabled"),
                    body.get("threshold"),
                )
            }
        if path == "/api/snip/delete":
            return {"ok": eng.delete_custom_snip(str(body.get("snip_id", "")))}
        if path == "/api/false-alarm":
            return eng.tighten_rule_false_alarm(str(body.get("rule_id", "")))
        if path == "/api/history/clear":
            eng.history.clear_all()
            eng._publish_snapshot()
            return {"ok": True}
        return {"ok": False, "error": f"Unknown endpoint: {path}"}

    def stop(self) -> None:
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None
