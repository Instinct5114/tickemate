@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0.."

set "COMPOSE=-f docker-compose.yml -f docker-compose.dev.yml"
set "BASE_URL=http://127.0.0.1:8000"
set "ACTION=%~1"
if "%ACTION%"=="" set "ACTION=start"

if /i "%ACTION%"=="start"   goto :start
if /i "%ACTION%"=="update"  goto :update
if /i "%ACTION%"=="reindex" goto :reindex
if /i "%ACTION%"=="status"  goto :status
if /i "%ACTION%"=="stop"    goto :stop
if /i "%ACTION%"=="deps"    goto :deps
echo 未知参数: %ACTION%
echo 用法: scripts\dev_sync.bat [start^|update^|reindex^|status^|stop^|deps]
exit /b 1

:start
echo === 启动开发同步模式（本地文件夹 ^<^-> Docker 容器，构建含 PG/Redis 驱动的本地镜像）===
call :fix_eol
REM 分两步：先 build 再 up。用 up --build 时 Compose 会先尝试把 tickemate:dev
REM 解析成 docker.io/library/tickemate:dev 去远端查 manifest，网络不通就报
REM failed to resolve reference，即使后面构建成功也留下一行吓人的 Error。
docker compose %COMPOSE% build
if errorlevel 1 goto :up_failed
docker compose %COMPOSE% up -d
if errorlevel 1 goto :up_failed
echo 等待服务就绪...
for /L %%i in (1,1,30) do (
    curl -s -m 2 "%BASE_URL%/health" >nul 2>nul
    if not errorlevel 1 goto :ready
    timeout /t 2 /nobreak >nul
)
echo 警告：60 秒内未就绪，执行 docker compose %COMPOSE% logs api 查看原因
exit /b 1

:up_failed
echo [错误] 容器启动或健康检查未通过，下面是 api 最近日志：
docker compose %COMPOSE% logs --tail 80 api
echo 排查：docker compose %COMPOSE% ps 看状态，确认 postgres/redis 为 Healthy
exit /b 1

:ready
echo.
echo === Current service status ===
curl -s "%BASE_URL%/health"
echo.
echo.
echo [OK] Dev sync is active: local src/ ui/ data/kb/ hot-reload into Docker.
echo      After editing KB md files, run: scripts\dev_sync.bat reindex
echo      To sync/upgrade from Git, run: scripts\dev_sync.bat update
echo      After committing local changes, run: scripts\dev_sync.bat update
exit /b 0

:update
echo === 用 Git 同步工作目录（不解压）===
set "OLD_SHA="
for /f "delims=" %%i in ('git rev-parse HEAD') do set "OLD_SHA=%%i"
git pull --ff-only
if errorlevel 1 (
    echo 拉取失败。请按报错区分：
    echo   1. 若出现 Could not connect to github.com / timeout：本机网络问题，检查代理后重试
    echo   2. 若出现 local changes / diverged：先执行 git status 处理未提交改动或历史分叉
    exit /b 1
)
call :fix_eol
set "NEED_BUILD=0"
docker image inspect tickemate:dev >nul 2>nul
if errorlevel 1 set "NEED_BUILD=1"
REM for /f 的 in 单引号括号绝不能放进 if 的圆括号块里，cmd 会把那个右括号
REM 当命令执行，报 is not recognized as an internal or external command。
REM 所以这里用 goto 跳过，而不是用括号包起来。
if not defined OLD_SHA goto :after_diff
for /f "delims=" %%f in ('git diff --name-only %OLD_SHA% HEAD ^| findstr /I /C:"Dockerfile" /C:"requirements" /C:"docker-compose"') do set "NEED_BUILD=1"
:after_diff
if "%NEED_BUILD%"=="1" (
    echo === 依赖或镜像有变化，重建本地镜像 ===
    docker compose %COMPOSE% build
    if errorlevel 1 goto :up_failed
)
docker compose %COMPOSE% up -d
if errorlevel 1 goto :up_failed
echo === 等待热重载 ===
curl -s -m 2 "%BASE_URL%/health" >nul 2>nul
if not errorlevel 1 (
    curl -s -X POST "%BASE_URL%/kb/reindex" >nul 2>nul
    echo === Current service status ===
    curl -s "%BASE_URL%/health"
    echo.
    echo [OK] 已同步到本地工作目录，容器自动热重载完成
    exit /b 0
)
echo [提示] 代码已更新，但服务未运行；先执行 scripts\dev_sync.bat start
exit /b 0

:reindex
echo === 热重建知识库索引 ===
curl -s -X POST "%BASE_URL%/kb/reindex"
echo.
exit /b 0

:status
echo === 服务状态 ===
curl -s "%BASE_URL%/health"
echo.
echo === git 状态 ===
git status -sb
exit /b 0

:stop
echo === 停止开发同步容器 ===
docker compose %COMPOSE% down
exit /b 0

:deps
echo === Install host Python drivers for real PostgreSQL + Redis ===
python -m pip install -r requirements-dev.txt
if errorlevel 1 exit /b 1
python scripts\check_prod_deps.py
exit /b %errorlevel%

:fix_eol
REM Windows git 默认可能把 .sh 检出为 CRLF，导致容器 shebang 报 bash\r 并 127 重启。
REM 关掉本仓库 autocrlf 并把现有 .sh 就地转回 LF；无 python 时由 Dockerfile 的 sed 兜底。
git config --local core.autocrlf false
where python >nul 2>nul
if not errorlevel 1 python scripts\fix_eol.py
exit /b 0
