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
  echo [x] 找不到可用的 Python 3。装一个，或用 --mac 参数手动指定。
  pause
  exit /b 1
)

echo 使用解释器：%PY%
echo.
%PY% "%~dp0bridge.py" %*
echo.
pause
