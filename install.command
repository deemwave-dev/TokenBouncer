#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

clear
echo "====================================================================="
echo "  TOKENBOUNCER 1-CLICK INSTALLER (macOS)"
echo "====================================================================="
echo ""

# 1. Check for Python 3
if command -v python3 >/dev/null 2>&1; then
    PY_CMD="python3"
    echo "[OK] Found $(python3 --version)"
else
    echo "[!] Python 3 not detected. Attempting to trigger macOS developer tools..."
    xcode-select --install
    echo "Please finish the Apple developer tools prompt and run install.command again."
    read -p "Press [Enter] to exit..."
    exit 1
fi

echo ""
echo "[1/3] Setting up isolated Python environment..."
VENV_PY=".venv/bin/python"
if [ ! -x "$VENV_PY" ]; then
    "$PY_CMD" -m venv .venv || {
        echo "[!] Failed to create .venv. Aborting before configuring IDEs."
        exit 1
    }
fi

if [ ! -x "$VENV_PY" ]; then
    echo "[!] Virtualenv Python executable not found at $VENV_PY. Aborting."
    exit 1
fi

echo "[2/3] Installing TokenBouncer core dependencies..."
"$VENV_PY" -m pip install --quiet --upgrade pip || {
    echo "[!] Failed to upgrade pip inside .venv. Aborting before configuring IDEs."
    exit 1
}
"$VENV_PY" -m pip install --quiet -e . || {
    echo "[!] Failed to install TokenBouncer dependencies into .venv. Aborting before configuring IDEs."
    exit 1
}
"$VENV_PY" -c "import tokenbouncer" >/dev/null 2>&1 || {
    echo "[!] Verification failed: $VENV_PY cannot import tokenbouncer. Aborting before configuring IDEs."
    exit 1
}

echo "[3/3] Configuring AI Coding Agents (Cursor, Claude, Windsurf)..."
"$VENV_PY" -m tokenbouncer.install || {
    echo "[!] TokenBouncer installer failed."
    exit 1
}

echo ""
echo "====================================================================="
echo "  SUCCESS! TokenBouncer is now protecting your AI coding agents."
echo "  Restart your editor (Cursor, Claude, Windsurf) to activate!"
echo "====================================================================="
echo ""
