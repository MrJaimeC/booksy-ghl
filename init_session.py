#!/usr/bin/env python3
"""
init_session.py
===============
Script de un solo uso para crear/regenerar la sesión persistida de Booksy.

Estrategia: usamos un *perfil persistente de Chrome* (no Chromium limpio).
Esto significa que al lanzarlo se abre Chrome con un user_data_dir propio
que guarda cookies, localStorage, cache y huellas de fingerprint exactamente
igual que un usuario humano que vuelve a abrir su navegador. Es la mejor
forma de pasar por sistemas anti-bot (DataDome/PerimeterX/Cloudflare):
no hay flag "automation", no hay headless, no hay user-agent raro.

Uso recomendado: ejecútalo una vez desde tu Mac. Se abre Chrome real, te
logueas a mano en Booksy (incluso si te pide captcha), y al pulsar Enter
el script:
  1. Guarda el storage_state.json (cookies + localStorage exportados).
  2. Deja el user_data_dir intacto (Chrome lo seguirá usando en próximas
     ejecuciones del cron, donde no hace falta tocar nada más).

Ejecución:
    python init_session.py
    python init_session.py --output /opt/booksy/storage_state.json
    python init_session.py --user-data-dir ./chrome_profile
"""
import argparse
import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright


LOGIN_URL = "https://booksy.com/pro/es-es/onboarding/Login"

# UA fallback (sólo se usa con Chromium bundled, no con Chrome real).
USER_AGENT_FALLBACK = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/127.0.0.0 Safari/537.36"
)

# Stealth mínimo: sólo neutralizamos navigator.webdriver. Con Chrome real
# no tocamos plugins ni idiomas — cualquier override puede crear una
# inconsistencia que DataDome detecte.
STEALTH_INIT_JS = r"""
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
"""


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument(
        "--output", "-o",
        default=os.environ.get("STORAGE_STATE_PATH", "storage_state.json"),
        help="Ruta donde guardar el storage_state.json (default storage_state.json).",
    )
    p.add_argument(
        "--user-data-dir", "-u",
        default=os.environ.get(
            "BOOKSY_USER_DATA_DIR",
            str(Path(__file__).resolve().parent / "chrome_profile"),
        ),
        help="Carpeta del perfil persistente de Chrome (default ./chrome_profile).",
    )
    p.add_argument(
        "--channel",
        default=os.environ.get("BOOKSY_CHROME_CHANNEL", "chrome"),
        help="Canal de Chrome: 'chrome' (recomendado, usa Chrome real) o "
             "vacío para Chromium bundled (default 'chrome').",
    )
    args = p.parse_args()

    out = Path(args.output).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    user_data_dir = Path(args.user_data_dir).expanduser().resolve()
    user_data_dir.mkdir(parents=True, exist_ok=True)

    print("Abriendo Chrome con perfil persistente…")
    print(f"  · Perfil:    {user_data_dir}")
    print(f"  · Canal:     {args.channel or 'chromium (bundled)'}")
    print(f"  · Salida:    {out}")
    print()
    print("1. Logueate en Booksy a mano (email + contraseña + captcha si lo pide).")
    print("2. Cuando estés dentro del calendario, vuelve a esta terminal y pulsa Enter.")
    print()

    # Con Chrome real (channel="chrome") NO sobreescribimos user_agent ni
    # locale/timezone — Chrome usa los del sistema y eso evita inconsistencias
    # UA-vs-TLS-fingerprint que disparan los antibots tipo DataDome.
    launch_kwargs: dict = dict(
        user_data_dir=str(user_data_dir),
        headless=False,
        viewport={"width": 1400, "height": 900},
        args=[
            "--disable-blink-features=AutomationControlled",
        ],
    )
    if args.channel:
        launch_kwargs["channel"] = args.channel
    else:
        # Sin Chrome real (Chromium bundled) sí merece la pena forzar UA
        # realista, porque el por defecto contiene "HeadlessChrome".
        launch_kwargs["user_agent"] = USER_AGENT_FALLBACK
        launch_kwargs["locale"] = "es-ES"
        launch_kwargs["timezone_id"] = "Europe/Madrid"

    with sync_playwright() as pw:
        try:
            context = pw.chromium.launch_persistent_context(**launch_kwargs)
        except Exception as e:
            # Si Chrome real no está instalado, caer a Chromium bundled.
            if args.channel:
                print(f"⚠ No se pudo abrir Chrome (canal '{args.channel}'): {e}")
                print("  Reintentando con Chromium bundled…")
                launch_kwargs.pop("channel", None)
                context = pw.chromium.launch_persistent_context(**launch_kwargs)
            else:
                raise

        context.add_init_script(STEALTH_INIT_JS)

        page = context.pages[0] if context.pages else context.new_page()
        page.goto(LOGIN_URL)

        try:
            input("➜ Pulsa Enter cuando hayas iniciado sesión y veas el calendario…")
        except KeyboardInterrupt:
            print("\nCancelado.")
            context.close()
            return 1

        if "/calendar" not in page.url.lower():
            print(f"⚠ La URL actual ({page.url}) no parece el calendario.")
            print("  Si no estás logueado, la sesión guardada no servirá.")

        context.storage_state(path=str(out))
        try:
            out.chmod(0o600)
        except Exception:
            pass

        print(f"✔ storage_state guardado en {out}")
        print(f"✔ Perfil de Chrome listo en {user_data_dir}")
        print("Listo para usar con booksy_to_ghl.py.")
        context.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
