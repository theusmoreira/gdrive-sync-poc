#!/usr/bin/env bash
# Gera GDriveSync.exe para Windows usando Docker + Wine + PyInstaller.
# Requer: Docker instalado e rodando.
# Saída: dist/windows/GDriveSync.exe

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DIST_DIR="$SCRIPT_DIR/dist/windows"

echo "==> Gerando GDriveSync.exe para Windows..."

docker run --rm \
  -v "$SCRIPT_DIR:/src/" \
  cdrx/pyinstaller-windows:python3 \
  "pip install -r requirements.txt && pyinstaller --clean sync_app.spec"

# O container salva em /src/dist/Windows — renomeia para minúsculo
if [ -d "$SCRIPT_DIR/dist/Windows" ]; then
  mv "$SCRIPT_DIR/dist/Windows" "$DIST_DIR"
fi

echo ""
echo "==> Pronto! Binário gerado em:"
echo "    $DIST_DIR/GDriveSync.exe"
echo ""
echo "==> Para usar:"
echo "    1. Copie GDriveSync.exe para o Windows"
echo "    2. Execute — um wizard pedirá a pasta e a URL da API"
echo "    3. O ícone aparece na bandeja do sistema (canto inferior direito)"
echo ""
echo "==> Variáveis de ambiente (alternativa ao wizard):"
echo "    Não são necessárias — tudo é configurado pela interface gráfica."
echo "    O config fica salvo em: %USERPROFILE%\\.gdrive\\config.json"
