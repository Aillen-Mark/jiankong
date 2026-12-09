#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在 master 上跑一条只读命令并打印输出（密码取环境变量 SDNU_PWD）。

用法：
    SDNU_PWD='***' python deploy/remote_exec.py "id; ls -la /opt/reid-web/web | head"
    SDNU_PWD='***' python deploy/remote_exec.py --sudo "cp -a a b"     # 先要确认 sudo 密码可用

只做「执行 + 打印」，不做任何隐式修改；写操作请自己写清命令。
"""
import os
import sys

import paramiko

HOST = "<SERVER_HOST>"
USER = "<SSH_USER>"
PWD = os.environ.get("SDNU_PWD", "")


def main():
    argv = sys.argv[1:]
    use_sudo = "--sudo" in argv
    timeout = 120
    for i, a in enumerate(argv):
        if a == "--timeout" and i + 1 < len(argv):
            try:
                timeout = int(argv[i + 1])
            except ValueError:
                pass
    skip = {"--sudo", "--timeout"}
    skip_idx = {i for i, a in enumerate(argv) if a in skip} | {i for i, a in enumerate(argv) if i and argv[i - 1] == "--timeout"}
    args = [a for i, a in enumerate(argv) if i not in skip_idx]
    if not args:
        print("用法: python deploy/remote_exec.py [--sudo] [--timeout 秒] \"<command>\"")
        return 2
    cmd = " ".join(args)
    if use_sudo:
        cmd = "sudo -S -p '' bash -c " + "'" + cmd.replace("'", "'\\''") + "'"

    if not PWD:
        print("环境变量 SDNU_PWD 为空")
        return 2

    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect(HOST, username=USER, password=PWD, timeout=20,
              allow_agent=False, look_for_keys=False)
    try:
        stdin, stdout, stderr = c.exec_command(cmd, timeout=timeout)
        if use_sudo:
            stdin.write(PWD + "\n")
            stdin.flush()
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        rc = stdout.channel.recv_exit_status()
        if out:
            sys.stdout.write(out)
        if err.strip():
            sys.stderr.write(err)
        print("\n[exit %d]" % rc)
        return 0 if rc == 0 else 1
    finally:
        c.close()


if __name__ == "__main__":
    sys.exit(main())
