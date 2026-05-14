#!/usr/bin/env python3
"""
extract_tokens.py
=================
Se conecta vía CDP a tu Chrome (con la pestaña de Booksy abierta y logueada)
y extrae:

  - x-access-token (token personal de sesión, el que cambia)
  - x-fingerprint
  - x-appsflyer-user-id, x-analytics-tokens, x-user-pseudo-id
  - cookies de booksy.com / es.booksy.com

Los guarda en tokens.json. Después booksy_api.py los usa para hablar
directamente con la API de Booksy sin navegador.

USO:

  1. Lanza Chrome con debug port (igual que para discover_api.py):
       /Applications/Google\\ Chrome.app/Contents/MacOS/Google\\ Chrome \\
         --remote-debugging-port=9222 \\
         --user-data-dir="$HOME/proyectos/booksy-ghl/chrome_profile"

  2. En esa ventana, abre el calendario de Booksy y comprueba que ves
     las citas (eso garantiza que la sesión está viva).

  3. Lanza este script:
       python extract_tokens.py

Cuando el token de Booksy caduque (días o semanas), repite los pasos.
"""
import argparse
import json
import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--cdp", default=os.environ.get("BOOKSY_CDP", "http://localhost:9222"))
    p.add_argument("--output", default="tokens.json")
    p.add_argument("--biz", default=os.environ.get("BOOKSY_BUSINESS_ID", "75868"))
    args = p.parse_args()

    out_path = Path(args.output).expanduser().resolve()

    with sync_playwright() as pw:
        try:
            browser = pw.chromium.connect_over_cdp(args.cdp)
        except Exception as e:
            print(f"✖ No pude conectar a {args.cdp}: {e}")
            print("  ¿Chrome lanzado con --remote-debugging-port=9222?")
            return 2

        contexts = browser.contexts
        if not contexts:
            print("✖ Chrome sin contextos.")
            return 3
        context = contexts[0]

        # Buscar la pestaña de booksy.com
        page = None
        for p_ in context.pages:
            if "booksy.com" in p_.url:
                page = p_
                break
        if page is None:
            print("⚠ No vi pestaña con booksy.com abierta. Abro una nueva en el calendario.")
            page = context.new_page()
            page.goto(
                f"https://booksy.com/pro/es-es/{args.biz}/calendar",
                wait_until="networkidle",
            )

        print(f"▶ Pestaña: {page.url}")

        # Disparamos una llamada al endpoint del calendario para que
        # interceptemos los headers exactos. Es la forma más fiable de leer
        # x-access-token, en lugar de hurgar en localStorage adivinando claves.
        captured: dict = {"headers": None, "cookies": None}

        def on_request(req):
            if "/business_api/me/businesses/" in req.url and "/calendar" in req.url:
                # Solo el primer match nos vale
                if captured["headers"] is None:
                    captured["headers"] = dict(req.headers)

        page.on("request", on_request)

        # Forzamos un refresh del calendario para que la SPA dispare la XHR.
        target_url = (
            f"https://booksy.com/pro/es-es/{args.biz}/calendar"
            f"?date=today&view=day&staffers=working"
        )
        try:
            page.goto(target_url, wait_until="networkidle", timeout=30_000)
        except Exception as e:
            print(f"⚠ Navegación con error (puede no importar): {e}")
        page.wait_for_timeout(2000)

        if captured["headers"] is None:
            print("✖ No pude capturar la XHR del calendario.")
            print("  Asegúrate de que la pestaña tiene sesión iniciada.")
            print("  Si te pide login, logueate en Booksy y repite este script.")
            return 4

        # Cookies del contexto entero (las del browser de la usuaria)
        all_cookies = context.cookies()
        booksy_cookies = [
            c for c in all_cookies
            if "booksy.com" in (c.get("domain") or "")
        ]

        wanted = {
            "x-api-key", "x-access-token", "x-fingerprint",
            "x-appsflyer-user-id", "x-analytics-tokens",
            "x-user-pseudo-id", "x-app-version",
            "user-agent", "accept-language",
        }
        clean_headers = {
            k.lower(): v for k, v in captured["headers"].items()
            if k.lower() in wanted
        }

        tokens = {
            "biz": args.biz,
            "headers": clean_headers,
            "cookies": booksy_cookies,
        }

        out_path.write_text(json.dumps(tokens, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            out_path.chmod(0o600)
        except Exception:
            pass

        print(f"✔ Guardado {out_path}")
        print(f"  · headers capturados: {sorted(clean_headers.keys())}")
        print(f"  · cookies de booksy:  {len(booksy_cookies)}")
        # NO cerramos el browser de la usuaria.
    return 0


if __name__ == "__main__":
    sys.exit(main())
