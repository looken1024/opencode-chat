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
import hashlib
import hmac
import io
import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import signal
import ssl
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
KB_EXTRACT_MODEL = os.environ.get("KB_EXTRACT_MODEL", "hy4-flash")

# Scheduled tasks: a run is submitted asynchronously, then settled by polling
# the session. A run that never settles is failed after this deadline.
TASK_RUN_TIMEOUT_MS = int(os.environ.get("TASK_RUN_TIMEOUT_MS", "1800000"))
TASK_CHECK_DELAY_MS = int(os.environ.get("TASK_CHECK_DELAY_MS", "3000"))

# WeChat iLink bridge: a local long-polling client that forwards messages to
# opencode sessions. Disabled unless explicitly enabled, and only the account
# that scanned the QR code (plus WECHAT_ALLOW_USERS) may talk to the agent.
WECHAT_ILINK_ENABLED = os.environ.get("WECHAT_ILINK_ENABLED", "1").lower() not in (
    "0", "false", "off", "no",
)
WECHAT_ALLOW_USERS = set(
    u.strip() for u in os.environ.get("WECHAT_ALLOW_USERS", "").split(",") if u.strip()
)
WECHAT_SESSIONS_FILE = os.environ.get(
    "WECHAT_SESSIONS_FILE", os.path.join(BASE_DIR, "wechat_sessions.json")
)
WECHAT_REPLY_TIMEOUT_MS = int(os.environ.get("WECHAT_REPLY_TIMEOUT_MS", "1800000"))
WECHAT_CHECK_DELAY_MS = int(os.environ.get("WECHAT_CHECK_DELAY_MS", "3000"))
_WECHAT_LOCK = threading.Lock()
_WECHAT_LOG = []
_WECHAT_LOG_LOCK = threading.Lock()
_WECHAT_LOGIN = {
    "status": "idle", "qrcode": "", "qrcode_url": "", "error": "", "generation": 0,
}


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
MEMOS_FILE = os.environ.get(
    "WEB_MEMOS_FILE", os.path.join(BASE_DIR, "memos.json")
)
BOOKSHELF_FILE = os.environ.get(
    "WEB_BOOKSHELF_FILE", os.path.join(BASE_DIR, "bookshelf.json")
)
ARTICLES_FILE = os.environ.get(
    "WEB_ARTICLES_FILE", os.path.join(BASE_DIR, "articles.json")
)
IMAGES_FILE = os.environ.get(
    "WEB_IMAGES_FILE", os.path.join(BASE_DIR, "images.json")
)
BOOKLEARN_HISTORY_FILE = os.environ.get(
    "WEB_BOOKLEARN_HISTORY_FILE", os.path.join(BASE_DIR, "booklearn_history.json")
)
BOOK_KNOWLEDGE_DIR = os.environ.get(
    "WEB_BOOK_KNOWLEDGE_DIR", "/home/work/book-knowledge"
)
IMAGE_UPLOAD_DIR = os.environ.get(
    "WEB_IMAGE_UPLOAD_DIR", os.path.join(UPLOAD_DIR, "images")
)
MAX_IMAGE_FILE_BYTES = int(
    os.environ.get("MAX_IMAGE_FILE_BYTES", str(20 * 1024 * 1024))
)
MEMO_UPLOAD_DIR = os.environ.get(
    "WEB_MEMO_UPLOAD_DIR", os.path.join(UPLOAD_DIR, "memos")
)
MAX_MEMO_FILE_BYTES = int(os.environ.get("MAX_MEMO_FILE_BYTES", str(20 * 1024 * 1024)))
MCP_SERVER_NAME = "opencode-chat-tools"
MCP_SERVER_PATH = os.path.join(BASE_DIR, "mcp_server.py")
OPENCODE_CONFIG = os.environ.get(
    "OPENCODE_CONFIG_FILE", "/home/work/.config/opencode/opencode.jsonc"
)

import vision_tool  # noqa: E402
import wechat_ilink  # noqa: E402
import segno  # noqa: E402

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
MEMO_RE = re.compile(r"^/api/memos/([^/]+)$")
ARTICLE_RE = re.compile(r"^/api/articles/([^/]+)$")
IMAGE_RE = re.compile(r"^/api/images/([^/]+)$")
IMAGE_MEDIA_RE = re.compile(r"^/api/images/media/([^/]+)$")
BL_HISTORY_RE = re.compile(r"^/api/booklearn/history/([^/]+)$")
BOOKSHELF_RE = re.compile(r"^/api/bookshelf/([^/]+)$")
BOOKSHELF_SUB_RE = re.compile(r"^/api/bookshelf/([^/]+)/(read|progress)$")
MEMO_MEDIA_RE = re.compile(r"^/api/memos/media/([^/]+)$")
MEMO_TYPES = ("text", "audio", "image", "video", "file")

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


# Hot news: pull public hot lists from the 60s API and fall back to a bundled
# local file when the network (or the upstream) is unavailable.
NEWS_API_BASE = os.environ.get("NEWS_API_BASE", "https://60s.viki.moe/v2").rstrip("/")
NEWS_FILE = os.environ.get("NEWS_FILE", os.path.join(BASE_DIR, "news.json"))
NEWS_TTL = float(os.environ.get("NEWS_CACHE_TTL", "600"))
_NEWS_LOCK = threading.Lock()
_NEWS_CACHE = {"time": 0.0, "data": None}
_NEWS_SOURCES = (
    ("今日要闻", "60s", "每日 60 秒读懂世界"),
    ("微博热搜", "weibo", "微博热搜榜"),
    ("知乎热榜", "zhihu", "知乎热榜"),
)


def _news_http_get(endpoint, timeout=8):
    req = Request(
        NEWS_API_BASE + "/" + endpoint,
        headers={"User-Agent": "Mozilla/5.0 (opencode-chat hot news)"},
    )
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    for attempt in range(3):
        try:
            with urlopen(req, timeout=timeout, context=ctx) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            if exc.code != 429 or attempt == 2:
                raise
            time.sleep(4 * (attempt + 1))


def _news_text(value, limit=4000):
    text = re.sub(r"<[^>]+>", " ", str(value if value is not None else ""))
    return re.sub(r"\s+", " ", text).strip()[:limit]


def _news_hot(value):
    try:
        return format(int(value), ",") + " 热度"
    except (TypeError, ValueError):
        return _news_text(value, 60)


def _normalize_news():
    """Fetch each source into a common {name, items[]} shape.

    A failing source is skipped so the rest still show; only when every source
    fails do we raise and let the caller fall back to the bundled data.
    """
    groups = []
    errors = []
    for idx, (name, endpoint, source) in enumerate(_NEWS_SOURCES):
        if idx:
            time.sleep(1.5)
        try:
            payload = _news_http_get(endpoint)
            if not isinstance(payload, dict) or payload.get("code") not in (0, 200):
                raise ValueError(str(payload.get("message") or "bad response"))
            data = payload.get("data")
            items = []
            note = ""
            if endpoint == "60s":
                data = data if isinstance(data, dict) else {}
                for i, title in enumerate(data.get("news") or []):
                    title = _news_text(title, 300)
                    if title:
                        items.append({
                            "id": "60s-%d" % i,
                            "rank": i + 1,
                            "title": title,
                            "detail": title,
                            "url": str(data.get("link") or ""),
                            "hot": "",
                            "extra": "",
                        })
                note = _news_text(data.get("tip"), 200)
            else:
                for i, entry in enumerate(data if isinstance(data, list) else []):
                    if not isinstance(entry, dict):
                        continue
                    title = _news_text(entry.get("title"), 300)
                    if not title:
                        continue
                    hot = _news_text(entry.get("hot_value_desc"), 60)
                    if not hot and entry.get("hot_value"):
                        hot = _news_hot(entry["hot_value"])
                    extra = ""
                    if endpoint == "zhihu":
                        extra = "回答 %s · 关注 %s · 评论 %s" % (
                            entry.get("answer_cnt", 0),
                            entry.get("follower_cnt", 0),
                            entry.get("comment_cnt", 0),
                        )
                    items.append({
                        "id": "%s-%d" % (endpoint, i),
                        "rank": i + 1,
                        "title": title,
                        "detail": _news_text(
                            entry.get("detail") or entry.get("desc") or title
                        ),
                        "url": str(entry.get("link") or ""),
                        "hot": hot,
                        "extra": extra,
                    })
            if not items:
                raise ValueError("empty list")
            groups.append({
                "name": name,
                "source": source,
                "endpoint": endpoint,
                "note": note,
                "items": items,
            })
        except Exception as exc:
            errors.append(name + ": " + str(exc))
    if not groups:
        raise ValueError("; ".join(errors) or "no news available")
    return groups, "; ".join(errors)


def _load_fallback_news():
    data = _read_json_file(NEWS_FILE, {})
    groups = data.get("groups") if isinstance(data, dict) else None
    out = []
    for g in groups if isinstance(groups, list) else []:
        if not isinstance(g, dict):
            continue
        out.append({
            "name": str(g.get("name") or "新闻"),
            "source": str(g.get("source") or "本地数据"),
            "endpoint": str(g.get("endpoint") or ""),
            "note": str(g.get("note") or ""),
            "items": [it for it in (g.get("items") or []) if isinstance(it, dict)],
        })
    return out


