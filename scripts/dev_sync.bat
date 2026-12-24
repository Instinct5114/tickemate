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
echo Unknown action: %ACTION%
echo Usage: scripts\dev_sync.bat [start^|update^|reindex^|status^|stop^|deps]
exit /b 1

:start
echo === Dev sync: local folder hot-reload into Docker with local PG/Redis image ===
call :fix_eol
REM Build then up in two steps: up --build makes Compose resolve tickemate:dev
REM against docker.io/library/tickemate:dev and print a false Error when offline.
docker compose %COMPOSE% build
if errorlevel 1 goto :up_failed
docker compose %COMPOSE% up -d
if errorlevel 1 goto :up_failed
echo Waiting for service...
for /L %%i in (1,1,30) do (
    curl -s -m 2 "%BASE_URL%/health" >nul 2>nul
    if not errorlevel 1 goto :ready
    timeout /t 2 /nobreak >nul
)
echo Warning: not ready within 60s, run: docker compose %COMPOSE% logs api
exit /b 1

:up_failed
echo [ERROR] Container startup or health check failed. Recent api logs:
docker compose %COMPOSE% logs --tail 80 api
echo Check: docker compose %COMPOSE% ps, make sure postgres and redis are Healthy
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
echo === Sync working directory via Git, no unzip ===
set "OLD_SHA="
for /f "delims=" %%i in ('git rev-parse HEAD') do set "OLD_SHA=%%i"
git pull --ff-only
if errorlevel 1 (
    echo Pull failed. Check:
    echo   1. Could not connect / timeout: local network or proxy
    echo   2. local changes / diverged: run git status first
    exit /b 1
)
call :fix_eol
set "NEED_BUILD=0"
docker image inspect tickemate:dev >nul 2>nul
if errorlevel 1 set "NEED_BUILD=1"
REM Do not put a for /f in ('...') inside an if block: cmd misparses the ')'.
REM Use goto to skip instead.
if not defined OLD_SHA goto :after_diff
for /f "delims=" %%f in ('git diff --name-only %OLD_SHA% HEAD ^| findstr /I /C:"Dockerfile" /C:"requirements" /C:"docker-compose"') do set "NEED_BUILD=1"
:after_diff
if "%NEED_BUILD%"=="1" (
    echo === Dependency or image changed, rebuilding local image ===
    docker compose %COMPOSE% build
    if errorlevel 1 goto :up_failed
)
docker compose %COMPOSE% up -d
if errorlevel 1 goto :up_failed
echo === Waiting for hot reload ===
curl -s -m 2 "%BASE_URL%/health" >nul 2>nul
if not errorlevel 1 (
    curl -s -X POST "%BASE_URL%/kb/reindex" >nul 2>nul
    echo === Current service status ===
    curl -s "%BASE_URL%/health"
    echo.
    echo [OK] Synced to local working directory, hot reload done
    exit /b 0
)
echo [HINT] Code updated but service is not running; run: scripts\dev_sync.bat start
exit /b 0

:reindex
echo === Hot rebuild knowledge base index ===
curl -s -X POST "%BASE_URL%/kb/reindex"
echo.
exit /b 0

:status
echo === Service status ===
curl -s "%BASE_URL%/health"
echo.
echo === git status ===
git status -sb
exit /b 0

:stop
echo === Stop dev sync containers ===
docker compose %COMPOSE% down
exit /b 0

:deps
echo === Install host Python drivers for real PostgreSQL + Redis ===
python -m pip install -r requirements-dev.txt
if errorlevel 1 exit /b 1
python scripts\check_prod_deps.py
exit /b %errorlevel%

:fix_eol
REM Windows git may check out .sh as CRLF, breaking container shebang with bash\r.
REM Disable autocrlf for this repo and convert existing .sh back to LF;
REM Dockerfile sed is the fallback when python is unavailable.
git config --local core.autocrlf false
where python >nul 2>nul
if not errorlevel 1 python scripts\fix_eol.py
exit /b 0
