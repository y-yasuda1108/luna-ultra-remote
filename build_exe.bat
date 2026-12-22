@echo off
rem ============================================================
rem  LunaTool.exe builder (double-click this file)
rem  Builds dist\LunaTool.exe with PyInstaller (onefile, windowed).
rem  Requires: Python 3.10+ installed with the py launcher.
rem  First run downloads PyInstaller/bleak/cryptography/onnxruntime.
rem ============================================================
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python launcher ^(py^) not found.
  echo Install Python from https://www.python.org/downloads/ and retry.
  pause
  exit /b 1
)

echo Installing build dependencies...
py -m pip install --upgrade pyinstaller bleak cryptography numpy onnxruntime
if errorlevel 1 (
  echo [ERROR] pip install failed. Check your internet connection.
  pause
  exit /b 1
)

set "FFMPEG_ARG="
if exist "%~dp0ffmpeg.exe" (
  echo Found ffmpeg.exe - it will be bundled into LunaTool.exe.
  set "FFMPEG_ARG=--add-binary ffmpeg.exe;."
) else (
  echo NOTE: ffmpeg.exe not in this folder - not bundled.
  echo       Preview needs ffmpeg: winget install Gyan.FFmpeg
  echo       or place ffmpeg.exe next to LunaTool.exe later.
)

echo Building LunaTool.exe ...
py -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name LunaTool ^
  --icon luna.ico ^
  --add-data "luna.ico;." ^
  --add-data "luna.png;." ^
  --collect-all bleak ^
  --collect-all onnxruntime ^
  --hidden-import winrt.windows.devices.bluetooth ^
  --hidden-import winrt.windows.devices.bluetooth.genericattributeprofile ^
  --hidden-import winrt.windows.devices.enumeration ^
  --hidden-import winrt.windows.foundation ^
  --hidden-import winrt.windows.storage.streams ^
  --hidden-import luna_ai ^
  --hidden-import luna_control ^
  --hidden-import luna_extras ^
  --hidden-import luna_files ^
  --hidden-import luna_ideas ^
  --hidden-import luna_paths ^
  --hidden-import luna_preview ^
  --hidden-import luna_remote ^
  --hidden-import luna_stream ^
  --hidden-import luna_tool ^
  --hidden-import luna_tracking ^
  --hidden-import luna_update ^
  --hidden-import cryptography.hazmat.primitives.asymmetric.ec ^
  --hidden-import cryptography.hazmat.primitives.serialization ^
  --hidden-import cryptography.hazmat.primitives.ciphers.aead ^
  --hidden-import numpy ^
  --hidden-import onnxruntime ^
  %FFMPEG_ARG% ^
  luna_gui.py
if errorlevel 1 (
  echo [ERROR] PyInstaller build failed. See messages above.
  pause
  exit /b 1
)

echo.
echo ============================================================
echo  Done: dist\LunaTool.exe
echo  Copy LunaTool.exe anywhere and double-click to run.
echo  Settings (luna_config.json, presets, shotlist, log etc.) are saved
echo  in %LOCALAPPDATA%\LunaTool
echo  (fixed folder). On first run, an existing luna_config.json next to
echo  the exe or in Downloads\luna-tool* folders is migrated automatically.
echo ============================================================
pause
endlocal