def _get_news(force=False):
    now = time.time()
    with _NEWS_LOCK:
        cached = _NEWS_CACHE["data"]
        if not force and cached and (now - _NEWS_CACHE["time"]) < NEWS_TTL:
            return cached
        groups = []
        error = ""
        live = False
        try:
            groups, error = _normalize_news()
            live = True
        except Exception as exc:
            error = str(exc)
        if error or not live:
            fetched = set(g["name"] for g in groups)
            for g in _load_fallback_news():
                if g["name"] not in fetched:
                    groups.append(g)
        payload = {
            "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
            "live": live,
            "error": error,
            "groups": groups,
        }
        _NEWS_CACHE["data"] = payload
        _NEWS_CACHE["time"] = now
        return payload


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
        "model": str(ir.get("model") or prev_ir.get("model") or "hy4-flash").strip(),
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


_MEMO_LOCK = threading.Lock()
_BOOKSHELF_LOCK = threading.Lock()
_ARTICLES_LOCK = threading.Lock()
_IMAGES_LOCK = threading.Lock()
_BL_HISTORY_LOCK = threading.Lock()
_BK_LOCK = threading.Lock()


def _load_articles():
    """Return the WeChat article list, newest first."""
    data = _read_json_file(ARTICLES_FILE, {})
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    out = []
    for a in items:
        if not isinstance(a, dict) or not isinstance(a.get("id"), str):
            continue
        out.append({
            "id": a["id"],
            "title": str(a.get("title") or ""),
            "summary": str(a.get("summary") or ""),
            "content": str(a.get("content") or ""),
            "source": str(a.get("source") or "manual"),
            "created": str(a.get("created") or ""),
            "updated": str(a.get("updated") or ""),
            "draftMediaId": str(a.get("draftMediaId") or ""),
            "draftPushedAt": str(a.get("draftPushedAt") or ""),
        })
    return out


def _save_articles(items):
    tmp = ARTICLES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"items": items}, fh, ensure_ascii=False, indent=2)
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, ARTICLES_FILE)


def _new_article_id():
    return "art_" + secrets.token_hex(4)


_IMAGE_ALLOWED_ROOTS = (
    IMAGE_UPLOAD_DIR,
    UPLOAD_DIR,
    os.path.join(BASE_DIR, "output"),
    "/home/work/output",
    "/home/work/gaozhifang-studio/output",
    "/home/work/article-assets",
    "/home/work/cover-image",
    "/tmp/opencode",
)


def _load_images():
    data = _read_json_file(IMAGES_FILE, {})
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    out = []
    for a in items:
        if not isinstance(a, dict) or not isinstance(a.get("id"), str):
            continue
        out.append({
            "id": a["id"],
            "prompt": str(a.get("prompt") or ""),
            "file": str(a.get("file") or ""),
            "mime": str(a.get("mime") or "image/png"),
            "model": str(a.get("model") or ""),
            "source": str(a.get("source") or ""),
            "created": str(a.get("created") or ""),
        })
    return out


def _save_images(items):
    tmp = IMAGES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"items": items}, fh, ensure_ascii=False, indent=2)
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, IMAGES_FILE)


def _new_image_id():
    return "img_" + secrets.token_hex(4)


def _load_bl_history():
    data = _read_json_file(BOOKLEARN_HISTORY_FILE, {})
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    return [x for x in items if isinstance(x, dict) and x.get("id")]


def _save_bl_history(items):
    tmp = BOOKLEARN_HISTORY_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"items": items}, fh, ensure_ascii=False, indent=2)
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, BOOKLEARN_HISTORY_FILE)


def _new_bl_history_id():
    return "blh_" + secrets.token_hex(4)


def _image_allowed_path(raw):
    if not raw:
        return None
    path = os.path.realpath(os.path.abspath(str(raw)))
    for root in _IMAGE_ALLOWED_ROOTS:
        root = os.path.realpath(os.path.abspath(root))
        if path == root or path.startswith(root + os.sep):
            return path
    return None


def _image_store_bytes(data, mime, original):
    os.makedirs(IMAGE_UPLOAD_DIR, exist_ok=True)
    stem = _safe_stem(original or "image")
    ext = os.path.splitext(os.path.basename(original or ""))[1].lower()
    if not re.match(r"^\.[a-z0-9]{1,6}$", ext):
        ext = mimetypes.guess_extension(mime or "") or ".png"
        if not re.match(r"^\.[a-z0-9]{1,6}$", ext):
            ext = ".png"
    name = "%s_%s_%s%s" % (
        time.strftime("%Y%m%d_%H%M%S"), stem[:40], secrets.token_hex(3), ext
    )
    path = os.path.join(IMAGE_UPLOAD_DIR, name)
    with open(path, "wb") as fh:
        fh.write(data)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass
    return name, mime or "image/png"


def _load_memos():
    """Return the memo list as dicts (newest first)."""
    data = _read_json_file(MEMOS_FILE, {})
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    out = []
    for m in items:
        if not isinstance(m, dict):
            continue
        mid = m.get("id")
        if not isinstance(mid, str) or not mid:
            continue
        mtype = str(m.get("type") or "text")
        if mtype not in MEMO_TYPES:
            mtype = "file"
        out.append(
            {
                "id": mid,
                "type": mtype,
                "title": str(m.get("title") or ""),
                "content": str(m.get("content") or ""),
                "fileName": str(m.get("fileName") or ""),
                "mime": str(m.get("mime") or ""),
                "size": int(m.get("size") or 0),
                "file": str(m.get("file") or ""),
                "created": str(m.get("created") or ""),
                "updated": str(m.get("updated") or ""),
            }
        )
    return out


def _save_memos(items):
    payload = {"items": items}
    tmp = MEMOS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, MEMOS_FILE)


def _new_memo_id():
    return "memo_" + time.strftime("%Y%m%d%H%M%S") + "_" + secrets.token_hex(4)


def _load_bookshelf():
    data = _read_json_file(BOOKSHELF_FILE, {})
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    out = []
    for b in items:
        if not isinstance(b, dict):
            continue
        bid = b.get("id")
        if not isinstance(bid, str) or not bid:
            continue
        try:
            progress = max(0.0, min(1.0, float(b.get("progress") or 0)))
        except (TypeError, ValueError):
            progress = 0.0
        out.append({
            "id": bid,
            "path": str(b.get("path") or ""),
            "name": str(b.get("name") or ""),
            "wordCount": int(b.get("wordCount") or 0),
            "lineCount": int(b.get("lineCount") or 0),
            "progress": progress,
            "index": b.get("index") if isinstance(b.get("index"), dict) else None,
            "added": str(b.get("added") or ""),
        })
    return out


def _save_bookshelf(items):
    tmp = BOOKSHELF_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"items": items}, fh, ensure_ascii=False, indent=2)
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, BOOKSHELF_FILE)


_BOOK_CHAPTER_RE = re.compile(
    r"^\s*(第[一二三四五六七八九十百千万零〇\d]+[章节回卷篇部][^\n]{0,40}"
    r"|卷[一二三四五六七八九十百千万零〇\d]+[^\n]{0,40}"
    r"|Chapter\s+\d+[^\n]{0,40})\s*$",
    re.I,
)


def _book_stats(path):
    with open(path, "rb") as fh:
        text = fh.read().decode("utf-8", "ignore")
    return len(re.sub(r"\s+", "", text)), text.count("\n") + (1 if text and not text.endswith("\n") else 0)


def _book_index(path):
    """Precomputed line offsets + chapter positions, stored with the shelf item."""
    with open(path, "rb") as fh:
        text = fh.read().decode("utf-8", "ignore")
    lines = text.split("\n")
    offsets = []
    pos = 0
    for line in lines:
        offsets.append(pos)
        pos += len(line) + 1
    chapters = [
        {"title": line.strip()[:40], "line": i}
        for i, line in enumerate(lines)
        if _BOOK_CHAPTER_RE.match(line)
    ]
    return {"lineOffsets": offsets, "chapters": chapters}


def _memo_file_path(stored_name):
    """Resolve a stored memo filename, refusing anything outside the memo dir."""
    if not stored_name or "/" in stored_name or "\\" in stored_name:
        return None
    if stored_name in (".", ".."):
        return None
    base = os.path.abspath(MEMO_UPLOAD_DIR)
    full = os.path.abspath(os.path.join(base, stored_name))
    if not (full.startswith(base + os.sep)):
        return None
    return full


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


def _ask_model_text(prompt, timeout=90):
    """Ask the model once in a throwaway session and return its final text."""
    sid = ""
    try:
        status, raw = oc_request(
            "POST", "/session", {"title": "学本书"}, timeout=30
        )
        if status == 200 and raw:
            try:
                sid = json.loads(raw.decode("utf-8")).get("id") or ""
            except Exception:
                sid = ""
        if not sid:
            return ""
        started = int(time.time() * 1000)
        status, raw = oc_request(
            "POST",
            "/session/" + quote(sid, safe="") + "/prompt_async",
            {"parts": [{"type": "text", "text": prompt}]},
            timeout=30,
        )
        if status >= 400:
            return ""
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(1)
            status, raw = oc_request(
                "GET", "/session/" + quote(sid, safe="") + "/message", timeout=15
            )
            if status != 200 or not raw:
                continue
            try:
                messages = json.loads(raw.decode("utf-8"))
            except Exception:
                continue
            if not isinstance(messages, list):
                continue
            final = None
            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                info = msg.get("info") or {}
                if info.get("role") != "assistant":
                    continue
                completed = int((info.get("time") or {}).get("completed") or 0)
                if completed <= started:
                    continue
                if info.get("finish") == "stop":
                    final = msg
            if final is not None:
                return "\n\n".join(
                    str(p.get("text") or "")
                    for p in (final.get("parts") or [])
                    if isinstance(p, dict) and p.get("type") == "text" and p.get("text")
                ).strip()
        return ""
    finally:
        if sid:
            try:
                oc_request("DELETE", "/session/" + quote(sid, safe=""), timeout=10)
            except Exception:
                pass


