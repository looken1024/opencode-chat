#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OpenCode Chat backend.

A tiny zero-dependency proxy that:
  * serves the static frontend
  * proxies the opencode HTTP API (session/message management)
  * streams opencode's server-sent events (/event) to the browser

Only Python 3.6+ standard library is required.
"""

import base64
import gzip
import hmac
import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import signal
import subprocess
import threading
import time
from http.client import HTTPConnection, HTTPSConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import Request, urlopen
from urllib.error import HTTPError

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

OC_URL = os.environ.get("OPENCODE_URL", "http://127.0.0.1:4096").rstrip("/")
OC_USER = os.environ.get("OPENCODE_SERVER_USERNAME", "admin")
OC_PASS = os.environ.get("OPENCODE_SERVER_PASSWORD", "admin")
WEB_HOST = os.environ.get("WEB_HOST", "0.0.0.0")
WEB_PORT = int(os.environ.get("WEB_PORT", "8080"))

# Web login (separate from the opencode server's own Basic credentials)
LOGIN_USER = os.environ.get("LOGIN_USER", "admin")
LOGIN_PASS = os.environ.get("LOGIN_PASS", "admin")
AUTH_COOKIE = "oc_chat_session"
_LOGIN_TOKENS = set()
_LOGIN_TOKENS_LOCK = threading.Lock()

SETTINGS_FILE = os.environ.get(
    "WEB_SETTINGS_FILE", os.path.join(BASE_DIR, "settings.json")
)
OPENCODE_CONFIG = os.environ.get(
    "OPENCODE_CONFIG_FILE", "/home/work/.config/opencode/opencode.jsonc"
)

_parsed = urlparse(OC_URL)
OC_SCHEME = _parsed.scheme or "http"
OC_HOST = _parsed.hostname or "127.0.0.1"
if OC_HOST in ("0.0.0.0", ""):
    OC_HOST = "127.0.0.1"
OC_PORT = _parsed.port or (443 if OC_SCHEME == "https" else 80)
OC_HTTPS = OC_SCHEME == "https"

AUTH_HEADER = "Basic " + base64.b64encode(
    (OC_USER + ":" + OC_PASS).encode("utf-8")
).decode("ascii")

SESSION_RE = re.compile(r"^/api/sessions/([^/]+)$")
MESSAGE_RE = re.compile(r"^/api/sessions/([^/]+)/message$")
ABORT_RE = re.compile(r"^/api/sessions/([^/]+)/abort$")
MESSAGES_RE = re.compile(r"^/api/sessions/([^/]+)/messages$")

PROVIDER_TTL = float(os.environ.get("PROVIDER_CACHE_TTL", "60"))
_PROVIDER_CACHE = {"time": 0.0, "data": None}


def _read_json_file(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
        # tolerate simple // comments used by JSONC
        text = re.sub(r"(?m)^\s*//.*$", "", text)
        return json.loads(text)
    except Exception:
        return default


def _load_settings():
    data = _read_json_file(SETTINGS_FILE, {})
    return {
        "hidden_providers": list(data.get("hidden_providers") or []),
        "hidden_models": list(data.get("hidden_models") or []),
        "default_model": data.get("default_model") or None,
    }


def _save_settings(data):
    payload = {
        "hidden_providers": list(data.get("hidden_providers") or []),
        "hidden_models": list(data.get("hidden_models") or []),
        "default_model": data.get("default_model") or None,
    }
    tmp = SETTINGS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, SETTINGS_FILE)
    _PROVIDER_CACHE["time"] = 0.0
    return payload


def _load_opencode_config():
    return _read_json_file(
        OPENCODE_CONFIG, {"$schema": "https://opencode.ai/config.json"}
    )


def _save_opencode_config(config):
    if not isinstance(config, dict):
        raise ValueError("config must be an object")
    backup = OPENCODE_CONFIG + ".bak." + time.strftime("%Y%m%d%H%M%S")
    try:
        shutil.copy2(OPENCODE_CONFIG, backup)
    except Exception:
        pass
    tmp = OPENCODE_CONFIG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(config, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, OPENCODE_CONFIG)
    _PROVIDER_CACHE["time"] = 0.0
    return backup


def _find_opencode_pid():
    try:
        names = os.listdir("/proc")
    except Exception:
        return None, None
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open("/proc/" + name + "/cmdline", "rb") as fh:
                parts = [
                    p.decode("utf-8", "replace")
                    for p in fh.read().split(b"\0")
                    if p
                ]
        except Exception:
            continue
        if not parts:
            continue
        if "opencode" in os.path.basename(parts[0]) and "serve" in parts:
            return int(name), parts
    return None, None


def _restart_opencode():
    pid, parts = _find_opencode_pid()
    if not pid:
        return False, "未找到运行中的 opencode 服务"
    try:
        cwd = os.readlink("/proc/%d/cwd" % pid)
    except Exception:
        cwd = os.path.dirname(parts[0])
    try:
        os.kill(pid, signal.SIGTERM)
    except Exception as exc:
        return False, "停止失败: %s" % exc
    for _ in range(20):
        if not os.path.exists("/proc/%d" % pid):
            break
        time.sleep(0.2)
    try:
        with open(os.devnull, "wb") as devnull:
            subprocess.Popen(
                parts,
                cwd=cwd,
                stdout=devnull,
                stderr=devnull,
                start_new_session=True,
            )
    except Exception as exc:
        return False, "启动失败: %s" % exc
    for _ in range(40):
        status, raw = oc_request("GET", "/global/health", timeout=2)
        if status == 200 and b"healthy" in raw:
            _PROVIDER_CACHE["time"] = 0.0
            return True, "opencode 已重启"
        time.sleep(0.5)
    return False, "已发出重启命令，但健康检查未通过"


def _cookie_value(headers, name):
    for part in (headers.get("Cookie") or "").split(";"):
        key, sep, value = part.strip().partition("=")
        if sep and key == name:
            return value
    return ""


def _has_session(headers):
    token = _cookie_value(headers, AUTH_COOKIE)
    if not token:
        return False
    with _LOGIN_TOKENS_LOCK:
        return token in _LOGIN_TOKENS


def _credentials_ok(username, password):
    return hmac.compare_digest(str(username), LOGIN_USER) and hmac.compare_digest(
        str(password), LOGIN_PASS
    )


def oc_request(method, path, body=None, timeout=120):
    """Call the opencode API and return (status_code, raw_bytes)."""
    url = OC_URL + path
    data = None
    headers = {"Authorization": AUTH_HEADER, "Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method=method)
    try:
        resp = urlopen(req, timeout=timeout)
        try:
            return resp.getcode(), resp.read()
        finally:
            resp.close()
    except HTTPError as exc:
        try:
            raw = exc.read()
        except Exception:
            raw = b""
        return exc.code, raw
    except Exception as exc:  # connection refused, timeout, ...
        payload = json.dumps({"error": str(exc)}).encode("utf-8")
        return 502, payload


class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "OpenCodeChat/1.0"

    # -- helpers ---------------------------------------------------------
    def log_message(self, fmt, *args):
        pass

    def _send_settings(self):
        settings = _load_settings()
        opencode_cfg = _load_opencode_config()
        config_providers = set((opencode_cfg.get("provider") or {}).keys()) | set(
            (opencode_cfg.get("providers") or {}).keys()
        )
        status, raw = oc_request("GET", "/provider", timeout=30)
        providers = []
        connected = []
        if status == 200:
            try:
                data = json.loads(raw.decode("utf-8"))
                connected = list(data.get("connected") or [])
                hidden_providers = set(settings["hidden_providers"])
                for prov in data.get("all") or []:
                    pid = prov.get("id")
                    if not pid:
                        continue
                    if pid not in connected and pid not in config_providers:
                        continue
                    models = []
                    for mid, m in (prov.get("models") or {}).items():
                        limit = m.get("limit") or {}
                        models.append(
                            {
                                "id": mid,
                                "name": m.get("name") or mid,
                                "status": m.get("status"),
                                "reasoning": bool(m.get("reasoning")),
                                "tool_call": bool(m.get("tool_call")),
                                "attachment": bool(m.get("attachment")),
                                "context": limit.get("context"),
                                "output": limit.get("output"),
                            }
                        )
                    models.sort(key=lambda x: (x["name"] or x["id"]).lower())
                    providers.append(
                        {
                            "id": pid,
                            "name": prov.get("name") or pid,
                            "source": prov.get("source"),
                            "env": prov.get("env") or [],
                            "connected": pid in connected,
                            "hidden": pid in hidden_providers,
                            "models": models,
                        }
                    )
                providers.sort(key=lambda x: (x["name"] or x["id"]).lower())
            except Exception:
                pass
        pid, _ = _find_opencode_pid()
        result = {
            "settings": settings,
            "providers": providers,
            "connected": connected,
            "opencode_config": opencode_cfg,
            "config_path": OPENCODE_CONFIG,
            "opencode_pid": pid,
        }
        self._send_json(
            200, json.dumps(result, ensure_ascii=False).encode("utf-8")
        )

    def _handle_settings_save(self):
        body = self._read_json_body() or {}
        saved = _save_settings(body)
        self._send_json(
            200,
            json.dumps({"settings": saved}, ensure_ascii=False).encode("utf-8"),
        )

    def _handle_config_save(self):
        body = self._read_json_body() or {}
        try:
            backup = _save_opencode_config(body.get("config"))
        except Exception as exc:
            self._send_json(
                400,
                json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"),
            )
            return
        self._send_json(
            200,
            json.dumps(
                {"ok": True, "backup": backup}, ensure_ascii=False
            ).encode("utf-8"),
        )

    def _handle_restart(self):
        ok, msg = _restart_opencode()
        self._send_json(
            200 if ok else 500,
            json.dumps(
                {"ok": ok, "message": msg}, ensure_ascii=False
            ).encode("utf-8"),
        )

    def _serve_login(self):
        full = os.path.join(STATIC_DIR, "login.html")
        if not os.path.isfile(full):
            self._send_bytes(500, b"login page missing", "text/plain; charset=utf-8")
            return
        with open(full, "rb") as fh:
            data = fh.read()
        self._send_bytes(200, data, "text/html; charset=utf-8", cache_control="no-store")

    def _require_auth(self):
        if _has_session(self.headers):
            return True
        if self.path.startswith("/api/"):
            self._send_json(401, b'{"error":"unauthorized"}')
        else:
            self._serve_login()
        return False

    def _handle_login(self):
        body = self._read_json_body() or {}
        if not _credentials_ok(body.get("username"), body.get("password")):
            self._send_json(401, b'{"error":"invalid username or password"}')
            return
        token = secrets.token_urlsafe(32)
        with _LOGIN_TOKENS_LOCK:
            _LOGIN_TOKENS.add(token)
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header(
            "Set-Cookie",
            "%s=%s; Path=/; HttpOnly; SameSite=Lax" % (AUTH_COOKIE, token),
        )
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "2")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(b"{}")

    def _handle_logout(self):
        token = _cookie_value(self.headers, AUTH_COOKIE)
        if token:
            with _LOGIN_TOKENS_LOCK:
                _LOGIN_TOKENS.discard(token)
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header(
            "Set-Cookie",
            "%s=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax" % AUTH_COOKIE,
        )
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "2")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(b"{}")

    def _accepts_gzip(self):
        return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def _compressible(self, content_type):
        base = (content_type or "").split(";")[0].strip().lower()
        return base.startswith("text/") or base in (
            "application/javascript",
            "application/json",
            "application/xml",
            "application/xhtml+xml",
            "image/svg+xml",
        )

    def _send_bytes(
        self, status, data, content_type, cache_control="no-store", etag=None
    ):
        body = data
        encoding = None
        if (
            data
            and len(data) >= 1024
            and self._accepts_gzip()
            and self._compressible(content_type)
        ):
            body = gzip.compress(data, compresslevel=6)
            encoding = "gzip"
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if encoding:
            self.send_header("Content-Encoding", encoding)
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        if etag:
            self.send_header("ETag", etag)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _send_json(self, status, data):
        self._send_bytes(status, data, "application/json; charset=utf-8")

    def _proxy_json(self, method, path, body=None):
        status, raw = oc_request(method, path, body)
        if not raw:
            raw = b"{}" if status != 204 else b""
        if status == 204:
            self.send_response(204)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        self._send_json(status, raw)

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return None
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return None

    def _serve_static(self, path):
        if path == "/" or path == "":
            path = "/index.html"
        rel = path.lstrip("/")
        full = os.path.normpath(os.path.join(STATIC_DIR, rel))
        if not (full == STATIC_DIR or full.startswith(STATIC_DIR + os.sep)):
            self._send_bytes(403, b"forbidden", "text/plain; charset=utf-8")
            return
        if not os.path.isfile(full):
            self._send_bytes(404, b"not found", "text/plain; charset=utf-8")
            return
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in (
            "application/javascript",
            "application/json",
        ):
            ctype += "; charset=utf-8"
        st = os.stat(full)
        etag = '"%x-%x"' % (st.st_mtime_ns, st.st_size)
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return
        with open(full, "rb") as fh:
            data = fh.read()
        self._send_bytes(
            200, data, ctype, cache_control="no-cache", etag=etag
        )

    def _proxy_providers(self):
        now = time.time()
        cached = _PROVIDER_CACHE["data"]
        if cached is not None and now - _PROVIDER_CACHE["time"] < PROVIDER_TTL:
            self._send_json(200, cached)
            return

        status, raw = oc_request("GET", "/provider", timeout=30)
        if status != 200:
            self._send_json(status, raw or b"{}")
            return
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send_json(502, b'{"error":"bad provider response"}')
            return

        connected = list(data.get("connected") or [])
        connected_set = set(connected)
        defaults = {
            k: v
            for k, v in (data.get("default") or {}).items()
            if k in connected_set
        }

        settings = _load_settings()
        hidden_providers = set(settings["hidden_providers"])
        hidden_models = set(settings["hidden_models"])
        default_model = settings["default_model"]
        if (
            default_model
            and default_model.get("providerID")
            and default_model.get("modelID")
        ):
            defaults = {
                default_model["providerID"]: default_model["modelID"]
            }

        providers = []
        for prov in data.get("all") or []:
            pid = prov.get("id")
            if pid not in connected_set:
                continue
            if pid in hidden_providers:
                continue
            models = []
            for mid, m in (prov.get("models") or {}).items():
                if pid + "/" + mid in hidden_models:
                    continue
                models.append(
                    {
                        "id": mid,
                        "name": m.get("name") or mid,
                        "status": m.get("status"),
                        "reasoning": bool(m.get("reasoning")),
                        "tool_call": bool(m.get("tool_call")),
                        "attachment": bool(m.get("attachment")),
                    }
                )
            models.sort(key=lambda x: (x["name"] or x["id"]).lower())
            providers.append(
                {
                    "id": pid,
                    "name": prov.get("name") or pid,
                    "models": models,
                }
            )
        providers.sort(key=lambda x: (x["name"] or x["id"]).lower())

        result = {
            "connected": connected,
            "default": defaults,
            "providers": providers,
        }
        payload = json.dumps(result, ensure_ascii=False).encode("utf-8")
        _PROVIDER_CACHE["time"] = time.time()
        _PROVIDER_CACHE["data"] = payload
        self._send_json(200, payload)

    def _proxy_events(self):
        # Open the client stream immediately so EventSource fires `open`
        # without waiting for the upstream server to respond.
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.wfile.flush()

        def send_chunk(data):
            self.wfile.write(
                ("%X\r\n" % len(data)).encode("ascii") + data + b"\r\n"
            )
            self.wfile.flush()

        send_chunk(b"retry: 2000\n: connected\n\n")

        events = queue.Queue(maxsize=1024)
        upstream = {"conn": None}

        def read_upstream():
            conn = None
            try:
                if OC_HTTPS:
                    conn = HTTPSConnection(OC_HOST, OC_PORT, timeout=None)
                else:
                    conn = HTTPConnection(OC_HOST, OC_PORT, timeout=None)
                upstream["conn"] = conn
                conn.putrequest("GET", "/event")
                conn.putheader("Authorization", AUTH_HEADER)
                conn.putheader("Accept", "text/event-stream")
                conn.putheader("Cache-Control", "no-cache")
                conn.endheaders()
                resp = conn.getresponse()
                if resp.status != 200:
                    events.put_nowait(
                        ("error", ("upstream status %d" % resp.status).encode())
                    )
                    return
                while True:
                    chunk = resp.read1(4096)
                    if not chunk:
                        break
                    try:
                        events.put(("data", chunk), timeout=5)
                    except queue.Full:
                        break
            except Exception as exc:
                try:
                    events.put_nowait(
                        ("error", str(exc).encode("utf-8", "replace"))
                    )
                except queue.Full:
                    pass
            finally:
                try:
                    events.put_nowait(("end", b""))
                except queue.Full:
                    pass
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

        reader = threading.Thread(target=read_upstream)
        reader.daemon = True
        reader.start()

        try:
            while True:
                try:
                    kind, payload = events.get(timeout=15)
                except queue.Empty:
                    send_chunk(b": ping\n\n")
                    continue
                if kind == "data":
                    send_chunk(payload)
                elif kind == "error":
                    line = payload.replace(b"\r", b" ").replace(b"\n", b" ")
                    send_chunk(b"event: error\ndata: " + line + b"\n\n")
                    break
                else:
                    break
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            pass
        finally:
            self.close_connection = True
            try:
                conn = upstream.get("conn")
                if conn is not None:
                    conn.close()
            except Exception:
                pass
            try:
                send_chunk(b"0\r\n\r\n")
            except Exception:
                pass

    # -- routing ---------------------------------------------------------
    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path == "/login":
                self._serve_login()
                return
            if not self._require_auth():
                return
            if path == "/api/event":
                self._proxy_events()
                return
            if path == "/api/sessions":
                self._proxy_json("GET", "/session")
                return
            if path == "/api/health":
                status, raw = oc_request("GET", "/global/health")
                self._send_json(status, raw or b"{}")
                return
            if path == "/api/providers":
                self._proxy_providers()
                return
            if path == "/api/settings":
                self._send_settings()
                return
            if path == "/settings":
                self._serve_static("/settings.html")
                return
            match = MESSAGES_RE.match(path)
            if match:
                sid = quote(match.group(1), safe="")
                upstream = "/session/" + sid + "/message"
                qs = parse_qs(urlparse(self.path).query)
                limit = (qs.get("limit") or [None])[0]
                if limit and limit.isdigit():
                    upstream += "?limit=" + limit
                self._proxy_json("GET", upstream)
                return
            self._serve_static(path)
        except Exception as exc:
            self._send_json(500, json.dumps({"error": str(exc)}).encode("utf-8"))

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if path == "/api/login":
                self._handle_login()
                return
            if path == "/api/logout":
                self._handle_logout()
                return
            if not self._require_auth():
                return
            if path == "/api/settings":
                self._handle_settings_save()
                return
            if path == "/api/settings/config":
                self._handle_config_save()
                return
            if path == "/api/settings/restart":
                self._handle_restart()
                return
            if path == "/api/sessions":
                body = self._read_json_body() or {}
                self._proxy_json(
                    "POST", "/session", {"title": body.get("title") or "新会话"}
                )
                return
            match = MESSAGE_RE.match(path)
            if match:
                sid = quote(match.group(1), safe="")
                body = self._read_json_body() or {}
                text = (body.get("text") or "").strip()
                if not text:
                    self._send_json(400, b'{"error":"empty message"}')
                    return
                payload = {"parts": [{"type": "text", "text": text}]}
                if body.get("model"):
                    payload["model"] = body["model"]
                self._proxy_json(
                    "POST", "/session/" + sid + "/prompt_async", payload
                )
                return
            match = ABORT_RE.match(path)
            if match:
                sid = quote(match.group(1), safe="")
                self._proxy_json("POST", "/session/" + sid + "/abort")
                return
            self._send_json(404, b'{"error":"not found"}')
        except Exception as exc:
            self._send_json(500, json.dumps({"error": str(exc)}).encode("utf-8"))

    def do_DELETE(self):
        path = urlparse(self.path).path
        try:
            if not self._require_auth():
                return
            match = SESSION_RE.match(path)
            if match:
                sid = quote(match.group(1), safe="")
                self._proxy_json("DELETE", "/session/" + sid)
                return
            self._send_json(404, b'{"error":"not found"}')
        except Exception as exc:
            self._send_json(500, json.dumps({"error": str(exc)}).encode("utf-8"))


def main():
    server = ThreadingHTTPServer((WEB_HOST, WEB_PORT), Handler)
    print("OpenCode Chat  ->  http://127.0.0.1:%d" % WEB_PORT)
    print("opencode server ->  %s" % OC_URL)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
