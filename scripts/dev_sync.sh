#!/usr/bin/env bash
# 开发同步模式一键脚本（Linux / macOS）
# 用法：bash scripts/dev_sync.sh [start|update|reindex|status|stop|deps]
set -euo pipefail
cd "$(dirname "$0")/.."

COMPOSE="docker compose -f docker-compose.yml -f docker-compose.dev.yml"
BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
ACTION="${1:-start}"

case "$ACTION" in
  start)
    echo "=== 启动开发同步模式（本地文件夹 <-> Docker 容器，构建含 PG/Redis 驱动的本地镜像）==="
    # 分两步：先 build 再 up。up --build 会让 Compose 先把 tickemate:dev 解析成
    # docker.io/library/tickemate:dev 去远端查 manifest，网络不通就报
    # failed to resolve reference，即使后面构建成功也留下一行吓人的 Error。
    $COMPOSE build || { echo "构建失败" >&2; exit 1; }
    $COMPOSE up -d || { echo "容器启动失败" >&2; $COMPOSE logs --tail 80 api; exit 1; }
    echo "等待服务就绪..."
    for _ in $(seq 1 30); do
      if curl -sf -m 2 "$BASE_URL/health" >/dev/null 2>&1; then
        echo "=== 当前服务状态 ==="
        curl -s "$BASE_URL/health"; echo
        echo "[OK] 同步已生效：修改本地 src/ ui/ data/kb/ 下的文件，Docker 会自动热重载"
        echo "     改知识库 md 后执行一次：bash scripts/dev_sync.sh reindex"
        echo "     同步/升级用 Git：bash scripts/dev_sync.sh update（不解压、不重建容器）"
        echo "     本地改动提交推送：git add -A && git commit -m '...' && git push"
        exit 0
      fi
      sleep 2
    done
    echo "警告：60 秒内未就绪，执行 $COMPOSE logs api 查看原因" >&2
    exit 1
    ;;
  update)
    echo "=== 用 Git 同步工作目录（不解压）==="
    OLD_SHA="$(git rev-parse HEAD 2>/dev/null || true)"
    if ! git pull --ff-only; then
      echo "拉取失败。请按报错区分：" >&2
      echo "  1. 若出现 Could not connect to github.com / timeout：本机网络问题，检查代理后重试" >&2
      echo "  2. 若出现 local changes / diverged：先 git status 处理未提交改动或历史分叉" >&2
      exit 1
    fi
    NEED_BUILD=0
    docker image inspect tickemate:dev >/dev/null 2>&1 || NEED_BUILD=1
    NEW_SHA="$(git rev-parse HEAD 2>/dev/null || true)"
    if [ -n "$OLD_SHA" ] && [ "$OLD_SHA" != "$NEW_SHA" ] \
       && git diff --name-only "$OLD_SHA" "$NEW_SHA" | grep -qE 'Dockerfile|requirements|docker-compose'; then
      NEED_BUILD=1
    fi
    if [ "$NEED_BUILD" = "1" ]; then
      echo "=== 依赖或镜像有变化，重建本地镜像（含 PG/Redis 驱动）==="
      $COMPOSE build || { echo "构建失败" >&2; exit 1; }
    fi
    $COMPOSE up -d || { echo "容器启动失败" >&2; $COMPOSE logs --tail 80 api; exit 1; }
    echo "=== 等待热重载 ==="
    for _ in $(seq 1 15); do
      if curl -sf -m 2 "$BASE_URL/health" >/dev/null 2>&1; then
        curl -s -X POST "$BASE_URL/kb/reindex" >/dev/null 2>&1 || true
        echo "=== 当前服务状态 ==="
        curl -s "$BASE_URL/health"; echo
        echo "[OK] 已同步到本地工作目录，容器自动热重载完成"
        exit 0
      fi
      sleep 1
    done
    echo "[提示] 代码已更新，但服务未运行；先执行 bash scripts/dev_sync.sh start" >&2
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
  deps)
    echo "=== Install host Python drivers for real PostgreSQL + Redis ==="
    python3 -m pip install -r requirements-dev.txt
    python3 scripts/check_prod_deps.py
    ;;
  *)
    echo "未知参数: $ACTION" >&2
    echo "用法: bash scripts/dev_sync.sh [start|update|reindex|status|stop|deps]" >&2
    exit 1
    ;;
esac
