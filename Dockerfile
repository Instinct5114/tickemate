# syntax=docker/dockerfile:1
FROM python:3.11-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PYTHONDONTWRITEBYTECODE=1

# 用国内镜像加速；依赖均为预编译 wheel，无需 build-essential，故跳过 apt 安装
RUN pip config set global.index-url https://mirrors.tencent.com/pypi/simple/

COPY requirements.txt requirements-dev.txt requirements-full.txt requirements-prod.txt ./
# requirements-prod.txt 装进镜像：psycopg / psycopg-pool / redis /
# langgraph-checkpoint-postgres。否则容器里即使配了 DATABASE_URL 也会
# 静默降级 SQLite，无法连 compose 起的真实 PG/Redis。
RUN pip install --no-cache-dir -r requirements-full.txt -r requirements-prod.txt

COPY . .

# 知识库种子：data/ 是挂载卷，会遮蔽镜像内的 /app/data/kb，
# 所以另存一份到 /opt/kb-seed，宿主机目录为空时由 entrypoint 补回。
# Windows 上 git clone 可能把 .sh 检出成 CRLF（shebang 变成 #!/usr/bin/env bash\r，
# 容器直接 env: 'bash\r': No such file or directory）。构建时强制转 LF 并授权，
# 保证即使宿主机文件是 CRLF，镜像内 entrypoint 也能正常执行。
RUN cp -a data/kb /opt/kb-seed && \
    sed -i 's/\r$//' docker/entrypoint.sh scripts/*.sh && \
    chmod +x docker/entrypoint.sh scripts/*.sh

# 构建信息：容器内能直接看到"这个镜像是哪次提交打的"，
# 排查"我改了代码怎么没生效"时，第一个该问的就是这个。
ARG GIT_SHA=unknown
ARG BUILD_TIME=unknown
ENV GIT_SHA=${GIT_SHA} BUILD_TIME=${BUILD_TIME}

# 密钥不进镜像，运行时用 env_file / --env-file 注入
EXPOSE 8000 8501

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=4).status==200 else 1)"

# 显式用 bash 调用，绕开 shebang 行尾解析（与上面的 sed 构成双保险）
ENTRYPOINT ["bash", "/app/docker/entrypoint.sh"]
CMD ["uvicorn", "src.api:app", "--host", "0.0.0.0", "--port", "8000"]
