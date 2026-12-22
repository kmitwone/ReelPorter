@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ==========================================
echo   ReelPorter - 首次安装
echo ==========================================
echo.

where python >nul 2>nul
if errorlevel 1 (
  echo [错误] 没有检测到 Python。
  echo 请先安装 Python 3.10 或更高版本：https://www.python.org/downloads/
  echo 安装时务必勾选 "Add python.exe to PATH"。
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo [1/4] 创建虚拟环境 .venv ...
  python -m venv .venv
  if errorlevel 1 (
    echo [错误] 虚拟环境创建失败。
    pause
    exit /b 1
  )
) else (
  echo [1/4] 已存在虚拟环境，跳过创建。
)

echo [2/4] 安装 Python 依赖（首次需要几分钟，请保持联网）...
".venv\Scripts\python.exe" -m pip install --upgrade pip setuptools wheel -q
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
  echo.
  echo [提示] 直连安装失败，尝试使用清华镜像重试一次...
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
  if errorlevel 1 (
    echo [错误] 依赖安装失败，请检查网络后重试。
    pause
    exit /b 1
  )
)

echo [3/4] 安装浏览器组件（TikTok 相关功能需要）...
".venv\Scripts\python.exe" -m playwright install chromium 2>nul
if errorlevel 1 echo     Playwright 浏览器安装跳过；如果本机装有 Chrome 或 Edge，程序会自动使用它们。

echo [4/4] 检查 FFmpeg（合并视频时需要）...
where ffmpeg >nul 2>nul
if errorlevel 1 (
  echo     [提示] 没有检测到 FFmpeg。单条下载不受影响；
  echo             "合并为一部" 需要它，可放到 tools\ffmpeg.exe 或安装到系统 PATH。
) else (
  echo     已检测到 FFmpeg。
)

echo.
echo 安装完成。双击 start.bat 即可启动。
pause
