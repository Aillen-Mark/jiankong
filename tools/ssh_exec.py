# -*- coding: utf-8 -*-
"""极简 SSH 执行器（paramiko），密码只从环境变量读，不落盘。

用法：
    set SDNU_PWD=***            (Windows)
    export SDNU_PWD=***         (bash)
    python tools/ssh_exec.py "hostname; whoami"
    python tools/ssh_exec.py --sudo "systemctl is-active reid-web"
    python tools/ssh_exec.py --file local_script.sh          # 把脚本内容发过去执行
    python tools/ssh_exec.py --put local.json /opt/reid-web/data/xxx.json
    python tools/ssh_exec.py --get /opt/reid-web/data/a.log local.log

约定：
    · 主机/用户默认 <SERVER_HOST> / <SSH_USER>，可用 --host --user 覆盖
    · 密码取环境变量 SDNU_PWD（不要写进任何文件）
    · 退出码＝远端命令退出码；连接失败返回 255
"""
import argparse
import os
import sys

import paramiko

HOST = "<SERVER_HOST>"
USER = "<SSH_USER>"


def connect(host, user, pwd, timeout=15):
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect(hostname=host, username=user, password=pwd, timeout=timeout,
              allow_agent=False, look_for_keys=False)
    return c


def run(client, cmd, timeout=60, stdin_data=None):
    chan = client.get_transport().open_session()
    chan.settimeout(timeout)
    chan.exec_command(cmd)
    if stdin_data:
        chan.sendall(stdin_data)
        try:
            chan.shutdown_write()
        except Exception:
            pass
    out = b""
    err = b""
    while True:
        if chan.recv_ready():
            out += chan.recv(65536)
        if chan.recv_stderr_ready():
            err += chan.recv_stderr(65536)
        if chan.exit_status_ready() and not chan.recv_ready() and not chan.recv_stderr_ready():
            break
    code = chan.recv_exit_status()
    chan.close()
    return code, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def _utf8_stdout():
    """远端输出多半是 UTF-8；Windows 控制台默认 cp936，直接 write 会 UnicodeEncodeError。"""
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def main(argv=None):
    _utf8_stdout()
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", nargs="?", default="", help="远端命令")
    ap.add_argument("--host", default=HOST)
    ap.add_argument("--user", default=USER)
    ap.add_argument("--sudo", action="store_true", help="用 sudo -S 执行（密码同 SSH）")
    ap.add_argument("--file", help="本地脚本文件，内容发到远端 bash 执行")
    ap.add_argument("--put", nargs=2, metavar=("LOCAL", "REMOTE"))
    ap.add_argument("--get", nargs=2, metavar=("REMOTE", "LOCAL"))
    ap.add_argument("--timeout", type=int, default=120)
    a = ap.parse_args(argv)

    pwd = os.environ.get("SDNU_PWD")
    if not pwd:
        print("[error] 先设环境变量 SDNU_PWD（不要写进文件）", file=sys.stderr)
        return 255

    try:
        c = connect(a.host, a.user, pwd)
    except Exception as e:
        print("[ssh] 连接失败：%s" % e, file=sys.stderr)
        return 255

    try:
        if a.put:
            sftp = c.open_sftp()
            sftp.put(a.put[0], a.put[1])
            print("[put] %s → %s" % (a.put[0], a.put[1]))
            sftp.close()
            return 0
        if a.get:
            sftp = c.open_sftp()
            sftp.get(a.get[0], a.get[1])
            print("[get] %s → %s" % (a.get[0], a.get[1]))
            sftp.close()
            return 0

        cmd = a.cmd
        stdin_data = None
        if a.file:
            with open(a.file, "r", encoding="utf-8") as f:
                cmd = f.read()
        if a.sudo:
            cmd = "sudo -S -p '' bash -lc %s" % _q(cmd)
            stdin_data = (pwd + "\n").encode("utf-8")
        code, out, err = run(c, cmd, timeout=a.timeout, stdin_data=stdin_data)
    finally:
        c.close()

    if out:
        sys.stdout.write(out)
    if err:
        sys.stderr.write(err)
    return code


def _q(s):
    return "'" + s.replace("'", "'\"'\"'") + "'"


if __name__ == "__main__":
    sys.exit(main())
