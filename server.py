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
import datetime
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
import sys
import threading
import time
from http.client import HTTPConnection, HTTPSConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, quote, unquote, urlparse
from urllib.request import Request, urlopen
from urllib.error import HTTPError

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

# Static assets that must load without a session, otherwise the login page
# itself cannot render (its CSS/JS/icons would be redirected to login.html).
PUBLIC_ASSET_EXTS = (
    ".css", ".js", ".mjs", ".png", ".jpg", ".jpeg", ".gif", ".svg",
    ".ico", ".webp", ".woff", ".woff2", ".ttf", ".otf", ".map",
    ".webmanifest", ".json", ".txt",
)


def _is_public_asset(path):
    p = (path or "").lower()
    return p.endswith(PUBLIC_ASSET_EXTS)

OC_URL = os.environ.get("OPENCODE_URL", "http://127.0.0.1:4096").rstrip("/")
OC_USER = os.environ.get("OPENCODE_SERVER_USERNAME", "admin")
OC_PASS = os.environ.get("OPENCODE_SERVER_PASSWORD", "admin")
WEB_HOST = os.environ.get("WEB_HOST", "0.0.0.0")
WEB_PORT = int(os.environ.get("WEB_PORT", "8080"))

# Web login (separate from the opencode server's own Basic credentials)
LOGIN_USER = os.environ.get("LOGIN_USER", "admin")
LOGIN_PASS = os.environ.get("LOGIN_PASS", "admin")
AUTH_COOKIE = "oc_chat_session"
TASKS_FILE = os.environ.get(
    "SCHEDULED_TASKS_FILE", os.path.join(BASE_DIR, "scheduled_tasks.json")
)
_TASK_LOCK = threading.Lock()
_TASK_WAKE = threading.Event()
LOGIN_TOKENS_FILE = os.environ.get(
    "WEB_LOGIN_TOKENS_FILE", os.path.join(BASE_DIR, ".web-login-tokens.json")
)
_LOGIN_TOKENS = set()
_LOGIN_TOKENS_LOCK = threading.Lock()

# Attachments are sent inline as base64 data URLs, so allow a generous body
# limit while still refusing pathological payloads.
MAX_BODY_BYTES = int(os.environ.get("MAX_BODY_BYTES", str(48 * 1024 * 1024)))
MAX_PARTS = 30

# Auto-compaction: before forwarding a new user message, if the session's
# current context exceeds this many tokens, compact it with /session/{id}/summarize.
AUTO_COMPACT_TOKENS = int(os.environ.get("AUTO_COMPACT_TOKENS", "500000"))
AUTO_COMPACT_ENABLED = os.environ.get("AUTO_COMPACT", "1").lower() not in (
    "0",
    "false",
    "off",
    "no",
)
# When compaction happens, distill prior conclusions into the knowledge base.
AUTO_KB_ENABLED = os.environ.get("AUTO_KB", "1").lower() not in (
    "0",
    "false",
    "off",
    "no",
)
KB_EXTRACT_MODEL = os.environ.get("KB_EXTRACT_MODEL", "deepseek-flash")

# Scheduled tasks: a run is submitted asynchronously, then settled by polling
# the session. A run that never settles is failed after this deadline.
TASK_RUN_TIMEOUT_MS = int(os.environ.get("TASK_RUN_TIMEOUT_MS", "1800000"))
TASK_CHECK_DELAY_MS = int(os.environ.get("TASK_CHECK_DELAY_MS", "3000"))


class PayloadTooLarge(Exception):
    pass

SETTINGS_FILE = os.environ.get(
    "WEB_SETTINGS_FILE", os.path.join(BASE_DIR, "settings.json")
)
KNOWLEDGE_FILE = os.environ.get(
    "WEB_KNOWLEDGE_FILE", os.path.join(BASE_DIR, "knowledge.json")
)
UPLOAD_DIR = os.environ.get(
    "WEB_UPLOAD_DIR", os.path.join(BASE_DIR, "uploads")
)
MCP_SERVER_NAME = "opencode-chat-tools"
MCP_SERVER_PATH = os.path.join(BASE_DIR, "mcp_server.py")
OPENCODE_CONFIG = os.environ.get(
    "OPENCODE_CONFIG_FILE", "/home/work/.config/opencode/opencode.jsonc"
)

import vision_tool  # noqa: E402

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
TASK_RE = re.compile(r"^/api/scheduled-tasks/([^/]+)$")
SKILL_RE = re.compile(r"^/api/skills/([^/]+)$")
QUESTION_REPLY_RE = re.compile(r"^/api/questions/([^/]+)/reply$")
QUESTION_REJECT_RE = re.compile(r"^/api/questions/([^/]+)/reject$")
PERMISSION_REPLY_RE = re.compile(r"^/api/permissions/([^/]+)/reply$")
KNOWLEDGE_RE = re.compile(r"^/api/knowledge/([^/]+)$")

PROVIDER_TTL = float(os.environ.get("PROVIDER_CACHE_TTL", "60"))
_PROVIDER_CACHE = {"time": 0.0, "data": None}
_MODEL_CAP_CACHE = {"time": 0.0, "data": None}

_OC_IDENTITY_CACHE = {"time": 0.0, "value": None}
_OC_IDENTITY_LOCK = threading.Lock()


def _read_json_file(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
        # tolerate simple // comments used by JSONC
        text = re.sub(r"(?m)^\s*//.*$", "", text)
        return json.loads(text)
    except Exception:
        return default


def _load_login_tokens():
    """Restore web login tokens so a web-server restart does not log users out."""
    data = _read_json_file(LOGIN_TOKENS_FILE, [])
    if isinstance(data, dict):
        data = data.get("tokens") or []
    if not isinstance(data, list):
        return set()
    return set(t for t in data if isinstance(t, str) and t)


def _persist_login_tokens():
    """Atomically write the current token set to disk (best effort)."""
    try:
        with _LOGIN_TOKENS_LOCK:
            tokens = sorted(_LOGIN_TOKENS)
        tmp = LOGIN_TOKENS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(tokens, fh)
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, LOGIN_TOKENS_FILE)
    except Exception:
        # Auth keeps working in-memory even if the token file is unwritable.
        pass


_LOGIN_TOKENS.update(_load_login_tokens())


def _load_settings():
    data = _read_json_file(SETTINGS_FILE, {})
    return {
        "hidden_providers": list(data.get("hidden_providers") or []),
        "hidden_models": list(data.get("hidden_models") or []),
        "default_model": data.get("default_model") or None,
        "image_recognition": vision_tool.public_settings(),
    }


def _save_settings(data):
    raw = _read_json_file(SETTINGS_FILE, {})
    prev_ir = raw.get("image_recognition") or {}
    ir = data.get("image_recognition") or {}
    api_key = str(ir.get("api_key") or "").strip()
    if not api_key:
        api_key = str(prev_ir.get("api_key") or "")
    try:
        max_tokens = int(ir.get("max_tokens") or prev_ir.get("max_tokens") or 1024)
    except Exception:
        max_tokens = 1024
    try:
        timeout = int(ir.get("timeout") or prev_ir.get("timeout") or 120)
    except Exception:
        timeout = 120
    image_recognition = {
        "enabled": bool(ir.get("enabled", prev_ir.get("enabled", True))),
        "base_url": str(ir.get("base_url") or prev_ir.get("base_url") or "").strip(),
        "api_key": api_key,
        "model": str(ir.get("model") or prev_ir.get("model") or "deepseek-flash").strip(),
        "max_tokens": max_tokens,
        "timeout": timeout,
        "prompt": str(
            ir.get("prompt")
            if ir.get("prompt") is not None
            else prev_ir.get("prompt") or vision_tool.DEFAULT_PROMPT
        ),
    }
    payload = {
        "hidden_providers": list(data.get("hidden_providers") or []),
        "hidden_models": list(data.get("hidden_models") or []),
        "default_model": data.get("default_model") or None,
        "image_recognition": image_recognition,
    }
    tmp = SETTINGS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, SETTINGS_FILE)
    _PROVIDER_CACHE["time"] = 0.0
    return _load_settings()


