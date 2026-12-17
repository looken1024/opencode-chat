#!/usr/bin/env python3
"""微信个人号 iLink Bot 客户端（仅文本闭环，标准库）。"""
import base64
import http.client
import json
import os
import random
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

BASE_URL = "https://ilinkai.weixin.qq.com"
CHANNEL_VERSION = "2.4.10"
ILINK_APP_ID = "bot"
ILINK_APP_CLIENT_VERSION = str((2 << 16) | (4 << 8) | 10)
LONG_POLL_TIMEOUT = 45
QR_STATUS_TIMEOUT = 45
REQUEST_TIMEOUT = 20
SESSION_EXPIRED_ERRCODE = -14
TOKEN_STALE_WINDOW = 3600
ITEM_TEXT = 1
ITEM_VOICE = 3
MSG_TYPE_BOT = 2
MSG_STATE_COMPLETE = 2
TEXT_CHUNK_LIMIT = 1800

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CREDENTIALS_PATH = os.environ.get(
    "WECHAT_ILINK_CREDENTIALS", os.path.join(BASE_DIR, "wechat_ilink_credentials.json")
)
STATE_PATH = os.environ.get(
    "WECHAT_ILINK_STATE", os.path.join(BASE_DIR, "wechat_ilink_state.json")
)
STALE_PATH = os.path.join(BASE_DIR, ".wechat_ilink_token_stale.json")


class ILinkError(Exception):
    pass


class ILinkTimeout(ILinkError):
    pass


class ILinkTransportError(ILinkError):
    pass


class ILinkTokenStale(ILinkError):
    pass


class ILinkSessionExpired(ILinkError):
    pass


def _random_uin_header():
    return base64.b64encode(str(random.randint(0, 2 ** 32 - 1)).encode()).decode()


def _write_private_json(path, data):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _note_token_stale():
    now = int(time.time())
    try:
        first = int(_read_json(STALE_PATH).get("first_seen", now))
    except Exception:
        first = now
    try:
        _write_private_json(STALE_PATH, {"first_seen": first})
    except Exception:
        pass
    return now - first


def _clear_token_stale():
    try:
        os.remove(STALE_PATH)
    except OSError:
        pass


def parse_message(raw):
    text = None
    types = []
    for item in raw.get("item_list") or []:
        kind = item.get("type")
        types.append(kind)
        if kind == ITEM_TEXT and text is None:
            text = (item.get("text_item") or {}).get("text")
        elif kind == ITEM_VOICE and text is None:
            text = (item.get("voice_item") or {}).get("text")
    return {
        "message_id": str(raw.get("message_id") or ""),
        "from_user_id": raw.get("from_user_id"),
        "message_type": raw.get("message_type"),
        "item_types": types,
        "text": text,
        "context_token": raw.get("context_token"),
        "create_time_ms": raw.get("create_time_ms"),
    }


def split_text(text, limit=TEXT_CHUNK_LIMIT):
    text = str(text or "")
    if not text:
        return []
    chunks = []
    current = ""
    for para in text.split("\n"):
        line = para if para else ""
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        piece = line if current == "" else current + "\n" + line
        if len(piece) > limit:
            chunks.append(current)
            current = line
        else:
            current = piece
    if current:
        chunks.append(current)
    return chunks


