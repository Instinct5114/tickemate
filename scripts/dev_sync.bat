@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0.."

set "COMPOSE=-f docker-compose.yml -f docker-compose.dev.yml"
set "BASE_URL=http://127.0.0.1:8000"
set "ACTION=%~1"
if "%ACTION%"=="" set "ACTION=start"

if /i "%ACTION%"=="start"   goto :start
if /i "%ACTION%"=="reindex" goto :reindex
if /i "%ACTION%"=="status"  goto :status
if /i "%ACTION%"=="stop"    goto :stop
echo 未知参数: %ACTION%
echo 用法: scripts\dev_sync.bat [start^|reindex^|status^|stop]
exit /b 1

:start
echo === 启动开发同步模式（本地文件夹 ^<^-> Docker 容器）===
docker compose %COMPOSE% up -d
if errorlevel 1 exit /b 1
echo 等待服务就绪...
for /L %%i in (1,1,30) do (
    curl -s -m 2 "%BASE_URL%/health" >nul 2>nul
    if not errorlevel 1 goto :ready
    timeout /t 2 /nobreak >nul
)
echo 警告：60 秒内未就绪，执行 docker compose %COMPOSE% logs api 查看原因
exit /b 1

:ready
echo.
echo === 当前服务状态 ===
curl -s "%BASE_URL%/health"
echo.
echo.
echo [OK] 同步已生效：修改本地 src\ / ui\ / data\kb\ 下的文件，Docker 会自动热重载
echo      改知识库 md 后执行一次：scripts\dev_sync.bat reindex
echo      改完提交推送：git add -A ^&^& git commit -m "..." ^&^& git push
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