_KNOWLEDGE_LOCK = threading.Lock()


def _load_knowledge():
    """Return the knowledge base as a list of entry dicts (oldest first)."""
    data = _read_json_file(KNOWLEDGE_FILE, {})
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    out = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        eid = e.get("id")
        if not isinstance(eid, str) or not eid:
            continue
        out.append(
            {
                "id": eid,
                "title": str(e.get("title") or ""),
                "type": str(e.get("type") or "note"),
                "tags": str(e.get("tags") or ""),
                "body": str(e.get("body") or ""),
                "private": bool(e.get("private")),
                "created": str(e.get("created") or ""),
                "updated": str(e.get("updated") or ""),
            }
        )
    return out


def _save_knowledge(entries):
    payload = {"entries": entries}
    tmp = KNOWLEDGE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, KNOWLEDGE_FILE)


def _new_knowledge_id(entries):
    day = time.strftime("%Y%m%d")
    n = 0
    for e in entries:
        if str(e.get("id", "")).startswith(day):
            n += 1
    return "%s-%03d" % (day, n + 1)


def _load_opencode_config():
    return _read_json_file(
        OPENCODE_CONFIG, {"$schema": "https://opencode.ai/config.json"}
    )


def _save_opencode_config(config):
    if not isinstance(config, dict):
        raise ValueError("config must be an object")
    # opencode 1.x (V1) 不接受 V2 风格的 permissions 键，写入前统一剥离
    config.pop("permissions", None)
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


def _skill_source_dirs():
    home = os.path.expanduser("~")
    cwd = os.getcwd()
    candidates = [
        os.path.join(home, ".config", "opencode", "skills"),
        os.path.join(home, ".claude", "skills"),
        os.path.join(home, ".agents", "skills"),
    ]
    d = cwd
    for _ in range(8):
        candidates.extend([
            os.path.join(d, ".opencode", "skills"),
            os.path.join(d, ".claude", "skills"),
            os.path.join(d, ".agents", "skills"),
        ])
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    try:
        cfg = _load_opencode_config()
        for entry in cfg.get("skills") or []:
            if not isinstance(entry, str) or re.match(r"^https?://", entry):
                continue
            if entry.startswith("~"):
                candidates.append(os.path.expanduser(entry))
            elif os.path.isabs(entry):
                candidates.append(entry)
            else:
                candidates.append(os.path.join(cwd, entry))
    except Exception:
        pass
    out, seen = [], set()
    for path in candidates:
        path = os.path.normpath(path)
        if path in seen or not os.path.isdir(path):
            continue
        seen.add(path)
        out.append(path)
    return out


def _parse_skill_meta(path):
    meta = {"name": "", "description": "", "auto_invoke": True}
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            lines = fh.read().splitlines()[:120]
    except OSError:
        return meta
    inside = False
    for line in lines:
        if line.strip() == "---":
            if not inside:
                inside = True
                continue
            break
        if not inside:
            continue
        stripped = line.strip()
        m = re.match(r"^name:\s*(.+)$", stripped)
        if m:
            meta["name"] = m.group(1).strip().strip("\"'")
            continue
        m = re.match(r"^description:\s*(.+)$", stripped)
        if m:
            meta["description"] = m.group(1).strip().strip("\"'")
            continue
        if re.search(r"opencode/autoinvoke:\s*false", stripped):
            meta["auto_invoke"] = False
        if re.search(r"disable-model-invocation:\s*true", stripped):
            meta["auto_invoke"] = False
    return meta


def _scan_skills():
    found = {}
    for source in _skill_source_dirs():
        try:
            names = os.listdir(source)
        except OSError:
            continue
        for name in names:
            if name.startswith(".") or name == "node_modules":
                continue
            full = os.path.join(source, name)
            if os.path.isfile(full) and name.lower().endswith(".md"):
                sid = name[:-3]
                meta = _parse_skill_meta(full)
                found[sid] = {
                    "id": sid,
                    "name": meta["name"] or sid,
                    "description": meta["description"],
                    "path": full,
                    "source": source,
                    "auto_invoke": meta["auto_invoke"],
                }
            elif os.path.isdir(full):
                skill_file = os.path.join(full, "SKILL.md")
                if os.path.isfile(skill_file):
                    meta = _parse_skill_meta(skill_file)
                    found[name] = {
                        "id": name,
                        "name": meta["name"] or name,
                        "description": meta["description"],
                        "path": skill_file,
                        "source": source,
                        "auto_invoke": meta["auto_invoke"],
                    }
    return sorted(found.values(), key=lambda x: (x["id"] or "").lower())


SKILL_RULES_FILE = os.path.join(BASE_DIR, "skill_permissions.json")


def _skill_rules():
    data = _read_json_file(SKILL_RULES_FILE, None)
    if isinstance(data, list):
        return data
    config = _load_opencode_config()
    rules = config.get("permissions")
    return rules if isinstance(rules, list) else []


def _save_skill_rules(rules):
    tmp = SKILL_RULES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(rules, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, SKILL_RULES_FILE)
    return list(rules)


def _skill_enabled(skill_id, config):
    enabled = True
    for rule in _skill_rules():
        if not isinstance(rule, dict):
            continue
        if str(rule.get("action") or "") != "skill":
            continue
        resource = str(rule.get("resource") or "")
        match = resource == "*" or resource == skill_id
        if resource.endswith("*") and not match:
            match = skill_id.startswith(resource[:-1])
        if not match:
            continue
        effect = str(rule.get("effect") or "")
        if effect in ("allow", "ask", "deny"):
            enabled = effect != "deny"
    return enabled


def _set_skill_enabled(skill_id, enabled):
    rules = _skill_rules()
    kept = []
    for rule in rules:
        if not isinstance(rule, dict):
            kept.append(rule)
            continue
        if (str(rule.get("action") or "") == "skill" and
                str(rule.get("resource") or "") == skill_id and
                str(rule.get("effect") or "") in ("allow", "ask", "deny")):
            continue
        kept.append(rule)
    if not enabled:
        kept.append({"action": "skill", "resource": skill_id, "effect": "deny"})
    _save_skill_rules(kept)
    return None


def _mcp_registered(cfg):
    mcp = cfg.get("mcp") or {}
    for spec in mcp.values():
        if not isinstance(spec, dict):
            continue
        cmd = spec.get("command") or []
        if isinstance(cmd, list) and any(
            isinstance(x, str) and x.endswith("mcp_server.py") for x in cmd
        ):
            return True
    return False


