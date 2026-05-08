#!/usr/bin/env bash
# Gera watcher.exe para Windows usando Docker + Wine + PyInstaller.
# Requer: Docker instalado e rodando.
# Saída: dist/windows/watcher.exe

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DIST_DIR="$SCRIPT_DIR/dist/windows"

echo "==> Gerando watcher.exe para Windows..."

docker run --rm \
  -v "$SCRIPT_DIR:/src/" \
  cdrx/pyinstaller-windows:python3 \
  "pip install -r requirements.txt && pyinstaller --onefile --name watcher --clean watcher.py"

# O container salva em /src/dist/Windows — renomeia para minúsculo
if [ -d "$SCRIPT_DIR/dist/Windows" ]; then
  mv "$SCRIPT_DIR/dist/Windows" "$DIST_DIR"
fi

echo ""
echo "==> Pronto! Binário gerado em:"
echo "    $DIST_DIR/watcher.exe"
echo ""
echo "==> Para rodar no Windows, configure as variáveis de ambiente:"
echo "    set API_URL=http://seu-servidor:8000"
echo "    set WATCH_DIR=C:\\Users\\voce\\DriveSync"
echo "    watcher.exe"
