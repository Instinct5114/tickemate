FROM python:3.11-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PYTHONDONTWRITEBYTECODE=1

# 用国内镜像加速；依赖均为预编译 wheel，无需 build-essential，故跳过 apt 安装
RUN pip config set global.index-url https://mirrors.tencent.com/pypi/simple/

COPY requirements.txt requirements-dev.txt requirements-full.txt ./
RUN pip install --no-cache-dir -r requirements-full.txt

COPY . .

# 密钥不进镜像，运行时用 --env-file .env 注入
EXPOSE 8000 8501
CMD ["uvicorn", "src.api:app", "--host", "0.0.0.0", "--port", "8000"]
