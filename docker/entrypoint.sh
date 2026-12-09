#!/usr/bin/env bash
# 容器启动前的一次性准备：把"跑起来就能用"需要的东西补齐，然后交回 CMD。
# 只做幂等操作，任何一步失败都不阻断启动（客服系统宁可少个优化项，也不能起不来）。
set -u

APP_DIR="${APP_DIR:-/app}"
KB_DIR="${KB_DIR:-$APP_DIR/data/kb}"
KB_SEED="${KB_SEED:-/opt/kb-seed}"

log() { printf '[entrypoint] %s\n' "$*"; }

# ---------------------------------------------------------------- 1. 知识库
# 容器里 ./data 是挂载卷。挂载会**遮蔽**镜像内的 /app/data/kb：
# 宿主机上 data/ 是空的时候，容器里就一个字都读不到，检索直接 0 命中。
# 所以镜像里另存一份种子（/opt/kb-seed），宿主机为空时补回去。
mkdir -p "$KB_DIR"
if [ -z "$(ls -A "$KB_DIR" 2>/dev/null)" ]; then
    if [ -d "$KB_SEED" ] && [ -n "$(ls -A "$KB_SEED" 2>/dev/null)" ]; then
        cp -a "$KB_SEED"/. "$KB_DIR"/ 2>/dev/null \
            && log "知识库为空，已从镜像种子恢复到 $KB_DIR（$(ls -1 "$KB_DIR" | wc -l) 个文件）"
    else
        log "警告：知识库为空且无种子，检索会返回 0 条"
    fi
fi

# ---------------------------------------------------------------- 2. 向量索引
# 索引文件（data/chroma/*.npz）不进镜像：它的文件名带知识库内容指纹，
# 内容一变就得重建，塞进镜像只会造成"镜像里的索引和挂载的知识库对不上"。
# 所以第一次启动时在容器内建一次，之后复用。PRECACHE_KB=0 可跳过。
if [ "${PRECACHE_KB:-1}" != "0" ] \
   && [ -n "${EMBEDDING_API_KEY:-}" ] \
   && [ "${EMBEDDING_BACKEND:-keyword}" != "keyword" ] \
   && ! ls "$APP_DIR"/data/chroma/kb_vectors_*.npz >/dev/null 2>&1; then
    log "未发现向量索引，开始构建（会调用一次 embedding 接口，几十秒）..."
    if python -m scripts.build_kb; then
        log "向量索引构建完成"
    else
        log "向量索引构建失败，服务将以关键词检索启动（/health 里能看到原因）"
    fi
fi

# ---------------------------------------------------------------- 3. 数据目录
mkdir -p "${LOG_DIR:-$APP_DIR/logs}" "$(dirname "${SQLITE_PATH:-$APP_DIR/data/ticket.db}")" 2>/dev/null

# 主进程用 exec 接管 PID 1，保证 docker stop 的 SIGTERM 能直达 uvicorn
exec "$@"
