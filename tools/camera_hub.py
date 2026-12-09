#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
教室摄像头取流中枢（部署在能访问摄像头的服务器上，例如 master）
================================================================
用 ffmpeg 拉 RTSP，转成 MJPEG 帧，按需启动、空闲自动回收：

    GET /stream/<id>       multipart MJPEG 实时流（浏览器 <img> 直接播放）
    GET /snap/<id>.jpg     最新一帧（抓拍 / 降级）
    GET /health            所有已配置摄像头的状态

用法:
    python3 camera_hub.py --config cameras.json --port 9800
    python3 camera_hub.py --test
    python3 camera_hub.py --config cameras.json --prewarm 3

与品牌无关：大华用 /cam/realmonitor?channel=1&subtype=1，
换成海康把配置里的 path 改成 /Streaming/Channels/101 即可。
"""
import argparse
import json
import os
import socketserver
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import unquote, quote, parse_qs, urlparse

FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
SOI, EOI = b"\xff\xd8", b"\xff\xd9"
IDLE_STOP = int(os.environ.get("IDLE_STOP", "120"))
MAX_PULLERS = int(os.environ.get("MAX_PULLERS", "24"))

# 画质档位：低档走子码流，标清/高清走主码流后缩放
QUALITY = {
    "low":    {"subtype": 1, "height": 480,  "fps": 8, "jpeg_quality": 6},
    "medium": {"subtype": 0, "height": 720,  "fps": 8, "jpeg_quality": 4},
    "high":   {"subtype": 0, "height": 1080, "fps": 6, "jpeg_quality": 3},
}


class Store:
    def __init__(self):
        self.lock = threading.Condition()
        self.frames = {}
        self.seq = {}
        self.stat = {}

    def put(self, cid, data):
        with self.lock:
            self.frames[cid] = data
            self.seq[cid] = self.seq.get(cid, 0) + 1
            st = self.stat.setdefault(cid, {"frames": 0, "last": 0, "err": "", "t0": time.time()})
            st["frames"] += 1
            st["last"] = time.time()
            self.lock.notify_all()

    def get(self, cid, after=0, timeout=5.0):
        with self.lock:
            end = time.time() + timeout
            while self.seq.get(cid, 0) <= after:
                left = end - time.time()
                if left <= 0:
                    return None, self.seq.get(cid, 0)
                self.lock.wait(left)
            return self.frames.get(cid), self.seq[cid]

    def mark(self, cid, err=""):
        with self.lock:
            st = self.stat.setdefault(cid, {"frames": 0, "last": 0, "err": "", "t0": time.time()})
            st["err"] = err


STORE = Store()


def build_url(cam, cfg, subtype=None):
    if cam.get("rtsp"):
        return cam["rtsp"]
    user = cam.get("username") or cfg.get("username", "")
    pwd = cam.get("password") or cfg.get("password", "")
    sub = subtype if subtype is not None else cam.get("subtype", cfg.get("subtype", 1))
    port = cam.get("port", cfg.get("port", 554))
    path = cam.get("path", cfg.get("path", "/cam/realmonitor?channel=1&subtype={subtype}")).format(subtype=sub)
    auth = "%s:%s@" % (quote(user, safe=""), quote(pwd, safe="")) if user else ""
    return "rtsp://%s%s:%s%s" % (auth, cam["ip"], port, path)


class Puller(threading.Thread):
    def __init__(self, cam, cfg, quality, key):
        super().__init__(daemon=True)
        self.cam = cam
        self.cid = key
        self.profile = QUALITY[quality]
        self.url = build_url(cam, cfg, self.profile["subtype"])
        self.fps = self.profile["fps"]
        self.q = self.profile["jpeg_quality"]
        self.height = self.profile["height"]
        self.proc = None
        self.stop = False
        self.no_timeout = False

    def cmd(self):
        if self.cam.get("test"):
            return [FFMPEG, "-re", "-f", "lavfi",
                    "-i", "testsrc=size=960x540:rate=15",
                    "-vf", "fps=%d" % self.fps,
                    "-c:v", "mjpeg", "-q:v", str(self.q), "-f", "image2pipe", "-"]
        base = [FFMPEG, "-nostdin", "-loglevel", "error", "-rtsp_transport", "tcp"]
        if not self.no_timeout:
            base += ["-stimeout", "5000000"]
        base += ["-i", self.url, "-an",
                 "-vf", "fps=%d,scale=-2:%d" % (self.fps, self.height),
                 "-c:v", "mjpeg", "-q:v", str(self.q), "-f", "image2pipe", "-"]
        return base

    def shutdown(self):
        self.stop = True
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.kill()
            except Exception:
                pass

    def run(self):
        backoff = 3
        fails = 0
        while not self.stop:
            try:
                self.proc = subprocess.Popen(self.cmd(), stdout=subprocess.PIPE,
                                             stderr=subprocess.PIPE, bufsize=0)
                print("  [start] %s" % self.cid, flush=True)
                self._pump()
            except Exception as e:
                STORE.mark(self.cid, str(e))
            finally:
                if self.proc and self.proc.poll() is None:
                    self.proc.kill()
                if self.stop:
                    break
                fails += 1
                err = b""
                try:
                    err = self.proc.stderr.read(400) if self.proc else b""
                except Exception:
                    pass
                if err:
                    msg = err.decode("utf-8", "ignore").strip()[:200]
                    STORE.mark(self.cid, msg)
                    print("  [ffmpeg] %s: %s" % (self.cid, msg), flush=True)
                    if "stimeout" in msg and not self.no_timeout:
                        self.no_timeout = True
                if fails >= 5:            # 熔断：连续失败 5 次后改为 5 分钟一次
                    time.sleep(300)
                    backoff = 3
                else:
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 30)

    def _pump(self):
        buf = b""
        while not self.stop:
            chunk = self.proc.stdout.read(8192)
            if not chunk:
                break
            buf += chunk
            while True:
                s = buf.find(SOI)
                if s < 0:
                    buf = buf[-2:]
                    break
                e = buf.find(EOI, s + 2)
                if e < 0:
                    if s:
                        buf = buf[s:]
                    break
                frame = buf[s:e + 2]
                buf = buf[e + 2:]
                if len(frame) > 1000:
                    STORE.put(self.cid, frame)


class Hub:
    def __init__(self, cams, cfg, idle=IDLE_STOP):
        self.cams = {c["id"]: c for c in cams}
        self.cfg = cfg
        self.idle = idle
        self.pullers = {}
        self.last = {}
        self.lock = threading.Lock()
        threading.Thread(target=self._janitor, daemon=True).start()

    def ensure(self, cid, quality="low"):
        if cid not in self.cams:
            return None
        cam = self.cams[cid]
        if cam.get("authConfigured") is False:
            return "__UNCONFIGURED__"
        quality = quality if quality in QUALITY else "low"
        key = cid if quality == "low" else "%s@%s" % (cid, quality)
        with self.lock:
            self.last[key] = time.time()
            p = self.pullers.get(key)
            if p and p.is_alive() and not p.stop:
                return key
            # 全校 ~700 路接入时限制同时拉流进程数，按最近访问时间 LRU 淘汰最久未看的流
            active = [(self.last.get(k, 0), k, pr) for k, pr in self.pullers.items() if pr.is_alive() and not pr.stop]
            while len(active) >= MAX_PULLERS and active:
                active.sort(key=lambda x: x[0])
                _, old_k, old_p = active.pop(0)
                print("  [lru] %s 淘汰（超出最大并发 %d）" % (old_k, MAX_PULLERS), flush=True)
                old_p.shutdown()
                self.pullers.pop(old_k, None)
            p = Puller(cam, self.cfg, quality, key)
            self.pullers[key] = p
            p.start()
            return key

    def touch(self, key):
        with self.lock:
            self.last[key] = time.time()

    def _janitor(self):
        while True:
            time.sleep(10)
            now = time.time()
            with self.lock:
                for key, p in list(self.pullers.items()):
                    if now - self.last.get(key, 0) > self.idle:
                        print("  [idle] %s 回收" % key, flush=True)
                        p.shutdown()
                        self.pullers.pop(key, None)

    def _entry(self, key):
        st = STORE.stat.get(key) or {}
        running = key in self.pullers and self.pullers[key].is_alive()
        return {
            "running": running,
            "frames": st.get("frames", 0),
            "alive": bool(st.get("last")) and time.time() - st["last"] < 5,
            "lastAgo": round(time.time() - st["last"], 1) if st.get("last") else None,
            "err": st.get("err", ""),
        }

    def health(self):
        out = {}
        with STORE.lock, self.lock:
            for cid in self.cams:
                out[cid] = self._entry(cid)
            for key in list(self.pullers.keys()) + list(STORE.stat.keys()):
                if "@" in key and key not in out:
                    out[key] = self._entry(key)
        return {"time": time.strftime("%H:%M:%S"), "count": len(self.cams), "cameras": out}


HUB = None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        pass

    def do_GET(self):
        u = urlparse(self.path)
        path = unquote(u.path)
        q = parse_qs(u.query)
        quality = (q.get("quality") or ["low"])[0]
        if quality not in QUALITY:
            quality = "low"
        if path == "/health":
            return self._json(HUB.health())

        if path.startswith("/snap/"):
            cid = path[6:].rsplit(".jpg", 1)[0]
            key = HUB.ensure(cid, quality)
            if key == "__UNCONFIGURED__":
                return self.send_error(403, "camera credentials not configured")
            if key is None:
                return self.send_error(404, "unknown camera")
            frame, _ = STORE.get(key, 0, timeout=6)
            HUB.touch(key)
            if not frame:
                return self.send_error(404, "no frame")
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(frame)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(frame)
            return

        if path.startswith("/stream/"):
            cid = path[8:]
            key = HUB.ensure(cid, quality)
            if key == "__UNCONFIGURED__":
                return self.send_error(403, "camera credentials not configured")
            if key is None:
                return self.send_error(404, "unknown camera")
            return self._stream(key)

        self.send_error(404)

    def _json(self, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _stream(self, key):
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        seq, idle = 0, 0
        try:
            while True:
                HUB.touch(key)
                frame, seq2 = STORE.get(key, seq, timeout=5)
                if frame is None:
                    idle += 1
                    if idle > 3:
                        break
                    continue
                idle = 0
                seq = seq2
                self.wfile.write(b"--frame\r\n")
                self.wfile.write(b"Content-Type: image/jpeg\r\n")
                self.wfile.write(("Content-Length: %d\r\n\r\n" % len(frame)).encode())
                self.wfile.write(frame)
                self.wfile.write(b"\r\n")
        except (BrokenPipeError, ConnectionResetError):
            pass


class Server(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    global HUB
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="data/cameras.json")
    ap.add_argument("--port", type=int, default=9800)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--prewarm", type=int, default=0)
    ap.add_argument("--only", default="")
    args = ap.parse_args()

    if args.test:
        cams = [{"id": "TEST-厚德楼102", "ip": "0.0.0.0", "test": True},
                {"id": "TEST-崇德楼107", "ip": "0.0.0.0", "test": True}]
        cfg = {}
    else:
        with open(args.config, encoding="utf-8") as f:
            cfg = json.load(f)
        cams = cfg.get("cameras", [])
        if args.only:
            want = set(x.strip() for x in args.only.split(","))
            cams = [c for c in cams if c["id"] in want]
    if not cams:
        print("没有可用的摄像头配置")
        return 2

    HUB = Hub(cams, cfg)
    for c in cams[: args.prewarm]:
        HUB.ensure(c["id"])

    srv = Server((args.host, args.port), Handler)
    print("camera hub on http://%s:%d  摄像头 %d 路（按需启动，空闲 %ss 回收）"
          % (args.host, args.port, len(cams), IDLE_STOP), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("stopped")


if __name__ == "__main__":
    sys.exit(main())
