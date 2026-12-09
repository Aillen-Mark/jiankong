#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""听课状态模块 · 线上部署脚本（在 master 上以 root 执行）

    sudo python3 /opt/reid-web/tools/deploy_state.py --root /opt/reid-web

它做什么（幂等，可重复执行）：
  1. 备份 server.py 与 web/assets/app.js（带时间戳）
  2. 检查/写入 tools/ 下的状态模块（文件已由 scp 放好，这里只校验完整性）
  3. 给 server.py 打两个补丁：
       a) import att_state_api（带 try 保护）
       b) do_GET 里挂 /api/state/ 分发
       c) 补 do_POST（人工修正需要）
     补丁用「标记块」实现，重复执行不会重复插入
  4. 初始化状态表（state_session / state_correction）
  5. 冒烟测试：直接 import + 调接口函数
  6. 重启 reid-web 并验证 HTTP 接口

为什么用补丁而不是覆盖 server.py：
  线上 server.py 已经集成了出勤（att_api）等大量本轮之外的改动，
  用本地副本覆盖会把它冲掉。补丁只加需要的几行，风险最小。
"""
import argparse
import datetime
import os
import shutil
import subprocess
import sys

MARK_IMPORT = "# --- 听课状态模块（由 deploy_state.py 注入）---"
MARK_ROUTE = "# --- 听课状态路由（由 deploy_state.py 注入）---"
MARK_POST = "# --- 听课状态 POST 路由（由 deploy_state.py 注入）---"

REQUIRED_TOOLS = [
    "states.py",
    "att_state.py",
    "att_state_api.py",
    "state_features.py",
    "state_worker.py",
    "build_enrollment.py",
]
REQUIRED_WEB = [
    "assets/attendance-state.js",
    "assets/attendance-state.css",
    "assets/app.js",
    "index.html",
]


def log(msg):
    print("[deploy] %s" % msg, flush=True)


def backup(path):
    if not os.path.isfile(path):
        return None
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = "%s.bak.state-%s" % (path, stamp)
    shutil.copy2(path, dst)
    log("已备份 %s -> %s" % (path, os.path.basename(dst)))
    return dst


# ---------------------------------------------------------------- server.py 补丁

def patch_server(root):
    path = os.path.join(root, "server.py")
    if not os.path.isfile(path):
        log("找不到 server.py")
        return False
    with open(path, encoding="utf-8") as f:
        src = f.read()

    if MARK_IMPORT in src and MARK_ROUTE in src:
        log("server.py 已打过补丁，跳过")
        return True

    backup(path)
    changed = []

    # --- a) import ---
    if MARK_IMPORT not in src:
        anchor = "from urllib.parse import urlparse, parse_qs, unquote"
        if anchor not in src:
            log("找不到 import 锚点，放弃打补丁")
            return False
        inject = (
            "\n\n" + MARK_IMPORT + "\n"
            "sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), \"tools\"))\n"
            "try:\n"
            "    import att_state_api\n"
            "except Exception:\n"
            "    att_state_api = None\n"
        )
        src = src.replace(anchor, anchor + inject, 1)
        changed.append("import")

    # --- b) do_GET 路由：插在静态文件处理之前 ---
    if MARK_ROUTE not in src:
        anchor = "# 静态文件"
        inject = (
            "            " + MARK_ROUTE + "\n"
            "            if p.startswith(\"/api/state/\"):\n"
            "                if att_state_api is None:\n"
            "                    return self.send_json({\"ok\": False, \"error\": \"状态模块未部署\"}, 404)\n"
            "                _code, _payload = att_state_api.dispatch(ROOT, p, q)\n"
            "                return self.send_json(_payload, _code)\n\n"
        )
        if anchor in src:
            src = src.replace(anchor, inject + "            " + anchor, 1)
            changed.append("do_GET")
        else:
            log("找不到 do_GET 的静态文件锚点")
            return False

    # --- c) do_POST ---
    if MARK_POST not in src:
        # 找到 class Handler 里第一个 def do_GET
        anchor = "    def do_GET(self):"
        inject = (
            "    " + MARK_POST + "\n"
            "    def do_POST(self):\n"
            "        u = urlparse(self.path)\n"
            "        p = u.path\n"
            "        try:\n"
            "            length = int(self.headers.get(\"Content-Length\") or 0)\n"
            "        except Exception:\n"
            "            length = 0\n"
            "        if length <= 0:\n"
            "            return self.send_json({\"ok\": False, \"error\": \"empty body\"}, 400)\n"
            "        if length > 2 * 1024 * 1024:\n"
            "            return self.send_json({\"ok\": False, \"error\": \"body too large\"}, 413)\n"
            "        try:\n"
            "            body = json.loads(self.rfile.read(length).decode(\"utf-8\"))\n"
            "        except Exception as e:\n"
            "            return self.send_json({\"ok\": False, \"error\": \"bad json: %s\" % e}, 400)\n"
            "        if p.startswith(\"/api/state/\"):\n"
            "            if att_state_api is None:\n"
            "                return self.send_json({\"ok\": False, \"error\": \"状态模块未部署\"}, 404)\n"
            "            _code, _payload = att_state_api.dispatch_post(ROOT, p, body)\n"
            "            return self.send_json(_payload, _code)\n"
            "        return self.send_json({\"ok\": False, \"error\": \"unknown POST path\"}, 404)\n\n"
        )
        if anchor in src:
            src = src.replace(anchor, inject + anchor, 1)
            changed.append("do_POST")
        else:
            log("找不到 do_GET 定义锚点，跳过 do_POST")

    with open(path, "w", encoding="utf-8") as f:
        f.write(src)
    log("server.py 补丁完成：%s" % ", ".join(changed))
    return True


# ---------------------------------------------------------------- 校验

def check_files(root):
    ok = True
    for name in REQUIRED_TOOLS:
        p = os.path.join(root, "tools", name)
        if os.path.isfile(p):
            log("  OK   tools/%s" % name)
        else:
            log("  MISS tools/%s" % name)
            ok = False
    for name in REQUIRED_WEB:
        p = os.path.join(root, "web", name)
        if os.path.isfile(p):
            log("  OK   web/%s" % name)
        else:
            log("  MISS web/%s" % name)
            ok = False
    return ok


def syntax_ok(root):
    """用系统 python3 编译一遍，确认没有 3.7+ 专属语法混进来。"""
    ok = True
    for name in REQUIRED_TOOLS:
        p = os.path.join(root, "tools", name)
        if not os.path.isfile(p):
            continue
        r = subprocess.call([sys.executable, "-m", "py_compile", p])
        if r != 0:
            log("  语法错误：tools/%s" % name.strip())
            ok = False
    for p in (os.path.join(root, "server.py"),):
        r = subprocess.call([sys.executable, "-m", "py_compile", p])
        if r != 0:
            log("  语法错误：%s" % os.path.basename(p))
            ok = False
    if ok:
        log("Python 语法检查通过（当前解释器 %s）" % sys.version.split()[0])
    return ok


def init_db(root):
    sys.path.insert(0, os.path.join(root, "tools"))
    try:
        import att_state
    except Exception as e:
        log("导入 att_state 失败：%s" % e)
        return False
    try:
        con = att_state.connect(root)
        att_state.init_db(con)
        n = con.execute("SELECT COUNT(*) FROM state_session").fetchone()[0]
        con.close()
        log("状态表就绪（当前 %d 条课次）" % n)
        return True
    except Exception as e:
        log("初始化状态表失败：%s" % e)
        return False


def smoke(root):
    """直接在进程内调接口函数，确认能跑通。"""
    sys.path.insert(0, os.path.join(root, "tools"))
    try:
        import att_state_api
    except Exception as e:
        log("导入 att_state_api 失败：%s" % e)
        return False
    for path, q in (("/api/state/catalog", {}),
                    ("/api/state/overview", {}),
                    ("/api/state/live", {"room": ""})):
        try:
            code, payload = att_state_api.dispatch(root, path, q)
            ok = payload.get("ok")
            log("  接口 %-26s %s ok=%s" % (path, code, ok))
        except Exception as e:
            log("  接口 %-26s 异常：%s" % (path, e))
            return False
    return True


def restart(service="reid-web"):
    try:
        r = subprocess.call(["systemctl", "restart", service])
        if r != 0:
            log("重启 %s 失败（返回码 %s）" % (service, r))
            return False
        log("已重启 %s" % service)
        return True
    except Exception as e:
        log("重启失败：%s" % e)
        return False


def http_check(port=8090):
    import time
    time.sleep(3)
    try:
        from urllib.request import urlopen
        import json
        for p in ("/api/health", "/api/state/catalog", "/api/state/live",
                  "/api/att/today"):
            try:
                with urlopen("http://127.0.0.1:%d%s" % (port, p), timeout=12) as r:
                    body = r.read(200)
                    ct = r.headers.get("Content-Type", "")
                    is_json = "json" in ct
                    log("  HTTP %-24s %s %s" % (p, r.status, ct.split(";")[0]))
                    if p.startswith("/api/state") and not is_json:
                        log("     ^ 返回的不是 JSON，路由未生效")
                        return False
            except Exception as e:
                log("  HTTP %-24s 失败：%s" % (p, e))
                return False
        return True
    except Exception as e:
        log("HTTP 检查失败：%s" % e)
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="/opt/reid-web")
    ap.add_argument("--no-restart", action="store_true")
    ap.add_argument("--check-only", action="store_true")
    args = ap.parse_args()
    root = os.path.abspath(args.root)

    log("部署目标：%s" % root)
    log("解释器：%s" % sys.version.split()[0])

    log("--- 1. 文件完整性 ---")
    if not check_files(root):
        log("缺少必要文件，先 scp 上来再跑本脚本")
        return 1

    log("--- 2. 语法检查 ---")
    if not syntax_ok(root):
        return 1

    if args.check_only:
        log("仅检查模式，结束")
        return 0

    log("--- 3. server.py 补丁 ---")
    if not patch_server(root):
        return 1

    log("--- 4. 再次语法检查 ---")
    if not syntax_ok(root):
        log("补丁后语法有问题，请用 .bak 回滚")
        return 1

    log("--- 5. 初始化状态表 ---")
    if not init_db(root):
        return 1

    log("--- 6. 接口冒烟测试 ---")
    if not smoke(root):
        return 1

    if args.no_restart:
        log("跳过重启（--no-restart）")
        return 0

    log("--- 7. 重启服务 ---")
    if not restart():
        return 1

    log("--- 8. HTTP 验证 ---")
    if not http_check():
        log("HTTP 验证未通过，请查 journalctl -u reid-web -n 50")
        return 1

    log("")
    log("部署完成。打开 http://<服务器>:8090/#/live 查看实时页的「听课状态」卡片，")
    log("或 http://<服务器>:8090/#/engagement 查看完整分析页。")
    log("")
    log("注意：状态数据由 tools/state_worker.py 采集，需要单独启动：")
    log("  /opt/face/python/bin/python3 /opt/reid-web/tools/state_worker.py \\")
    log("      --root /opt/reid-web --once")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
