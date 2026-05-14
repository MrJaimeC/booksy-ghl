#!/usr/bin/env python3
"""
discover_api.py
===============
Se conecta vía CDP a un Chrome ya abierto por TI (con tu sesión Booksy ya
logueada), navega por el calendario de los próximos días, y captura todas
las llamadas XHR/fetch que hace la SPA. El objetivo es descubrir qué
endpoint de la API de Booksy devuelve las citas y con qué auth, para
poder llamarla directamente desde `requests` sin navegador.

PASOS PREVIOS (en tu Mac):

1. Cierra TODOS los Chrome (Cmd+Q sobre Chrome, no solo cerrar la ventana).
2. Abre Terminal y lanza Chrome con debug port y perfil dedicado:

   /Applications/Google\\ Chrome.app/Contents/MacOS/Google\\ Chrome \\
     --remote-debugging-port=9222 \\
     --user-data-dir="$HOME/proyectos/booksy-ghl/chrome_profile"

3. En la ventana de Chrome que se abre, navega a Booksy, te logueas, y
   abres https://booksy.com/pro/es-es/75868/calendar
   Asegúrate de que ves el calendario del día.

4. Vuelve a la terminal (otra pestaña), activa el venv y lanza:

       cd ~/proyectos/booksy-ghl
       source venv/bin/activate
       python discover_api.py

USO:
    python discover_api.py                     # 3 días desde hoy
    python discover_api.py --days 5
    python discover_api.py --cdp http://localhost:9222
    python discover_api.py --output captures.json

SALIDA:
    - api_capture.json: lista de todas las requests/responses capturadas
      (URL, método, headers de request, body, status, headers de response,
      JSON de respuesta si lo es).
    - api_capture_summary.txt: resumen legible con los endpoints únicos.
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--cdp", default=os.environ.get("BOOKSY_CDP", "http://localhost:9222"),
                   help="Endpoint CDP del Chrome ya abierto (default http://localhost:9222).")
    p.add_argument("--days", type=int, default=3,
                   help="Cuántos días navegar para capturar XHR (default 3).")
    p.add_argument("--biz", default=os.environ.get("BOOKSY_BUSINESS_ID", "75868"),
                   help="ID de negocio de Booksy (default 75868).")
    p.add_argument("--output", default="api_capture.json",
                   help="Archivo de salida con todas las capturas (default api_capture.json).")
    args = p.parse_args()

    out_path = Path(args.output).expanduser().resolve()
    summary_path = out_path.with_name(out_path.stem + "_summary.txt")

    print(f"▶ Conectando a Chrome vía CDP en {args.cdp}…")
    print("  (Si falla: asegúrate de haber lanzado Chrome con --remote-debugging-port=9222)")
    print()

    captured: list[dict[str, Any]] = []

    def on_request(req):
        url = req.url
        # Filtramos solo lo que parece API de Booksy o llamadas internas.
        # No queremos capturar imágenes, fonts, ni Google Tag Manager.
        if not _is_interesting(url):
            return
        try:
            post_data = req.post_data
        except Exception:
            post_data = None
        captured.append({
            "phase": "request",
            "ts": dt.datetime.utcnow().isoformat() + "Z",
            "url": url,
            "method": req.method,
            "headers": dict(req.headers),
            "post_data": post_data,
            "resource_type": req.resource_type,
        })

    def on_response(resp):
        url = resp.url
        if not _is_interesting(url):
            return
        try:
            body_text = resp.text() if resp.status < 400 else None
        except Exception:
            body_text = None
        body_json: Any = None
        if body_text:
            try:
                body_json = json.loads(body_text)
            except Exception:
                body_json = None
        captured.append({
            "phase": "response",
            "ts": dt.datetime.utcnow().isoformat() + "Z",
            "url": url,
            "method": resp.request.method,
            "status": resp.status,
            "headers": dict(resp.headers),
            "body_text_preview": (body_text or "")[:2000] if body_text else None,
            "body_json": body_json,
        })

    with sync_playwright() as pw:
        try:
            browser = pw.chromium.connect_over_cdp(args.cdp)
        except Exception as e:
            print(f"✖ No pude conectar a {args.cdp}: {e}")
            print()
            print("  ¿Has lanzado Chrome con --remote-debugging-port=9222?")
            print("  Comando exacto:")
            print('    /Applications/Google\\ Chrome.app/Contents/MacOS/Google\\ Chrome \\')
            print('      --remote-debugging-port=9222 \\')
            print('      --user-data-dir="$HOME/proyectos/booksy-ghl/chrome_profile"')
            return 2

        contexts = browser.contexts
        if not contexts:
            print("✖ El Chrome no tiene contexto. ¿Está abierto sin perfil?")
            return 3

        context = contexts[0]
        # Buscar la pestaña de Booksy ya abierta; si no, crear una nueva.
        page = None
        for p_ in context.pages:
            if "booksy.com" in p_.url:
                page = p_
                break
        if page is None:
            print("⚠ No vi ninguna pestaña con booksy.com abierta. Abro una nueva.")
            page = context.new_page()

        page.on("request", on_request)
        page.on("response", on_response)

        # Navegar por N días para que la SPA dispare las XHR.
        today = dt.date.today()
        for i in range(args.days):
            day = today + dt.timedelta(days=i)
            ymd = day.isoformat()
            url = (
                f"https://booksy.com/pro/es-es/{args.biz}/calendar"
                f"?date={ymd}&view=day&staffers=working"
            )
            print(f"  → {ymd}")
            try:
                page.goto(url, wait_until="networkidle", timeout=30_000)
            except Exception as e:
                print(f"    ⚠ navegación con error: {e}")
            # Esperar un poco más por XHR diferidas.
            time.sleep(2.5)

        print()
        print(f"✔ Capturadas {len(captured)} entradas (request+response).")
        # NO cerramos el browser — es el de la usuaria.

    # Guardar JSON completo
    out_path.write_text(json.dumps(captured, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"✔ JSON detallado → {out_path}")

    # Generar resumen legible
    write_summary(captured, summary_path)
    print(f"✔ Resumen → {summary_path}")
    print()
    print("Siguiente paso: pásame los dos archivos (o pega el resumen) y armo el")
    print("script HTTP-puro contra la API que hayamos descubierto.")
    return 0


def _is_interesting(url: str) -> bool:
    """
    Filtra URLs que probablemente sean API de Booksy / útiles para el discovery.
    Excluye fonts, imágenes, GTM, analytics, sentry, datadome, etc.
    """
    blacklist = (
        ".woff", ".woff2", ".ttf", ".otf",
        ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico",
        ".css", ".map",
        "googletagmanager.com", "google-analytics.com", "doubleclick.net",
        "facebook.net", "facebook.com/tr", "hotjar.com", "fullstory.com",
        "segment.io", "segment.com", "intercom.io", "intercomcdn.com",
        "sentry.io", "sentry-cdn.com",
        "datadome.co", "captcha-delivery.com",
        "/static/", "/assets/", "/_next/static",
    )
    lower = url.lower()
    for token in blacklist:
        if token in lower:
            return False
    # Lo que queda nos interesa, sobre todo si va a booksy.com/api o /core o /v1
    return True


def write_summary(captured: list[dict[str, Any]], path: Path) -> None:
    by_endpoint: dict[str, dict[str, Any]] = {}
    for entry in captured:
        if entry["phase"] != "response":
            continue
        url = entry["url"]
        # Normalizar la URL (sin query) para agrupar
        parsed = urlparse(url)
        key = f"{entry['method']} {parsed.scheme}://{parsed.netloc}{parsed.path}"
        info = by_endpoint.setdefault(key, {
            "method": entry["method"],
            "host": parsed.netloc,
            "path": parsed.path,
            "count": 0,
            "statuses": set(),
            "sample_query": parsed.query,
            "sample_response_keys": None,
            "sample_response_preview": None,
        })
        info["count"] += 1
        info["statuses"].add(entry["status"])
        if info["sample_response_keys"] is None and isinstance(entry.get("body_json"), dict):
            info["sample_response_keys"] = list(entry["body_json"].keys())[:20]
            info["sample_response_preview"] = json.dumps(
                entry["body_json"], ensure_ascii=False
            )[:600]

    lines = []
    lines.append("# Endpoints capturados (resumen)")
    lines.append("")
    lines.append(f"Total entradas capturadas: {len(captured)}")
    lines.append(f"Endpoints únicos: {len(by_endpoint)}")
    lines.append("")
    # Ordenar por host y por path
    for key in sorted(by_endpoint.keys()):
        info = by_endpoint[key]
        lines.append(f"## {key}")
        lines.append(f"  · llamadas: {info['count']}")
        lines.append(f"  · status:   {sorted(info['statuses'])}")
        if info["sample_query"]:
            lines.append(f"  · query:    {info['sample_query'][:200]}")
        if info["sample_response_keys"]:
            lines.append(f"  · keys:     {info['sample_response_keys']}")
        if info["sample_response_preview"]:
            lines.append(f"  · preview:  {info['sample_response_preview']}")
        lines.append("")

    # Pista sobre cuál es probable que sea el endpoint de citas
    likely_appt = [k for k in by_endpoint
                   if re.search(r"appointment|booking|calendar|agenda", k, re.I)]
    if likely_appt:
        lines.append("## Probables endpoints de citas")
        for k in likely_appt:
            lines.append(f"  → {k}")

    path.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
