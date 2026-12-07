#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bridge.py —— 同一个端口上同时提供静态页面、模型代理和支付宝通道（零依赖，Python 3.8+）

用法（在 index.html 所在目录）：
    python bridge.py            # 默认 127.0.0.1:8123
    set PORT=8124 && python bridge.py     # Windows 换端口

它做四件事：
  1. 和 `python -m http.server 8123` 一样，把当前目录当静态站点发出去；
  2. /api/health、/api/config、/api/generate —— 模型代理，密钥只从
     local.config.json 读，浏览器永远拿不到；
  3. /api/pay/* —— 支付宝当面付（建单 / 查单 / 异步通知验签 / 模拟支付），
     三态 mock / sandbox / live，逻辑与 Scendance 的 pay-api 一致；
  4. 把 local.config.json、*.db、*.py 这些本机文件挡在静态访问之外。

密钥只在这一次请求的内存里过一遍，不写日志、不落盘、不下发前端。
"""

import base64
import binascii
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT", "8123"))
HOST = os.environ.get("HOST", "127.0.0.1")
UPSTREAM_TIMEOUT = 120
CONFIG_PATH = os.environ.get("VQL_CONFIG") or os.path.join(ROOT, "local.config.json")
DB_PATH = os.environ.get("VQL_DB") or os.path.join(ROOT, "pay.local.db")

SYSTEM_PROMPT = (
    "你是字幕排版助手。把用户给的演讲文字压成竖版长图里的台词："
    "一行一句，每行不超过 18 个字，保留原话的口语感，不加序号、不加引号、不加解释，"
    "只输出台词本身。"
)

# 静态目录里永远不该被浏览器拿到的文件
BLOCKED_EXACT = {"local.config.json", "pay.local.db", "pay.local.db-journal"}
BLOCKED_SUFFIX = (".db", ".py", ".pyc", ".log", ".local.json", ".sqlite", ".sqlite3")
BEIJING = timezone(timedelta(hours=8))


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------

def load_config():
    # 云平台（Render 等）不方便挂文件时，整个配置可以用一个环境变量传进来
    inline = os.environ.get("VQL_CONFIG_JSON")
    if inline:
        try:
            return json.loads(inline)
        except ValueError as exc:
            print("VQL_CONFIG_JSON 不是合法 JSON：%s（按未配置处理）" % exc)
            return {}
    if not os.path.exists(CONFIG_PATH):
        return {}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError) as exc:
        print("local.config.json 读不了：%s（按未配置处理）" % exc)
        return {}


CONFIG = load_config()
PROVIDERS = CONFIG.get("providers") or {}
PAY = CONFIG.get("pay") or {}
ALIPAY = CONFIG.get("alipay") or {}
DEFAULT_PROVIDER = CONFIG.get("default") or (next(iter(PROVIDERS)) if PROVIDERS else "")


def sku_list():
    """在售 SKU：金额只认这里的整数分，前端传来的金额一律不采信。"""
    out = []
    for item in PAY.get("skus") or []:
        try:
            cents = int(item.get("amountCents"))
        except (TypeError, ValueError):
            continue
        out.append({
            "code": str(item.get("code") or ""),
            "title": str(item.get("title") or ""),
            "note": str(item.get("note") or ""),
            "times": int(item.get("times") or 1),
            "amountCents": cents,
            "badge": item.get("badge") or None,
        })
    return [s for s in out if s["code"]]


SKUS = {s["code"]: s for s in sku_list()}

CONFIG_MTIME = 0.0
try:
    CONFIG_MTIME = os.path.getmtime(CONFIG_PATH)
except OSError:
    pass


def reload_config_if_changed():
    """改了 local.config.json 即时生效，不用重启（填凭据时省一步）。"""
    global CONFIG, PROVIDERS, PAY, ALIPAY, DEFAULT_PROVIDER, SKUS, CONFIG_MTIME
    try:
        mtime = os.path.getmtime(CONFIG_PATH)
    except OSError:
        return False
    if mtime <= CONFIG_MTIME:
        return False
    CONFIG_MTIME = mtime
    CONFIG = load_config()
    PROVIDERS = CONFIG.get("providers") or {}
    PAY = CONFIG.get("pay") or {}
    ALIPAY = CONFIG.get("alipay") or {}
    DEFAULT_PROVIDER = CONFIG.get("default") or (next(iter(PROVIDERS)) if PROVIDERS else "")
    SKUS = {s["code"]: s for s in sku_list()}
    sys.stdout.write("local.config.json 已重新载入（支付模式：%s）\n" % pay_mode())
    return True


def pay_mode():
    if str(ALIPAY.get("mock", "")).lower() in ("1", "true", "yes"):
        return "mock"
    if os.environ.get("PAY_MOCK") == "1":
        return "mock"
    has = ALIPAY.get("appId") and ALIPAY.get("privateKey") and ALIPAY.get("publicKey")
    if not has:
        return "mock"
    return "sandbox" if str(ALIPAY.get("sandbox", "")).lower() in ("1", "true", "yes") else "live"


def alipay_gateway():
    if ALIPAY.get("gateway"):
        return str(ALIPAY["gateway"])
    return ("https://openapi-sandbox.dl.alipaydev.com/gateway.do"
            if pay_mode() == "sandbox" else "https://openapi.alipay.com/gateway.do")


# --------------------------------------------------------------------------
# RSA2（SHA256withRSA）—— 不引第三方库，PKCS#1 v1.5 + SHA-256
# --------------------------------------------------------------------------

DIGEST_INFO_SHA256 = bytes.fromhex("3031300d060960864801650304020105000420")


def _b64d(text):
    return base64.b64decode(re.sub(r"\s+", "", text or "") + "=" * (-len(re.sub(r"\s+", "", text or "")) % 4))


def _b64e(raw):
    return base64.b64encode(raw).decode("ascii")


def _pem_der(pem):
    body = re.sub(r"-----(BEGIN|END)[^-]+-----", "", pem or "")
    body = re.sub(r"\s+", "", body)
    if not body:
        raise ValueError("空的密钥")
    return _b64d(body)


def _tlv(data, pos=0):
    tag = data[pos]
    pos += 1
    length = data[pos]
    pos += 1
    if length & 0x80:
        count = length & 0x7F
        length = int.from_bytes(data[pos:pos + count], "big")
        pos += count
    return tag, data[pos:pos + length], pos + length


def _children(blob):
    out, pos = [], 0
    while pos < len(blob):
        tag, value, pos = _tlv(blob, pos)
        out.append((tag, value))
    return out


def _as_int(raw):
    return int.from_bytes(raw, "big")


def _sequence_contents(blob):
    tag, value, _ = _tlv(blob, 0)
    if tag != 0x30:
        raise ValueError("不是 DER SEQUENCE")
    return value


def parse_private_key(pem):
    """PKCS#8（BEGIN PRIVATE KEY）或 PKCS#1（BEGIN RSA PRIVATE KEY）→ (n, d)。"""
    der = _pem_der(pem)
    if "RSA PRIVATE KEY" in pem and "BEGIN PRIVATE KEY" not in pem:
        contents = _sequence_contents(der)          # PKCS#1
    else:
        outer = _sequence_contents(der)             # PKCS#8
        parts = _children(outer)
        if len(parts) >= 3 and parts[2][0] == 0x04:  # 第三段是 OCTET STRING
            contents = _sequence_contents(parts[2][1])
        else:
            contents = outer
    fields = [v for tag, v in _children(contents)]
    if len(fields) < 4:
        raise ValueError("私钥结构不对")
    return _as_int(fields[1]), _as_int(fields[3])    # n, d


def parse_public_key(pem):
    """SPKI（BEGIN PUBLIC KEY）或 PKCS#1（BEGIN RSA PUBLIC KEY）→ (n, e)。"""
    der = _pem_der(pem)
    if "RSA PUBLIC KEY" in pem and "BEGIN PUBLIC KEY" not in pem:
        contents = _sequence_contents(der)          # PKCS#1
    else:
        outer = _sequence_contents(der)             # SPKI
        parts = _children(outer)
        if len(parts) >= 2 and parts[1][0] == 0x03:  # BIT STRING
            contents = _sequence_contents(parts[1][1][1:])
        else:
            contents = outer
    fields = [v for tag, v in _children(contents)]
    if len(fields) < 2:
        raise ValueError("公钥结构不对")
    return _as_int(fields[0]), _as_int(fields[1])    # n, e


def _emsa_pkcs1_v15(message, size):
    digest = hashlib.sha256(message).digest()
    tail = DIGEST_INFO_SHA256 + digest
    if size < len(tail) + 11:
        raise ValueError("密钥太短")
    return b"\x00\x01" + b"\xff" * (size - len(tail) - 3) + b"\x00" + tail


def rsa_sign(message, pem):
    n, d = parse_private_key(pem)
    size = (n.bit_length() + 7) // 8
    signature = pow(_as_int(_emsa_pkcs1_v15(message, size)), d, n)
    return _b64e(signature.to_bytes(size, "big"))


def rsa_verify(message, signature_b64, pem):
    try:
        n, e = parse_public_key(pem)
        size = (n.bit_length() + 7) // 8
        raw = _b64d(signature_b64)
        if len(raw) > size:
            return False
        decoded = pow(_as_int(raw), e, n).to_bytes(size, "big")
        return hmac.compare_digest(decoded, _emsa_pkcs1_v15(message, size))
    except (ValueError, IndexError, binascii.Error):
        return False


# --------------------------------------------------------------------------
# 支付宝
# --------------------------------------------------------------------------

class AlipayError(Exception):
    pass


def canonical_string(params, drop_sign_type=False):
    """去掉 sign（回调还要去掉 sign_type）与空值，按 key 字典序，k=v 用 & 连接。

    网关验签的串**包含 sign_type**，所以请求签名时只能剔除 sign；
    异步通知验签才需要同时剔除 sign 和 sign_type。
    """
    skip = ("sign", "sign_type") if drop_sign_type else ("sign",)
    items = [(k, v) for k, v in params.items()
             if k not in skip and v not in (None, "")]
    return "&".join("%s=%s" % (k, v) for k, v in sorted(items))


def canonical_notify(params):
    return canonical_string(params, drop_sign_type=True)


def _timestamp():
    return datetime.now(BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def extract_raw_section(text, key):
    """从响应 JSON 原文里截出某个节点的原始片段（支付宝对原始子串验签）。"""
    marker = '"%s"' % key
    start = text.find(marker)
    if start < 0:
        return None
    colon = text.find(":", start + len(marker))
    if colon < 0:
        return None
    opening = text.find("{", colon)
    if opening < 0:
        return None
    depth, in_string = 0, False
    i = opening
    while i < len(text):
        ch = text[i]
        if in_string:
            if ch == "\\":
                i += 1
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[opening:i + 1]
        i += 1
    return None


def alipay_call(method, biz, extra=None):
    params = {
        "app_id": str(ALIPAY.get("appId") or ""),
        "method": method,
        "format": "JSON",
        "charset": "utf-8",
        "sign_type": "RSA2",
        "timestamp": _timestamp(),
        "version": "1.0",
        "biz_content": json.dumps(biz, ensure_ascii=False, separators=(",", ":")),
    }
    for k, v in (extra or {}).items():
        if v:
            params[k] = str(v)
    params["sign"] = rsa_sign(canonical_string(params).encode("utf-8"), str(ALIPAY.get("privateKey") or ""))

    body = urllib.parse.urlencode(params).encode("utf-8")
    req = urllib.request.Request(alipay_gateway() + "?charset=utf-8", data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded;charset=utf-8")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            text = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise AlipayError("网关返回 %s" % exc.code)
    except urllib.error.URLError as exc:
        raise AlipayError("连不上支付宝网关：%s" % exc.reason)

    try:
        parsed = json.loads(text)
    except ValueError:
        raise AlipayError("网关返回不是 JSON")
    node_key = method.replace(".", "_") + "_response"
    node = parsed.get(node_key)
    if not isinstance(node, dict):
        raise AlipayError("响应里没有 %s" % node_key)

    signature = parsed.get("sign")
    raw_section = extract_raw_section(text, node_key)
    if signature and raw_section:
        if not rsa_verify(raw_section.encode("utf-8"), signature, str(ALIPAY.get("publicKey") or "")):
            raise AlipayError("响应验签失败")
    if str(node.get("code") or "") != "10000":
        raise AlipayError("%s:%s" % (node.get("sub_code") or node.get("code") or "ERROR",
                                     node.get("sub_msg") or node.get("msg") or ""))

    return node


# --------------------------------------------------------------------------
# 订单库（本机 SQLite）
# --------------------------------------------------------------------------

def db_connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS orders (
        id TEXT PRIMARY KEY, owner_key TEXT NOT NULL, sku TEXT NOT NULL,
        title TEXT, amount_cents INTEGER NOT NULL, times INTEGER NOT NULL,
        status TEXT NOT NULL, provider TEXT NOT NULL, provider_order_id TEXT,
        qr_code TEXT, idempotency_key TEXT UNIQUE, created_at TEXT NOT NULL,
        paid_at TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS pay_events (
        event_id TEXT PRIMARY KEY, provider TEXT, payload TEXT, created_at TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS consumptions (
        job_id TEXT PRIMARY KEY, owner_key TEXT NOT NULL, times INTEGER NOT NULL,
        reason TEXT, created_at TEXT NOT NULL)""")
    conn.commit()
    return conn


def order_view(row):
    if row is None:
        return None
    return {
        "id": row["id"],
        "sku": row["sku"],
        "title": row["title"],
        "amountCents": row["amount_cents"],
        "times": row["times"],
        "status": row["status"],
        "provider": row["provider"],
        "createdAt": row["created_at"],
        "paidAt": row["paid_at"],
        "qrCode": row["qr_code"],
        "mode": pay_mode(),
    }


def entitlement(conn, owner_key):
    paid = conn.execute(
        "SELECT COALESCE(SUM(times),0) AS times, COUNT(*) AS orders FROM orders "
        "WHERE owner_key = ? AND status = 'paid'", (owner_key,)).fetchone()
    used = conn.execute(
        "SELECT COALESCE(SUM(times),0) AS times, COUNT(*) AS runs FROM consumptions "
        "WHERE owner_key = ?", (owner_key,)).fetchone()
    purchased = int(paid["times"])
    consumed = int(used["times"])
    return {
        "times": purchased - consumed,
        "purchased": purchased,
        "consumed": consumed,
        "orders": int(paid["orders"]),
        "runs": int(used["runs"]),
        "mode": pay_mode(),
    }


def cents_to_yuan(cents):
    return "%d.%02d" % (cents // 100, cents % 100)


def yuan_to_cents(value):
    text = str(value or "").strip()
    if not re.match(r"^\d+(\.\d{1,2})?$", text):
        return None
    yuan, _, fen = text.partition(".")
    return int(yuan) * 100 + int((fen or "0").ljust(2, "0"))


def new_order_id():
    return "VQL%s%s" % (datetime.now(BEIJING).strftime("%Y%m%d%H%M%S"), secrets.token_hex(3).upper())


def mark_paid(conn, order_id, provider_order_id=None):
    row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if row is None:
        return None
    if row["status"] == "paid":
        return row
    conn.execute(
        "UPDATE orders SET status='paid', paid_at=?, provider_order_id=COALESCE(?, provider_order_id) "
        "WHERE id=? AND status='pending'", (datetime.now(BEIJING).isoformat(timespec="seconds"),
                                            provider_order_id, order_id))
    conn.commit()
    return conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()


def qr_available():
    try:
        import qrcode  # noqa: F401
        return True
    except ImportError:
        return False


def qr_png(text):
    """返回 PNG 字节；没装 qrcode 就返回 None，前端退化成显示原始串。"""
    try:
        import qrcode
    except ImportError:
        return None
    img = qrcode.make(text, box_size=8, border=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def _json(handler, status, payload):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler._cors()
    handler.end_headers()
    handler.wfile.write(body)


def _text(handler, status, text):
    body = text.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "text/plain; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler._cors()
    handler.end_headers()
    handler.wfile.write(body)


def _endpoint(url):
    """把用户填的 base 收成标准的 /chat/completions。"""
    url = (url or "").strip().rstrip("/")
    if not url.lower().startswith(("http://", "https://")):
        return ""
    if url.lower().endswith("/chat/completions"):
        return url
    return url + "/chat/completions"


def provider_view(name):
    p = PROVIDERS.get(name) or {}
    return {"name": name, "label": p.get("label") or name, "base": p.get("base") or "", "model": p.get("model") or ""}


class Handler(SimpleHTTPRequestHandler):
    server_version = "vql-bridge/2.0"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=ROOT, **kwargs)

    # 只打印方法与路径，不打印请求头
    def log_message(self, fmt, *args):
        sys.stdout.write("%s  %s\n" % (self.address_string(), fmt % args))

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Api-Key, X-Idempotency-Key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Cache-Control", "no-store")

    def list_directory(self, path):
        self.send_error(403, "Directory listing disabled")
        return None

    def _blocked(self, path):
        name = os.path.basename(urllib.parse.unquote(path.split("?")[0]))
        if name in BLOCKED_EXACT or name.startswith(".env"):
            return True
        return name.lower().endswith(BLOCKED_SUFFIX)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self._cors()
        self.end_headers()

    # ---------- GET ----------
    def do_GET(self):
        reload_config_if_changed()
        path = self.path.split("?")[0]
        query = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}

        if path == "/api/health":
            mode = pay_mode()
            _json(self, 200, {
                "ok": True,
                "bridge": "vql-bridge/2.0",
                "port": PORT,
                "provider": {
                    "configured": bool(DEFAULT_PROVIDER and (PROVIDERS.get(DEFAULT_PROVIDER) or {}).get("key")),
                    **provider_view(DEFAULT_PROVIDER),
                },
                "pay": {
                    "mode": mode,
                    "skus": len(SKUS),
                    "notifyUrl": bool(ALIPAY.get("notifyUrl")),
                    "qr": bool(qr_available()),
                },
            })
            return

        if path == "/api/config":
            _json(self, 200, {
                "ok": True,
                "default": DEFAULT_PROVIDER,
                "providers": [provider_view(n) for n in PROVIDERS],
                "pay": {"mode": pay_mode(), "skus": list(SKUS.values())},
            })
            return

        if path == "/api/pay/skus":
            _json(self, 200, {"ok": True, "mode": pay_mode(), "skus": list(SKUS.values())})
            return

        if path == "/api/pay/entitlement":
            owner = (query.get("ownerKey") or [""])[0].strip()
            if not owner:
                _json(self, 400, {"ok": False, "error": "需要 ownerKey"})
                return
            conn = db_connect()
            try:
                _json(self, 200, {"ok": True, "entitlement": entitlement(conn, owner)})
            finally:
                conn.close()
            return

        if path == "/api/pay/ledger":
            owner = (query.get("ownerKey") or [""])[0].strip()
            if not owner:
                _json(self, 400, {"ok": False, "error": "需要 ownerKey"})
                return
            conn = db_connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM consumptions WHERE owner_key = ? ORDER BY created_at DESC LIMIT 50",
                    (owner,)).fetchall()
                _json(self, 200, {
                    "ok": True,
                    "ledger": [{"jobId": r["job_id"], "times": r["times"], "reason": r["reason"],
                                "createdAt": r["created_at"]} for r in rows],
                    "entitlement": entitlement(conn, owner),
                })
            finally:
                conn.close()
            return

        match = re.match(r"^/api/pay/order/([^/]+)$", path)
        if match:
            self._query_order(urllib.parse.unquote(match.group(1)))
            return

        match = re.match(r"^/api/pay/qr/([^/]+)\.png$", path)
        if match:
            order_id = urllib.parse.unquote(match.group(1))
            conn = db_connect()
            try:
                row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
            finally:
                conn.close()
            if row is None or not row["qr_code"]:
                _json(self, 404, {"ok": False, "error": "订单不存在或还没出码"})
                return
            png = qr_png(row["qr_code"])
            if png is None:
                _json(self, 501, {"ok": False, "error": "本机没装 qrcode，装一下：pip install qrcode"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(png)))
            self._cors()
            self.end_headers()
            self.wfile.write(png)
            return

        if path.startswith("/api/"):
            _json(self, 404, {"ok": False, "error": "unknown route"})
            return

        if self._blocked(path):
            self.send_error(404, "Not Found")
            return
        super().do_GET()

    # ---------- POST ----------
    def do_POST(self):
        reload_config_if_changed()
        path = self.path.split("?")[0]
        raw = self._read_body()

        if path == "/api/generate":
            self._generate(raw)
            return
        if path == "/api/pay/create":
            self._pay_create(raw)
            return
        if path == "/api/pay/mock-paid":
            self._pay_mock_paid(raw)
            return
        if path == "/api/pay/consume":
            self._pay_consume(raw)
            return
        if path == "/api/pay/notify":
            self._pay_notify(raw)
            return
        _json(self, 404, {"ok": False, "error": "unknown route"})

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length > 0 else b""

    @staticmethod
    def _parse_json(raw):
        try:
            return json.loads(raw.decode("utf-8") or "{}"), None
        except ValueError:
            return None, "请求体不是合法 JSON"

    # ---------- 模型代理 ----------
    def _generate(self, raw):
        payload, err = self._parse_json(raw)
        if err:
            _json(self, 400, {"ok": False, "error": err})
            return

        name = str(payload.get("provider") or "").strip()
        if name and name not in PROVIDERS:
            _json(self, 400, {"ok": False, "error": "没有这个 provider：%s" % name})
            return
        provider = PROVIDERS.get(name) or {}
        endpoint = payload.get("endpoint") or ""

        key = (self.headers.get("X-Api-Key") or payload.get("key") or "").strip()
        used_server_key = False
        if not key and (provider or payload.get("useServerKey")):
            provider = provider or (PROVIDERS.get(DEFAULT_PROVIDER) or {})
            key = provider.get("key") or ""
            endpoint = endpoint or provider.get("base") or ""
            used_server_key = bool(key)

        url = _endpoint(endpoint)
        if not url:
            _json(self, 400, {"ok": False, "error": "endpoint 必须是 http(s) 地址"})
            return
        model = (payload.get("model") or provider.get("model") or "").strip()
        text = (payload.get("text") or "").strip()
        messages = payload.get("messages")
        if not messages:
            if not text:
                _json(self, 400, {"ok": False, "error": "没有要生成的文字"})
                return
            messages = [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": text},
            ]

        body = json.dumps({
            "model": model,
            "messages": messages,
            "temperature": float(payload.get("temperature", 0.3)),
            "stream": False,
        }).encode("utf-8")

        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", "vql-bridge/2.0")
        if key:
            req.add_header("Authorization", "Bearer " + key)

        try:
            with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            content = ""
            try:
                content = data["choices"][0]["message"]["content"] or ""
            except (KeyError, IndexError, TypeError):
                pass
            _json(self, 200, {
                "ok": True,
                "status": 200,
                "content": content,
                "model": data.get("model") or model,
                "usage": data.get("usage"),
                "serverKey": used_server_key,
                "provider": provider.get("label") or provider.get("name") or None,
            })
        except urllib.error.HTTPError as exc:
            snippet = exc.read().decode("utf-8", "replace")[:600]
            _json(self, exc.code if exc.code in (400, 401, 403, 404, 429) else 502,
                  {"ok": False, "status": exc.code, "error": "上游返回 %s：%s" % (exc.code, snippet)})
        except urllib.error.URLError as exc:
            _json(self, 502, {"ok": False, "error": "连不上上游：%s" % exc.reason})
        except Exception as exc:  # noqa: BLE001 —— 代理层兜底，错误回给页面
            _json(self, 500, {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)})

    # ---------- 支付宝：建单 ----------
    def _pay_create(self, raw):
        payload, err = self._parse_json(raw)
        if err:
            _json(self, 400, {"ok": False, "error": err})
            return

        sku_code = str(payload.get("sku") or "").strip()
        owner = str(payload.get("ownerKey") or "").strip()
        if not sku_code or not owner:
            _json(self, 400, {"ok": False, "error": "需要 sku 与 ownerKey", "mode": pay_mode()})
            return

        sku = SKUS.get(sku_code)
        if not sku:
            _json(self, 404, {"ok": False, "error": "商品不存在或已下架", "mode": pay_mode()})
            return

        mode = pay_mode()
        idem = (self.headers.get("X-Idempotency-Key") or "").strip() or \
            "order:%s:%s:%d" % (owner, sku_code, int(time.time()) // 60)

        conn = db_connect()
        try:
            existing = conn.execute("SELECT * FROM orders WHERE idempotency_key = ?", (idem,)).fetchone()
            if existing:
                _json(self, 200, {"ok": True, "order": order_view(existing), "mode": mode})
                return

            order_id = new_order_id()
            conn.execute(
                "INSERT INTO orders (id, owner_key, sku, title, amount_cents, times, status, provider,"
                " qr_code, idempotency_key, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (order_id, owner, sku_code, sku["title"], sku["amountCents"], sku["times"], "pending",
                 "mock" if mode == "mock" else "alipay", None, idem,
                 datetime.now(BEIJING).isoformat(timespec="seconds")))
            conn.commit()
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()

            if mode == "mock":
                conn.execute("UPDATE orders SET qr_code = ? WHERE id = ?", ("mock://vql/" + order_id, order_id))
                conn.commit()
                row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
                _json(self, 200, {"ok": True, "order": order_view(row), "mode": mode, "mock": True,
                                  "note": "模拟通道：不会真的扣款，点「模拟支付成功」走完状态机"})
                return

            try:
                result = alipay_call("alipay.trade.precreate", {
                    "out_trade_no": order_id,
                    "total_amount": cents_to_yuan(sku["amountCents"]),
                    "subject": "看山长图 · %s" % sku["title"],
                    "timeout_express": "30m",
                    "product_code": "FACE_TO_FACE_PAYMENT",
                }, {"notify_url": ALIPAY.get("notifyUrl") or ""})
            except AlipayError as exc:
                conn.execute("UPDATE orders SET status='cancelled' WHERE id=? AND status='pending'", (order_id,))
                conn.commit()
                _json(self, 502, {"ok": False, "error": str(exc), "mode": mode, "order": order_view(row)})
                return

            qr = result.get("qr_code")
            # 沙箱维护期间会"造"一个查不到的码，扫了只会提示已失效；先自查一次再交付。
            if qr and mode == "sandbox":
                try:
                    alipay_call("alipay.trade.query", {"out_trade_no": order_id})
                except AlipayError as exc:
                    if "TRADE_NOT_EXIST" in str(exc):
                        conn.execute("UPDATE orders SET status='cancelled' WHERE id=?", (order_id,))
                        conn.commit()
                        row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
                        _json(self, 502, {"ok": False, "mode": mode,
                                          "error": "沙箱当前不可用：建单返回了二维码，但网关查不到这笔交易（常见于周日 12:00 至周一 12:00 维护窗口）。稍后重试。",
                                          "order": order_view(row)})
                        return

            conn.execute("UPDATE orders SET qr_code = ?, provider_order_id = ? WHERE id = ?", (qr, order_id, order_id))
            conn.commit()
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
            _json(self, 200, {
                "ok": True,
                "order": order_view(row),
                "mode": mode,
                "qrCode": qr,
                "note": "沙盒环境，不产生真实扣款" if mode == "sandbox" else None,
            })
        finally:
            conn.close()

    # ---------- 支付宝：模拟支付 ----------
    def _pay_mock_paid(self, raw):
        if pay_mode() != "mock":
            _json(self, 403, {"ok": False, "error": "真实通道下不开放模拟支付", "mode": pay_mode()})
            return
        payload, err = self._parse_json(raw)
        if err:
            _json(self, 400, {"ok": False, "error": err})
            return
        order_id = str(payload.get("orderId") or "").strip()
        conn = db_connect()
        try:
            row = mark_paid(conn, order_id, "mock_" + order_id)
            if row is None:
                _json(self, 404, {"ok": False, "error": "订单不存在", "mode": "mock"})
                return
            _json(self, 200, {"ok": True, "order": order_view(row), "mode": "mock",
                              "entitlement": entitlement(conn, row["owner_key"])})
        finally:
            conn.close()

    # ---------- 扣次（生成成功后调用，按 jobId 幂等） ----------
    def _pay_consume(self, raw):
        payload, err = self._parse_json(raw)
        if err:
            _json(self, 400, {"ok": False, "error": err})
            return
        owner = str(payload.get("ownerKey") or "").strip()
        job_id = str(payload.get("jobId") or "").strip()
        if not owner or not job_id:
            _json(self, 400, {"ok": False, "error": "需要 ownerKey 与 jobId"})
            return
        try:
            times = max(1, min(10, int(payload.get("times") or 1)))
        except (TypeError, ValueError):
            _json(self, 400, {"ok": False, "error": "times 必须是整数"})
            return
        reason = str(payload.get("reason") or "api-generate")[:40]

        conn = db_connect()
        try:
            existing = conn.execute("SELECT * FROM consumptions WHERE job_id = ?", (job_id,)).fetchone()
            if existing:
                _json(self, 200, {
                    "ok": True,
                    "dedup": True,
                    "consumption": {"jobId": existing["job_id"], "times": existing["times"],
                                    "reason": existing["reason"], "createdAt": existing["created_at"]},
                    "entitlement": entitlement(conn, owner),
                })
                return

            ent = entitlement(conn, owner)
            if ent["times"] < times:
                _json(self, 402, {
                    "ok": False,
                    "code": "INSUFFICIENT_CREDITS",
                    "error": "本机只剩 %d 次，不够这一次" % ent["times"],
                    "entitlement": ent,
                })
                return

            created = datetime.now(BEIJING).isoformat(timespec="seconds")
            conn.execute("INSERT INTO consumptions (job_id, owner_key, times, reason, created_at)"
                         " VALUES (?,?,?,?,?)", (job_id, owner, times, reason, created))
            conn.commit()
            _json(self, 200, {
                "ok": True,
                "dedup": False,
                "consumption": {"jobId": job_id, "times": times, "reason": reason, "createdAt": created},
                "entitlement": entitlement(conn, owner),
            })
        finally:
            conn.close()

    # ---------- 支付宝：查单（回调丢失时补偿） ----------
    def _query_order(self, order_id):
        conn = db_connect()
        try:
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
            if row is None:
                _json(self, 404, {"ok": False, "error": "订单不存在", "mode": pay_mode()})
                return

            mode = pay_mode()
            if row["status"] == "pending" and mode != "mock":
                try:
                    result = alipay_call("alipay.trade.query", {"out_trade_no": order_id})
                    status = str(result.get("trade_status") or "")
                    paid = yuan_to_cents(result.get("total_amount"))
                    if status in ("TRADE_SUCCESS", "TRADE_FINISHED"):
                        if paid != row["amount_cents"]:
                            _json(self, 409, {"ok": False, "error": "查询金额与订单不一致",
                                              "mode": mode, "order": order_view(row)})
                            return
                        row = mark_paid(conn, order_id, order_id)
                        _json(self, 200, {"ok": True, "order": order_view(row), "mode": mode,
                                          "reconciled": True,
                                          "entitlement": entitlement(conn, row["owner_key"])})
                        return
                except AlipayError as exc:
                    # 查询失败不阻断前端轮询，保持 pending
                    _json(self, 200, {"ok": True, "order": order_view(row), "mode": mode,
                                      "queryError": str(exc)})
                    return

            _json(self, 200, {"ok": True, "order": order_view(row), "mode": mode,
                              "entitlement": entitlement(conn, row["owner_key"])})
        finally:
            conn.close()

    # ---------- 支付宝：异步通知 ----------
    def _pay_notify(self, raw):
        mode = pay_mode()
        if mode == "mock":
            _json(self, 403, {"ok": False, "error": "模拟通道不接收回调", "mode": mode})
            return

        params = {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode("utf-8", "replace"),
                                                            keep_blank_values=True).items()}
        if not rsa_verify(canonical_notify(params).encode("utf-8"), params.get("sign", ""),
                          str(ALIPAY.get("publicKey") or "")):
            _json(self, 401, {"ok": False, "error": "回调验签失败", "mode": mode})
            return
        if str(params.get("sign_type") or "RSA2").upper() != "RSA2":
            _json(self, 401, {"ok": False, "error": "只接受 RSA2", "mode": mode})
            return
        if params.get("app_id") and params["app_id"] != str(ALIPAY.get("appId") or ""):
            _json(self, 401, {"ok": False, "error": "回调 app_id 不是本应用", "mode": mode})
            return
        if params.get("trade_status") not in ("TRADE_SUCCESS", "TRADE_FINISHED"):
            _text(self, 200, "success")
            return

        out_trade_no = params.get("out_trade_no") or ""
        paid_cents = yuan_to_cents(params.get("total_amount"))
        if not out_trade_no or paid_cents is None:
            _json(self, 400, {"ok": False, "error": "回调缺少订单号或金额", "mode": mode})
            return

        conn = db_connect()
        try:
            event_id = params.get("notify_id") or "%s:%s" % (out_trade_no, params.get("trade_status"))
            if conn.execute("SELECT 1 FROM pay_events WHERE event_id = ?", (event_id,)).fetchone():
                _text(self, 200, "success")
                return
            conn.execute("INSERT OR IGNORE INTO pay_events (event_id, provider, payload, created_at) "
                         "VALUES (?,?,?,?)",
                         (event_id, "alipay", json.dumps(params, ensure_ascii=False),
                          datetime.now(BEIJING).isoformat(timespec="seconds")))
            conn.commit()

            row = conn.execute("SELECT * FROM orders WHERE id = ?", (out_trade_no,)).fetchone()
            if row is None:
                _json(self, 404, {"ok": False, "error": "回调的订单不存在", "mode": mode})
                return
            if int(row["amount_cents"]) != paid_cents:
                _json(self, 400, {"ok": False, "mode": mode,
                                  "error": "回调金额 %s 与订单 %d 分不一致" % (params.get("total_amount"),
                                                                          row["amount_cents"])})
                return
            if row["status"] == "paid":
                _text(self, 200, "success")
                return
            mark_paid(conn, out_trade_no, params.get("trade_no"))
            # 支付宝只认纯文本 success，返回 JSON 会被当成失败并反复重投
            _text(self, 200, "success")
        finally:
            conn.close()


def main():
    try:
        httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError as exc:
        print("端口 %s 起不来：%s" % (PORT, exc))
        print("如果 8123 上已经有一个 python -m http.server 在跑，先关掉它，再执行 python bridge.py。")
        print("或者换一个端口：set PORT=8124 && python bridge.py")
        raise SystemExit(1)

    mode = pay_mode()
    provider = provider_view(DEFAULT_PROVIDER) if DEFAULT_PROVIDER else {}
    print("台词长图 · 本地桥接 v2 已启动")
    print("  页面  http://%s:%s/index.html" % (HOST, PORT))
    print("  健康  http://%s:%s/api/health" % (HOST, PORT))
    print("  代理  POST http://%s:%s/api/generate" % (HOST, PORT))
    print("  模型  %s（%s）" % (provider.get("label") or "未配置",
                               provider.get("model") or "local.config.json 缺 providers"))
    print("  支付  %s · %d 个档位 · %s" % (mode, len(SKUS),
                                          "模拟通道（不扣款）" if mode == "mock" else alipay_gateway()))
    print("按 Ctrl+C 结束。")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
        httpd.server_close()


if __name__ == "__main__":
    main()
