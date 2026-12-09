#!/usr/bin/env bash
# 安装「课堂画面采集」定时任务（root crontab）
# 每 30 分钟一轮、08:05–19:35，错开整点的 attendance_sweep（整点跑）
# 幂等：检测到标记就跳过，不会重复追加
set -euo pipefail

MARK="# attendance-capture-v1"
LINE='5,35 8-19 * * * cd /opt/reid-web && /usr/bin/nice -n 15 /opt/face/python/bin/python3 tools/capture_frames.py --root /opt/reid-web --once >> /opt/reid-web/data/training/capture.log 2>&1'

mkdir -p /opt/reid-web/data/training
touch /opt/reid-web/data/training/capture.log
chmod 640 /opt/reid-web/data/training/capture.log

if crontab -l 2>/dev/null | grep -qF "$MARK"; then
  echo "[cron] 已存在，跳过安装"
else
  { crontab -l 2>/dev/null || true; echo "$MARK"; echo "$LINE"; } | crontab -
  echo "[cron] 已安装"
fi

echo "--- 当前 root crontab（去注释） ---"
crontab -l | grep -v '^#' | grep -v '^$'
