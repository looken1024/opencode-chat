"""Shared vision helper for opencode-chat.

Used by both the web server (settings "test" button) and the MCP server that
opencode launches. Reads the active settings.json so configuration changes take
effect without restarting opencode.
"""

import base64
import json
import mimetypes
import os
import re
import struct
import urllib.error
import urllib.request
import zlib

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.environ.get(
    "WEB_SETTINGS_FILE", os.path.join(BASE_DIR, "settings.json")
)
OPENCODE_CONFIG = os.environ.get(
    "OPENCODE_CONFIG_FILE", "/home/work/.config/opencode/opencode.jsonc"
)

DEFAULT_PROMPT = "请详细描述这张图片的内容；如果包含文字，请完整转写（OCR）。"

DEFAULT_CFG = {
    "enabled": True,
    "base_url": "https://api.deepseek.com/v1",
    "api_key": "",
    "model": "deepseek-flash",
    "max_tokens": 1024,
    "timeout": 120,
    "prompt": DEFAULT_PROMPT,
}

MODE_PROMPTS = {
    "describe": "请详细描述这张图片的内容（主体、场景、颜色、布局等）。",
    "ocr": "请提取图片中的所有文字，尽量保持原有结构与顺序，直接输出文字内容。",
    "ui": "这是一张界面截图。请描述界面布局、主要控件、按钮、输入框和所有可见文字，供只能读文本的模型理解。",
}

MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
        text = re.sub(r"(?m)^\s*//.*$", "", text)
        return json.loads(text)
    except Exception:
        return default


def _provider_credentials(base=None):
    cfg = _read_json(OPENCODE_CONFIG, {})
    providers = cfg.get("provider") or cfg.get("providers") or {}
    provider_id = (
        "opencode-go"
        if "opencode.ai/inference/go" in str(base or "")
        else "my-deepseek"
    )
    spec = providers.get(provider_id) or {}
    options = spec.get("options") or spec.get("settings") or {}
    return options.get("baseURL") or options.get("base_url"), options.get("apiKey")


def load_settings():
    """Full settings (including the real API key) for making requests."""
    raw = _read_json(SETTINGS_FILE, {})
    stored = raw.get("image_recognition") or {}
    cfg = dict(DEFAULT_CFG)
    for key in ("enabled", "base_url", "model", "max_tokens", "timeout", "prompt"):
        val = stored.get(key)
        if val is not None and val != "":
            cfg[key] = val
    if stored.get("api_key"):
        cfg["api_key"] = stored["api_key"]
    base, key = _provider_credentials(stored.get("base_url"))
    if not cfg.get("base_url"):
        cfg["base_url"] = base or DEFAULT_CFG["base_url"]
    if not cfg.get("api_key"):
        cfg["api_key"] = key or ""
    cfg["base_url"] = str(cfg.get("base_url") or "").rstrip("/")
    try:
        cfg["max_tokens"] = int(cfg.get("max_tokens") or 1024)
    except Exception:
        cfg["max_tokens"] = 1024
    try:
        cfg["timeout"] = int(cfg.get("timeout") or 120)
    except Exception:
        cfg["timeout"] = 120
    cfg["enabled"] = bool(cfg.get("enabled", True))
    return cfg


def public_settings():
    """Settings safe to return to the browser (no API key)."""
    cfg = load_settings()
    raw = _read_json(SETTINGS_FILE, {})
    stored = raw.get("image_recognition") or {}
    has_stored_key = bool(stored.get("api_key"))
    _base, provider_key = _provider_credentials(stored.get("base_url"))
    out = dict(cfg)
    out["api_key"] = ""
    out["api_key_set"] = bool(cfg.get("api_key"))
    if has_stored_key:
        out["api_key_source"] = "settings"
    elif provider_key:
        out["api_key_source"] = "provider"
    else:
        out["api_key_source"] = None
    return out


def mime_from_name(name):
    name = str(name or "")
    ext = os.path.splitext(name)[1].lower()
    return MIME_BY_EXT.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream"