def _extract_json(text):
    if not text:
        return None
    cleaned = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text.strip())
    try:
        return json.loads(cleaned)
    except Exception:
        pass
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        start = cleaned.find(open_ch)
        end = cleaned.rfind(close_ch)
        if start >= 0 and end > start:
            try:
                return json.loads(cleaned[start:end + 1])
            except Exception:
                pass
    return None


def _booklearn_catalog():
    path = os.path.join(
        os.path.dirname(BASE_DIR), "distilled-books", "蒸馏优先清单.md"
    )
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()[:20000]
    except Exception:
        return ""


BOOKLEARN_RULE = (
    "严格只输出一个 JSON 对象或数组，不要 Markdown 代码块，不要解释，不要多余文字。"
    "每轮 options 必须正好 3 个：前 2 个是内容选项，第 3 个 id 固定为 finish、label 固定为“结束本书学习”。"
)


def _normalize_booklearn_round(data, rounds):
    if not isinstance(data, dict):
        data = {}
    kind = str(data.get("type") or "round")
    text = str(data.get("text") or "").strip()[:400]
    raw_options = data.get("options")
    options = []
    if isinstance(raw_options, list):
        for item in raw_options:
            if not isinstance(item, dict) or not item.get("id") or not item.get("label"):
                continue
            oid = str(item["id"])[:20]
            if oid == "finish":
                continue
            options.append({"id": oid, "label": str(item["label"])[:120]})
    options = options[:2]
    options.append({"id": "finish", "label": "结束本书学习"})
    if not text:
        text = "继续从下面的角度理解这本书。"
    if kind == "knowledge" and rounds < 2:
        kind = "round"
    if rounds >= 12 and kind == "round":
        kind = "knowledge"
        text = "这本书的主要脉络已经走过，建议结束学习并查看总结。"
    return {"type": kind, "text": text, "options": options}


def _booklearn_model_json(prompt):
    data = _extract_json(_ask_model_text(prompt))
    if data is None:
        data = _extract_json(_ask_model_text(
            prompt + "\n上一次输出不是合法 JSON。现在只输出 JSON，不要代码块，不要任何解释。"
        ))
    return data


_BOOKLEARN_CACHE = {}
_BOOKLEARN_CACHE_LOCK = threading.Lock()


def _bl_history_text(history):
    lines = []
    for idx, item in enumerate(history[-4:]):
        if not isinstance(item, dict):
            continue
        lines.append(
            "第%d轮引导：%s\n用户选择：%s\n模型回应：%s" % (
                idx + 1,
                str(item.get("roundText") or "")[:120],
                str((item.get("selected") or {}).get("label") or "")[:80]
                if isinstance(item.get("selected"), dict) else "",
                str((item.get("response") or {}).get("text") or "")[:120]
                if isinstance(item.get("response"), dict) else "",
            )
        )
    return "\n".join(lines) or "暂无历史。"


def _bl_step_prompt(book, history, selection, rounds):
    label = str((selection or {}).get("label") or "").strip()
    return (
        "你在带用户用选择题学《" + book + "》。互动记录：\n" + _bl_history_text(history) +
        "\n用户本轮选择了：" + (label or "（未填写）") +
        "\n请根据累计选择判断用户反馈是否已经足够明确。若已明确，输出 type=knowledge，"
        "text 为一个不超过 120 字的对应知识点；若还不够明确，输出 type=round，"
        "text 为不超过 80 字的下一轮引导。两种情况都必须给下一轮的 2 个内容选项和结束选项。"
        "注意：至少经过 2 轮后才允许输出 knowledge。" + BOOKLEARN_RULE +
        ' 输出 {"type":"round 或 knowledge","text":"...","options":[{"id":"a","label":"..."},{"id":"b","label":"..."},{"id":"finish","label":"结束本书学习"}]}'
    )


def _bl_cache_key(book, history, sid):
    payload = json.dumps(
        {"book": book, "history": history, "selection": sid},
        ensure_ascii=False, sort_keys=True,
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def _bl_cache_get(key):
    with _BOOKLEARN_CACHE_LOCK:
        return _BOOKLEARN_CACHE.get(key)


def _bl_cache_put(key, value):
    with _BOOKLEARN_CACHE_LOCK:
        _BOOKLEARN_CACHE[key] = value
        while len(_BOOKLEARN_CACHE) > 300:
            _BOOKLEARN_CACHE.pop(next(iter(_BOOKLEARN_CACHE)))


def _bl_prefetch(book, history, option, rounds):
    if not isinstance(option, dict) or str(option.get("id") or "") == "finish":
        return
    sid = str(option.get("id") or "")
    key = _bl_cache_key(book, history, sid)
    if _bl_cache_get(key) is not None:
        return

    def worker():
        try:
            data = _booklearn_model_json(_bl_step_prompt(
                book, history, {"id": sid, "label": option.get("label") or ""}, rounds
            ))
            result = _normalize_booklearn_round(data, rounds)
            _bl_cache_put(key, result)
        except Exception:
            pass

    threading.Thread(target=worker, daemon=True).start()


def _bk_slug(book):
    raw = str(book or "").strip()
    base = re.sub(r"[^\w\u4e00-\u9fff]+", "-", raw).strip("-")[:60] or "book"
    return base + "_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]


def _bk_dir(slug):
    if not re.match(r"^[A-Za-z0-9_\-\u4e00-\u9fff]+$", str(slug or "")):
        return None
    root = os.path.realpath(BOOK_KNOWLEDGE_DIR)
    path = os.path.realpath(os.path.join(BOOK_KNOWLEDGE_DIR, str(slug)))
    if path == root or not path.startswith(root + os.sep):
        return None
    return path


def _bk_load(folder, name, default):
    path = os.path.join(folder, name)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def _bk_save(folder, name, value):
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(value, fh, ensure_ascii=False, indent=2)
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, path)


def _bk_append_event(folder, event):
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "events.jsonl")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")


def _bk_new_id():
    return "n_" + secrets.token_hex(4)


def _bk_normalize_node(raw, depth=0, counter=None):
    if counter is None:
        counter = [0]
    if not isinstance(raw, dict) or counter[0] >= 200:
        return None
    title = str(raw.get("title") or "").strip()[:120]
    if not title:
        return None
    counter[0] += 1
    node = {
        "id": str(raw.get("id") or _bk_new_id())[:40],
        "title": title,
        "summary": str(raw.get("summary") or raw.get("description") or "").strip()[:600],
        "status": str(raw.get("status") or "skeleton")[:20],
        "depth": depth,
        "questions": [],
        "analysis": "",
        "children": [],
    }
    children = raw.get("children")
    if isinstance(children, list) and depth < 4:
        for child in children:
            normalized = _bk_normalize_node(child, depth + 1, counter)
            if normalized:
                node["children"].append(normalized)
    return node


def _bk_normalize_tree(data, book, author):
    root_raw = data.get("root") if isinstance(data, dict) else None
    if not isinstance(root_raw, dict):
        root_raw = data if isinstance(data, dict) else {}
    counter = [0]
    root = _bk_normalize_node(root_raw, 0, counter)
    if not root:
        root = {
            "id": "root", "title": str(book)[:120], "summary": "",
            "status": "skeleton", "depth": 0, "questions": [],
            "analysis": "", "children": [],
        }
    root["id"] = "root"
    root["title"] = str(book)[:120]
    return root


def _bk_find_node(node, node_id):
    if not isinstance(node, dict):
        return None
    if str(node.get("id") or "") == str(node_id):
        return node
    for child in (node.get("children") or []):
        found = _bk_find_node(child, node_id)
        if found:
            return found
    return None


def _bk_list():
    try:
        names = os.listdir(BOOK_KNOWLEDGE_DIR)
    except Exception:
        return []
    out = []
    for name in names:
        folder = _bk_dir(name)
        if not folder or not os.path.isdir(folder):
            continue
        meta = _bk_load(folder, "meta.json", {})
        if not isinstance(meta, dict):
            continue
        out.append({
            "slug": name,
            "book": str(meta.get("book") or ""),
            "author": str(meta.get("author") or ""),
            "created": str(meta.get("created") or ""),
            "updated": str(meta.get("updated") or ""),
        })
    out.sort(key=lambda x: x.get("updated") or x.get("created") or "", reverse=True)
    return out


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


def _wechat_log_event(message):
    with _WECHAT_LOG_LOCK:
        _WECHAT_LOG.append({
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "message": str(message)[:500],
        })
        del _WECHAT_LOG[:-100]


def _load_wechat_sessions():
    data = _read_json_file(WECHAT_SESSIONS_FILE, {})
    if isinstance(data, dict):
        return {
            str(k): str(v)
            for k, v in (data.get("sessions") or {}).items()
            if k and v
        }
    return {}


def _save_wechat_sessions(sessions):
    tmp = WECHAT_SESSIONS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"sessions": sessions}, fh, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, WECHAT_SESSIONS_FILE)


_WECHAT_SESSIONS = _load_wechat_sessions()


