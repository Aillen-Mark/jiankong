#!/usr/bin/env bash
# ==============================================================================
# 人头模型训练 · 服务器一键脚本（在 master 上执行）
#
# 用法（在服务器上）：
#   mkdir -p /opt/head-train && cd /opt/head-train
#   # 把这三件放到同一目录：
#   #   setup_head_training.sh  crowdhuman_to_yolo.py  train_head_model.py
#   bash setup_head_training.sh
#
# 可重复执行：每步都会先检查，已完成的跳过。
# 只碰 /opt/head-train/，不触碰 /opt/reid-web、/opt/face/python 与三个生产服务。
# ==============================================================================
set -o pipefail

ROOT=/opt/head-train
DATA=$ROOT/dataset
MODELS=$ROOT/models
LOG=$ROOT/setup.log
VENV=$ROOT/venv
MIRROR=https://pypi.tuna.tsinghua.edu.cn/simple
HF=https://huggingface.co/datasets/Funtion/CrowdHuman/resolve/main

log()  { echo "[$(date +%H:%M:%S)] $*" | tee -a "$LOG"; }
die()  { log "✗ $*"; log "  详见 $LOG"; exit 1; }

mkdir -p "$ROOT" "$MODELS"
log "================ 人头模型训练环境 ================"

# ---------------------------------------------------------------- 0 前置检查
log "--- 0/7 前置检查"
command -v curl   >/dev/null || die "缺少 curl"
command -v unzip  >/dev/null || die "缺少 unzip（apt install -y unzip）"
[ -x /opt/face/python/bin/python3 ] || die "找不到 /opt/face/python/bin/python3"
BASE_PY=/opt/face/python/bin/python3

if command -v nvidia-smi >/dev/null; then
  GPU_N=$(nvidia-smi -L 2>/dev/null | grep -c '^GPU')
  log "    检测到 $GPU_N 张 GPU：$(nvidia-smi -L 2>/dev/null | head -2 | tr '\n' ' ')"
  [ "$GPU_N" -ge 1 ] || die "nvidia-smi 能用但列不出 GPU，驱动异常"
else
  die "没有 nvidia-smi —— 这台机器不是 GPU 服务器，训练会慢到不可用"
fi

DISK_FREE_GB=$(df -BG /opt | awk 'NR==2{gsub("G","",$4); print $4}')
log "    /opt 剩余 ${DISK_FREE_GB}GB"
[ "$DISK_FREE_GB" -ge 20 ] || die "磁盘不足 20GB（数据 4GB + 解压 4GB + 训练产物 1GB）"

for f in crowdhuman_to_yolo.py train_head_model.py; do
  [ -f "$ROOT/$f" ] || [ -f "$PWD/$f" ] || die "缺少 $f（和本脚本放同一目录）"
  [ -f "$ROOT/$f" ] || cp "$PWD/$f" "$ROOT/$f"
done
log "    ✓ 脚本就位"

# ---------------------------------------------------------------- 1 venv
log "--- 1/7 独立 venv（绝不装进 /opt/face/python）"
if [ ! -x "$VENV/bin/python" ]; then
  $BASE_PY -m venv "$VENV" || die "建 venv 失败"
  log "    ✓ 已建 $VENV"
else
  log "    ✓ 已存在，跳过"
fi
"$VENV/bin/python" -V | sed 's/^/    /'

# ---------------------------------------------------------------- 2 torch
log "--- 2/7 PyTorch（CUDA 版）"
if "$VENV/bin/python" -c "import torch,sys; sys.exit(0 if torch.cuda.is_available() else 1)" 2>/dev/null; then
  log "    ✓ torch 已就绪：$("$VENV/bin/python" -c 'import torch;print(torch.__version__, torch.cuda.device_count(), "GPU")')"
else
  "$VENV/bin/pip" install -q --upgrade pip -i "$MIRROR" >/dev/null 2>&1
  if [ -d "$ROOT/wheels" ] && ls "$ROOT/wheels"/torch-*.whl >/dev/null 2>&1; then
    log "    离线安装（$ROOT/wheels）"
    "$VENV/bin/pip" install -q --no-index --find-links "$ROOT/wheels" torch torchvision \
      || die "离线装 torch 失败"
  else
    log "    直连 pytorch.org（超时就 Ctrl-C，改走离线：见文档 1.4）"
    if ! "$VENV/bin/pip" install -q torch torchvision \
           --index-url https://download.pytorch.org/whl/cu118; then
      die "torch 装不上。请在本机 pip download 后 scp 到 $ROOT/wheels 再重跑本脚本"
    fi
  fi
  "$VENV/bin/python" -c "import torch; assert torch.cuda.is_available(), 'CUDA 不可用'; \
print('    ✓ torch', torch.__version__, torch.cuda.device_count(), 'GPU')" \
    || die "装好的 torch 看不到 CUDA（可能装成了 CPU 版）"
fi

log "--- 3/7 ultralytics"
if "$VENV/bin/python" -c "import ultralytics" 2>/dev/null; then
  log "    ✓ 已安装"