class ILinkClient:
    def __init__(self, base_url=BASE_URL):
        self.login_base_url = base_url.rstrip("/")
        self.base_url = self.login_base_url
        self.bot_token = None
        self.ilink_bot_id = None
        self.ilink_user_id = None
        self.session_expired = False
        self._load_credentials()
        state = _read_json(STATE_PATH)
        self.get_updates_buf = state.get("get_updates_buf", "")
        self._last_context = state.get("last_context", {})
        self._seen_ids = state.get("seen_ids", [])

    def _request(self, method, path, body=None, auth=False, timeout=REQUEST_TIMEOUT,
                 base=None, extra_headers=None):
        url = (base or self.base_url) + path
        data = None
        headers = {
            "Content-Type": "application/json",
            "iLink-App-Id": ILINK_APP_ID,
            "iLink-App-ClientVersion": ILINK_APP_CLIENT_VERSION,
        }
        if extra_headers:
            headers.update(extra_headers)
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        if auth:
            if not self.bot_token:
                raise ILinkError("还没有 bot_token，请先扫码登录")
            headers["Authorization"] = "Bearer " + self.bot_token
            headers["AuthorizationType"] = "ilink_bot_token"
            headers["X-WECHAT-UIN"] = _random_uin_header()
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raise ILinkTransportError("HTTP %s on %s" % (exc.code, path)) from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                raise ILinkTimeout("等待超时 on " + path) from exc
            raise ILinkTransportError("网络错误 on %s: %s" % (path, exc.reason)) from exc
        except (TimeoutError, socket.timeout) as exc:
            raise ILinkTimeout("等待超时 on " + path) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise ILinkTransportError("连接异常 on %s: %s" % (path, type(exc).__name__)) from exc
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError as exc:
            raise ILinkError("响应不是 JSON on " + path) from exc

    @staticmethod
    def _check(resp, path):
        ret = resp.get("ret")
        errcode = resp.get("errcode")
        if SESSION_EXPIRED_ERRCODE in (ret, errcode):
            if _note_token_stale() < TOKEN_STALE_WINDOW:
                raise ILinkTokenStale(path + " 返回 -14，处于 stale 窗口")
            _clear_token_stale()
            raise ILinkSessionExpired(path + " 返回 -14 且超过 1 小时，需要重新扫码")
        if ret not in (0, None) or errcode not in (0, None):
            raise ILinkError("%s 返回 ret=%s errcode=%s errmsg=%s" % (
                path, ret, errcode, resp.get("errmsg")))

    def get_qrcode(self):
        resp = self._request(
            "POST", "/ilink/bot/get_bot_qrcode?bot_type=3",
            body={"bot_type": 3, "local_token_list": []},
            base=self.login_base_url,
        )
        if not resp.get("qrcode"):
            raise ILinkError("取码失败，响应无 qrcode 字段：" + str(list(resp.keys())))
        return {
            "qrcode": resp["qrcode"],
            "qrcode_img_content": resp.get("qrcode_img_content", ""),
            "ret": resp.get("ret", 0),
        }

    def get_qrcode_status(self, qrcode):
        path = "/ilink/bot/get_qrcode_status?qrcode=" + urllib.parse.quote(qrcode, safe="")
        try:
            return self._request("GET", path, timeout=QR_STATUS_TIMEOUT,
                                 base=self.login_base_url)
        except ILinkTimeout:
            return {"status": "wait"}

    def apply_login(self, status_resp):
        if status_resp.get("status") != "confirmed":
            raise ILinkError("扫码状态不是 confirmed")
        self.bot_token = status_resp.get("bot_token")
        self.ilink_bot_id = status_resp.get("ilink_bot_id")
        self.ilink_user_id = status_resp.get("ilink_user_id")
        if status_resp.get("baseurl"):
            self.base_url = status_resp["baseurl"].rstrip("/")
        if not self.bot_token:
            raise ILinkError("confirmed 响应里没有 bot_token")
        self.session_expired = False
        self._save_credentials()
        return self.status()

    def _save_credentials(self):
        _write_private_json(CREDENTIALS_PATH, {
            "bot_token": self.bot_token,
            "ilink_bot_id": self.ilink_bot_id,
            "ilink_user_id": self.ilink_user_id,
            "baseurl": self.base_url,
            "session_expired": self.session_expired,
        })

    def _load_credentials(self):
        cred = _read_json(CREDENTIALS_PATH)
        if cred.get("bot_token"):
            self.bot_token = cred["bot_token"]
            self.ilink_bot_id = cred.get("ilink_bot_id")
            self.ilink_user_id = cred.get("ilink_user_id")
            self.session_expired = bool(cred.get("session_expired", False))
            if cred.get("baseurl"):
                self.base_url = cred["baseurl"].rstrip("/")

    @property
    def logged_in(self):
        return bool(self.bot_token) and not self.session_expired

    def clear_credentials(self):
        self.bot_token = None
        self.ilink_bot_id = None
        self.ilink_user_id = None
        self.session_expired = False
        self.base_url = self.login_base_url
        self.get_updates_buf = ""
        self._last_context = {}
        self._seen_ids = []
        for path in (CREDENTIALS_PATH, STATE_PATH, STALE_PATH):
            try:
                os.remove(path)
            except OSError:
                pass

    def mark_session_expired(self):
        self.session_expired = True
        if self.bot_token:
            self._save_credentials()

    def status(self):
        return {
            "logged_in": bool(self.bot_token) and not self.session_expired,
            "session_expired": self.session_expired,
            "ilink_bot_id": self.ilink_bot_id,
            "ilink_user_id": self.ilink_user_id,
            "baseurl": self.base_url,
            "pending_cursor": bool(self.get_updates_buf),
            "known_users": len(self._last_context),
        }

    def commit(self):
        _write_private_json(STATE_PATH, {
            "get_updates_buf": self.get_updates_buf,
            "last_context": self._last_context,
            "seen_ids": self._seen_ids[-200:],
        })

    def get_updates(self):
        path = "/ilink/bot/getupdates"
        try:
            resp = self._request(
                "POST", path,
                body={"get_updates_buf": self.get_updates_buf,
                      "base_info": {"channel_version": CHANNEL_VERSION}},
                auth=True, timeout=LONG_POLL_TIMEOUT,
            )
        except ILinkTimeout:
            return []
        self._check(resp, path)
        _clear_token_stale()
        if resp.get("get_updates_buf"):
            self.get_updates_buf = resp["get_updates_buf"]
        msgs = [parse_message(raw) for raw in resp.get("msgs") or []]
        fresh = []
        for msg in msgs:
            mid = msg["message_id"]
            if mid and mid in self._seen_ids:
                continue
            if mid:
                self._seen_ids.append(mid)
            if msg.get("context_token") and msg.get("from_user_id"):
                self._last_context[msg["from_user_id"]] = msg["context_token"]
            fresh.append(msg)
        return fresh

    def send_text(self, to_user_id, text, context_token=None, client_id=None):
        ctx = context_token or self._last_context.get(to_user_id)
        if not ctx:
            raise ILinkError("没有可用的 context_token，对方还未发过消息")
        body = {
            "msg": {
                "from_user_id": "",
                "to_user_id": to_user_id,
                "client_id": client_id or uuid.uuid4().hex,
                "message_type": MSG_TYPE_BOT,
                "message_state": MSG_STATE_COMPLETE,
                "item_list": [{"type": ITEM_TEXT, "text_item": {"text": text}}],
                "context_token": ctx,
            },
            "base_info": {"channel_version": CHANNEL_VERSION},
        }
        path = "/ilink/bot/sendmessage"
        last_error = None
        for attempt in range(3):
            try:
                resp = self._request("POST", path, body=body, auth=True)
            except (ILinkTimeout, ILinkTransportError) as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(5)
                continue
            self._check(resp, path)
            _clear_token_stale()
            return resp
        raise last_error


_client = None
_client_lock = __import__("threading").Lock()


def get_client():
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = ILinkClient()
    return _client
