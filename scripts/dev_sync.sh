#!/usr/bin/env bash
# 开发同步模式一键脚本（Linux / macOS）
# 用法：bash scripts/dev_sync.sh [start|reindex|status|stop]
set -euo pipefail
cd "$(dirname "$0")/.."

COMPOSE="docker compose -f docker-compose.yml -f docker-compose.dev.yml"
BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
ACTION="${1:-start}"

case "$ACTION" in
  start)
    echo "=== 启动开发同步模式（本地文件夹 <-> Docker 容器）==="
    $COMPOSE up -d
    echo "等待服务就绪..."
    for _ in $(seq 1 30); do
      if curl -sf -m 2 "$BASE_URL/health" >/dev/null 2>&1; then
        echo "=== 当前服务状态 ==="
        curl -s "$BASE_URL/health"; echo
        echo "[OK] 同步已生效：修改本地 src/ ui/ data/kb/ 下的文件，Docker 会自动热重载"
        echo "     改知识库 md 后执行一次：bash scripts/dev_sync.sh reindex"
        echo "     改完提交推送：git add -A && git commit -m '...' && git push"
        exit 0
      fi
      sleep 2
    done
    echo "警告：60 秒内未就绪，执行 $COMPOSE logs api 查看原因" >&2
    exit 1
    ;;
  reindex)
    echo "=== 热重建知识库索引 ==="
    curl -s -X POST "$BASE_URL/kb/reindex"; echo
    ;;
  status)
    echo "=== 服务状态 ==="
    curl -s "$BASE_URL/health"; echo
    echo "=== git 状态 ==="
    git status -sb
    ;;
  stop)
    echo "=== 停止开发同步容器 ==="
    $COMPOSE down
    ;;
  *)
    echo "未知参数: $ACTION" >&2
    echo "用法: bash scripts/dev_sync.sh [start|reindex|status|stop]" >&2
    exit 1
    ;;
esac