def _ensure_mcp_config():
    cfg = _load_opencode_config()
    mcp = cfg.get("mcp")
    if not isinstance(mcp, dict):
        mcp = {}
    entry = {
        "type": "local",
        "command": [sys.executable or "/usr/bin/python3", MCP_SERVER_PATH],
        "enabled": True,
        "environment": {},
    }
    if mcp.get(MCP_SERVER_NAME) != entry:
        mcp[MCP_SERVER_NAME] = entry
        cfg["mcp"] = mcp
        backup = _save_opencode_config(cfg)
        return True, backup
    return False, None


def _safe_stem(name):
    stem = os.path.splitext(os.path.basename(str(name or "")))[0]
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")
    return (stem or "image")[:40]


def _ext_for_image(mime, name):
    ext = os.path.splitext(os.path.basename(str(name or "")))[1].lower()
    if ext and re.match(r"^\.[a-z0-9]{1,6}$", ext):
        return ext
    return mimetypes.guess_extension(mime or "") or ".png"


def _persist_image_parts(parts):
    """Save inline image attachments and append a synthetic path hint for tools."""
    try:
        cfg = vision_tool.load_settings()
    except Exception:
        return parts
    if not cfg.get("enabled"):
        return parts
    try:
        os.makedirs(UPLOAD_DIR, exist_ok=True)
    except Exception:
        return parts
    hints = []
    for p in parts:
        if p.get("type") != "file":
            continue
        mime = str(p.get("mime") or "")
        if not mime.startswith("image/"):
            continue
        url = str(p.get("url") or "")
        if not url.startswith("data:"):
            continue
        head, _, payload = url.partition(",")
        if ";base64" not in head:
            continue
        try:
            data = base64.b64decode(payload)
        except Exception:
            continue
        if not data or len(data) > 20 * 1024 * 1024:
            continue
        name = p.get("filename") or ("image" + _ext_for_image(mime, None))
        fname = "%s_%s_%s%s" % (
            time.strftime("%Y%m%d_%H%M%S"),
            secrets.token_hex(4),
            _safe_stem(name),
            _ext_for_image(mime, name),
        )
        path = os.path.join(UPLOAD_DIR, fname)
        try:
            with open(path, "wb") as fh:
                fh.write(data)
        except Exception:
            continue
        hints.append(
            "- %s -> %s (%s, %.1f KB)" % (name, path, mime, len(data) / 1024.0)
        )
    if not hints:
        return parts
    hint = (
        "[图片附件已保存到服务器]\n"
        + "\n".join(hints)
        + '\n如果当前模型无法直接查看图片，请调用 image_recognize 工具识别，'
        + '并传入 path="上面的路径"。'
    )
    return parts + [{"type": "text", "text": hint, "synthetic": True}]


def _model_supports_image(provider_id, model_id):
    """Whether the given model accepts image input (confirmed via /provider)."""
    if not provider_id or not model_id:
        return False
    now = time.time()
    data = _MODEL_CAP_CACHE["data"]
    if data is None or now - _MODEL_CAP_CACHE["time"] >= PROVIDER_TTL:
        status, raw = oc_request("GET", "/provider", timeout=30)
        data = None
        if status == 200:
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception:
                data = None
        _MODEL_CAP_CACHE["time"] = now
        _MODEL_CAP_CACHE["data"] = data
    if not data:
        return False
    for prov in data.get("all") or []:
        if prov.get("id") != provider_id:
            continue
        model = (prov.get("models") or {}).get(model_id)
        if not isinstance(model, dict):
            return False
        cap = model.get("capabilities") or {}
        attachment = model.get("attachment")
        if attachment is None:
            attachment = cap.get("attachment")
        image = (cap.get("input") or {}).get("image")
        if attachment is not None:
            return bool(attachment) and (image is None or bool(image))
        if image is not None:
            return bool(image)
        return False
    return False


def _message_tokens_total(info):
    tokens = (info or {}).get("tokens") or {}
    total = tokens.get("total")
    if total is None:
        cache = tokens.get("cache") or {}
        total = (
            (tokens.get("input") or 0)
            + (tokens.get("output") or 0)
            + (tokens.get("reasoning") or 0)
            + (cache.get("read") or 0)
            + (cache.get("write") or 0)
        )
    try:
        return int(total)
    except Exception:
        return 0


def _session_context_tokens(sid):
    """Current context size = tokens.total of the latest meaningful assistant message."""
    status, raw = oc_request(
        "GET", "/session/%s/message?limit=8" % quote(sid, safe=""), timeout=60
    )
    if status != 200:
        return None
    try:
        messages = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(messages, list):
        return None
    for item in reversed(messages):
        info = (item or {}).get("info") or {}
        if info.get("role") != "assistant":
            continue
        total = _message_tokens_total(info)
        if total > 0:
            return total
    return 0


def _resolve_session_model(sid, model):
    if (
        isinstance(model, dict)
        and model.get("providerID")
        and model.get("modelID")
    ):
        return {"providerID": model["providerID"], "modelID": model["modelID"]}
    status, raw = oc_request(
        "GET", "/session/%s" % quote(sid, safe=""), timeout=30
    )
    if status == 200:
        try:
            info = json.loads(raw.decode("utf-8"))
            sm = info.get("model") or {}
            pid = sm.get("providerID")
            mid = sm.get("id") or sm.get("modelID")
            if pid and mid:
                return {"providerID": pid, "modelID": mid}
        except Exception:
            pass
    dm = _load_settings().get("default_model") or {}
    if dm.get("providerID") and dm.get("modelID"):
        return {"providerID": dm["providerID"], "modelID": dm["modelID"]}
    return None


def _latest_summary_text(sid):
    """Text of the most recent compaction-summary message, if any."""
    status, raw = oc_request(
        "GET", "/session/%s/message?limit=30" % quote(sid, safe=""), timeout=60
    )
    if status != 200:
        return None
    try:
        messages = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(messages, list):
        return None
    for item in reversed(messages):
        info = (item or {}).get("info") or {}
        if info.get("role") != "assistant" or not info.get("summary"):
            continue
        texts = [
            p.get("text")
            for p in (item.get("parts") or [])
            if p.get("type") == "text" and p.get("text")
        ]
        if texts:
            return "\n".join(texts)
    return None


def _parse_json_object(text):
    s = str(text or "").strip()
    if s.startswith("```"):
        s = s.strip("`").strip()
        if s.lower().startswith("json"):
            s = s[4:]
        s = s.strip()
    i = s.find("{")
    j = s.rfind("}")
    if i < 0 or j < i:
        raise ValueError("no JSON object in model output")
    return json.loads(s[i : j + 1])


_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|https?://\S*(token|secret|key|passwd|password|subs?)\S*)",
    re.I,
)


def _looks_private(text):
    return bool(_SECRET_RE.search(str(text or "")))


