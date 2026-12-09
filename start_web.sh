#!/bin/bash
# 启动 Web 服务（端口 8090）
cd /opt/reid-web || exit 1
pkill -f "[s]erver.py --host 0.0.0.0 --port 8090" 2>/dev/null
sleep 1
export CAM_HUB="http://127.0.0.1:9800"
export CAM_HUB_PUBLIC="http://<SERVER_HOST>:9800"
setsid nohup python3 -u server.py --host 0.0.0.0 --port 8090 >/tmp/web.log 2>&1 </dev/null &
sleep 2
echo "web launcher done"
