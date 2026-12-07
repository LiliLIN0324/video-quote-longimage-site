#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pay_setup.py —— 支付宝沙箱/正式：填凭据、自检、单笔冒烟

四条命令：
    python pay_setup.py check      看现在是什么通道、凭据齐不齐、桥接通不通
    python pay_setup.py setup      交互填入 APPID / 应用私钥 / 支付宝公钥，校验后写盘
    python pay_setup.py smoke      用沙箱买家扫一单，轮询查单直到 paid
    python pay_setup.py selftest   用临时密钥对把回调验签链路重跑一遍（不需要真凭据）

凭据只写进 local.config.json（本机、不进前端、静态服务挡掉了）。脚本不回显私钥。
"""

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = os.path.dirname(os.path.abspath(__file__))
CFG = os.environ.get("VQL_CONFIG") or os.path.join(ROOT, "local.config.json")
PORT = os.environ.get("PORT", "8123")
BASE = "http://127.0.0.1:%s" % PORT

SANDBOX_GW = "https://openapi-sandbox.dl.alipaydev.com/gateway.do"
LIVE_GW = "https://openapi.alipay.com/gateway.do"

OK = "[ok]"
NO = "[--]"
WARN = "[!!]"


# ---------------------------------------------------------------- 小工具

def load_cfg():
    if not os.path.exists(CFG):
        return {}
    with open(CFG, "r", encoding="utf-8") as fh:
        return json.load(fh)


def mask(value, keep=4):
    value = str(value or "")
    if not value:
        return "—"
    if len(value) <= keep * 2:
        return value[:2] + "***"
    return value[:keep] + "…" + value[-2:]


def http_json(method, path, payload=None, timeout=25):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8", "replace"))
        except ValueError:
            return exc.code, {"ok": False, "error": "HTTP %s" % exc.code}
    except urllib.error.URLError as exc:
        return 0, {"ok": False, "error": "连不上桥接：%s" % exc.reason}


def read_block(prompt):
    """允许一次粘贴多行 PEM；也接受文件路径。"""
    first = input(prompt).strip()
    if not first:
        return ""
    if os.path.exists(first):
        with open(first, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    if "BEGIN" in first and "END" not in first:
        lines = [first]
        while True:
            line = input().strip()
            if not line:
                continue
            lines.append(line)
            if "END" in line:
                break
        return "\n".join(lines)
    return first


def pem_of(value, label):
    """把裸 base64 或带壳 PEM 统一成 PEM。"""
    text = (value or "").strip()
    if "BEGIN" in text:
        return text
    body = re.sub(r"\s+", "", text)
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return "-----BEGIN %s-----\n%s\n-----END %s-----" % (label, "\n".join(lines), label)


def print_qr(text):
    try:
        import qrcode
    except ImportError:
        print("  （未装 qrcode，终端出不了码；装一下：pip install qrcode）")
        print("  付款串：%s" % text)
        return
    qr = qrcode.QRCode(border=1, box_size=1)
    qr.add_data(text)
    qr.make(fit=True)
    try:
        qr.print_ascii(invert=True)
    except Exception:
        print("  付款串：%s" % text)


# ---------------------------------------------------------------- pubkey

def _der_len(n):
    if n < 0x80:
        return bytes([n])
    body = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(body)]) + body


def _der_tlv(tag, body):
    return bytes([tag]) + _der_len(len(body)) + body


def _der_int(value):
    body = value.to_bytes((value.bit_length() + 7) // 8, "big")
    if body[0] & 0x80:
        body = b"\x00" + body
    return _der_tlv(0x02, body)


def cmd_ping(args):
    """只验签不建单：查一个不存在的订单，网关能进到业务层就说明签名对了。"""
    import bridge

    if not (bridge.ALIPAY.get("appId") and bridge.ALIPAY.get("privateKey")):
        print("%s 三件套不齐，先跑 setup" % NO)
        return 2
    print("网关  %s" % bridge.alipay_gateway())
    try:
        bridge.alipay_call("alipay.trade.query", {"out_trade_no": "VQLPING0001"})
        print("%s 签名通过（网关直接返回了业务结果）" % OK)
        return 0
    except Exception as exc:
        msg = str(exc)
        if msg.startswith("ACQ.") or "TRADE_NOT_EXIST" in msg:
            print("%s 签名通过（返回 ACQ.TRADE_NOT_EXIST 属正常）" % OK)
            return 0
        print("%s %s" % (NO, msg))
        if "invalid-signature" in msg:
            print("   密钥不匹配：跑 python pay_setup.py pubkey 导出应用公钥，"
                  "上传到该 APPID 的「接口加签方式 → 公钥模式」")
        return 1


def cmd_pubkey(args):
    """从配置里的应用私钥推出「应用公钥」，拿去上传到开放平台。"""
    import base64
    import bridge

    cfg = load_cfg()
    alipay = cfg.get("alipay") or {}
    if not alipay.get("privateKey"):
        print("%s 还没配置私钥，先跑 setup" % NO)
        return 2

    n, _ = bridge.parse_private_key(pem_of(alipay["privateKey"], "PRIVATE KEY"))
    e = 65537
    rsa_pub = _der_tlv(0x30, _der_int(n) + _der_int(e))
    alg = _der_tlv(0x30, bytes.fromhex("06092a864886f70d010101") + b"\x05\x00")
    spki = _der_tlv(0x30, alg + _der_tlv(0x03, b"\x00" + rsa_pub))
    b64 = base64.b64encode(spki).decode()

    print("APPID   %s" % alipay.get("appId"))
    print("应用公钥（一行，贴到开放平台「接口加签方式 → 公钥模式」）：\n")
    print(b64)
    print()
    print("PEM 形式（有些工具只收这种）：\n")
    print("-----BEGIN PUBLIC KEY-----")
    for i in range(0, len(b64), 64):
        print(b64[i:i + 64])
    print("-----END PUBLIC KEY-----")
    print()
    print("这一步必须和当前 privateKey 成对：上传后保存，再跑 smoke。")
    return 0


# ---------------------------------------------------------------- check

def cmd_check(args):
    import bridge

    bridge.reload_config_if_changed()
    cfg = load_cfg()
    alipay = cfg.get("alipay") or {}
    mode = bridge.pay_mode() if cfg else "mock"
    gateway = alipay.get("gateway") or (SANDBOX_GW if str(alipay.get("sandbox", "")).lower() in ("1", "true", "yes") else LIVE_GW)

    print("配置   %s" % CFG)
    print("模式   %s%s" % (mode, "（不会真实扣款）" if mode == "mock" else "（会走真网关）"))
    print("网关   %s" % gateway)
    print("APPID  %s" % (alipay.get("appId") or "未配置"))
    print("私钥   %s" % ("已配置 " + mask(str(alipay.get("privateKey")), 6) if alipay.get("privateKey") else "未配置"))
    print("公钥   %s" % ("已配置 " + mask(str(alipay.get("publicKey")), 6) if alipay.get("publicKey") else "未配置"))
    print("回调   %s" % (alipay.get("notifyUrl") or "未配置（本机靠查单补偿，够联调用）"))

    if alipay.get("privateKey"):
        try:
            n, _ = bridge.parse_private_key(pem_of(alipay["privateKey"], "PRIVATE KEY"))
            print("私钥位 %d 位，签名自检 %s" % (n.bit_length(), "通过" if _self_sign_ok(alipay["privateKey"], n) else "失败"))
        except Exception as exc:
            print("%s 私钥读不了：%s" % (WARN, exc))
    if alipay.get("publicKey"):
        try:
            n, e = bridge.parse_public_key(pem_of(alipay["publicKey"], "PUBLIC KEY"))
            print("公钥位 %d 位，e=%d" % (n.bit_length(), e))
        except Exception as exc:
            print("%s 支付宝公钥读不了：%s" % (WARN, exc))

    status, _ = http_json("GET", "/api/health", timeout=4)
    print("桥接   %s" % ("http://127.0.0.1:%s 在线" % PORT if status == 200 else "没在跑（先 python bridge.py）"))

    skus = (cfg.get("pay") or {}).get("skus") or []
    if skus:
        print("档位   " + " / ".join("%s ¥%.2f" % (s.get("code"), (s.get("amountCents") or 0) / 100) for s in skus))
    print()
    if mode == "mock":
        print("下一步：python pay_setup.py setup，把三件套填进来。")
    else:
        print("下一步：python pay_setup.py smoke —— 终端出码，用沙箱买家扫。")
    return 0


def _self_sign_ok(pem_text, n):
    import bridge
    pem = pem_of(pem_text, "PRIVATE KEY")
    msg = b"sandbox-selfcheck"
    sig = bridge.rsa_sign(msg, pem)
    size = (n.bit_length() + 7) // 8
    raw = bridge._b64d(sig)
    decoded = pow(bridge._as_int(raw), 65537, n).to_bytes(size, "big")
    return decoded == bridge._emsa_pkcs1_v15(msg, size)


# ---------------------------------------------------------------- setup

def cmd_setup(args):
    import bridge

    cfg = load_cfg()
    alipay = dict(cfg.get("alipay") or {})

    app_id = (args.app_id or "").strip()
    if not app_id:
        app_id = input("APPID（沙箱应用里的 9021…）：").strip()
    if not re.fullmatch(r"\d{10,24}", app_id):
        print("%s APPID 应该是一串数字，你给的是 %r" % (NO, app_id))
        return 2

    if args.private_key_file:
        with open(args.private_key_file, "r", encoding="utf-8", errors="replace") as fh:
            priv_raw = fh.read()
    else:
        print("应用私钥：粘贴整段（含 BEGIN/END），或直接输 .txt 路径。")
        priv_raw = read_block("  私钥：")
    if not priv_raw.strip():
        print("%s 没有私钥，退出，什么也没改。" % NO)
        return 2
    priv_pem = pem_of(priv_raw, "PRIVATE KEY")
    try:
        n, _ = bridge.parse_private_key(priv_pem)
    except Exception as exc:
        print("%s 私钥读不了（%s）。支付宝工具导出的 RSA2 私钥是 PKCS#8，以 BEGIN PRIVATE KEY 开头。" % (NO, exc))
        return 2
    if not _self_sign_ok(priv_pem, n):
        print("%s 私钥能解析但签名自检没过，别填。" % NO)
        return 2
    print("%s 私钥：%d 位，签名自检通过" % (OK, n.bit_length()))

    if args.alipay_public_key_file:
        with open(args.alipay_public_key_file, "r", encoding="utf-8", errors="replace") as fh:
            pub_raw = fh.read()
    else:
        print("支付宝公钥：在开放平台「应用公钥」上传后由平台生成，复制那串（不是你自己生成的应用公钥）。")
        pub_raw = read_block("  支付宝公钥：")
    if not pub_raw.strip():
        print("%s 没有支付宝公钥，退出，什么也没改。" % NO)
        return 2
    pub_pem = pem_of(pub_raw, "PUBLIC KEY")
    try:
        pub_n, pub_e = bridge.parse_public_key(pub_pem)
    except Exception as exc:
        print("%s 支付宝公钥读不了（%s）。" % (NO, exc))
        return 2
    print("%s 支付宝公钥：%d 位，e=%d" % (OK, pub_n.bit_length(), pub_e))

    notify = (args.notify_url or "").strip()
    if not notify and not args.yes:
        notify = input("异步通知地址（可空，本机联调靠查单补偿）：").strip()

    alipay.update({
        "appId": app_id,
        "privateKey": priv_pem,
        "publicKey": pub_pem,
        "notifyUrl": notify,
        "sandbox": "0" if args.live else "1",
        "mock": "0",
    })
    cfg["alipay"] = alipay

    if os.path.exists(CFG):
        shutil.copyfile(CFG, CFG + ".bak")
        print("%s 旧的配置备份到 %s.bak" % (OK, os.path.basename(CFG)))
    with open(CFG, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
        fh.write("\n")

    print("%s 已写入 %s" % (OK, CFG))
    print("   通道：%s    APPID：%s" % ("正式 live" if args.live else "沙箱 sandbox", app_id))
    print("   bridge.py 会自己热加载这份配置，不用重启；没在跑就先 python bridge.py。")
    print("   下一步：python pay_setup.py check，再 python pay_setup.py smoke")
    return 0


# ---------------------------------------------------------------- smoke

def cmd_smoke(args):
    status, health = http_json("GET", "/api/health", timeout=5)
    if status != 200:
        print("%s 桥接没在跑。先在另一个窗口执行 python bridge.py" % NO)
        return 2
    mode = (health.get("pay") or {}).get("mode")
    print("通道：%s" % mode)

    order_id = args.order
    if not order_id:
        if mode == "mock":
            print("%s 现在还是 mock：local.config.json 里三件套没齐，或 mock=1。" % WARN)
            print("   先跑 python pay_setup.py setup。")
            return 2
        sku = args.sku
        status, created = http_json("POST", "/api/pay/create", {"sku": sku, "ownerKey": "sandbox_smoke"})
        if status != 200 or not created.get("ok"):
            print("%s 建单失败：%s" % (NO, created.get("error")))
            if created.get("order"):
                print("   订单 %s 状态 %s" % (created["order"].get("id"), created["order"].get("status")))
            return 1
        order = created["order"]
        order_id = order["id"]
        print()
        print("订单   %s" % order_id)
        print("金额   ¥%.2f   %s 次" % (order["amountCents"] / 100, order["times"]))
        print("说明   %s" % (created.get("note") or "沙箱/正式通道"))
        qr = created.get("qrCode") or order.get("qrCode")
        if qr:
            print("\n用支付宝扫这个码（沙箱买家账号）：\n")
            print_qr(qr)
            print("付款串：%s\n" % qr)
        else:
            print("%s 网关没回码，看 bridge.py 的窗口输出。" % NO)
            return 1

    print("轮询查单中（%d 秒超时，Ctrl+C 可停；重跑 --order %s 继续）…" % (args.timeout, order_id))
    deadline = time.time() + args.timeout
    last = None
    while time.time() < deadline:
        status, data = http_json("GET", "/api/pay/order/" + order_id, timeout=20)
        if status != 200 or not data.get("ok"):
            print("  查单失败：%s（继续）" % data.get("error"))
        else:
            order = data["order"]
            state = "%s %s" % (order["status"], "· 补单" if data.get("reconciled") else "")
            if state != last:
                print("  [%s] %s" % (datetime.now().strftime("%H:%M:%S"), state.strip()))
                last = state
            if data.get("queryError"):
                print("  网关查单报：%s" % data["queryError"])
            if order["status"] == "paid":
                ent = data.get("entitlement") or {}
                print()
                print("%s 收款成功 · %s · ¥%.2f" % (OK, order_id, order["amountCents"] / 100))
                print("   已付 %s 次 / 已扣 %s 次 / 剩余 %s 次" % (ent.get("purchased"), ent.get("consumed"), ent.get("times")))
                status, ledger = http_json("GET", "/api/pay/ledger?ownerKey=sandbox_smoke")
                if ledger.get("ok") and ledger.get("ledger"):
                    print("   流水：%s" % ledger["ledger"][:3])
                return 0
        time.sleep(args.interval)
    print("%s 超时仍未 paid。可能还没扫，或沙箱买家账号余额/状态有问题。" % WARN)
    print("   继续：python pay_setup.py smoke --order %s" % order_id)
    return 1


# ---------------------------------------------------------------- selftest

def cmd_selftest(args):
    """临时密钥对 + 临时库 + 临时端口，验证建单/回调/幂等/热加载，全程不碰真凭据。"""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    scratch = os.path.join(ROOT, ".box-agent-scratch")
    os.makedirs(scratch, exist_ok=True)
    cfg_path = os.path.join(scratch, "selftest.config.json")
    db_path = os.path.join(scratch, "selftest.db")
    port = 8311
    for path in (db_path,):
        if os.path.exists(path):
            os.remove(path)

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()
    pub = key.public_key().public_bytes(serialization.Encoding.PEM,
                                        serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    cfg = {
        "default": "selftest",
        "providers": {},
        "pay": {"skus": [{"code": "export_1", "title": "单次导出", "note": "", "times": 1, "amountCents": 190}]},
        "alipay": {"appId": "9021000000000000", "privateKey": priv, "publicKey": pub,
                   "notifyUrl": "http://127.0.0.1:%d/api/pay/notify" % port, "sandbox": "1"},
    }
    with open(cfg_path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False)

    base = "http://127.0.0.1:%d" % port

    def call(method, path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(body)
            except ValueError:
                return exc.code, {"raw": body}

    env = dict(os.environ, PORT=str(port), VQL_CONFIG=cfg_path, VQL_DB=db_path)
    proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "bridge.py")], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    checks = []

    def record(name, ok, detail=""):
        checks.append(ok)
        print("%s %-28s %s" % (OK if ok else NO, name, detail))

    try:
        for _ in range(60):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.4).close()
                break
            except OSError:
                time.sleep(0.2)
        status, health = call("GET", "/api/health")
        record("临时通道启动", status == 200 and health["pay"]["mode"] == "sandbox",
               "mode=%s" % (health.get("pay", {}).get("mode") if status == 200 else status))

        call("GET", "/api/pay/entitlement?ownerKey=warm")
        import sqlite3
        conn = sqlite3.connect(db_path)
        conn.execute("INSERT INTO orders (id, owner_key, sku, title, amount_cents, times, status, provider,"
                     " qr_code, idempotency_key, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     ("VQLSELFTEST1", "anon_self", "export_1", "单次导出", 190, 1, "pending", "alipay",
                      None, "self-1", datetime.now().isoformat(timespec="seconds")))
        conn.commit()
        conn.close()

        def sign(params):
            body = "&".join("%s=%s" % (k, v) for k, v in sorted(params.items())
                            if k not in ("sign", "sign_type") and v not in (None, ""))
            params["sign"] = __import__("base64").b64encode(
                key.sign(body.encode(), padding.PKCS1v15(), hashes.SHA256())).decode()
            return params

        def notify(params):
            data = urllib.parse.urlencode(params).encode()
            req = urllib.request.Request(base + "/api/pay/notify", data=data, method="POST")
            req.add_header("Content-Type", "application/x-www-form-urlencoded;charset=utf-8")
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return resp.status, resp.read().decode()
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read().decode("utf-8", "replace")

        base_params = {"app_id": "9021000000000000", "out_trade_no": "VQLSELFTEST1", "total_amount": "1.90",
                       "trade_status": "TRADE_SUCCESS", "trade_no": "2026SELFTEST", "notify_id": "self-n1",
                       "sign_type": "RSA2", "charset": "utf-8"}
        status, body = notify(sign(dict(base_params)))
        record("回调验签 + 改单", status == 200 and body.strip() == "success", "%s %r" % (status, body[:20]))

        status, body = notify(sign(dict(base_params, notify_id="self-n2")))
        record("回调重投幂等", status == 200 and body.strip() == "success", "%s" % status)

        status, body = notify({"app_id": "9021000000000000", "out_trade_no": "VQLSELFTEST1",
                               "total_amount": "1.90", "trade_status": "TRADE_SUCCESS",
                               "sign_type": "RSA2", "sign": "A" * 344})
        record("坏签名被拒", status == 401, "%s" % status)

        bad = dict(base_params); bad["notify_id"] = "self-n3"; bad["total_amount"] = "0.01"
        status, body = notify(sign(bad))
        record("金额不符被拒", status == 400, "%s" % status)

        status, data = call("GET", "/api/pay/order/VQLSELFTEST1")
        record("订单已 paid", status == 200 and data["order"]["status"] == "paid",
               data.get("entitlement", {}).get("times") if status == 200 else status)

        # 热加载：把配置改成 mock，健康检查应立刻变
        cfg2 = dict(cfg)
        cfg2["alipay"] = dict(cfg["alipay"], mock="1")
        time.sleep(0.05)
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg2, fh, ensure_ascii=False)
        status, health2 = call("GET", "/api/health")
        record("改配置热加载", status == 200 and health2["pay"]["mode"] == "mock",
               "mode=%s" % (health2.get("pay", {}).get("mode") if status == 200 else status))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()

    print()
    print("%d/%d 项通过" % (sum(1 for c in checks if c), len(checks)))
    return 0 if all(checks) else 1


# ---------------------------------------------------------------- 入口

def main():
    parser = argparse.ArgumentParser(description="支付宝沙箱/正式的配置与冒烟工具")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("check", help="看当前通道与凭据状态")

    p = sub.add_parser("setup", help="写入 APPID / 应用私钥 / 支付宝公钥")
    p.add_argument("--app-id")
    p.add_argument("--private-key-file")
    p.add_argument("--alipay-public-key-file")
    p.add_argument("--notify-url")
    p.add_argument("--live", action="store_true", help="走正式网关（默认沙箱）")
    p.add_argument("--yes", action="store_true", help="不再追问可选字段")

    p = sub.add_parser("smoke", help="建一单并轮询到 paid")
    p.add_argument("--sku", default="export_1")
    p.add_argument("--order", help="接着查已有订单")
    p.add_argument("--timeout", type=int, default=300)
    p.add_argument("--interval", type=int, default=3)

    sub.add_parser("selftest", help="用临时密钥对重跑回调验签链路")

    sub.add_parser("pubkey", help="从当前私钥导出应用公钥（上传到开放平台用）")
    sub.add_parser("ping", help="只验签不建单：查一个不存在的订单")
    args = parser.parse_args()
    if not args.cmd:
        parser.print_help()
        return 0
    return {"check": cmd_check, "setup": cmd_setup, "smoke": cmd_smoke,
            "selftest": cmd_selftest, "pubkey": cmd_pubkey,
            "ping": cmd_ping}[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())