#!/usr/bin/env bash
# 启动演示服务
set -e
cd "$(dirname "$0")"
PY="${PY:-/Users/apple/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/bin/python3}"
[ -x "$PY" ] || PY=python3
exec "$PY" server.py --port "${PORT:-8090}"