def _wechat_session_for(user_id):
    with _WECHAT_LOCK:
        sid = _WECHAT_SESSIONS.get(user_id)
        if sid:
            status, raw = oc_request(
                "GET", "/session/" + quote(sid, safe=""), timeout=10
            )
            if status == 200:
                return sid
        status, raw = oc_request(
            "POST", "/session", {"title": "微信 " + str(user_id)[:20]}, timeout=30
        )
        if status >= 400 or not raw:
            raise RuntimeError("创建会话失败：HTTP %s %s" % (status, (raw or b"")[:200]))
        sid = json.loads(raw.decode("utf-8")).get("id")
        if not sid:
            raise RuntimeError("创建会话响应缺少 id")
        _WECHAT_SESSIONS[user_id] = sid
        _save_wechat_sessions(_WECHAT_SESSIONS)
        return sid


def _approve_wechat_permissions(sid):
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
        req_sid = req.get("sessionID") or (req.get("session") or {}).get("id")
        pid = req.get("id")
        if req_sid == sid and pid:
            oc_request(
                "POST",
                "/permission/" + quote(str(pid), safe="") + "/reply",
                {"reply": "always"},
                timeout=30,
            )


def _wechat_outcome(sid, started):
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
            error = str(info["error"])
        if info.get("finish") == "stop":
            final = msg
    if final:
        return True, _task_result_text(final), ""
    if error:
        return True, "", error
    return False, "", ""


def _wechat_allowed(user_id, client):
    if not user_id:
        return False
    allowed = set(WECHAT_ALLOW_USERS)
    if client.ilink_user_id:
        allowed.add(client.ilink_user_id)
    return user_id in allowed


def _wechat_send(client, user_id, text, context_token, message_id):
    for i, chunk in enumerate(wechat_ilink.split_text(text)):
        client_id = hashlib.md5(
            ("%s:%d" % (message_id, i)).encode("utf-8")
        ).hexdigest()
        client.send_text(
            user_id, chunk, context_token=context_token, client_id=client_id
        )


