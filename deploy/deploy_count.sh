#!/usr/bin/env bash
# =============================================================================
# 部署 count-worker（课堂出勤计数服务）
# -----------------------------------------------------------------------------
# 只在本地执行。目标机器是 master（ssh 别名 sdnu-root，root@<SERVER_HOST>）。
# 本脚本只做四件事：
#   1) 远端备份要覆盖的文件（带时间戳）
#   2) scp 新文件上去
#   3) md5sum 双向对比，不一致就中止
#   4) 重装 systemd 单元 → systemctl restart count-worker → 打印 is-active
#
# !!! 绝对不碰 reid-web / camera-hub / face-worker 的 service !!!
#   本脚本里出现的 systemctl 动作只有 count-worker 一个单元。
#   脚本末尾有一条自检（assert_only_count_worker），万一将来有人往 RESTART
#   列表里加了别的服务，脚本会直接中止而不是把它们重启掉。
#
# 用法：
#   bash deploy/deploy_count.sh                 # 正常部署
#   bash deploy/deploy_count.sh --dry-run       # 只打印将执行的动作
#   MASTER=sdnu bash deploy/deploy_count.sh     # 换 ssh 别名
#
# 前置：
#   - 本地能 ssh sdnu-root（免密）
#   - 远端已有 /opt/face/python/bin/python3 与 /opt/reid-web
#   - 模型已就位：/opt/reid-web/data/models/count/yolox_s.onnx
# =============================================================================
set -euo pipefail

MASTER="${MASTER:-sdnu-root}"
REMOTE_ROOT="${REMOTE_ROOT:-/opt/reid-web}"
TS="$(date +%Y%m%d-%H%M%S)"
DRY_RUN=0
if [ "${1:-}" = "--dry-run" ]; then DRY_RUN=1; fi

# 本地仓库根（脚本所在目录的上一级）
LOCAL_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# 要同步的文件：本地相对路径 -> 远端绝对路径
PAIRS=(
  "tools/count_worker.py|${REMOTE_ROOT}/tools/count_worker.py"
  "docs/attendance-schema.md|${REMOTE_ROOT}/docs/attendance-schema.md"
  "deploy/count-worker.service|/etc/systemd/system/count-worker.service"
)

# 只允许重启这一个单元
RESTART_UNITS=("count-worker")

log()  { printf '\033[36m[deploy]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[warn ]\033[0m %s\n' "$*"; }
die()  { printf '\033[31m[fail ]\033[0m %s\n' "$*" >&2; exit 1; }
run()  { if [ "$DRY_RUN" = "1" ]; then printf '\033[90m[dry  ] %s\033[0m\n' "$*"; else "$@"; fi; }

md5_local() {
  if command -v md5sum >/dev/null 2>&1; then
    md5sum "$1" | awk '{print $1}'
  else
    md5 -q "$1"          # macOS
  fi
}
md5_remote() { ssh "$MASTER" "md5sum '$1' 2>/dev/null | awk '{print \$1}'"; }

# ---------------------------------------------------------------- 0. 自检
assert_only_count_worker() {
  local u
  for u in "${RESTART_UNITS[@]}"; do
    [ "$u" = "count-worker" ] || die "RESTART_UNITS 里出现非 count-worker 的单元（$u），拒绝执行"
  done
  # 兜底自检：脚本里任何 "systemctl restart/stop/disable <其它单元>" 都要拦下来。
  # 允许的只有两个目标：字面量 count-worker，以及循环变量 $u（已在上面的循环里校验过）。
  # 注意排除注释行（^[^#]* 这一层就是为了不吃到注释里的说明文字）。
  local bad
  bad="$(grep -nE '^[^#]*systemctl[[:space:]]+(restart|stop|disable|reload-or-restart)' \
        "${BASH_SOURCE[0]}" | grep -v 'count-worker' | grep -v 'restart \$u' || true)"
  if [ -n "$bad" ]; then
    printf '%s\n' "$bad" >&2
    die "脚本里出现了操作其它服务的 systemctl 语句，拒绝执行（上面是命中的行）"
  fi
}

