#!/usr/bin/env bash
# 开发模式启动脚本：在仓库根目录直接运行 Python 服务。
set -euo pipefail
cd "$(dirname "$0")"
exec python3 -m app.server "$@"
