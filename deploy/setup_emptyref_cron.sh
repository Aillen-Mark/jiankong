#!/usr/bin/env bash
# 安装「空教室参考图」采集任务（root crontab）
# 用途：A1-5 背景对照——空教室图上被检出的框，视为固定物体（椅背/挂包/投影），
#       运行时与之一致（IoU>0.5）的检出直接剔除。
# 时间：每晚 22:00（教室已空、灯光状态稳定），一轮 36 间各 1 张。
set -euo pipefail

MARK="# attendance-emptyref-v1"
LINE='0 22 * * * cd /opt/reid-web && /usr/bin/nice -n 15 /opt/face/python/bin/python3 tools/capture_frames.py --root /opt/reid-web --out /opt/reid-web/data/training/empty-ref --once --max-per-day 60 >> /opt/reid-web/data/training/empty-ref.log 2>&1'

mkdir -p /opt/reid-web/data/training
touch /opt/reid-web/data/training/empty-ref.log
chmod 640 /opt/reid-web/data/training/empty-ref.log

if crontab -l 2>/dev/null | grep -qF "$MARK"; then
  echo "[cron] empty-ref 已存在，跳过"
else
  { crontab -l 2>/dev/null || true; echo "$MARK"; echo "$LINE"; } | crontab -
  echo "[cron] empty-ref 已安装"
fi

echo "--- root crontab（去注释） ---"
crontab -l | grep -v '^#' | grep -v '^$'
