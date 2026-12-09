#!/bin/bash
# 听课状态采集 + 入库（由 state-worker.service 调用）
# 为什么要包一层：state_worker 只负责把结果写 jsonl，
# 入库是另一件事（att_state.py --import-jsonl）。两步串起来才能让页面看到数据。
cd /opt/reid-web || exit 1
export CAM_HUB=http://127.0.0.1:9800

# 1) 采集（失败不影响后面的入库：可能只是这段时间没课）
/opt/face/python/bin/python3 tools/state_worker.py --root /opt/reid-web --once
RC=$?

# 2) 入库当天数据（幂等，重复导入会覆盖同一课次）
D=$(date +%Y-%m-%d)
F="data/attendance/states-$D.jsonl"
if [ -f "$F" ]; then
  /usr/bin/python3 tools/att_state.py --root /opt/reid-web --import-jsonl "$F"
fi
exit $RC