def _apply_kb_ops(ops):
    """Apply create/update operations produced by the extraction model."""
    applied = []
    if not isinstance(ops, list) or not ops:
        return applied
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    with _KNOWLEDGE_LOCK:
        entries = _load_knowledge()
        by_id = {e["id"]: e for e in entries}
        changed = False
        for op in ops:
            if not isinstance(op, dict):
                continue
            kind = str(op.get("op") or "").strip().lower()
            if kind == "create":
                title = str(op.get("title") or "").strip()[:200]
                body = str(op.get("body") or "").strip()
                if not title or not body:
                    continue
                eid = _new_knowledge_id(entries)
                entry = {
                    "id": eid,
                    "title": title,
                    "type": (str(op.get("type") or "note").strip() or "note")[:60],
                    "tags": str(op.get("tags") or "").strip()[:300],
                    "body": body,
                    "private": bool(op.get("private")) or _looks_private(body),
                    "created": now,
                    "updated": now,
                }
                entries.append(entry)
                by_id[eid] = entry
                changed = True
                applied.append({"op": "create", "id": eid, "title": title})
            elif kind == "update":
                eid = str(op.get("id") or "").strip()
                entry = by_id.get(eid)
                if not entry:
                    continue
                append = str(op.get("append") or "").strip()
                if append:
                    if str(entry.get("body") or "").strip():
                        entry["body"] = entry["body"].rstrip() + "\n\n---\n\n" + append
                    else:
                        entry["body"] = append
                if op.get("title"):
                    entry["title"] = str(op["title"]).strip()[:200]
                if op.get("type"):
                    entry["type"] = str(op["type"]).strip()[:60]
                tags = str(op.get("tags") or "").strip()
                if tags:
                    cur = set(
                        t.strip()
                        for t in str(entry.get("tags") or "").split(",")
                        if t.strip()
                    )
                    for t in tags.split(","):
                        t = t.strip()
                        if t:
                            cur.add(t)
                    entry["tags"] = ",".join(sorted(cur))
                if op.get("private") is True:
                    entry["private"] = True
                entry["updated"] = now
                changed = True
                applied.append({"op": "update", "id": eid})
        if changed:
            _save_knowledge(entries)
    return applied


def _absorb_knowledge(summary_text):
    """Distill conclusions from the compaction summary into the knowledge base."""
    if not AUTO_KB_ENABLED or not summary_text:
        return None
    entries = _load_knowledge()
    lines = []
    for e in entries:
        body = re.sub(r"\s+", " ", str(e.get("body") or ""))[:300]
        lines.append(
            "- id=%s | type=%s | tags=%s | private=%s | title=%s | body=%s"
            % (e["id"], e["type"], e["tags"], e["private"], e["title"], body)
        )
    kb_ctx = "\n".join(lines) if lines else "(空)"
    system = (
        "你是知识整理助手。请从对话的压缩摘要中提炼值得长期保存的结论、决策、约束、"
        "环境事实或可复用流程，并整理进知识库。只保留长期有效的信息，忽略一次性的任务"
        "进度、临时路径和闲聊。若结论属于已有条目，用 update 追加或合并；否则用 create "
        "新建。密钥/订阅/密码等敏感内容必须设 private=true。严格只输出 JSON，格式："
        '{"operations":[{"op":"create","title":"...","type":"note","tags":"a,b",'
        '"body":"...","private":false},{"op":"update","id":"...","append":"...",'
        '"tags":"a,b"}]}。没有值得保存的内容时输出 {"operations":[]}。'
    )
    user = "会话压缩摘要:\n%s\n\n现有知识库条目:\n%s\n\n请输出 JSON。" % (
        summary_text,
        kb_ctx,
    )
    text = vision_tool.call_chat(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        model=KB_EXTRACT_MODEL,
        max_tokens=2000,
        timeout=120,
    )
    obj = _parse_json_object(text)
    return _apply_kb_ops(obj.get("operations") or [])


def _maybe_auto_compact(sid, model):
    """Compact the session first if its context exceeds the threshold."""
    if not AUTO_COMPACT_ENABLED or AUTO_COMPACT_TOKENS <= 0:
        return None
    before = _session_context_tokens(sid)
    if before is None or before <= AUTO_COMPACT_TOKENS:
        return {"compacted": False, "tokens": before}
    resolved = _resolve_session_model(sid, model)
    if not resolved:
        return {
            "compacted": False,
            "tokens": before,
            "error": "no model available for compaction",
        }
    status, raw = oc_request(
        "POST",
        "/session/%s/summarize" % quote(sid, safe=""),
        body={
            "providerID": resolved["providerID"],
            "modelID": resolved["modelID"],
        },
        timeout=300,
    )
    after = _session_context_tokens(sid)
    kb = None
    if status == 200:
        try:
            kb = _absorb_knowledge(_latest_summary_text(sid))
        except Exception as exc:
            kb = {"error": str(exc)}
    return {
        "compacted": status == 200,
        "before": before,
        "after": after,
        "status": status,
        "kb": kb,
    }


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


def _proc_starttime(pid):
    """Return the kernel start-time field for a PID (identifies restarts)."""
    try:
        with open("/proc/%d/stat" % pid, "rb") as fh:
            data = fh.read().decode("utf-8", "replace")
        rest = data[data.rfind(")") + 2:].split()
        return rest[19]
    except Exception:
        return None


def _opencode_instance():
    """Stable id for the current opencode process; changes when it restarts."""
    now = time.time()
    with _OC_IDENTITY_LOCK:
        cached = _OC_IDENTITY_CACHE["value"]
        if cached is not None and now - _OC_IDENTITY_CACHE["time"] < 3:
            return cached
    pid, _ = _find_opencode_pid()
    value = None
    if pid:
        value = "%d-%s" % (pid, _proc_starttime(pid) or "0")
    with _OC_IDENTITY_LOCK:
        _OC_IDENTITY_CACHE["time"] = now
        _OC_IDENTITY_CACHE["value"] = value
    return value


def _systemd_manages(unit):
    try:
        out = subprocess.check_output(
            ["systemctl", "is-enabled", unit], stderr=subprocess.DEVNULL
        )
        return out.strip() in (b"enabled", b"static", b"enabled-runtime")
    except Exception:
        return False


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
    if not _systemd_manages("opencode-server"):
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
            # Pick up the freshly started process identity immediately.
            with _OC_IDENTITY_LOCK:
                _OC_IDENTITY_CACHE["time"] = 0.0
                _OC_IDENTITY_CACHE["value"] = None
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


