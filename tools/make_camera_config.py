#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
由全校 classrooms.json 生成 camera_hub.py 的配置 data/cameras.json。

支持双账号组隔离：
  - upgrade：36 间 2025 改造教室（CAM_USER / CAM_PWD）
  - exam_bc：240+ 间 BC 区/千佛山考场摄像头（EXAM_CAM_USER / EXAM_CAM_PWD），
    若暂未配置密码则标记 authConfigured=false，防止中枢/采集脚本用错误密码反复登录锁死设备。

用法:
    python3 tools/make_camera_config.py
    python3 tools/make_camera_config.py --user admin --password '******' --exam-user admin --exam-password '******'
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

from _secrets import secret  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", default="")
    ap.add_argument("--password", default="")
    ap.add_argument("--exam-user", default="")
    ap.add_argument("--exam-password", default="")
    ap.add_argument("--subtype", type=int, default=1, help="0=主码流 1=子码流（预览建议 1）")
    ap.add_argument("--fps", type=int, default=8)
    ap.add_argument("--height", type=int, default=480)
    ap.add_argument("--quality", type=int, default=6, help="ffmpeg -q:v，2~10，越小越清晰")
    ap.add_argument("--path", default="/cam/realmonitor?channel=1&subtype={subtype}",
                    help="大华默认；海康用 /Streaming/Channels/101")
    ap.add_argument("--out", default=os.path.join(ROOT, "data", "cameras.json"))
    ap.add_argument("--only", default="", help="只导出指定教室，逗号分隔")
    ap.add_argument("--include-unconfigured", action="store_true",
                    help="保留未配密码的占位摄像头（默认仅导出凭据完整的摄像头）")
    args = ap.parse_args()

    up_user = args.user or secret("CAM_USER", "")
    up_pwd = args.password or secret("CAM_PWD", "")
    ex_user = args.exam_user or secret("EXAM_CAM_USER", "") or up_user
    ex_pwd = args.exam_password or secret("EXAM_CAM_PWD", "")

    with open(os.path.join(ROOT, "data", "classrooms.json"), encoding="utf-8") as f:
        rooms = json.load(f)["rooms"]

    if args.only:
        want = {x.strip() for x in args.only.split(",") if x.strip()}
        rooms = [r for r in rooms if r["name"] in want or r["id"] in want]

    cams = []
    seen_ips = set()

    def add_cam(cid, r, position, ip, auth_group, user, pwd, role_hint=""):
        if not ip:
            return
        configured = bool(user and pwd)
        if not configured and not args.include_unconfigured:
            return
        entry = {
            "id": cid,
            "name": r["name"],
            "position": position,
            "ip": ip,
            "building": r.get("building") or "",
            "campus": r.get("campus") or "",
            "authGroup": auth_group,
            "authConfigured": configured,
        }
        if role_hint:
            entry["roleHint"] = role_hint
        if auth_group != "upgrade":
            entry["username"] = user
            entry["password"] = pwd
        cams.append(entry)
        seen_ips.add(ip)

    for r in rooms:
        grp = r.get("authGroup") or "upgrade"
        is_up = (grp == "upgrade")
        u = up_user if is_up else ex_user
        p = up_pwd if is_up else ex_pwd

        fip = r.get("frontIp") or ""
        bip = r.get("backIp") or ""
        if fip:
            add_cam(r["name"], r, "前", fip, grp, u, p, "dome" if not is_up else "upgrade_front")
        if bip:
            add_cam("%s·后" % r["name"], r, "后", bip, grp, u, p, "ptz" if (not is_up or bip.startswith("10.20.4.")) else "upgrade_back")
        extra_i = 0
        for dip in (r.get("domeIps") or []):
            if dip in (fip, bip) or dip in seen_ips:
                continue
            extra_i += 1
            add_cam("%s·辅%d" % (r["name"], extra_i), r, "辅", dip, "exam_bc", ex_user, ex_pwd, "dome")

    cfg = {
        "username": up_user,
        "password": up_pwd,
        "subtype": args.subtype,
        "port": 554,
        "path": args.path,
        "fps": args.fps,
        "height": args.height,
        "quality": args.quality,
        "cameras": cams,
    }
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)

    ready_n = sum(1 for c in cams if c.get("authConfigured"))
    print("已生成 %s：%d 路摄像头（%d 间教室；其中已配凭据可拉流 %d 路，待配考场密码 %d 路）" % (
        args.out, len(cams), len(rooms), ready_n, len(cams) - ready_n))


if __name__ == "__main__":
    main()
