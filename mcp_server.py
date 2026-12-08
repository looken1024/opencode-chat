#!/usr/bin/env python3
"""Minimal MCP (stdio) server exposing opencode-chat tools.

Add future tools to TOOLS and dispatch them in call_tool(). This process is
launched by opencode via the `mcp` config entry and speaks newline-delimited
JSON-RPC 2.0 on stdin/stdout. All diagnostics go to stderr.
"""

import base64
import json
import os
import sys
import traceback
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vision_tool  # noqa: E402

MAX_IMAGE_BYTES = 20 * 1024 * 1024

TOOLS = [
    {
        "name": "image_recognize",
        "description": (
            "识别图片内容（视觉理解 / OCR / UI 截图解读）。"
            "当用户发送截图或图片、而你看不到图片时，调用本工具并传入图片的本地路径"
            "（用户消息中会给出形如 /path/to/uploads/xxx.png 的路径），即可得到图片的文字描述或提取的文字。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "图片在服务器上的本地路径（优先使用用户消息里给出的路径）。",
                },
                "url": {
                    "type": "string",
                    "description": "图片地址，支持 http(s):// 或 data:image/...;base64,...",
                },
                "data": {
                    "type": "string",
                    "description": "图片的 base64 内容（可带 data: 前缀）。path/url 不可用时的后备方式。",
                },
                "mime": {
                    "type": "string",
                    "description": "图片 MIME 类型，例如 image/png（通常可自动识别，无需填写）。",
                },
                "prompt": {
                    "type": "string",
                    "description": "自定义识别指令。留空则使用设置页的默认指令。",
                },
                "mode": {
                    "type": "string",
                    "enum": ["auto", "describe", "ocr", "ui"],
                    "description": "auto=默认；describe=描述图片；ocr=只提取文字；ui=解读界面截图。",
                },
            },
            "additionalProperties": False,
        },
    }
]


def log(*args):
    print(*args, file=sys.stderr, flush=True)


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def send_result(mid, result):
    send({"jsonrpc": "2.0", "id": mid, "result": result})


def send_error(mid, code, message):
    send(
        {
            "jsonrpc": "2.0",
            "id": mid,
            "error": {"code": code, "message": message},
        }
    )


def load_image(args):
    path = args.get("path")
    if path:
        path = os.path.expanduser(str(path))
        with open(path, "rb") as fh:
            data = fh.read()
        return data, (args.get("mime") or vision_tool.mime_from_name(path))
    data = args.get("data")
    if data:
        mime = args.get("mime") or "image/png"
        if str(data).startswith("data:"):
            head, _, b64 = str(data).partition(",")
            mime = head[5:].split(";")[0] or mime
            data = b64
        return base64.b64decode(data), mime
    url = args.get("url")
    if url:
        url = str(url)
        if url.startswith("data:"):
            head, _, b64 = url.partition(",")
            return base64.b64decode(b64), (head[5:].split(";")[0] or "image/png")
        req = urllib.request.Request(url, headers={"User-Agent": "opencode-chat/1.0"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read()
            mime = resp.headers.get_content_type() or vision_tool.mime_from_name(url)
            return data, mime
    raise ValueError("需要提供 path、url 或 data 之一")


def call_tool(name, args):
    if name != "image_recognize":
        return {
            "content": [{"type": "text", "text": "未知工具: %s" % name}],
            "isError": True,
        }
    cfg = vision_tool.load_settings()
    if not cfg.get("enabled"):
        return {
            "content": [
                {
                    "type": "text",
                    "text": "识图工具未启用。请在 opencode-chat 设置页启用后再试。",
                }
            ],
            "isError": True,
        }
    try:
        image, mime = load_image(args)
    except Exception as exc:
        return {
            "content": [{"type": "text", "text": "读取图片失败: %s" % exc}],
            "isError": True,
        }
    if not image:
        return {"content": [{"type": "text", "text": "图片为空"}], "isError": True}
    if len(image) > MAX_IMAGE_BYTES:
        return {
            "content": [
                {
                    "type": "text",
                    "text": "图片过大（%.1f MB，限制 20 MB）"
                    % (len(image) / 1024.0 / 1024.0),
                }
            ],
            "isError": True,
        }
    if not mime or mime == "application/octet-stream":
        mime = vision_tool.mime_from_bytes(image) or "image/png"
    prompt = vision_tool.prompt_for(args.get("prompt"), args.get("mode"))
    try:
        text = vision_tool.call_vision(image, mime, prompt, cfg)
    except Exception as exc:
        log(traceback.format_exc())
        return {
            "content": [{"type": "text", "text": "识图失败: %s" % exc}],
            "isError": True,
        }
    return {"content": [{"type": "text", "text": text}], "isError": False}


def handle(msg):
    if not isinstance(msg, dict):
        return
    method = msg.get("method")
    if not method:
        return
    mid = msg.get("id")
    if mid is None:
        # Notification (e.g. notifications/initialized); nothing to answer.
        return
    if method == "initialize":
        params = msg.get("params") or {}
        protocol = params.get("protocolVersion") or "2025-06-18"
        send_result(
            mid,
            {
                "protocolVersion": protocol,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "opencode-chat-tools", "version": "1.0.0"},
            },
        )
    elif method == "ping":
        send_result(mid, {})
    elif method == "tools/list":
        send_result(mid, {"tools": TOOLS})
    elif method == "tools/call":
        params = msg.get("params") or {}
        result = call_tool(params.get("name"), params.get("arguments") or {})
        send_result(mid, result)
    elif method == "resources/list":
        send_result(mid, {"resources": []})
    elif method == "prompts/list":
        send_result(mid, {"prompts": []})
    elif method == "shutdown":
        send_result(mid, {})
    else:
        send_error(mid, -32601, "Method not found: %s" % method)


def main():
    log("opencode-chat MCP server started")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except Exception:
            log("invalid JSON: %r" % line[:200])
            continue
        messages = payload if isinstance(payload, list) else [payload]
        for msg in messages:
            try:
                handle(msg)
            except Exception:
                log(traceback.format_exc())


if __name__ == "__main__":
    main()