def mime_from_bytes(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:2] == b"BM":
        return "image/bmp"
    return None


def make_data_url(data, mime):
    return "data:%s;base64,%s" % (mime or "application/octet-stream", base64.b64encode(data).decode("ascii"))


def call_vision(image_bytes, mime, prompt, cfg=None):
    """Send one image + prompt to an OpenAI-compatible vision endpoint."""
    cfg = cfg or load_settings()
    if not cfg.get("api_key"):
        raise ValueError("未配置 API Key（设置页留空会回退到 my-deepseek provider）")
    base = str(cfg.get("base_url") or "").rstrip("/")
    if base.endswith("/chat/completions"):
        url = base
    else:
        url = base + "/chat/completions"
    body = {
        "model": cfg.get("model") or "deepseek-flash",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt or DEFAULT_PROMPT},
                    {
                        "type": "image_url",
                        "image_url": {"url": make_data_url(image_bytes, mime)},
                    },
                ],
            }
        ],
        "max_tokens": cfg.get("max_tokens") or 1024,
        "stream": False,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "User-Agent": "opencode-chat/1.0",
            "Content-Type": "application/json",
            "Authorization": "Bearer " + cfg["api_key"],
            "x-opencode-session": "opencode-chat-vision",
        },
        method="POST",
    )
    try:
        resp = urllib.request.urlopen(req, timeout=cfg.get("timeout") or 120)
        raw = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise RuntimeError("视觉接口返回 %s: %s" % (exc.code, detail[:500]))
    except Exception as exc:
        raise RuntimeError("请求视觉接口失败: %s" % exc)
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        raise RuntimeError("视觉接口返回了非 JSON 内容")
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("视觉接口未返回 choices: %s" % json.dumps(data)[:300])
    msg = choices[0].get("message") or {}
    text = msg.get("content")
    if not text:
        text = msg.get("reasoning_content")
    if not text:
        raise RuntimeError("视觉接口返回空内容")
    return text


def call_chat(messages, model=None, max_tokens=1024, cfg=None, timeout=None):
    """Plain text chat completion against the configured OpenAI-compatible API."""
    cfg = cfg or load_settings()
    if not cfg.get("api_key"):
        raise ValueError("未配置 API Key")
    base = str(cfg.get("base_url") or "").rstrip("/")
    url = base if base.endswith("/chat/completions") else base + "/chat/completions"
    body = {
        "model": model or cfg.get("model") or "deepseek-flash",
        "messages": messages,
        "max_tokens": max_tokens or 1024,
        "stream": False,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "User-Agent": "opencode-chat/1.0",
            "Content-Type": "application/json",
            "Authorization": "Bearer " + cfg["api_key"],
            "x-opencode-session": "opencode-chat-vision",
        },
        method="POST",
    )
    try:
        resp = urllib.request.urlopen(req, timeout=timeout or cfg.get("timeout") or 120)
        raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            "接口返回 %s: %s" % (exc.code, exc.read().decode("utf-8", "replace")[:500])
        )
    except Exception as exc:
        raise RuntimeError("请求失败: %s" % exc)
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        raise RuntimeError("接口返回了非 JSON 内容")
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("接口未返回 choices")
    msg = choices[0].get("message") or {}
    text = msg.get("content") or msg.get("reasoning_content")
    if not text:
        raise RuntimeError("接口返回空内容")
    return text


def prompt_for(prompt=None, mode=None):
    if prompt:
        return str(prompt)
    mode = (mode or "").strip().lower()
    if mode in MODE_PROMPTS:
        return MODE_PROMPTS[mode]
    return load_settings().get("prompt") or DEFAULT_PROMPT


def test_png():
    """A deterministic 3-band image (red/green/blue) for connectivity tests."""
    w, h = 96, 48
    rows = []
    for y in range(h):
        row = bytearray([0])
        for x in range(w):
            if x < 32:
                row += bytes([255, 0, 0, 255])
            elif x < 64:
                row += bytes([0, 255, 0, 255])
            else:
                row += bytes([0, 0, 255, 255])
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(tag, data):
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )
