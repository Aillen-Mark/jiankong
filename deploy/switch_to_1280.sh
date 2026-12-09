#!/usr/bin/env bash
# 把生产计数切到 1280 模型（+ 配套阈值），幂等，可一键回滚
#
# 依据（实测，见 docs/计数精度实测_2026-11-01.md 与本轮补充）：
#   val mAP50        0.828 → 0.8526（CrowdHuman，严格更优）
#   18 间真实课堂帧   534 → 549 人（+2.8%），人工抽查未见重复计数
#   10 张空教室帧     误检 2 → 0
#   椅子靠背误检      4 → 2（教学4楼4211）
#   单帧耗时          2.83s → 4.38s（Dual，+55%，可接受）
#
# 为什么阈值一起改：1280 模型在 0.35/0.25 下反而少算（124 vs 133），
#   它的最优点在 0.25/0.15；这是同一模型不同工作点，不是"放松标准"。
set -euo pipefail

TS=$(date +%Y%m%d-%H%M%S)
ROOT=/opt/reid-web
SRC=/opt/head-train/models_ft/head_yolov8s_1280.onnx
DST=$ROOT/data/models/head_yolov8s_1280.onnx
UNIT=/etc/systemd/system/count-worker.service

[ -f "$SRC" ] || { echo "[fail] 缺新模型 $SRC"; exit 1; }

echo "[1/5] 安装模型 → $DST"
install -o root -g root -m 600 "$SRC" "$DST"
ls -l "$DST"

echo "[2/5] 备份 unit + crontab"
cp -a "$UNIT" "$UNIT.bak.$TS"
crontab -l > "/tmp/crontab.bak.$TS"
echo "  unit → $UNIT.bak.$TS"
echo "  cron → /tmp/crontab.bak.$TS"

echo "[3/5] 改 unit"
sed -i 's#head_yolov8s_960\.onnx#head_yolov8s_1280.onnx#; s#--input-size 960#--input-size 1280#; s#--conf 0\.35#--conf 0.25#' "$UNIT"
grep -q 'dual-recall-conf' "$UNIT" || sed -i 's#--hub #--dual-recall-conf 0.15 --hub #' "$UNIT"
grep ExecStart "$UNIT"

echo "[4/5] 改 crontab（attendance_sweep 两行）"
if crontab -l | grep -q 'attendance_sweep.py.*--input-size 1280'; then
  echo "  已含 1280 参数，跳过"
else
  crontab -l | sed 's#attendance_sweep.py --root /opt/reid-web#attendance_sweep.py --root /opt/reid-web --model /opt/reid-web/data/models/head_yolov8s_1280.onnx --input-size 1280 --conf 0.25 --dual-recall-conf 0.15#g' | crontab -
fi
crontab -l | grep attendance_sweep

echo "[5/5] 重启 count-worker"
systemctl daemon-reload
systemctl restart count-worker
sleep 4
echo -n "  count-worker: "; systemctl is-active count-worker
echo "  最近日志："
journalctl -u count-worker -n 15 --no-pager | tail -8

echo
echo "=== 回滚（复制即用） ==="
echo "  cp -a $UNIT.bak.$TS $UNIT && systemctl daemon-reload && systemctl restart count-worker"
echo "  crontab /tmp/crontab.bak.$TS"
