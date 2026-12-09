#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
批量探测教室摄像头：验证账号密码、RTSP 通道是否可用，并给出可用地址。
纯标准库实现（RTSP DESCRIBE + Digest 认证 + 可选纯 TCP 554 连通性检测）。

用法:
    python3 tools/probe_cameras.py --from-cameras --tcp-only
    python3 tools/probe_cameras.py --from-cameras --group upgrade
    python3 tools/probe_cameras.py --user admin --password '******' --group exam_bc
"""
import argparse
import base64
import hashlib
import json
import os
import re
import socket
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def md5(s):
    return hashlib.md5(s.encode()).hexdigest()


def parse_auth(header):
    out = {}
    for k, v in re.findall(r'(\w+)="?([^",]+)"?', header):
        out[k.lower()] = v
    return out


def digest_header(user, pwd, method, uri, challenge):
    realm = challenge.get("realm", "")
    nonce = challenge.get("nonce", "")
    qop = challenge.get("qop")
    opaque = challenge.get("opaque")
    ha1 = md5(f"{user}:{realm}:{pwd}")
    ha2 = md5(f"{method}:{uri}")
    if qop:
        nc, cnonce = "00000001", md5(str(os.urandom(8)))
        resp = md5(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop.split(',')[0]}:{ha2}")
        return (f'Digest username="{user}", realm="{realm}", nonce="{nonce}", uri="{uri}", '
                f'qop={qop.split(",")[0]}, nc={nc}, cnonce="{cnonce}", response="{resp}"'
                + (f', opaque="{opaque}"' if opaque else ""))
    resp = md5(f"{ha1}:{nonce}:{ha2}")
    return (f'Digest username="{user}", realm="{realm}", nonce="{nonce}", uri="{uri}", '
            f'response="{resp}"' + (f', opaque="{opaque}"' if opaque else ""))


def tcp_check(ip, port=554, timeout=2):
    try:
        s = socket.create_connection((ip, port), timeout=timeout)
        s.close()
        return {"ip": ip, "ok": True, "tcpOnly": True}
    except Exception as e:
        return {"ip": ip, "ok": False, "reason": "TCP 554 不通: %s" % e}


def describe(ip, user, pwd, path, port=554, timeout=5):
    url = f"rtsp://{ip}:{port}{path}"
    try:
        s = socket.create_connection((ip, port), timeout=timeout)
    except Exception as e:  # noqa: BLE001
        return {"ip": ip, "ok": False, "reason": f"连接失败: {e}"}

    def send(auth=None, cseq=1):
        hdr = f"DESCRIBE {url} RTSP/1.0\r\nCSeq: {cseq}\r\nUser-Agent: probe\r\nAccept: application/sdp\r\n"
        if auth:
            hdr += f"Authorization: {auth}\r\n"
        s.sendall((hdr + "\r\n").encode())
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
        return data.decode("utf-8", "replace")

    try:
        resp = send()
        if "401" in resp.split("\r\n")[0]:
            m = re.search(r"WWW-Authenticate:\s*(.+)", resp, re.I)
            if not m:
                return {"ip": ip, "ok": False, "reason": "401 无认证头"}
            chal = parse_auth(m.group(1))
            if not m.group(1).lower().startswith("digest"):
                token = base64.b64encode(f"{user}:{pwd}".encode()).decode()
                auth = f"Basic {token}"
            else:
                auth = digest_header(user, pwd, "DESCRIBE", url, chal)
            resp2 = send(auth, 2)
            first = resp2.split("\r\n")[0]
            if " 200 " in first:
                return {"ip": ip, "ok": True, "url": f"rtsp://{user}:{pwd}@{ip}:{port}{path}",
                        "realm": chal.get("realm", "")}
            if " 401 " in first:
                return {"ip": ip, "ok": False, "reason": "密码错误"}
            return {"ip": ip, "ok": False, "reason": first.strip()}
        first = resp.split("\r\n")[0]
        if " 200 " in first:
            return {"ip": ip, "ok": True, "url": f"rtsp://{ip}:{port}{path}", "note": "无需认证"}
        return {"ip": ip, "ok": False, "reason": first.strip()}
    except Exception as e:  # noqa: BLE001
        return {"ip": ip, "ok": False, "reason": str(e)}
    finally:
        s.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", default="")
    ap.add_argument("--password", default="")
    ap.add_argument("--from-cameras", action="store_true", help="直接读取 data/cameras.json 含各自凭据")
    ap.add_argument("--group", default="all", choices=("all", "upgrade", "exam_bc"))
    ap.add_argument("--tcp-only", action="store_true", help="仅检测 554 端口连通，不发鉴权")
    ap.add_argument("--path", default="/cam/realmonitor?channel=1&subtype=1")
    ap.add_argument("--limit", type=int, default=0, help="只测前 N 个，0=全部")
    ap.add_argument("--workers", type=int, default=24)
    ap.add_argument("--out", default=os.path.join(ROOT, "data", "probe-result.json"))
    args = ap.parse_args()

    targets = []
    cam_path = os.path.join(ROOT, "data", "cameras.json")
    if args.from_cameras or not args.password:
        with open(cam_path, encoding="utf-8") as f:
            cfg = json.load(f)
        def_u = args.user or cfg.get("username") or ""
        def_p = args.password or cfg.get("password") or ""
        for c in cfg.get("cameras") or []:
            grp = c.get("authGroup") or "upgrade"
            if args.group != "all" and grp != args.group:
                continue
            u = args.user or (c.get("username") if "username" in c else def_u)
            p = args.password or (c.get("password") if "password" in c else def_p)
            auth_ok = bool(args.password) or bool(c.get("authConfigured", True))
            if not args.tcp_only and not (auth_ok and u and p):
                continue
            targets.append((c.get("id") or c.get("name"), c.get("ip"), u, p, grp))
    else:
        with open(os.path.join(ROOT, "data", "classrooms.json"), encoding="utf-8") as f:
            rooms = json.load(f)["rooms"]
        for r in rooms:
            grp = r.get("authGroup") or "upgrade"
            if args.group != "all" and grp != args.group:
                continue
            if r.get("frontIp"):
                targets.append((r["name"] + "·前", r["frontIp"], args.user, args.password, grp))
            if r.get("backIp"):
                targets.append((r["name"] + "·后", r["backIp"], args.user, args.password, grp))

    if args.limit:
        targets = targets[: args.limit]

    print(f"探测 {len(targets)} 路摄像头 (mode={'tcp-554' if args.tcp_only else 'rtsp-describe'}) ...")
    results = []

    def work(t):
        name, ip, u, p, grp = t
        r = tcp_check(ip) if args.tcp_only else describe(ip, u, p, args.path)
        r["name"] = name
        r["authGroup"] = grp
        return r

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        for i, r in enumerate(ex.map(work, targets), 1):
            results.append(r)
            if i <= 30 or not r["ok"] or i % 50 == 0 or i == len(targets):
                flag = "✓" if r["ok"] else "✗"
                print(f"  [{i:3}/{len(targets)}] {flag} {r['name']:<18} {r['ip']:<15} "
                      f"{'成功' if r['ok'] else r.get('reason', '')}")

    ok = [r for r in results if r["ok"]]
    print(f"\n可用 {len(ok)} / {len(targets)} 路")
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump({"ok": len(ok), "total": len(targets), "results": results}, f,
                  ensure_ascii=False, indent=2)
    print(f"结果已写入 {args.out}")


if __name__ == "__main__":
    main()
