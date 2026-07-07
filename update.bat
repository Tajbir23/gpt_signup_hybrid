@echo off
REM gpt_signup_hybrid — 1-click update (Windows): git pull → rebuild → start.
REM Chạy trong repo đã clone. Double-click hoặc: update.bat
REM Lần đầu: git clone https://github.com/Tajbir23/gpt_signup_hybrid.git
REM Giữ nguyên .env, runtime\, .venv\ (gitignore — reset --hard không đụng).

setlocal
cd /d "%~dp0"

where git >nul 2>nul
if errorlevel 1 (
    echo ERROR: chua cai git. Tai: https://git-scm.com/download/win
    exit /b 1
)
if not exist ".git" (
    echo ERROR: khong phai git clone ^(thieu .git^).
    echo   Clone truoc: git clone https://github.com/Tajbir23/gpt_signup_hybrid.git
    exit /b 1
)

for /f "delims=" %%b in ('git rev-parse --abbrev-ref HEAD 2^>nul') do set "BRANCH=%%b"
if "%BRANCH%"=="" set "BRANCH=main"
if "%BRANCH%"=="HEAD" set "BRANCH=main"

echo ═══════════════════════════════════════════════════════════
echo   gpt_signup_hybrid — UPDATE ^(pull + rebuild^)
echo   branch: %BRANCH%
echo   giu: .env, runtime\, .venv ^(gitignore^)
echo ═══════════════════════════════════════════════════════════

echo [pull] fetch + reset --hard origin/%BRANCH% ...
git fetch --prune origin %BRANCH% || exit /b 1
git reset --hard origin/%BRANCH% || exit /b 1

echo [build] chay setup.bat ...
call "%~dp0setup.bat"
