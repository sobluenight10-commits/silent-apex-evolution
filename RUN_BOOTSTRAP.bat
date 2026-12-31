@echo off
chcp 65001 >nul
cd /d "%~dp0"
where node >nul 2>nul
if errorlevel 1 (
  echo Node.js가 필요합니다. https://nodejs.org 에서 LTS를 설치하세요.
  pause
  exit /b 1
)
node "bootstrap\bootstrap.js"
pause
