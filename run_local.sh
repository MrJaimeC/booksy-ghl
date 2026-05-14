#!/usr/bin/env bash
# run_local.sh — setup + prueba en local del scraper Booksy → GHL
#
# Qué hace:
#   1. Crea venv si no existe.
#   2. Instala requirements y Chromium de Playwright.
#   3. Verifica que .env exista (si no, lo crea desde .env.example y avisa).
#   4. Si no hay storage_state.json, lanza init_session.py para que te logues a mano
#      con Chrome real (perfil persistente: ./chrome_profile).
#   5. Ejecuta booksy_to_ghl.py en modo --no-ghl --days 3 para validar el scraping.
#
# Uso:
#   cd ~/proyectos/booksy-ghl
#   bash run_local.sh
#
# Si todo va bien, abre el CSV resultante (ruta que imprime al final).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

info()  { echo -e "${GREEN}▶${NC} $*"; }
warn()  { echo -e "${YELLOW}⚠${NC} $*"; }
error() { echo -e "${RED}✖${NC} $*" >&2; }

# 1. Python
if ! command -v python3 >/dev/null 2>&1; then
  error "Python 3 no encontrado. Instálalo (brew install python3)."
  exit 1
fi
PY_VER=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
info "Python $PY_VER detectado."

# 2. venv
if [ ! -d "venv" ]; then
  info "Creando venv…"
  python3 -m venv venv
fi
# shellcheck disable=SC1091
source venv/bin/activate

# 3. dependencias
if [ ! -f "venv/.deps_installed" ] || [ requirements.txt -nt venv/.deps_installed ]; then
  info "Instalando requirements…"
  pip install --quiet --upgrade pip
  pip install --quiet -r requirements.txt
  info "Instalando Chromium de Playwright (fallback por si no hay Chrome real)…"
  python -m playwright install chromium
  touch venv/.deps_installed
else
  info "Dependencias ya instaladas."
fi

# 4. .env
if [ ! -f ".env" ]; then
  if [ -f ".env.example" ]; then
    cp .env.example .env
    chmod 600 .env
    warn "He creado .env desde .env.example."
    warn "Edítalo y rellena BOOKSY_PASSWORD (y opcionalmente GHL_WEBHOOK_URL)."
    warn "Luego vuelve a lanzar: bash run_local.sh"
    exit 1
  else
    error ".env.example no existe. ¿Estás en la carpeta correcta?"
    exit 1
  fi
fi

# Cargar .env
set -a
# shellcheck disable=SC1091
source .env
set +a

STORAGE_PATH="${STORAGE_STATE_PATH:-$SCRIPT_DIR/storage_state.json}"
# Si la ruta apunta a /opt/booksy (servidor), úsala localmente bajo ./storage_state.json
case "$STORAGE_PATH" in
  /opt/*) STORAGE_PATH="$SCRIPT_DIR/storage_state.json" ;;
esac

USER_DATA_DIR="${BOOKSY_USER_DATA_DIR:-$SCRIPT_DIR/chrome_profile}"
case "$USER_DATA_DIR" in
  /opt/*) USER_DATA_DIR="$SCRIPT_DIR/chrome_profile" ;;
esac

CHROME_CHANNEL="${BOOKSY_CHROME_CHANNEL:-chrome}"

# Si Chrome real no está, avisamos pero seguimos (se cae a Chromium bundled).
if [ "$CHROME_CHANNEL" = "chrome" ]; then
  if [ ! -d "/Applications/Google Chrome.app" ] && ! command -v google-chrome >/dev/null 2>&1; then
    warn "BOOKSY_CHROME_CHANNEL=chrome pero no encuentro Google Chrome instalado."
    warn "Instálalo (https://www.google.com/chrome/) o pon BOOKSY_CHROME_CHANNEL= vacío en .env."
    warn "De momento se intentará igual; si falla caerá a Chromium bundled."
  fi
fi

# 5. storage_state + perfil persistente
if [ ! -f "$STORAGE_PATH" ]; then
  warn "No existe $STORAGE_PATH ni perfil persistente."
  info "Voy a abrir Chrome real para que te logues a mano en Booksy."
  info "Cuando veas el calendario, vuelve a esta terminal y pulsa Enter."
  echo
  python init_session.py \
    --output "$STORAGE_PATH" \
    --user-data-dir "$USER_DATA_DIR" \
    --channel "$CHROME_CHANNEL"
fi

if [ ! -f "$STORAGE_PATH" ]; then
  error "Sigue sin existir $STORAGE_PATH. Aborto."
  exit 1
fi

# 6. prueba sin enviar a GHL — IMPORTANTE: pasamos --headful en local
#    porque DataDome detecta headless aunque le metas stealth. Para el
#    cron en Linux usaremos Xvfb (ver INSTALL.md).
info "Lanzando scraping de prueba (--no-ghl --days 3 --headful)…"
echo
python booksy_to_ghl.py \
  --no-ghl --days 3 \
  --headful \
  --storage-state "$STORAGE_PATH" \
  --user-data-dir "$USER_DATA_DIR" \
  --channel "$CHROME_CHANNEL"
echo
info "Listo. Revisa el CSV/JSON en \$OUTPUT_DIR (${OUTPUT_DIR:-$SCRIPT_DIR})."
info "Si todo está bien, configura GHL_WEBHOOK_URL en .env y lanza:"
echo "    python booksy_to_ghl.py --days 3 --headful"
