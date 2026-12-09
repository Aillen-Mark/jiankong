#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把「课堂出勤 v2」的 5 个静态文件部署到生产服务器（不重启任何服务）。

和 deploy_attendance_v2.ps1 做同一件事，区别是走 paramiko：只建一条连接，
不需要交互输密码 —— 密码取自环境变量 SDNU_PWD（沿用 _transfer/pipeline.py 的约定，
不落盘、不写日志）。

用法：
    SDNU_PWD='********' python deploy/deploy_attendance_v2.py --dry-run
    SDNU_PWD='********' python deploy/deploy_attendance_v2.py

做的事：
    1) 本地打包 web/ 下 5 个文件（内存里打，不落盘）
    2) SFTP 上传到 /tmp
    3) 远端：逐个备份 .<ts>.bak → 解包 → 打印 md5 → HTTP 自检 → 打印服务状态（只读）
    4) 本地/远端 md5 逐个比对，不一致就报错退出（此时备份仍在，可回滚）
"""
import hashlib
import io
import os
import sys
import tarfile
import time

import paramiko

HOST = "<SERVER_HOST>"
USER = "<SSH_USER>"
PWD = os.environ.get("SDNU_PWD", "")
REMOTE_ROOT = "/opt/reid-web"
PORT = "8090"

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB = os.path.join(ROOT, "web")

FILES = [
    "index.html",
    "attendance-v2.html",
    "assets/app.js",
    "assets/attendance-v2.js",
    "assets/attendance-v2.css",
]


def log(msg):
    print("[deploy] %s" % msg, flush=True)


def die(msg):
    print("[fail  ] %s" % msg, flush=True)
    sys.exit(1)


def md5_local(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_package():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel in FILES:
            p = os.path.join(WEB, rel.replace("/", os.sep))
            if not os.path.isfile(p):
                die("本地缺文件：web/%s" % rel)
            tar.add(p, arcname=rel)
    buf.seek(0)
    return buf


def remote_script(ts):
    pkg = "/tmp/att-v2-%s.tgz" % ts
    return """set -e
TS="%s"
ROOT="%s"
PKG="%s"
cd "$ROOT"
echo "-- 备份将被覆盖的文件"
for f in index.html attendance-v2.html assets/app.js assets/attendance-v2.js assets/attendance-v2.css; do
  if [ -f "web/$f" ]; then
    cp -a "web/$f" "web/$f.$TS.bak"
    echo "   backup web/$f -> web/$f.$TS.bak"
  else
    echo "   new    web/$f"
  fi
done
echo "-- 解包"
tar -xzf "$PKG" -C web
# 线上现状是 root:root 600（服务以 root 跑），新文件保持同样权限姿势
chown root:root web/index.html web/attendance-v2.html web/assets/app.js web/assets/attendance-v2.js web/assets/attendance-v2.css 2>/dev/null || true
chmod 600 web/index.html web/attendance-v2.html web/assets/app.js web/assets/attendance-v2.js web/assets/attendance-v2.css 2>/dev/null || true
echo "-- 远端 md5"
md5sum web/index.html web/attendance-v2.html web/assets/app.js web/assets/attendance-v2.js web/assets/attendance-v2.css
echo "-- 权限"
ls -l web/index.html web/attendance-v2.html web/assets/attendance-v2.js | awk '{print "   "$1" "$3":"$4" "$9}'
echo "-- HTTP 自检"
for u in "/" "/attendance-v2.html" "/assets/attendance-v2.js" "/api/attendance?date=$(date +%%F)"; do
  printf '   GET %%-34s -> ' "$u"
  curl -s -o /dev/null -w "%%{http_code}\\n" "http://127.0.0.1:%s$u" || true
done
echo "-- 服务状态（只读，不重启）"
systemctl is-active reid-web camera-hub face-worker count-worker 2>/dev/null | paste -sd' ' -
echo "-- 回滚命令"
echo "   cd $ROOT/web && for f in index.html attendance-v2.html assets/app.js assets/attendance-v2.js assets/attendance-v2.css; do [ -f \\"$f.$TS.bak\\" ] && cp -a \\"$f.$TS.bak\\" \\"$f\\"; done"
rm -f "$PKG" /tmp/att-v2-%s.remote.sh
""" % (ts, REMOTE_ROOT, pkg, PORT, ts)


def main():
    dry = "--dry-run" in sys.argv

    local = {}
    for rel in FILES:
        p = os.path.join(WEB, rel.replace("/", os.sep))
        local[rel] = md5_local(p)
        log("  %-28s %s" % (rel, local[rel]))

    buf = build_package()
    ts = time.strftime("%Y%m%d-%H%M%S")
    script = remote_script(ts)

    if dry:
        log("dry-run：本地包 %d 字节；远端脚本如下（不执行）" % len(buf.getbuffer()))
        print(script)
        buf.close()
        return

    if not PWD:
        die("环境变量 SDNU_PWD 为空，无法登录 %s@%s" % (USER, HOST))

    log("连接 %s@%s ..." % (USER, HOST))
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        c.connect(HOST, username=USER, password=PWD, timeout=20,
                  allow_agent=False, look_for_keys=False)
    except Exception as e:  # noqa: BLE001
        die("SSH 登录失败：%s" % e)

    try:
        log("上传 /tmp/att-v2-%s.tgz" % ts)
        sftp = c.get_transport().open_sftp_client()
        sftp.putfo(buf, "/tmp/att-v2-%s.tgz" % ts)
        run_sh = "/tmp/att-v2-%s.remote.sh" % ts
        sftp.putfo(io.BytesIO(script.encode("utf-8")), run_sh)
        sftp.close()
        buf.close()

        log("远端执行（sudo）")
        # 线上 web/ 是 root:root 755 + 文件 600，只能提权写；密码走 stdin，不出现在命令行
        stdin, stdout, stderr = c.exec_command("sudo -S -p '' bash %s" % run_sh, timeout=180)
        stdin.write(PWD + "\n")
        stdin.flush()
        stdin.channel.shutdown_write()
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        print(out.rstrip())
        if err.strip():
            print(err.rstrip(), file=sys.stderr)
    finally:
        c.close()

    remote = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and len(parts[0]) == 32 and parts[1].startswith("web/"):
            remote[parts[1]] = parts[0]

    bad = 0
    for rel in FILES:
        key = "web/" + rel
        r = remote.get(key)
        if not r:
            print("[warn  ] 远端没读到 %s 的 md5" % key, flush=True)
            bad += 1
        elif r != local[rel]:
            print("[warn  ] md5 不一致 %s  本地 %s  远端 %s" % (key, local[rel], r), flush=True)
            bad += 1
        else:
            log("  ok %s  %s" % (key, r))
    if bad:
        die("有 %d 个文件 md5 不一致；备份仍在 web/*.bak.%s，可回滚" % (bad, ts))

    log("部署完成")
    log("  真实页面：http://%s:%s/#/attendance" % (HOST, PORT))
    log("  演示数据：http://%s:%s/?demo=1#/attendance" % (HOST, PORT))
    log("  独立原型：http://%s:%s/attendance-v2.html" % (HOST, PORT))


if __name__ == "__main__":
    main()
