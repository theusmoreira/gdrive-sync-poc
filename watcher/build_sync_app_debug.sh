#!/usr/bin/env bash
# Gera GDriveSyncDebug.exe para diagnostico (com console) no Windows.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DIST_DIR="$SCRIPT_DIR/dist/windows"

echo "==> Gerando GDriveSyncDebug.exe (build de diagnostico)..."

docker run --rm \
  -v "$SCRIPT_DIR:/src/" \
  cdrx/pyinstaller-windows:python3 \
  "pip install -r requirements.txt && pyinstaller --clean sync_app_debug.spec"

if [ -d "$SCRIPT_DIR/dist/Windows" ]; then
  mv "$SCRIPT_DIR/dist/Windows" "$DIST_DIR"
fi

echo ""
echo "==> Pronto! Binario de diagnostico em:"
echo "    $DIST_DIR/GDriveSyncDebug.exe"
echo ""
echo "==> No Windows, execute via CMD para ver traceback:"
echo "    GDriveSyncDebug.exe"
