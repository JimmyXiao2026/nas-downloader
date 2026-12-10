@echo off
chcp 65001 >nul
title NAS 下载器 · 一键发布
cd /d "%~dp0"

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
  where python >nul 2>nul && set "PY=python"
)
if not defined PY (
  echo 找不到 Python，请先安装 Python 3.8 以上版本并勾选 Add to PATH。
  pause
  exit /b 1
)

%PY% "%~dp0deploy.py" %*
echo.
pause