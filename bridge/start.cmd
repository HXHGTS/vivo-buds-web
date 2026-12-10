@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

set "PY="
py -3 -c "import sys" >nul 2>nul && set "PY=py -3"
if not defined PY (
  python -c "import sys" >nul 2>nul && set "PY=python"
)
if not defined PY (
  if exist "D:\AgentDir\CherryStudio\Toolchain\mise\uv-python\cpython-3.12-windows-x86_64-none\python.exe" (
    set "PY=D:\AgentDir\CherryStudio\Toolchain\mise\uv-python\cpython-3.12-windows-x86_64-none\python.exe"
  )
)
if not defined PY (
  echo [x] Python 3 not found.
  pause
  exit /b 1
)

echo Using Python: %PY%
echo.
%PY% "%~dp0bridge.py" %*
echo.
pause