else
  "$VENV/bin/pip" install -q ultralytics -i "$MIRROR" || die "ultralytics 装失败"
  log "    ✓ 已安装"
fi

# ---------------------------------------------------------------- 4 数据
log "--- 4/7 CrowdHuman 数据"
[ -f "$ROOT/annotation_train.odgt" ] || {
  log "    下标注 76MB..."
  curl -fL --retry 3 -C - -o "$ROOT/annotation_train.odgt" "$HF/annotation_train.odgt" \
    || die "标注下载失败（可从本机 scp 到 $ROOT/）"
}
log "    ✓ 标注 $(du -h "$ROOT/annotation_train.odgt" | cut -f1)"

IMG_DIR=""
if [ -d "$ROOT/CrowdHuman_train01/Images" ]; then
  IMG_DIR="$ROOT/CrowdHuman_train01/Images"
elif [ -d "$ROOT/Images" ]; then
  IMG_DIR="$ROOT/Images"
fi

if [ -z "$IMG_DIR" ]; then
  ZIP=$ROOT/CrowdHuman_train01.zip
  [ -f "$ZIP" ] || {
    log "    下图片分卷 4GB（可断点续传，中断后重跑本脚本即可）..."
    curl -fL --retry 3 -C - -o "$ZIP" "$HF/CrowdHuman_train01.zip" \
      || die "图片下载失败。可本机下载后 scp 到 $ZIP 再重跑"
  }
  log "    解压..."
  unzip -q -o "$ZIP" -d "$ROOT" || die "解压失败"
  if [ -d "$ROOT/CrowdHuman_train01/Images" ]; then
    IMG_DIR="$ROOT/CrowdHuman_train01/Images"
  elif [ -d "$ROOT/Images" ]; then
    IMG_DIR="$ROOT/Images"
  else
    die "解压后找不到 Images 目录，请手动确认并设 IMG_DIR"
  fi
fi
N_IMG=$(ls "$IMG_DIR" | wc -l)
log "    ✓ 图片 $N_IMG 张（$IMG_DIR）"
[ "$N_IMG" -ge 1000 ] || die "图片数量太少（$N_IMG），检查压缩包是否完整"

# ---------------------------------------------------------------- 5 转换
log "--- 5/7 转 YOLO 格式（head 单类）"
if [ -f "$DATA/data.yaml" ] && [ -f "$DATA/stats.json" ]; then
  log "    ✓ 已转换，跳过（要重转请删 $DATA）"
else
  cd "$ROOT"
  "$VENV/bin/python" crowdhuman_to_yolo.py \
      --odgt "$ROOT/annotation_train.odgt" \
      --images "$IMG_DIR" \
      --out "$DATA" \
      --limit 5000 --val-ratio 0.1 2>&1 | tee -a "$LOG" \
    || die "转换失败"
fi
log "    统计：$(cat "$DATA/stats.json" | tr -d '\n' | tr -s ' ')"
TRAIN_N=$("$VENV/bin/python" -c "import json;d=json.load(open('$DATA/stats.json'));print(d['images_train'])")
HEADS=$("$VENV/bin/python" -c "import json;d=json.load(open('$DATA/stats.json'));print(d['head_labels_written'])")
log "    train=$TRAIN_N 张 / $HEADS 个头"
[ "$HEADS" -ge 50000 ] || die "头框太少（$HEADS），标注转换有问题"

# ---------------------------------------------------------------- 6 训练
log "--- 6/7 训练（后台，2-3 小时）"
if [ -f "$ROOT/runs/head/weights/best.pt" ]; then
  log "    ✓ 已有 best.pt，跳过训练（要重训请删 $ROOT/runs）"
else
  cd "$ROOT"
  nohup "$VENV/bin/python" train_head_model.py \
      --data "$DATA/data.yaml" \
      --model yolov8s.pt \
      --epochs 80 --imgsz 960 --batch 16 --device 0 \
      --project "$ROOT/runs" --name head \
      --export-dir "$MODELS" \
      >> "$ROOT/train.log" 2>&1 &
  TPID=$!
  log "    训练 PID=$TPID，日志 $ROOT/train.log"
  log "    盯进度： tail -f $ROOT/train.log"
  log "    盯 GPU ： watch -n5 nvidia-smi"
fi

# ---------------------------------------------------------------- 7 收尾
log "--- 7/7 完成后要做的事"
cat <<'EOF'

训练跑完后（best.pt 出现）：

  # 看指标
  cat /opt/head-train/runs/head/report.json | python3 -m json.tool | head -20

  # 找导出的 ONNX
  ls -lh /opt/head-train/models/

  # 拷回本机验证（在 Windows 本机执行）
  #   scp root@<SERVER_HOST>:/opt/head-train/models/head_yolov8s_960.onnx .

  # 验证通过后上线（只改 service 里的一处）
  #   --model /opt/reid-web/data/models/count/head_yolov8s_960.onnx --input-size 960 --conf 0.35

本脚本不会自动改 service —— 上线必须人工确认 C3（空教室必须报 0）。
EOF
log "================ 脚本结束 ================"