# ---------------------------------------------------------------- 1. 本地检查
check_local() {
  log "本地仓库：$LOCAL_ROOT"
  local p src dst
  for p in "${PAIRS[@]}"; do
    src="${p%%|*}"; dst="${p##*|}"
    [ -f "$LOCAL_ROOT/$src" ] || die "本地缺文件：$src"
  done
  # 语法自检（用本地 python，远端是 3.11）
  if command -v python3 >/dev/null 2>&1; then
    run python3 -m py_compile "$LOCAL_ROOT/tools/count_worker.py" \
      || die "count_worker.py 语法检查失败"
    log "py_compile 通过"
  else
    warn "本机没有 python3，跳过 py_compile"
  fi
}

# ---------------------------------------------------------------- 2. 远端备份
backup_remote() {
  log "远端备份（$TS）"
  local p src dst
  for p in "${PAIRS[@]}"; do
    dst="${p##*|}"
    run ssh "$MASTER" "if [ -f '$dst' ]; then cp -a '$dst' '$dst.bak.$TS'; echo '  备份 $dst -> $dst.bak.$TS'; else echo '  (无旧文件) $dst'; fi"
  done
}

# ---------------------------------------------------------------- 3. scp
upload() {
  log "上传文件"
  local p src dst
  for p in "${PAIRS[@]}"; do
    src="${p%%|*}"; dst="${p##*|}"
    run ssh "$MASTER" "mkdir -p '$(dirname "$dst")'"
    run scp -q "$LOCAL_ROOT/$src" "$MASTER:$dst"
    log "  $src -> $MASTER:$dst"
  done
}

# ---------------------------------------------------------------- 4. 双向 md5
verify_md5() {
  log "md5 双向对比"
  local p src dst m1 m2
  for p in "${PAIRS[@]}"; do
    src="${p%%|*}"; dst="${p##*|}"
    m1="$(md5_local "$LOCAL_ROOT/$src")"
    if [ "$DRY_RUN" = "1" ]; then
      log "  [dry] $src  $m1"
      continue
    fi
    m2="$(md5_remote "$dst")"
    [ -n "$m2" ] || die "远端读不到 $dst 的 md5"
    if [ "$m1" != "$m2" ]; then
      die "md5 不一致：$src
  本地 $m1
  远端 $m2
  远端文件可能没写成功或被改动，已中止（未重启任何服务）"
    fi
    log "  ok $src  $m1"
  done
}

# ---------------------------------------------------------------- 5. 装单元 + 重启
restart_service() {
  log "校验并重载 systemd 单元"
  # 单元文件语法自检：systemd-analyze verify 有告警不阻塞，只提示
  run ssh "$MASTER" "systemd-analyze verify /etc/systemd/system/count-worker.service 2>&1 | head -20 || true"
  run ssh "$MASTER" "systemctl daemon-reload"
  run ssh "$MASTER" "systemctl enable count-worker >/dev/null 2>&1 || true"

  local u
  for u in "${RESTART_UNITS[@]}"; do
    log "重启 $u"
    run ssh "$MASTER" "systemctl restart $u"
  done

  log "服务状态"
  if [ "$DRY_RUN" = "1" ]; then
    log "  [dry] 跳过 is-active"
    return 0
  fi
  local state
  state="$(ssh "$MASTER" "systemctl is-active count-worker" || true)"
  log "  count-worker: $state"
  [ "$state" = "active" ] || {
    warn "count-worker 不是 active，最近 30 行日志："
    ssh "$MASTER" "journalctl -u count-worker -n 30 --no-pager" || true
    die "部署完成但服务未起来"
  }

  # 顺带确认另外三个服务没被这场部署影响（只读查询，不动它们）
  log "旁证（只读）：reid-web / camera-hub / face-worker 当前状态"
  ssh "$MASTER" "systemctl is-active reid-web camera-hub face-worker 2>/dev/null | paste -sd' ' -" || true

  log "最近 12 行日志："
  ssh "$MASTER" "journalctl -u count-worker -n 12 --no-pager" || true
}

main() {
  [ "$DRY_RUN" = "1" ] && warn "dry-run 模式：只打印，不执行"
  assert_only_count_worker
  check_local
  backup_remote
  upload
  verify_md5
  restart_service
  log "完成。回滚：scp 回 ${REMOTE_ROOT}/tools/count_worker.py.bak.${TS} 并 systemctl restart count-worker"
}

main "$@"
