@echo off
setlocal enabledelayedexpansion
title TokenBouncer Installer
color 0B

echo =====================================================================
echo   TOKENBOUNCER 1-CLICK INSTALLER (WINDOWS)
echo =====================================================================
echo.

:: 1. Check for Python
where python >nul 2>nul
if %ERRORLEVEL% equ 0 (
    echo [OK] Python detected!
    set "PY_CMD=python"
    goto :PYTHON_READY
)

where py >nul 2>nul
if %ERRORLEVEL% equ 0 (
    echo [OK] Python Launcher detected!
    set "PY_CMD=py"
    goto :PYTHON_READY
)

echo [!] Python not detected on your system.
echo Attempting automatic installation via Windows Package Manager (winget)...
echo.

where winget >nul 2>nul
if %ERRORLEVEL% equ 0 (
    echo Downloading and installing Python 3.11 silently...
    winget install Python.Python.3.11 --silent --accept-package-agreements --accept-source-agreements
    if %ERRORLEVEL% equ 0 (
        echo [OK] Python installed successfully!
        set "PATH=%LOCALAPPDATA%\Programs\Python\Python311;%LOCALAPPDATA%\Programs\Python\Python311\Scripts;%PATH%"
        set "PY_CMD=python"
        goto :PYTHON_READY
    )
)

echo.
echo [ERROR] Could not install Python automatically.
echo Please download and install Python from https://python.org (make sure to check 'Add Python to PATH').
pause
exit /b 1

:PYTHON_READY
echo.
echo [1/3] Setting up isolated Python environment...
if not exist ".venv\Scripts\python.exe" (
    %PY_CMD% -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create .venv. Aborting before configuring IDEs.
        pause
        exit /b 1
    )
)

echo [2/3] Installing TokenBouncer core dependencies...
.venv\Scripts\python.exe -m pip install --quiet --upgrade pip
if errorlevel 1 (
    echo [ERROR] Failed to upgrade pip inside .venv. Aborting before configuring IDEs.
    pause
    exit /b 1
)
.venv\Scripts\python.exe -m pip install --quiet -e .
if errorlevel 1 (
    echo [ERROR] Failed to install TokenBouncer dependencies into .venv. Aborting before configuring IDEs.
    pause
    exit /b 1
)
.venv\Scripts\python.exe -c "import tokenbouncer" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Verification failed: .venv\Scripts\python.exe cannot import tokenbouncer. Aborting before configuring IDEs.
    pause
    exit /b 1
)

echo [3/3] Configuring AI Coding Agents (Cursor, Claude, Windsurf, Antigravity)...
.venv\Scripts\python.exe -m tokenbouncer.install
if errorlevel 1 (
    echo [ERROR] TokenBouncer installer failed.
    pause
    exit /b 1
)

echo.
echo =====================================================================
echo   SUCCESS! TokenBouncer is now protecting your AI coding agents.
echo   Restart your editor (Cursor, Claude, Windsurf) to activate!
echo =====================================================================
echo.
pause
