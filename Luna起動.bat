@echo off
rem ============================================================
rem  LunaTool GUI launcher (double-click this file)
rem  No need to open PowerShell or cd anywhere.
rem  Works both at the zip root and inside the luna-tool folder.
rem  Settings are saved in %LOCALAPPDATA%\LunaTool (fixed folder),
rem  so re-extracting a new zip keeps your pairing.
rem ============================================================
setlocal
cd /d "%~dp0"
if exist "luna-tool\luna_gui.py" cd /d "luna-tool"
if not exist "luna_gui.py" goto notfound

rem Prefer the no-console launcher (pyw / pythonw), fall back to py / python.
where pyw >nul 2>nul
if not errorlevel 1 goto run_pyw
where pythonw >nul 2>nul
if not errorlevel 1 goto run_pythonw
where py >nul 2>nul
if not errorlevel 1 goto run_py
where python >nul 2>nul
if not errorlevel 1 goto run_python
goto nopython

:run_pyw
start "" pyw luna_gui.pyw
exit /b 0

:run_pythonw
start "" pythonw luna_gui.pyw
exit /b 0

:run_py
py luna_gui.py
if errorlevel 1 pause
exit /b

:run_python
python luna_gui.py
if errorlevel 1 pause
exit /b

:notfound
echo [ERROR] luna_gui.py not found next to this .bat file.
echo Extract the whole zip first, then double-click this file
echo in the extracted folder.
pause
exit /b 1

:nopython
echo [ERROR] Python not found.
echo Install Python from https://www.python.org/downloads/
echo ^(check "py launcher" during install^), then retry.
pause
exit /b 1