def _wechat_handle_message(client, msg):
    user_id = msg.get("from_user_id")
    if not _wechat_allowed(user_id, client):
        _wechat_log_event("拒绝未授权用户：" + str(user_id))
        return
    text = (msg.get("text") or "").strip()
    if not text:
        client.send_text(
            user_id,
            "目前只支持文字消息，请改用文字描述。",
            context_token=msg.get("context_token"),
        )
        return
    sid = _wechat_session_for(user_id)
    started = int(time.time() * 1000)
    status, raw = oc_request(
        "POST",
        "/session/" + quote(sid, safe="") + "/prompt_async",
        {"parts": [{"type": "text", "text": text}]},
        timeout=60,
    )
    if status >= 400:
        raise RuntimeError("下发指令失败：HTTP %s %s" % (status, (raw or b"")[:200]))
    deadline = started + WECHAT_REPLY_TIMEOUT_MS
    while int(time.time() * 1000) < deadline:
        time.sleep(max(1, WECHAT_CHECK_DELAY_MS // 1000))
        try:
            _approve_wechat_permissions(sid)
        except Exception:
            pass
        done, result, error = _wechat_outcome(sid, started)
        if done:
            reply = result or ("处理失败：" + error)
            _wechat_send(
                client, user_id, reply, msg.get("context_token"),
                msg.get("message_id", ""),
            )
            _wechat_log_event(
                "回复 %s：%s" % (str(user_id)[:16], reply[:120])
            )
            return
    _wechat_send(
        client, user_id, "处理超时，请稍后重试。",
        msg.get("context_token"), msg.get("message_id", ""),
    )


def _wechat_login_watch(qrcode, generation):
    client = wechat_ilink.get_client()
    deadline = time.time() + 480

    def current():
        with _WECHAT_LOCK:
            return _WECHAT_LOGIN.get("generation") == generation

    while time.time() < deadline and current():
        try:
            resp = client.get_qrcode_status(qrcode)
        except Exception as exc:
            with _WECHAT_LOCK:
                if _WECHAT_LOGIN.get("generation") == generation:
                    _WECHAT_LOGIN["error"] = str(exc)
            time.sleep(2)
            continue
        if not current():
            return
        status = resp.get("status")
        with _WECHAT_LOCK:
            if status and _WECHAT_LOGIN.get("generation") == generation:
                _WECHAT_LOGIN["status"] = status
        if status == "confirmed":
            try:
                client.apply_login(resp)
                with _WECHAT_LOCK:
                    if _WECHAT_LOGIN.get("generation") == generation:
                        _WECHAT_LOGIN["error"] = ""
                _wechat_log_event("微信扫码绑定成功")
            except Exception as exc:
                with _WECHAT_LOCK:
                    if _WECHAT_LOGIN.get("generation") == generation:
                        _WECHAT_LOGIN["error"] = str(exc)
            return
        if status == "expired":
            return
        time.sleep(1)
    with _WECHAT_LOCK:
        if _WECHAT_LOGIN.get("generation") == generation:
            _WECHAT_LOGIN["status"] = "expired"


def _wechat_bridge_loop():
    if not WECHAT_ILINK_ENABLED:
        return
    while True:
        client = wechat_ilink.get_client()
        if not client.logged_in:
            time.sleep(30)
            continue
        try:
            msgs = client.get_updates()
            for msg in msgs:
                try:
                    _wechat_handle_message(client, msg)
                except wechat_ilink.ILinkSessionExpired:
                    client.mark_session_expired()
                    raise
                except Exception as exc:
                    _wechat_log_event("处理消息失败：%s" % exc)
                    try:
                        client.send_text(
                            msg.get("from_user_id"),
                            "处理出错，请稍后重试。",
                            context_token=msg.get("context_token"),
                        )
                    except Exception:
                        pass
            client.commit()
        except wechat_ilink.ILinkSessionExpired:
            client.mark_session_expired()
            _wechat_log_event("微信登录态失效，请重新扫码")
        except (wechat_ilink.ILinkTokenStale, wechat_ilink.ILinkTransportError) as exc:
            _wechat_log_event("微信连接抖动：%s" % exc)
            time.sleep(5)
        except Exception as exc:
            _wechat_log_event("微信桥接异常：%s" % exc)
            time.sleep(10)


class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _system_monitor_data():
    """Return CPU / memory / disk usage of the machine running the server."""
    cpu = 0.0
    try:
        def read_stat():
            with open("/proc/stat", "r", encoding="utf-8") as fh:
                parts = fh.readline().split()[1:8]
            vals = [int(x) for x in parts]
            return vals[3] + vals[4], sum(vals)

        idle1, total1 = read_stat()
        time.sleep(0.15)
        idle2, total2 = read_stat()
        delta_total = total2 - total1
        if delta_total > 0:
            cpu = round(100.0 * (1 - (idle2 - idle1) / delta_total), 1)
    except Exception:
        cpu = 0.0

    mem_total = mem_available = 0
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    mem_total = int(line.split()[1]) * 1024
                elif line.startswith("MemAvailable:"):
                    mem_available = int(line.split()[1]) * 1024
    except Exception:
        pass
    mem_used = max(0, mem_total - mem_available)
    mem_pct = round(100.0 * mem_used / mem_total, 1) if mem_total else 0.0

    try:
        usage = shutil.disk_usage(BASE_DIR)
        disk_total, disk_used, disk_free = usage.total, usage.used, usage.free
        disk_pct = round(100.0 * disk_used / disk_total, 1) if disk_total else 0.0
    except Exception:
        disk_total = disk_used = disk_free = 0
        disk_pct = 0.0

    try:
        load1, load5, load15 = os.getloadavg()
    except Exception:
        load1 = load5 = load15 = 0.0

    return {
        "cpu": {"percent": cpu, "cores": os.cpu_count() or 0},
        "memory": {
            "percent": mem_pct, "total": mem_total, "used": mem_used,
            "available": mem_available,
        },
        "disk": {
            "percent": disk_pct, "total": disk_total, "used": disk_used,
            "free": disk_free, "path": BASE_DIR,
        },
        "load": [round(load1, 2), round(load5, 2), round(load15, 2)],
        "host": os.uname().nodename,
        "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }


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

    def _handle_wechat_status(self):
        client = wechat_ilink.get_client()
        info = client.status()
        info["enabled"] = WECHAT_ILINK_ENABLED
        info["login"] = dict(_WECHAT_LOGIN)
        with _WECHAT_LOG_LOCK:
            info["log"] = list(_WECHAT_LOG[-30:])
        self._send_json(
            200, json.dumps(info, ensure_ascii=False).encode("utf-8")
        )

    def _handle_wechat_qrstatus(self):
        client = wechat_ilink.get_client()
        qs = parse_qs(urlparse(self.path).query)
        qrcode = (qs.get("qrcode") or [""])[0]
        if qrcode and qrcode == _WECHAT_LOGIN.get("qrcode"):
            info = dict(_WECHAT_LOGIN)
        elif qrcode:
            try:
                info = client.get_qrcode_status(qrcode)
            except Exception as exc:
                info = {"status": "error", "error": str(exc)}
        else:
            info = dict(_WECHAT_LOGIN)
        info["logged_in"] = client.logged_in
        self._send_json(
            200, json.dumps(info, ensure_ascii=False).encode("utf-8")
        )

    def _handle_wechat_qrimage(self):
        qs = parse_qs(urlparse(self.path).query)
        qrcode = (qs.get("qrcode") or [""])[0]
        url = (qs.get("url") or [""])[0]
        if not qrcode:
            self._send_json(400, b'{"error":"qrcode required"}')
            return
        with _WECHAT_LOCK:
            if qrcode == _WECHAT_LOGIN.get("qrcode") and _WECHAT_LOGIN.get("qrcode_url"):
                url = _WECHAT_LOGIN["qrcode_url"]
        if not url:
            url = (
                "https://liteapp.weixin.qq.com/q/7GiQu1?qrcode="
                + quote(qrcode, safe="") + "&bot_type=3"
            )
        try:
            buf = io.BytesIO()
            segno.make(url, error="m").save(buf, kind="svg", scale=6, border=3)
        except Exception as exc:
            self._send_json(
                500, json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8")
            )
            return
        self._send_bytes(200, buf.getvalue(), "image/svg+xml; charset=utf-8")

    def _handle_wechat_login(self):
        client = wechat_ilink.get_client()
        try:
            qr = client.get_qrcode()
        except Exception as exc:
            self._send_json(
                500, json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8")
            )
            return
        with _WECHAT_LOCK:
            _WECHAT_LOGIN["generation"] += 1
            generation = _WECHAT_LOGIN["generation"]
            _WECHAT_LOGIN.update({
                "status": "waiting",
                "qrcode": qr["qrcode"],
                "qrcode_url": qr.get("qrcode_img_content", ""),
                "error": "",
            })
        threading.Thread(
            target=_wechat_login_watch, args=(qr["qrcode"], generation), daemon=True
        ).start()
        self._send_json(200, json.dumps(qr, ensure_ascii=False).encode("utf-8"))

    def _handle_wechat_logout(self):
        client = wechat_ilink.get_client()
        client.clear_credentials()
        with _WECHAT_LOCK:
            _WECHAT_SESSIONS.clear()
            _save_wechat_sessions(_WECHAT_SESSIONS)
            _WECHAT_LOGIN["generation"] += 1
            _WECHAT_LOGIN.update({
                "status": "idle", "qrcode": "", "qrcode_url": "", "error": "",
            })
        self._send_json(200, b"{}")

    def _handle_wechat_send(self):
        body = self._read_json_body() or {}
        text = str(body.get("text") or "").strip()
        if not text:
            self._send_json(400, b'{"error":"text required"}')
            return
        client = wechat_ilink.get_client()
        if not client.logged_in:
            self._send_json(400, b'{"error":"not logged in"}')
            return
        to = str(body.get("to_user_id") or client.ilink_user_id or "")
        try:
            resp = client.send_text(to, text)
            self._send_json(
                200,
                json.dumps({"ok": True, "resp": resp}, ensure_ascii=False).encode("utf-8"),
            )
        except Exception as exc:
            self._send_json(
                500, json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8")
            )

    def _handle_images_list(self):
        with _IMAGES_LOCK:
            items = _load_images()
        self._send_json(
            200, json.dumps({"items": items}, ensure_ascii=False).encode("utf-8")
        )

    def _handle_image_create(self):
        body = self._read_json_body() or {}
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            self._send_json(400, b'{"error":"prompt required"}')
            return
        data = None
        mime = str(body.get("mime") or "").strip()[:120]
        original = str(body.get("fileName") or "").strip()
        data_url = str(body.get("dataUrl") or "")
        if data_url:
            head, sep, payload = data_url.partition(",")
            if not sep or ";base64" not in head:
                self._send_json(400, b'{"error":"invalid image data"}')
                return
            try:
                data = base64.b64decode(payload)
            except Exception:
                self._send_json(400, b'{"error":"invalid image data"}')
                return
            if not mime:
                mime = head[5:].split(";")[0] or "image/png"
        else:
            path = _image_allowed_path(body.get("path"))
            if path and os.path.isfile(path):
                try:
                    with open(path, "rb") as fh:
                        data = fh.read(MAX_IMAGE_FILE_BYTES + 1)
                except OSError as exc:
                    self._send_json(400, json.dumps(
                        {"error": str(exc)}, ensure_ascii=False
                    ).encode("utf-8"))
                    return
                original = original or os.path.basename(path)
                mime = mime or mimetypes.guess_type(path)[0] or "image/png"
        if not data:
            self._send_json(400, b'{"error":"image data or path required"}')
            return
        if len(data) > MAX_IMAGE_FILE_BYTES:
            self._send_json(413, b'{"error":"image too large"}')
            return
        if not mime.startswith("image/"):
            self._send_json(400, b'{"error":"not an image"}')
            return
        name, mime = _image_store_bytes(data, mime, original)
        with _IMAGES_LOCK:
            items = _load_images()
            image = {
                "id": _new_image_id(),
                "prompt": prompt[:4000],
                "file": name,
                "mime": mime,
                "model": str(body.get("model") or "").strip()[:120],
                "source": (str(body.get("source") or "manual").strip() or "manual")[:60],
                "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            items.insert(0, image)
            _save_images(items)
        self._send_json(
            200, json.dumps({"image": image}, ensure_ascii=False).encode("utf-8")
        )

    def _handle_image_delete(self, iid):
        with _IMAGES_LOCK:
            items = _load_images()
            remaining = [a for a in items if a.get("id") != iid]
            if len(remaining) == len(items):
                self._send_json(404, b'{"error":"not found"}')
                return
            _save_images(remaining)
        self._send_json(200, b'{"ok":true}')

    def _handle_image_media(self, iid):
        with _IMAGES_LOCK:
            items = _load_images()
        image = next((a for a in items if a.get("id") == iid), None)
        if not image or not image.get("file"):
            self._send_json(404, b'{"error":"not found"}')
            return
        path = _image_allowed_path(image["file"])
        if not path:
            path = os.path.join(IMAGE_UPLOAD_DIR, os.path.basename(image["file"]))
        if not os.path.isfile(path):
            self._send_json(404, b'{"error":"file not found"}')
            return
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError as exc:
            self._send_json(400, json.dumps(
                {"error": str(exc)}, ensure_ascii=False
            ).encode("utf-8"))
            return
        mime = image.get("mime") or mimetypes.guess_type(path)[0] or "image/png"
        self._send_bytes(200, data, mime)

    def _handle_booklearn_recommend(self):
        body = self._read_json_body() or {}
        exclude = [str(x) for x in (body.get("exclude") or []) if isinstance(x, str)]
        prompt = (
            "你是中文经典书推荐编辑。从下面这份真实书单里随机挑 4 本适合深度学习、"
            "类型尽量分散的书。只输出 JSON 数组，4 项，每项字段 "
            "title、author、hook（≤30字）、difficulty（入门/进阶/深读）。"
            "不要输出书单之外的书。" + BOOKLEARN_RULE +
            "\n排除最近学过或已选过的书：" + ("、".join(exclude) or "无") +
            "\n真实书单：\n" + _booklearn_catalog()
        )
        data = _booklearn_model_json(prompt)
        books = []
        if isinstance(data, list):
            books = data
        elif isinstance(data, dict) and isinstance(data.get("books"), list):
            books = data["books"]
        out = []
        seen = set()
        for item in books:
            if not isinstance(item, dict) or not item.get("title"):
                continue
            title = str(item["title"]).strip()[:120]
            if title in seen:
                continue
            seen.add(title)
            out.append({
                "title": title,
                "author": str(item.get("author") or "").strip()[:80],
                "hook": str(item.get("hook") or "").strip()[:60],
                "difficulty": str(item.get("difficulty") or "").strip()[:20],
            })
            if len(out) >= 4:
                break
        if not out:
            self._send_json(502, json.dumps(
                {"error": "模型未返回可用书单"}, ensure_ascii=False
            ).encode("utf-8"))
            return
        self._send_json(
            200, json.dumps({"books": out}, ensure_ascii=False).encode("utf-8")
        )

    def _handle_booklearn_start(self):
        body = self._read_json_body() or {}
        book = str(body.get("book") or "").strip()
        if not book:
            self._send_json(400, b'{"error":"book required"}')
            return
        author = str(body.get("author") or "").strip()
        prompt = (
            "你在带用户用选择题学一本书。书名《" + book + "》" +
            ("，作者" + author if author else "") +
            "。这是第 1 轮：给一段不超过 80 字的引导语，引出这本书最值得先想清楚的一个问题，"
            "再给 2 个内容选项让用户选想从哪里开始。不要讲答案，不要输出大段知识。" +
            BOOKLEARN_RULE +
            ' 输出 {"type":"round","text":"...","options":[{"id":"a","label":"..."},{"id":"b","label":"..."},{"id":"finish","label":"结束本书学习"}]}'
        )
        data = _booklearn_model_json(prompt)
        result = _normalize_booklearn_round(data, 0)
        self._send_json(
            200, json.dumps(result, ensure_ascii=False).encode("utf-8")
        )
        pending = [{
            "roundText": result.get("text") or "",
            "options": result.get("options") or [],
            "selected": {"id": o.get("id"), "label": o.get("label")},
            "response": None,
        } for o in (result.get("options") or []) if o.get("id") != "finish"]
        for entry in pending:
            option = next(
                (o for o in (result.get("options") or []) if o.get("id") == entry["selected"]["id"]),
                None,
            )
            if option:
                _bl_prefetch(book, [entry], option, 1)

    def _handle_booklearn_step(self):
        body = self._read_json_body() or {}
        book = str(body.get("book") or "").strip()
        if not book:
            self._send_json(400, b'{"error":"book required"}')
            return
        history = body.get("history") if isinstance(body.get("history"), list) else []
        selection = body.get("selection") if isinstance(body.get("selection"), dict) else {}
        sid = str(selection.get("id") or "")
        rounds = len(history)

        if sid == "finish":
            prompt = (
                "用户在学《" + book + "》并选择结束学习。下面是互动记录：\n" + _bl_history_text(history) +
                "\n请生成学后总结。只输出 JSON："
                '{"type":"recap","text":"3-5条要点，每条一句，用换行分隔，总共不超过200字"}。'
                "严格只输出 JSON，不要代码块，不要解释。"
            )
            data = _booklearn_model_json(prompt)
            text = ""
            if isinstance(data, dict):
                text = str(data.get("text") or "").strip()[:500]
            if not text:
                text = "已学完《" + book + "》。可回到聊天会话继续深入讨论。"
            knowledge = []
            for item in history:
                if not isinstance(item, dict):
                    continue
                response = item.get("response")
                if isinstance(response, dict) and response.get("type") == "knowledge":
                    knowledge.append(str(response.get("text") or "")[:400])
            record = {
                "id": _new_bl_history_id(),
                "book": book,
                "author": str(body.get("author") or "").strip()[:80],
                "rounds": rounds,
                "knowledge": knowledge,
                "recap": text,
                "history": history[-20:],
                "finished": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            with _BL_HISTORY_LOCK:
                items = _load_bl_history()
                items.insert(0, record)
                _save_bl_history(items[:100])
            self._send_json(
                200,
                json.dumps({
                    "type": "recap", "text": text,
                    "recordId": record["id"],
                }, ensure_ascii=False).encode("utf-8"),
            )
            return

        key = _bl_cache_key(book, history, sid)
        result = _bl_cache_get(key)
        if result is None:
            data = _booklearn_model_json(_bl_step_prompt(book, history, selection, rounds))
            result = _normalize_booklearn_round(data, rounds)
            _bl_cache_put(key, result)
        self._send_json(
            200, json.dumps(result, ensure_ascii=False).encode("utf-8")
        )
        next_history = list(history) + [{
            "roundText": result.get("text") or "",
            "options": result.get("options") or [],
            "selected": {"id": sid, "label": str(selection.get("label") or "")},
            "response": None,
        }]
        for option in (result.get("options") or []):
            _bl_prefetch(book, next_history, option, rounds + 1)

    def _handle_bl_history_list(self):
        with _BL_HISTORY_LOCK:
            items = _load_bl_history()
        self._send_json(
            200, json.dumps({"items": items}, ensure_ascii=False).encode("utf-8")
        )

    def _handle_bl_history_delete(self, hid):
        with _BL_HISTORY_LOCK:
            items = _load_bl_history()
            remaining = [x for x in items if x.get("id") != hid]
            if len(remaining) == len(items):
                self._send_json(404, b'{"error":"not found"}')
                return
            _save_bl_history(remaining)
        self._send_json(200, b'{"ok":true}')

    def _handle_bk_list(self):
        with _BK_LOCK:
            items = _bk_list()
        self._send_json(
            200, json.dumps({"items": items}, ensure_ascii=False).encode("utf-8")
        )

    def _handle_bk_create(self):
        body = self._read_json_body() or {}
        book = str(body.get("book") or "").strip()
        if not book:
            self._send_json(400, b'{"error":"book required"}')
            return
        author = str(body.get("author") or "").strip()
        prompt = (
            "请为《" + book + "》" + ("（作者" + author + "）" if author else "") +
            "生成一份详尽的知识体系骨架，用于脑图展示。要求：6 到 8 个一级分支，"
            "每个分支下 6 到 10 个具体知识点，知识点总数至少 50 个。"
            "每个知识点 title ≤ 24 字，summary 40 到 100 字，必须写具体信息："
            "人物、年代、事件、制度、数字、篇名、地名、原著原句等；"
            "历史类书籍必须写明确史实，不能只写抽象概念或空泛标签。"
            "只给骨架，不要展开长篇讲解，不要重复目录式罗列。" + BOOKLEARN_RULE +
            ' 输出 {"root":{"title":"书名","summary":"一句话总览","children":[{"title":"分支","summary":"...","children":[{"title":"知识点","summary":"..."}]}]}}'
        )
        data = _booklearn_model_json(prompt)
        root = _bk_normalize_tree(data, book, author)
        slug = _bk_slug(book)
        folder = _bk_dir(slug)
        if not folder:
            self._send_json(400, b'{"error":"invalid book"}')
            return
        with _BK_LOCK:
            meta = {
                "slug": slug, "book": book, "author": author,
                "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            _bk_save(folder, "meta.json", meta)
            _bk_save(folder, "tree.json", {"root": root})
            _bk_append_event(folder, {
                "at": meta["created"], "type": "create",
                "book": book, "author": author,
                "nodeCount": 1 + sum(
                    1 + len(c.get("children") or []) for c in (root.get("children") or [])
                ),
            })
        self._send_json(
            200,
            json.dumps({"slug": slug, "root": root}, ensure_ascii=False).encode("utf-8"),
        )

    def _handle_bk_tree(self):
        qs = parse_qs(urlparse(self.path).query)
        slug = (qs.get("slug") or [""])[0]
        folder = _bk_dir(slug)
        if not folder or not os.path.isdir(folder):
            self._send_json(404, b'{"error":"not found"}')
            return
        with _BK_LOCK:
            tree = _bk_load(folder, "tree.json", {})
            meta = _bk_load(folder, "meta.json", {})
            events = []
            path = os.path.join(folder, "events.jsonl")
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    events = [json.loads(line) for line in fh if line.strip()]
            except Exception:
                pass
        self._send_json(200, json.dumps({
            "slug": slug,
            "root": tree.get("root") or {},
            "meta": meta,
            "layout": _bk_load(folder, "layout.json", {}),
            "events": events[-30:],
        }, ensure_ascii=False).encode("utf-8"))

    def _handle_bk_select(self):
        body = self._read_json_body() or {}
        folder = _bk_dir(body.get("slug"))
        node_id = str(body.get("nodeId") or "")
        if not folder or not os.path.isdir(folder):
            self._send_json(404, b'{"error":"not found"}')
            return
        with _BK_LOCK:
            tree = _bk_load(folder, "tree.json", {})
        root = tree.get("root") or {}
        node = _bk_find_node(root, node_id)
        if not node:
            self._send_json(404, b'{"error":"node not found"}')
            return
        prompt = (
            "用户正在用知识地图学《" + str((_bk_load(folder, "meta.json", {}) or {}).get("book") or "") +
            "》，选中了知识点「" + str(node.get("title") or "") + "」：" +
            str(node.get("summary") or "") +
            "。请给出 3 个最值得深入追问的问题，每个 ≤ 40 字，帮助把这个知识点理解透。" + BOOKLEARN_RULE +
            ' 输出 {"questions":[{"id":"q1","text":"..."},{"id":"q2","text":"..."},{"id":"q3","text":"..."}]}'
        )
        data = _booklearn_model_json(prompt)
        questions = []
        if isinstance(data, dict) and isinstance(data.get("questions"), list):
            for item in data["questions"]:
                if isinstance(item, dict) and item.get("text"):
                    questions.append({
                        "id": str(item.get("id") or _bk_new_id())[:20],
                        "text": str(item["text"]).strip()[:120],
                    })
        questions = questions[:3]
        if not questions:
            questions = [
                {"id": "q1", "text": "这个知识点的核心含义是什么？"},
                {"id": "q2", "text": "它和其他知识点有什么关系？"},
                {"id": "q3", "text": "它在现实中有怎样的例子？"},
            ]
        with _BK_LOCK:
            tree = _bk_load(folder, "tree.json", {})
            target = _bk_find_node(tree.get("root") or {}, node_id)
            if target is not None:
                target["questions"] = questions
            _bk_save(folder, "tree.json", tree)
            _bk_append_event(folder, {
                "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "type": "select", "nodeId": node_id,
                "nodeTitle": node.get("title") or "", "questions": questions,
            })
        self._send_json(
            200, json.dumps({"questions": questions}, ensure_ascii=False).encode("utf-8")
        )

    def _handle_bk_analyze(self):
        body = self._read_json_body() or {}
        folder = _bk_dir(body.get("slug"))
        node_id = str(body.get("nodeId") or "")
        question = str(body.get("questionText") or body.get("questionId") or "").strip()
        if not folder or not os.path.isdir(folder):
            self._send_json(404, b'{"error":"not found"}')
            return
        with _BK_LOCK:
            tree = _bk_load(folder, "tree.json", {})
        root = tree.get("root") or {}
        node = _bk_find_node(root, node_id)
        if not node:
            self._send_json(404, b'{"error":"node not found"}')
            return
        prompt = (
            "用户正在学《" + str((_bk_load(folder, "meta.json", {}) or {}).get("book") or "") +
            "》，针对知识点「" + str(node.get("title") or "") + "」选择了问题：" +
            (question or "请深入分析") +
            "。请给出 300 到 600 字的深入分析，必须包含具体人物、时间、事件、数字与原书依据，" +
            "不能只讲抽象概念；并补充 3 到 6 个由此延伸出的具体子知识点，" +
            "让知识体系更丰满。子知识点 title ≤ 24 字，summary 40 到 100 字且含具体信息。" + BOOKLEARN_RULE +
            ' 输出 {"analysis":"...","children":[{"title":"...","summary":"..."}]}'
        )
        data = _booklearn_model_json(prompt)
        analysis = ""
        new_children = []
        if isinstance(data, dict):
            analysis = str(data.get("analysis") or "").strip()[:1200]
            raw_children = data.get("children")
            if isinstance(raw_children, list):
                for child in raw_children[:3]:
                    normalized = _bk_normalize_node(child, (node.get("depth") or 0) + 1)
                    if normalized:
                        new_children.append(normalized)
        if not analysis:
            analysis = "这个知识点还需要结合原书进一步理解。"
        with _BK_LOCK:
            tree = _bk_load(folder, "tree.json", {})
            target = _bk_find_node(tree.get("root") or {}, node_id)
            if target is None:
                self._send_json(404, b'{"error":"node not found"}')
                return
            existing = {str(x.get("title") or "") for x in (target.get("children") or [])}
            for child in new_children:
                if child["title"] not in existing:
                    target.setdefault("children", []).append(child)
                    existing.add(child["title"])
            target["analysis"] = analysis
            target["status"] = "expanded"
            meta = _bk_load(folder, "meta.json", {})
            meta["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            _bk_save(folder, "tree.json", tree)
            _bk_save(folder, "meta.json", meta)
            _bk_append_event(folder, {
                "at": meta["updated"], "type": "analyze", "nodeId": node_id,
                "nodeTitle": node.get("title") or "", "question": question,
                "analysis": analysis,
                "children": [c["title"] for c in new_children],
            })
        self._send_json(200, json.dumps({
            "root": tree.get("root") or {},
            "analysis": analysis,
        }, ensure_ascii=False).encode("utf-8"))

    def _handle_bk_layout(self):
        body = self._read_json_body() or {}
        folder = _bk_dir(body.get("slug"))
        positions = body.get("positions")
        if not folder or not os.path.isdir(folder) or not isinstance(positions, dict):
            self._send_json(400, b'{"error":"invalid layout"}')
            return
        with _BK_LOCK:
            layout = _bk_load(folder, "layout.json", {})
            if not isinstance(layout, dict):
                layout = {}
            valid = {}
            for node_id, pos in positions.items():
                if not isinstance(pos, dict):
                    continue
                item = {}
                for key in ("x", "y"):
                    if key in pos:
                        try:
                            item[key] = max(0, min(20000, int(pos[key])))
                        except (TypeError, ValueError):
                            pass
                if item:
                    valid[str(node_id)] = item
            layout.update(valid)
            if valid:
                meta = _bk_load(folder, "meta.json", {})
                meta["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                _bk_save(folder, "layout.json", layout)
                _bk_save(folder, "meta.json", meta)
                _bk_append_event(folder, {
                    "at": meta["updated"], "type": "layout", "count": len(valid),
                })
        self._send_json(200, json.dumps({"ok": True, "changed": len(valid)}, ensure_ascii=False).encode("utf-8"))

    def _handle_system_monitor(self):
        self._send_json(
            200,
            json.dumps(_system_monitor_data(), ensure_ascii=False).encode("utf-8"),
        )

    def _handle_news(self):
        qs = parse_qs(urlparse(self.path).query)
        force = (qs.get("refresh") or [""])[0] in ("1", "true", "yes")
        payload = _get_news(force=force)
        self._send_json(
            200, json.dumps(payload, ensure_ascii=False).encode("utf-8")
        )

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

    def _handle_articles_list(self):
        with _ARTICLES_LOCK:
            items = _load_articles()
        self._send_json(
            200, json.dumps({"items": items}, ensure_ascii=False).encode("utf-8")
        )

    def _handle_article_create(self):
        body = self._read_json_body() or {}
        title = str(body.get("title") or "").strip()
        content = str(body.get("content") or "")
        if not title and not content.strip():
            self._send_json(400, b'{"error":"title or content required"}')
            return
        with _ARTICLES_LOCK:
            items = _load_articles()
            article = {
                "id": _new_article_id(),
                "title": (title or content.strip().splitlines()[0][:120])[:200],
                "summary": str(body.get("summary") or "").strip()[:400],
                "content": content,
                "source": (str(body.get("source") or "manual").strip() or "manual")[:60],
                "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "updated": "",
                "draftMediaId": "",
                "draftPushedAt": "",
            }
            items.insert(0, article)
            _save_articles(items)
        self._send_json(
            200, json.dumps({"article": article}, ensure_ascii=False).encode("utf-8")
        )

    def _handle_article_update(self, aid):
        body = self._read_json_body() or {}
        with _ARTICLES_LOCK:
            items = _load_articles()
            target = None
            for a in items:
                if a.get("id") == aid:
                    target = a
                    break
            if target is None:
                self._send_json(404, b'{"error":"not found"}')
                return
            if "title" in body:
                title = str(body.get("title") or "").strip()
                if title:
                    target["title"] = title[:200]
            if "summary" in body:
                target["summary"] = str(body.get("summary") or "").strip()[:400]
            if "content" in body:
                target["content"] = str(body.get("content") or "")
            if "draftMediaId" in body:
                target["draftMediaId"] = str(body.get("draftMediaId") or "")[:300]
                if target["draftMediaId"]:
                    target["draftPushedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            target["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            _save_articles(items)
        self._send_json(
            200, json.dumps({"article": target}, ensure_ascii=False).encode("utf-8")
        )

    def _handle_article_delete(self, aid):
        with _ARTICLES_LOCK:
            items = _load_articles()
            remaining = [a for a in items if a.get("id") != aid]
            if len(remaining) == len(items):
                self._send_json(404, b'{"error":"not found"}')
                return
            _save_articles(remaining)
        self._send_json(200, b'{"ok":true}')

    def _handle_bookshelf_list(self):
        with _BOOKSHELF_LOCK:
            items = _load_bookshelf()
        self._send_json(
            200, json.dumps({"items": items}, ensure_ascii=False).encode("utf-8")
        )

    def _handle_bookshelf_add(self):
        body = self._read_json_body() or {}
        raw = str(body.get("path") or "")
        path = self._directory_resolve(raw)
        if not path or not os.path.isfile(path):
            self._send_json(400, b'{"error":"invalid path"}')
            return
        name = os.path.basename(path)
        if not name.lower().endswith(".txt"):
            self._send_json(400, b'{"error":"only txt files can be added"}')
            return
        with _BOOKSHELF_LOCK:
            items = _load_bookshelf()
            for item in items:
                if item["path"] == path:
                    self._send_json(200, json.dumps(
                        {"item": item, "duplicate": True}, ensure_ascii=False
                    ).encode("utf-8"))
                    return
            try:
                words, lines = _book_stats(path)
            except OSError as exc:
                self._send_json(400, json.dumps(
                    {"error": str(exc)}, ensure_ascii=False
                ).encode("utf-8"))
                return
            try:
                index = _book_index(path)
            except OSError:
                index = None
            item = {
                "id": "book_" + time.strftime("%Y%m%d%H%M%S") + "_" + secrets.token_hex(4),
                "path": path,
                "name": str(body.get("name") or name).strip()[:200] or name,
                "wordCount": words,
                "lineCount": lines,
                "index": index,
                "added": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            items.insert(0, item)
            _save_bookshelf(items)
        self._send_json(
            200, json.dumps({"item": item, "duplicate": False}, ensure_ascii=False).encode("utf-8")
        )

    def _handle_bookshelf_delete(self, bid):
        with _BOOKSHELF_LOCK:
            items = _load_bookshelf()
            kept = [b for b in items if b["id"] != bid]
            if len(kept) == len(items):
                self._send_json(404, b'{"error":"not found"}')
                return
            _save_bookshelf(kept)
        self._send_json(200, b'{"ok":true}')

    def _handle_bookshelf_read(self, bid):
        with _BOOKSHELF_LOCK:
            items = _load_bookshelf()
            book = next((b for b in items if b["id"] == bid), None)
            if not book:
                self._send_json(404, b'{"error":"not found"}')
                return
            path = self._directory_resolve(book["path"])
            if not path or not os.path.isfile(path):
                self._send_json(400, b'{"error":"book file missing"}')
                return
            index = book.get("index")
            if not isinstance(index, dict) or not index.get("lineOffsets"):
                try:
                    index = _book_index(path)
                    book["index"] = index
                    _save_bookshelf(items)
                except OSError:
                    index = {"lineOffsets": [], "chapters": []}
        try:
            with open(path, "rb") as fh:
                data = fh.read(8 * 1024 * 1024)
        except OSError as exc:
            self._send_json(400, json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"))
            return
        payload = {
            "name": book["name"],
            "text": data.decode("utf-8", "ignore"),
            "wordCount": book["wordCount"],
            "truncated": os.path.getsize(path) > len(data),
            "progress": book["progress"],
            "index": index,
        }
        self._send_json(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def _handle_bookshelf_progress(self, bid):
        body = self._read_json_body() or {}
        try:
            progress = max(0.0, min(1.0, float(body.get("progress") or 0)))
        except (TypeError, ValueError):
            self._send_json(400, b'{"error":"invalid progress"}')
            return
        with _BOOKSHELF_LOCK:
            items = _load_bookshelf()
            target = next((b for b in items if b["id"] == bid), None)
            if not target:
                self._send_json(404, b'{"error":"not found"}')
                return
            target["progress"] = progress
            _save_bookshelf(items)
        self._send_json(200, json.dumps({"progress": progress}, ensure_ascii=False).encode("utf-8"))

    def _handle_memos_list(self):
        with _MEMO_LOCK:
            items = _load_memos()
        self._send_json(
            200, json.dumps({"items": items}, ensure_ascii=False).encode("utf-8")
        )

    def _handle_memo_create(self):
        body = self._read_json_body() or {}
        mtype = str(body.get("type") or "text").strip()
        if mtype not in MEMO_TYPES:
            mtype = "text"
        content = str(body.get("content") or "")
        file_name = str(body.get("fileName") or "").strip()[:200]
        if mtype == "text" and not content.strip() and not file_name:
            self._send_json(400, b'{"error":"content required"}')
            return
        with _MEMO_LOCK:
            items = _load_memos()
            memo = {
                "id": _new_memo_id(),
                "type": mtype,
                "title": str(body.get("title") or "").strip()[:200],
                "content": content,
                "fileName": file_name,
                "mime": str(body.get("mime") or "").strip()[:120],
                "size": 0,
                "file": "",
                "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "updated": "",
            }
            items.insert(0, memo)
            _save_memos(items)
        self._send_json(
            200, json.dumps({"memo": memo}, ensure_ascii=False).encode("utf-8")
        )

    def _handle_memo_upload(self):
        body = self._read_json_body() or {}
        mtype = str(body.get("type") or "text").strip()
        if mtype not in MEMO_TYPES:
            mtype = "file"
        data_url = str(body.get("dataUrl") or "")
        head, sep, payload = data_url.partition(",")
        if not sep or ";base64" not in head:
            self._send_json(400, b'{"error":"invalid file data"}')
            return
        try:
            data = base64.b64decode(payload)
        except Exception:
            self._send_json(400, b'{"error":"invalid file data"}')
            return
        if not data:
            self._send_json(400, b'{"error":"empty file"}')
            return
        if len(data) > MAX_MEMO_FILE_BYTES:
            self._send_json(413, b'{"error":"file too large"}')
            return
        mime = str(body.get("mime") or "").strip()[:120]
        if not mime:
            mime = head[5:].split(";")[0] or "application/octet-stream"
        prefix = {"image": "image/", "audio": "audio/", "video": "video/"}.get(mtype)
        if prefix and not mime.startswith(prefix):
            self._send_json(
                400,
                json.dumps(
                    {"error": "文件类型与所选分类不符"}, ensure_ascii=False
                ).encode("utf-8"),
            )
            return
        original = str(body.get("fileName") or "").strip()
        stem = _safe_stem(original or "memo")
        ext = os.path.splitext(os.path.basename(original))[1].lower()
        if not re.match(r"^\.[a-z0-9]{1,6}$", ext):
            ext = mimetypes.guess_extension(mime) or ".bin"
            if not re.match(r"^\.[a-z0-9]{1,6}$", ext):
                ext = ".bin"
        stored = "%s_%s_%s%s" % (
            time.strftime("%Y%m%d_%H%M%S"),
            secrets.token_hex(4),
            stem[:40],
            ext,
        )
        try:
            os.makedirs(MEMO_UPLOAD_DIR, exist_ok=True)
            with open(os.path.join(MEMO_UPLOAD_DIR, stored), "wb") as fh:
                fh.write(data)
        except OSError as exc:
            self._send_json(
                500,
                json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"),
            )
            return
        with _MEMO_LOCK:
            items = _load_memos()
            memo = {
                "id": _new_memo_id(),
                "type": mtype,
                "title": str(body.get("title") or "").strip()[:200]
                or (original or "备忘录")[:200],
                "content": str(body.get("content") or "")[:100000],
                "fileName": original[:200],
                "mime": mime,
                "size": len(data),
                "file": stored,
                "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "updated": "",
            }
            items.insert(0, memo)
            _save_memos(items)
        self._send_json(
            200, json.dumps({"memo": memo}, ensure_ascii=False).encode("utf-8")
        )

    def _handle_memo_delete(self, mid):
        with _MEMO_LOCK:
            items = _load_memos()
            target = None
            for m in items:
                if m.get("id") == mid:
                    target = m
                    break
            if target is None:
                self._send_json(404, b'{"error":"not found"}')
                return
            _save_memos([m for m in items if m.get("id") != mid])
        if target.get("file"):
            path = _memo_file_path(target["file"])
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass
        self._send_json(200, b'{"ok":true}')

    def _handle_memo_media(self, mid):
        with _MEMO_LOCK:
            items = _load_memos()
        memo = None
        for m in items:
            if m.get("id") == mid:
                memo = m
                break
        if not memo or not memo.get("file"):
            self._send_json(404, b'{"error":"not found"}')
            return
        path = _memo_file_path(memo["file"])
        if not path or not os.path.isfile(path):
            self._send_json(404, b'{"error":"file not found"}')
            return
        mime = (
            memo.get("mime")
            or mimetypes.guess_type(path)[0]
            or "application/octet-stream"
        )
        size = os.path.getsize(path)
        start, end = 0, size - 1
        status = 200
        range_header = (self.headers.get("Range") or "").strip()
        match = re.match(r"^bytes=(\d*)-(\d*)$", range_header)
        if match:
            s, e = match.group(1), match.group(2)
            if s:
                start = int(s)
                if e:
                    end = int(e)
            elif e:
                start = max(0, size - int(e))
            if start >= size or end < start:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.end_headers()
                return
            end = min(end, size - 1)
            status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        if status == 206:
            self.send_header(
                "Content-Range", "bytes %d-%d/%d" % (start, end, size)
            )
        self.send_header(
            "Content-Disposition",
            "inline; filename*=UTF-8''%s" % quote(memo.get("fileName") or "memo"),
        )
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (OSError, BrokenPipeError):
            pass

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
            if path == "/api/news":
                self._handle_news()
                return
            if path == "/api/system/monitor":
                self._handle_system_monitor()
                return
            if path == "/api/wechat/status":
                self._handle_wechat_status()
                return
            if path == "/api/wechat/qrstatus":
                self._handle_wechat_qrstatus()
                return
            if path == "/api/wechat/qrimage":
                self._handle_wechat_qrimage()
                return
            if path == "/api/knowledge":
                self._handle_knowledge_list()
                return
            if path == "/api/memos":
                self._handle_memos_list()
                return
            if path == "/api/articles":
                self._handle_articles_list()
                return
            if path == "/api/images":
                self._handle_images_list()
                return
            if path == "/api/booklearn/history":
                self._handle_bl_history_list()
                return
            if path == "/api/bookmap/list":
                self._handle_bk_list()
                return
            if path == "/api/bookmap/tree":
                self._handle_bk_tree()
                return
            match = IMAGE_MEDIA_RE.match(path)
            if match:
                self._handle_image_media(unquote(match.group(1)))
                return
            if path == "/api/bookshelf":
                self._handle_bookshelf_list()
                return
            match = BOOKSHELF_SUB_RE.match(path)
            if match and match.group(2) == "read":
                self._handle_bookshelf_read(unquote(match.group(1)))
                return
            match = MEMO_MEDIA_RE.match(path)
            if match:
                self._handle_memo_media(unquote(match.group(1)))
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
            if path == "/user":
                self._serve_static("/user.html")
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
            if path == "/api/wechat/login":
                self._handle_wechat_login()
                return
            if path == "/api/wechat/logout":
                self._handle_wechat_logout()
                return
            if path == "/api/wechat/send":
                self._handle_wechat_send()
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
            if path == "/api/memos":
                self._handle_memo_create()
                return
            if path == "/api/articles":
                self._handle_article_create()
                return
            if path == "/api/images":
                self._handle_image_create()
                return
            if path == "/api/booklearn/recommend":
                self._handle_booklearn_recommend()
                return
            if path == "/api/booklearn/start":
                self._handle_booklearn_start()
                return
            if path == "/api/booklearn/step":
                self._handle_booklearn_step()
                return
            if path == "/api/bookmap/create":
                self._handle_bk_create()
                return
            if path == "/api/bookmap/select":
                self._handle_bk_select()
                return
            if path == "/api/bookmap/analyze":
                self._handle_bk_analyze()
                return
            if path == "/api/bookmap/layout":
                self._handle_bk_layout()
                return
            if path == "/api/bookshelf":
                self._handle_bookshelf_add()
                return
            match = BOOKSHELF_SUB_RE.match(path)
            if match and match.group(2) == "progress":
                self._handle_bookshelf_progress(unquote(match.group(1)))
                return
            if path == "/api/memos/upload":
                self._handle_memo_upload()
                return
            match = KNOWLEDGE_RE.match(path)
            if match:
                self._handle_knowledge_update(unquote(match.group(1)))
                return
            match = ARTICLE_RE.match(path)
            if match:
                self._handle_article_update(unquote(match.group(1)))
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
            match = MEMO_RE.match(path)
            if match:
                mid = unquote(match.group(1))
                self._handle_memo_delete(mid)
                return
            match = ARTICLE_RE.match(path)
            if match:
                self._handle_article_delete(unquote(match.group(1)))
                return
            match = IMAGE_RE.match(path)
            if match:
                self._handle_image_delete(unquote(match.group(1)))
                return
            match = BL_HISTORY_RE.match(path)
            if match:
                self._handle_bl_history_delete(unquote(match.group(1)))
                return
            match = BOOKSHELF_RE.match(path)
            if match:
                self._handle_bookshelf_delete(unquote(match.group(1)))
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
    threading.Thread(target=_get_news, daemon=True).start()
    threading.Thread(target=_wechat_bridge_loop, daemon=True).start()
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