def _load_tasks():
    try:
        with open(TASKS_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_tasks(tasks):
    tmp = TASKS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(tasks, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, TASKS_FILE)
    os.chmod(TASKS_FILE, 0o600)


def _parse_hhmm(value):
    try:
        hh, mm = str(value or "09:00").split(":")
        return min(23, max(0, int(hh))), min(59, max(0, int(mm)))
    except Exception:
        return 9, 0


def _task_next_run(task, now_ms=None):
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    schedule = task.get("schedule") or {}
    kind = schedule.get("kind") or "interval"
    if kind == "daily":
        hh, mm = _parse_hhmm(schedule.get("time"))
        dt = datetime.datetime.now().replace(
            hour=hh, minute=mm, second=0, microsecond=0
        )
        ts = int(dt.timestamp() * 1000)
        return ts if ts > now else ts + 86400000
    if kind == "weekly":
        hh, mm = _parse_hhmm(schedule.get("time"))
        target = int(schedule.get("weekday") or 1) % 7
        dt = datetime.datetime.now().replace(
            hour=hh, minute=mm, second=0, microsecond=0
        )
        dt += datetime.timedelta(days=(target - dt.weekday()) % 7)
        ts = int(dt.timestamp() * 1000)
        return ts if ts > now else ts + 7 * 86400000
    minutes = max(1, int(schedule.get("minutes") or 60))
    return now + minutes * 60000


def _run_task(task):
    sid = str(task.get("sessionID") or "")
    if sid:
        status, _raw = oc_request(
            "GET", "/session/" + quote(sid, safe=""), timeout=10
        )
        if status != 200:
            sid = ""
    if not sid:
        last_error = ""
        for attempt in range(3):
            status, raw = oc_request(
                "POST",
                "/session",
                {"title": str(task.get("name") or "定时任务")[:80]},
                timeout=30,
            )
            if status == 200 and raw:
                try:
                    sid = json.loads(raw.decode("utf-8")).get("id")
                except Exception:
                    sid = None
                if sid:
                    break
                last_error = "响应缺少 session id"
            else:
                last_error = "HTTP %s: %s" % (
                    status, raw.decode("utf-8", "replace")[:200]
                )
            if attempt < 2:
                time.sleep(3)
        if not sid:
            raise RuntimeError("无法创建会话（" + (last_error or "无响应") + "）")
        task["sessionID"] = sid
    body = {"parts": [{"type": "text", "text": str(task.get("prompt") or "")}]}
    status, raw = oc_request(
        "POST", "/session/" + quote(sid, safe="") + "/prompt_async",
        body, timeout=30,
    )
    if status >= 400:
        raise RuntimeError("下发指令失败：HTTP %s %s" % (
            status, raw.decode("utf-8", "replace")[:300]
        ))
    return sid


def _task_status(task):
    status = task.get("status")
    if status in ("running", "succeeded", "failed"):
        return status
    return "failed" if task.get("lastError") else "idle"


def _start_task(task, now=None):
    now = now if now is not None else int(time.time() * 1000)
    _run_task(task)
    task["status"] = "running"
    task["startedAt"] = now
    task["finishedAt"] = None
    task["lastResult"] = ""
    task["lastError"] = ""
    task["lastRun"] = now
    task["nextRun"] = _task_next_run(task, now)


def _task_result_text(message):
    return "\n\n".join(
        str(p.get("text") or "")
        for p in (message.get("parts") or [])
        if isinstance(p, dict) and p.get("type") == "text" and p.get("text")
    ).strip()


def _task_outcome(task):
    """Return (done, result, error) for a task that is currently running."""
    sid = str(task.get("sessionID") or "")
    if not sid:
        return True, "", "会话不存在"
    status, raw = oc_request("GET", "/session/status", timeout=10)
    if status == 200 and raw:
        try:
            states = json.loads(raw.decode("utf-8"))
            state = states.get(sid) if isinstance(states, dict) else None
            if isinstance(state, dict) and state.get("type") in ("busy", "retry"):
                return False, "", ""
        except Exception:
            pass
    status, raw = oc_request(
        "GET", "/session/" + quote(sid, safe="") + "/message", timeout=15
    )
    if status != 200 or not raw:
        return False, "", ""
    try:
        messages = json.loads(raw.decode("utf-8"))
    except Exception:
        return False, "", ""
    if not isinstance(messages, list):
        return False, "", ""
    started = int(task.get("startedAt") or 0)
    final = None
    error = ""
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        info = msg.get("info") or {}
        if info.get("role") != "assistant":
            continue
        completed = int((info.get("time") or {}).get("completed") or 0)
        if completed <= started:
            continue
        if info.get("error"):
            error = str(info["error"])[:300]
        if info.get("finish") == "stop":
            final = msg
    if final is not None:
        return True, _task_result_text(final), ""
    if error:
        return True, "", error
    return False, "", ""


def _record_history(task, at_ms, error="", result=""):
    history = task.get("history")
    if not isinstance(history, list):
        history = []
    history.insert(
        0,
        {
            "at": at_ms,
            "ok": not error,
            "error": str(error)[:300],
            "result": str(result)[:2000],
            "sessionID": str(task.get("sessionID") or ""),
        },
    )
    task["history"] = history[:50]


def _auto_approve_task_permissions(tasks):
    sessions = set()
    for task in tasks:
        if (
            task.get("enabled")
            and task.get("autoApprove", True)
            and task.get("sessionID")
        ):
            sessions.add(task["sessionID"])
    if not sessions:
        return
    status, raw = oc_request("GET", "/permission", timeout=10)
    if status != 200 or not raw:
        return
    try:
        pending = json.loads(raw.decode("utf-8"))
    except Exception:
        return
    if not isinstance(pending, list):
        return
    for req in pending:
        sid = req.get("sessionID") or (req.get("session") or {}).get("id")
        pid = req.get("id")
        if sid not in sessions or not pid:
            continue
        oc_request(
            "POST",
            "/permission/" + quote(str(pid), safe="") + "/reply",
            {"reply": "always"},
            timeout=30,
        )


def _scheduler_loop():
    while True:
        try:
            now = int(time.time() * 1000)
            with _TASK_LOCK:
                tasks = _load_tasks()
            _auto_approve_task_permissions(tasks)
            dirty = False
            for task in tasks:
                if _task_status(task) == "running":
                    started = int(task.get("startedAt") or 0)
                    if now - started > TASK_RUN_TIMEOUT_MS:
                        task["status"] = "failed"
                        task["finishedAt"] = now
                        task["lastError"] = "执行超时（超过 %d 分钟）" % (
                            TASK_RUN_TIMEOUT_MS // 60000
                        )
                        _record_history(task, now, task["lastError"])
                        dirty = True
                    elif now - started >= TASK_CHECK_DELAY_MS:
                        done, result, error = _task_outcome(task)
                        if done:
                            task["status"] = "failed" if error else "succeeded"
                            task["finishedAt"] = now
                            task["lastResult"] = result
                            task["lastError"] = error
                            _record_history(task, task["finishedAt"], error, result)
                            dirty = True
                    continue
                if not task.get("enabled") or (task.get("nextRun") or 0) > now:
                    continue
                try:
                    _start_task(task, now)
                    dirty = True
                except Exception as exc:
                    task["status"] = "failed"
                    task["finishedAt"] = now
                    task["lastError"] = str(exc)[:300]
                    _record_history(task, now, task["lastError"])
                    task["nextRun"] = _task_next_run(task, now)
                    dirty = True
            if dirty:
                with _TASK_LOCK:
                    _save_tasks(tasks)
        except Exception as exc:
            print("scheduler error: %s" % exc, file=sys.stderr, flush=True)
        _TASK_WAKE.wait(15)
        _TASK_WAKE.clear()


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
            "mcp_registered": _mcp_registered(opencode_cfg),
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

    def _directory_resolve(self, raw):
        root = "/home"
        if not raw:
            raw = root
        path = os.path.realpath(os.path.abspath(raw))
        if path != root and not path.startswith(root + os.sep):
            return None
        return path

    def _handle_skills_list(self):
        try:
            config = _load_opencode_config()
            items = _scan_skills()
            for item in items:
                item["enabled"] = item.get("auto_invoke", True) and _skill_enabled(item["id"], config)
        except Exception as exc:
            self._send_json(
                500,
                json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"),
            )
            return
        self._send_json(
            200,
            json.dumps(
                {"skills": items, "config_path": OPENCODE_CONFIG},
                ensure_ascii=False,
            ).encode("utf-8"),
        )

    def _handle_skill_update(self, skill_id):
        body = self._read_json_body() or {}
        if "enabled" not in body:
            self._send_json(400, b'{"error":"enabled required"}')
            return
        try:
            backup = _set_skill_enabled(skill_id, bool(body.get("enabled")))
        except Exception as exc:
            self._send_json(
                400,
                json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"),
            )
            return
        self._send_json(
            200,
            json.dumps(
                {"ok": True, "id": skill_id, "enabled": bool(body.get("enabled")), "backup": backup},
                ensure_ascii=False,
            ).encode("utf-8"),
        )

    def _handle_directory_list(self):
        qs = parse_qs(urlparse(self.path).query)
        raw = (qs.get("path") or ["/home"])[0]
        path = self._directory_resolve(raw)
        if not path:
            self._send_json(403, json.dumps({"error": "仅允许访问 /home 下的目录"}, ensure_ascii=False).encode("utf-8"))
            return
        if not os.path.isdir(path):
            self._send_json(400, json.dumps({"error": "不是目录"}, ensure_ascii=False).encode("utf-8"))
            return
        items = []
        try:
            for name in os.listdir(path):
                full = os.path.join(path, name)
                st = os.stat(full)
                is_dir = os.path.isdir(full)
                items.append({
                    "name": name,
                    "path": full,
                    "type": "dir" if is_dir else "file",
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                })
        except OSError as exc:
            self._send_json(400, json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"))
            return
        items.sort(key=lambda x: (x["type"] != "dir", x["name"].lower()))
        payload = {"path": path, "parent": os.path.dirname(path) if path != "/home" else None, "items": items}
        self._send_json(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def _handle_directory_read(self):
        qs = parse_qs(urlparse(self.path).query)
        raw = (qs.get("path") or [""])[0]
        path = self._directory_resolve(raw)
        if not path:
            self._send_json(403, json.dumps({"error": "仅允许访问 /home 下的文件"}, ensure_ascii=False).encode("utf-8"))
            return
        if not os.path.isfile(path):
            self._send_json(400, json.dumps({"error": "不是文件"}, ensure_ascii=False).encode("utf-8"))
            return
        name = os.path.basename(path)
        mime, _ = mimetypes.guess_type(path)
        if mime and mime.startswith("image/"):
            self._send_json(200, json.dumps({"image": True, "name": name}, ensure_ascii=False).encode("utf-8"))
            return
        limit = 2 * 1024 * 1024
        try:
            with open(path, "rb") as fh:
                head = fh.read(8192)
                if not head or b"\x00" in head:
                    self._send_json(200, json.dumps({"binary": True, "name": name},
                                                    ensure_ascii=False).encode("utf-8"))
                    return
                data = head + fh.read(limit)
        except OSError as exc:
            self._send_json(400, json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"))
            return
        truncated = len(data) >= limit
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            self._send_json(200, json.dumps({"binary": True, "name": os.path.basename(path)},
                                            ensure_ascii=False).encode("utf-8"))
            return
        payload = {"name": os.path.basename(path), "text": text, "truncated": truncated}
        self._send_json(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def _handle_directory_image(self):
        qs = parse_qs(urlparse(self.path).query)
        raw = (qs.get("path") or [""])[0]
        path = self._directory_resolve(raw)
        if not path:
            self._send_json(403, json.dumps({"error": "仅允许访问 /home 下的文件"}, ensure_ascii=False).encode("utf-8"))
            return
        if not os.path.isfile(path):
            self._send_json(400, json.dumps({"error": "不是文件"}, ensure_ascii=False).encode("utf-8"))
            return
        mime, _ = mimetypes.guess_type(path)
        if not mime or not mime.startswith("image/"):
            self._send_json(400, json.dumps({"error": "不是图片文件"}, ensure_ascii=False).encode("utf-8"))
            return
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError as exc:
            self._send_json(400, json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"))
            return
        self._send_bytes(200, data, mime)

    def _handle_knowledge_list(self):
        entries = _load_knowledge()
        self._send_json(
            200,
            json.dumps({"entries": entries}, ensure_ascii=False).encode("utf-8"),
        )

    def _handle_knowledge_create(self):
        body = self._read_json_body() or {}
        title = str(body.get("title") or "").strip()
        if not title:
            self._send_json(400, b'{"error":"title required"}')
            return
        with _KNOWLEDGE_LOCK:
            entries = _load_knowledge()
            entry = {
                "id": _new_knowledge_id(entries),
                "title": title[:200],
                "type": (str(body.get("type") or "note").strip() or "note")[:60],
                "tags": str(body.get("tags") or "").strip()[:300],
                "body": str(body.get("body") or ""),
                "private": bool(body.get("private")),
                "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            entries.append(entry)
            _save_knowledge(entries)
        self._send_json(
            200, json.dumps({"entry": entry}, ensure_ascii=False).encode("utf-8")
        )

    def _handle_knowledge_delete(self, eid):
        with _KNOWLEDGE_LOCK:
            entries = _load_knowledge()
            remaining = [e for e in entries if e.get("id") != eid]
            if len(remaining) == len(entries):
                self._send_json(404, b'{"error":"not found"}')
                return
            _save_knowledge(remaining)
        self._send_json(200, b'{"ok":true}')

    def _handle_knowledge_update(self, eid):
        body = self._read_json_body() or {}
        with _KNOWLEDGE_LOCK:
            entries = _load_knowledge()
            target = None
            for entry in entries:
                if entry.get("id") == eid:
                    target = entry
                    break
            if target is None:
                self._send_json(404, b'{"error":"not found"}')
                return
            if "title" in body:
                title = str(body.get("title") or "").strip()
                if title:
                    target["title"] = title[:200]
            if "type" in body:
                target["type"] = (
                    str(body.get("type") or "note").strip() or "note"
                )[:60]
            if "tags" in body:
                target["tags"] = str(body.get("tags") or "").strip()[:300]
            if "body" in body:
                target["body"] = str(body.get("body") or "")
            if "private" in body:
                target["private"] = bool(body.get("private"))
            target["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            _save_knowledge(entries)
        self._send_json(
            200, json.dumps({"entry": target}, ensure_ascii=False).encode("utf-8")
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
        pid, _ = _find_opencode_pid()
        if not pid:
            self._send_json(
                500,
                json.dumps(
                    {"ok": False, "message": "未找到运行中的 opencode 服务"},
                    ensure_ascii=False,
                ).encode("utf-8"),
            )
            return

        def worker():
            try:
                _restart_opencode()
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()
        self._send_json(
            200,
            json.dumps(
                {"ok": True, "message": "正在重启 opencode，请稍候…"},
                ensure_ascii=False,
            ).encode("utf-8"),
        )

    def _handle_image_test(self):
        cfg = vision_tool.load_settings()
        if not cfg.get("enabled"):
            self._send_json(
                400,
                json.dumps({"error": "识图工具未启用"}, ensure_ascii=False).encode(
                    "utf-8"
                ),
            )
            return
        body = self._read_json_body() or {}
        image = vision_tool.test_png()
        mime = "image/png"
        data_url = body.get("data_url")
        if isinstance(data_url, str) and data_url.startswith("data:") and "," in data_url:
            head, _, b64 = data_url.partition(",")
            try:
                image = base64.b64decode(b64)
                mime = head[5:].split(";")[0] or "image/png"
            except Exception:
                self._send_json(
                    400,
                    json.dumps({"error": "无效的 data_url"}, ensure_ascii=False).encode(
                        "utf-8"
                    ),
                )
                return
        prompt = body.get("prompt") or (
            "图片从左到右由三种纯色竖条组成。"
            "请按从左到右的顺序只说出这三种颜色（中文，逗号分隔）。"
        )
        started = time.time()
        try:
            text = vision_tool.call_vision(image, mime, prompt, cfg)
        except Exception as exc:
            self._send_json(
                502,
                json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"),
            )
            return
        self._send_json(
            200,
            json.dumps(
                {
                    "ok": True,
                    "text": text,
                    "model": cfg.get("model"),
                    "elapsed_ms": int((time.time() - started) * 1000),
                },
                ensure_ascii=False,
            ).encode("utf-8"),
        )

    def _handle_tools_register(self):
        body = self._read_json_body() or {}
        try:
            changed, backup = _ensure_mcp_config()
        except Exception as exc:
            self._send_json(
                500,
                json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"),
            )
            return
        restarted = False
        message = ""
        if body.get("restart"):
            ok, message = _restart_opencode()
            restarted = ok
            if not ok:
                self._send_json(
                    500,
                    json.dumps(
                        {
                            "ok": False,
                            "changed": changed,
                            "backup": backup,
                            "restarted": False,
                            "message": message,
                        },
                        ensure_ascii=False,
                    ).encode("utf-8"),
                )
                return
        if not message:
            message = (
                "MCP 已注册，重启 opencode 后生效" if changed else "MCP 已注册"
            )
        self._send_json(
            200,
            json.dumps(
                {
                    "ok": True,
                    "changed": changed,
                    "backup": backup,
                    "restarted": restarted,
                    "message": message,
                },
                ensure_ascii=False,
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
        _persist_login_tokens()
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
            _persist_login_tokens()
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

    def _proxy_json(self, method, path, body=None, timeout=120):
        status, raw = oc_request(method, path, body, timeout=timeout)
        if not raw:
            raw = b"{}" if status != 204 else b""
        if status == 204:
            self.send_response(204)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        self._send_json(status, raw)

    def _proxy_sessions(self):
        """List sessions, hiding child sessions spawned by subagents."""
        status, raw = oc_request("GET", "/session")
        if status == 200 and raw:
            try:
                sessions = json.loads(raw.decode("utf-8"))
                if isinstance(sessions, list):
                    sessions = [
                        s
                        for s in sessions
                        if isinstance(s, dict) and not s.get("parentID")
                    ]
                    raw = json.dumps(sessions, ensure_ascii=False).encode("utf-8")
            except Exception:
                pass
        self._send_json(status, raw or b"[]")

    def _handle_scheduled_task(self, task_id=None):
        body = self._read_json_body() or {}
        with _TASK_LOCK:
            tasks = _load_tasks()
        if task_id is None:
            if not str(body.get("prompt") or "").strip():
                self._send_json(400, b'{"error":"prompt required"}')
                return
            schedule = body.get("schedule")
            if not isinstance(schedule, dict):
                schedule = {"kind": "interval", "minutes": 60}
            task = {
                "id": "task_" + secrets.token_hex(4),
                "name": str(body.get("name") or "定时任务").strip()[:80],
                "prompt": str(body.get("prompt") or "").strip(),
                "schedule": schedule,
                "sessionID": str(body.get("sessionID") or ""),
                "enabled": bool(body.get("enabled", True)),
                "autoApprove": bool(body.get("autoApprove", True)),
                "createdAt": int(time.time() * 1000),
                "status": "idle",
                "startedAt": None,
                "finishedAt": None,
                "lastRun": None,
                "lastResult": "",
                "lastError": "",
                "history": [],
            }
            task["nextRun"] = _task_next_run(task)
            tasks.append(task)
            with _TASK_LOCK:
                _save_tasks(tasks)
            _TASK_WAKE.set()
            self._send_json(
                200, json.dumps(task, ensure_ascii=False).encode("utf-8")
            )
            return
        found = None
        for t in tasks:
            if t.get("id") == task_id:
                found = t
                break
        if not found:
            self._send_json(404, b'{"error":"not found"}')
            return
        if body.get("action") == "run":
            if _task_status(found) == "running":
                self._send_json(409, b'{"error":"task already running"}')
                return
            try:
                _start_task(found)
            except Exception as exc:
                found["status"] = "failed"
                found["finishedAt"] = int(time.time() * 1000)
                found["lastError"] = str(exc)[:300]
                _record_history(found, int(time.time() * 1000), found["lastError"])
                found["nextRun"] = _task_next_run(found)
        elif body.get("action") == "clear_history":
            found["history"] = []
        else:
            for key in ("name", "prompt", "sessionID"):
                if key in body:
                    found[key] = str(body.get(key) or "").strip()[:2000]
            if isinstance(body.get("schedule"), dict):
                found["schedule"] = body["schedule"]
            if "enabled" in body:
                found["enabled"] = bool(body["enabled"])
            if "autoApprove" in body:
                found["autoApprove"] = bool(body["autoApprove"])
        found["nextRun"] = _task_next_run(found)
        with _TASK_LOCK:
            _save_tasks(tasks)
        self._send_json(200, json.dumps(found, ensure_ascii=False).encode("utf-8"))

    def _drain_body(self):
        # 必须把未读的请求体读完，否则 keep-alive 连接里残留的字节会被当成
        # 下一个请求的起始，产生 "Unsupported method ('{}'GET')" 之类的 501。
        if getattr(self, "_body_consumed", True):
            return
        self._body_consumed = True
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except Exception:
            length = 0
        if length > 0:
            try:
                self.rfile.read(length)
            except Exception:
                pass

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            self._body_consumed = True
            return None
        if length > MAX_BODY_BYTES:
            raise PayloadTooLarge()
        self._body_consumed = True
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return None

    def _sanitize_parts(self, raw_parts):
        """Keep only well-formed text/file parts that are safe to forward."""
        out = []
        if not isinstance(raw_parts, list):
            return out
        for p in raw_parts[:MAX_PARTS]:
            if not isinstance(p, dict):
                continue
            ptype = p.get("type")
            if ptype == "text":
                txt = p.get("text")
                if isinstance(txt, str) and txt.strip():
                    out.append({"type": "text", "text": txt})
            elif ptype == "file":
                mime = p.get("mime")
                url = p.get("url")
                if not isinstance(mime, str) or not isinstance(url, str):
                    continue
                if not (
                    url.startswith("data:")
                    or url.startswith("file://")
                    or url.startswith("http://")
                    or url.startswith("https://")
                ):
                    continue
                part = {"type": "file", "mime": mime, "url": url}
                name = p.get("filename")
                if isinstance(name, str) and name:
                    part["filename"] = name
                out.append(part)
        return out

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
                        # The client is too slow to keep up. Give up on this
                        # stream; the `finally` below enqueues an `end` marker
                        # which the writer turns into a `resync` so the client
                        # refetches instead of keeping a truncated view.
                        break
            except Exception as exc:
                try:
                    events.put_nowait(
                        ("resync", str(exc).encode("utf-8", "replace"))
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
                elif kind == "resync":
                    line = payload.replace(b"\r", b" ").replace(b"\n", b" ")
                    send_chunk(b"event: resync\ndata: " + line + b"\n\n")
                    break
                else:
                    # Upstream closed the stream (normal EOF). Tell the client
                    # to re-sync so a dropped tail of the conversation is
                    # refetched instead of leaving tools/messages stuck.
                    send_chunk(b"event: resync\ndata: upstream closed\n\n")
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
            if _is_public_asset(path):
                self._serve_static(path)
                return
            if not self._require_auth():
                return
            if path == "/api/event":
                self._proxy_events()
                return
            if path == "/api/sessions":
                self._proxy_sessions()
                return
            if path == "/api/session/status":
                # Current status of every session (busy/retry/idle + the reason,
                # e.g. "Free usage exceeded"). Used to surface why a reply is
                # pending instead of leaving the UI looking stuck.
                self._proxy_json("GET", "/session/status", timeout=10)
                return
            if path == "/api/health":
                # Cheap, fast probe used by the frontend to poll while the
                # upstream service is restarting. Keep the timeout short so a
                # hung upstream never blocks the browser's reconnect loop.
                status, raw = oc_request("GET", "/global/health", timeout=4)
                healthy = status == 200 and b"healthy" in raw.lower()
                info = {
                    "web": True,
                    "healthy": bool(healthy),
                    "upstream_status": status,
                }
                if healthy:
                    info["instance"] = _opencode_instance()
                payload = json.dumps(info, ensure_ascii=False).encode("utf-8")
                self._send_json(200 if healthy else 503, payload)
                return
            if path == "/api/providers":
                self._proxy_providers()
                return
            if path == "/api/questions":
                self._proxy_json("GET", "/question")
                return
            if path == "/api/permissions":
                # Pending tool-permission requests (e.g. a tool touching files
                # outside the workspace). Without surfacing + answering these,
                # the agent's tool calls hang forever and the UI looks frozen.
                self._proxy_json("GET", "/permission", timeout=10)
                return
            if path == "/api/settings":
                self._send_settings()
                return
            if path == "/api/scheduled-tasks":
                with _TASK_LOCK:
                    tasks = _load_tasks()
                self._send_json(
                    200, json.dumps(tasks, ensure_ascii=False).encode("utf-8")
                )
                return
            if path == "/api/knowledge":
                self._handle_knowledge_list()
                return
            if path == "/api/skills":
                self._handle_skills_list()
                return
            if path == "/api/directory/list":
                self._handle_directory_list()
                return
            if path == "/api/directory/read":
                self._handle_directory_read()
                return
            if path == "/api/directory/image":
                self._handle_directory_image()
                return
            if path == "/api/auto-compact":
                self._send_json(
                    200,
                    json.dumps(
                        {
                            "enabled": AUTO_COMPACT_ENABLED,
                            "tokens": AUTO_COMPACT_TOKENS,
                            "kb": AUTO_KB_ENABLED,
                        },
                        ensure_ascii=False,
                    ).encode("utf-8"),
                )
                return
            if path == "/agent":
                self._serve_static("/agent.html")
                return
            if path == "/settings":
                self._serve_static("/settings.html")
                return
            if path == "/knowledge":
                self._serve_static("/knowledge.html")
                return
            if path == "/directory":
                self._serve_static("/directory.html")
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
        self._body_consumed = False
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
            if path == "/api/scheduled-tasks":
                self._handle_scheduled_task()
                return
            match = TASK_RE.match(path)
            if match:
                self._handle_scheduled_task(unquote(match.group(1)))
                return
            match = SKILL_RE.match(path)
            if match:
                self._handle_skill_update(unquote(match.group(1)))
                return
            if path == "/api/knowledge":
                self._handle_knowledge_create()
                return
            match = KNOWLEDGE_RE.match(path)
            if match:
                self._handle_knowledge_update(unquote(match.group(1)))
                return
            if path == "/api/settings/config":
                self._handle_config_save()
                return
            if path == "/api/settings/restart":
                self._handle_restart()
                return
            if path == "/api/tools/image-recognize/test":
                self._handle_image_test()
                return
            if path == "/api/tools/register":
                self._handle_tools_register()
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
                parts = _persist_image_parts(
                    self._sanitize_parts(body.get("parts"))
                )
                text = (body.get("text") or "").strip()
                model = body.get("model") or {}
                try:
                    ir_enabled = vision_tool.load_settings().get("enabled")
                except Exception:
                    ir_enabled = False
                if ir_enabled and not _model_supports_image(
                    model.get("providerID"), model.get("modelID")
                ):
                    # Text-only models error out on image file parts. Drop the
                    # image itself and rely on the saved-path hint + MCP tool.
                    parts = [
                        p
                        for p in parts
                        if not (
                            p.get("type") == "file"
                            and str(p.get("mime") or "").startswith("image/")
                        )
                    ]
                    has_real = any(
                        (p.get("type") == "text" and not p.get("synthetic"))
                        or p.get("type") == "file"
                        for p in parts
                    )
                    if not has_real:
                        parts.append(
                            {
                                "type": "text",
                                "text": "请识别我发送的图片。",
                            }
                        )
                if not parts:
                    if not text:
                        self._send_json(400, b'{"error":"empty message"}')
                        return
                    parts = [{"type": "text", "text": text}]
                payload = {"parts": parts}
                if body.get("model"):
                    payload["model"] = body["model"]

                # Auto-compaction (summarize + KB extraction) can take minutes.
                # Run compaction *then* the actual prompt submission together in
                # a background thread so the browser gets an immediate response
                # instead of a multi-minute hang / proxy timeout. Ordering is
                # preserved: the prompt is still submitted only after the
                # session has been compacted.
                def _bg_send(_sid=sid, _model=body.get("model"), _payload=payload):
                    try:
                        _maybe_auto_compact(_sid, _model)
                    except Exception:
                        pass
                    try:
                        oc_request(
                            "POST",
                            "/session/" + _sid + "/prompt_async",
                            body=_payload,
                            timeout=60,
                        )
                    except Exception:
                        pass

                threading.Thread(target=_bg_send, daemon=True).start()
                self._send_json(
                    202, b'{"accepted":true}'
                )
                return
            match = ABORT_RE.match(path)
            if match:
                sid = quote(match.group(1), safe="")
                self._proxy_json("POST", "/session/" + sid + "/abort")
                return
            match = QUESTION_REPLY_RE.match(path)
            if match:
                rid = quote(match.group(1), safe="")
                body = self._read_json_body() or {}
                answers = body.get("answers")
                if not isinstance(answers, list):
                    self._send_json(400, b'{"error":"answers must be an array"}')
                    return
                self._proxy_json("POST", "/question/" + rid + "/reply", {"answers": answers})
                return
            match = QUESTION_REJECT_RE.match(path)
            if match:
                rid = quote(match.group(1), safe="")
                self._proxy_json("POST", "/question/" + rid + "/reject", {})
                return
            match = PERMISSION_REPLY_RE.match(path)
            if match:
                pid = quote(match.group(1), safe="")
                body = self._read_json_body() or {}
                reply = body.get("reply")
                if reply not in ("once", "always", "reject"):
                    self._send_json(
                        400,
                        b'{"error":"reply must be once, always or reject"}',
                    )
                    return
                self._proxy_json(
                    "POST", "/permission/" + pid + "/reply", {"reply": reply}
                )
                return
            self._send_json(404, b'{"error":"not found"}')
        except PayloadTooLarge:
            self._send_json(413, b'{"error":"payload too large"}')
        except Exception as exc:
            self._send_json(500, json.dumps({"error": str(exc)}).encode("utf-8"))
        finally:
            self._drain_body()

    def do_DELETE(self):
        path = urlparse(self.path).path
        try:
            if not self._require_auth():
                return
            match = KNOWLEDGE_RE.match(path)
            if match:
                eid = unquote(match.group(1))
                self._handle_knowledge_delete(eid)
                return
            match = TASK_RE.match(path)
            if match:
                tid = unquote(match.group(1))
                with _TASK_LOCK:
                    tasks = _load_tasks()
                with _TASK_LOCK:
                    _save_tasks([t for t in tasks if t.get("id") != tid])
                self._send_json(200, b"{}")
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
    threading.Thread(target=_scheduler_loop, daemon=True).start()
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
