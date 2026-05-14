#!/usr/bin/env python3
"""
booksy_to_ghl.py
================
Login en Booksy Pro, extrae las citas de los próximos N días desde la vista de
calendario, las deduplica y las envía a un webhook de GoHighLevel (HighLevel CRM).

Persistencia de sesión:
    Si STORAGE_STATE_PATH apunta a un archivo válido, el script reutiliza esa
    sesión y se salta el login. Si el archivo no existe o la sesión caducó,
    hace login con BOOKSY_EMAIL/BOOKSY_PASSWORD y guarda la nueva sesión en
    ese mismo archivo, lista para la próxima ejecución (ideal para cron).

Uso típico (cron diario a las 8:00):
    0 8 * * *  cd /opt/booksy && set -a && . .env && set +a \\
               && /opt/booksy/venv/bin/python booksy_to_ghl.py >> /var/log/booksy.log 2>&1

Requisitos:
    pip install playwright requests python-dotenv
    playwright install chromium
    playwright install-deps
"""

import argparse
import csv
import datetime as dt
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

import requests
from playwright.sync_api import (
    BrowserContext,
    Page,
    sync_playwright,
)


# -------------------------- CONFIG / LOGGING ----------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("booksy")


def env(name: str, default: str | None = None, required: bool = False) -> str | None:
    val = os.environ.get(name, default)
    if required and not val:
        log.error(f"Falta variable de entorno requerida: {name}")
        sys.exit(2)
    return val


# -------------------------- SCRAPER -------------------------------------

LOGIN_URL = "https://booksy.com/pro/es-es/onboarding/Login"
CAL_URL_TPL = (
    "https://booksy.com/pro/es-es/{biz}/calendar"
    "?date={ymd}&view=day&staffers=working"
)


EXTRACT_JS = r"""
(() => {
  const headers = Array.from(document.querySelectorAll('._name_5jog6_43'))
    .filter(el => (el.textContent || '').trim().length > 0)
    .map(el => ({
      name: el.textContent.trim(),
      left: Math.round(el.getBoundingClientRect().left),
    }));

  const wraps = Array.from(document.querySelectorAll('._cardWrap_x81jj_10'));
  const out = [];
  wraps.forEach(wrap => {
    const inner = wrap.querySelector('._card_x81jj_10');
    if (!inner) return;
    const text = (inner.textContent || '').trim();
    if (!text) return;
    const isBreak = inner.className.includes('isBreak') ||
                    inner.className.includes('_off_');
    const apptId = wrap.getAttribute('data-appointment-id') || '';
    const testid = wrap.getAttribute('data-testid') || '';
    const colMatch = testid.match(/card-(\d+)-/);
    const colIdx = colMatch ? parseInt(colMatch[1], 10) : -1;
    out.push({
      text, isBreak, apptId,
      colIdx,
      staffName: (colIdx >= 0 && headers[colIdx]) ? headers[colIdx].name : '',
    });
  });
  return { headers, items: out };
})();
"""


def parse_card_text(text: str) -> tuple[str, str, str, str]:
    import re
    m = re.match(r"(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})(.*)", text)
    if not m:
        return "", "", "", text
    start, end, rest = m.group(1), m.group(2), m.group(3).strip()
    if "•" in rest:
        client, _, service = rest.partition("•")
        return start, end, client.strip(), service.strip()
    return start, end, "", rest.strip()


# -------------------------- AUTH ----------------------------------------

def is_logged_in(page: Page, biz: str, timeout_ms: int = 8000) -> bool:
    """
    Comprueba si la sesión actual ya está autenticada navegando al calendario.
    Si Booksy redirige al login, no estamos logueados.
    """
    cal_url = CAL_URL_TPL.format(biz=biz, ymd=dt.date.today().isoformat())
    try:
        page.goto(cal_url, wait_until="networkidle", timeout=timeout_ms + 5000)
    except Exception:
        return False
    # Si la URL contiene /calendar y NO contiene /onboarding/Login, estamos dentro
    url = page.url.lower()
    return "/calendar" in url and "onboarding/login" not in url


class CaptchaRequired(Exception):
    """Se ha detectado un CAPTCHA u otra forma de verificación humana."""


def _captcha_present(page: Page) -> bool:
    """Heurística: detecta si la página actual contiene un widget de CAPTCHA."""
    selectors = [
        "iframe[src*='recaptcha']",
        "iframe[src*='hcaptcha']",
        "iframe[src*='cloudflare']",
        "iframe[title*='captcha' i]",
        "div.g-recaptcha",
        "div.h-captcha",
        "div[id*='captcha' i]",
    ]
    for sel in selectors:
        try:
            if page.locator(sel).count() > 0:
                return True
        except Exception:
            pass
    return False


def login_with_credentials(page: Page, email: str, password: str) -> None:
    log.info("Login con credenciales…")
    page.goto(LOGIN_URL, wait_until="networkidle")

    if "/calendar" in page.url:
        log.info("Sesión ya activa, login no necesario.")
        return

    # Si Booksy está pidiendo CAPTCHA, no intentamos resolverlo ni esquivarlo.
    if _captcha_present(page):
        raise CaptchaRequired(
            "Booksy ha mostrado un CAPTCHA en el login. "
            "Ejecuta init_session.py manualmente desde un equipo con UI "
            "para regenerar storage_state.json."
        )

    page.wait_for_selector('input[type="email"], input[name="email"]', timeout=15_000)

    # Tipeo "humano" (caracter a caracter, no fill instantáneo) — reduce
    # heurísticas de detección de bot que miran latencia entre eventos.
    page.click('input[type="email"], input[name="email"]')
    page.keyboard.type(email, delay=40)
    page.click('input[type="password"], input[name="password"]')
    page.keyboard.type(password, delay=40)

    page.get_by_role(
        "button", name=["Iniciar sesión", "Continuar", "Acceder"]
    ).first.click()

    # Tras pulsar el botón puede aparecer CAPTCHA en lugar de redirigir.
    try:
        page.wait_for_url("**/calendar*", timeout=30_000)
    except Exception:
        if _captcha_present(page):
            raise CaptchaRequired(
                "Booksy ha mostrado un CAPTCHA tras introducir las credenciales."
            )
        raise

    log.info("Login OK.")


def save_storage_state(context: BrowserContext, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    context.storage_state(path=str(path))
    try:
        path.chmod(0o600)
    except Exception:
        pass
    log.info(f"Sesión guardada en {path}")


# -------------------------- SCRAPING ------------------------------------

def scrape_day(page: Page, biz: str, day: dt.date) -> list[dict[str, Any]]:
    ymd = day.isoformat()
    url = CAL_URL_TPL.format(biz=biz, ymd=ymd)
    log.info(f"  → {ymd}")
    page.goto(url, wait_until="networkidle")
    page.wait_for_timeout(1500)

    raw = page.evaluate(EXTRACT_JS)
    items = raw.get("items", [])
    rows: list[dict[str, Any]] = []
    for it in items:
        if it["isBreak"]:
            continue
        start, end, client, service = parse_card_text(it["text"])
        if not client:
            continue
        rows.append(
            {
                "fecha": ymd,
                "dia": ["Lunes","Martes","Miércoles","Jueves","Viernes","Sábado","Domingo"][day.weekday()],
                "hora_inicio": start,
                "hora_fin": end,
                "cliente": client,
                "servicio": service,
                "empleado": it["staffName"] or f"col{it['colIdx']}",
                "id_cita": it["apptId"],
                "email": "",
            }
        )
    log.info(f"     {len(rows)} cita(s) cliente extraídas.")
    return rows


def enrich_email_for_appointment(page: Page, biz: str, appt_id: str) -> str:
    if not appt_id:
        return ""
    try:
        url = (
            f"https://booksy.com/pro/es-es/{biz}/calendar"
            f"?view=day&staffers=working&appointment=a-{appt_id}"
        )
        page.goto(url, wait_until="networkidle")
        page.wait_for_timeout(1000)
        client_link = page.locator(
            "xpath=//*[contains(@class,'_card') or contains(@class,'_clientCard')]"
            "//*[name()='svg' and contains(@class,'arrow')]"
        ).first
        if client_link and client_link.count() > 0:
            client_link.click()
            page.wait_for_timeout(800)
        edit_btn = page.locator(
            "button[aria-label*='Editar' i], a[aria-label*='Editar' i]"
        ).first
        if edit_btn.count() == 0:
            return ""
        edit_btn.click()
        page.wait_for_url("**/customers/*/edit*", timeout=10_000)
        return (page.eval_on_selector(
            "input[name='email']", "el => el ? el.value : ''"
        ) or "").strip()
    except Exception as e:
        log.warning(f"     · email enrichment falló para {appt_id}: {e}")
        return ""


# -------------------------- SALIDA --------------------------------------

CSV_HEADERS = [
    "fecha", "dia", "hora_inicio", "hora_fin",
    "cliente", "servicio", "empleado", "email", "id_cita",
]


def write_csv(rows: list[dict[str, Any]], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CSV_HEADERS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in CSV_HEADERS})


def write_json(rows: list[dict[str, Any]], path: Path) -> None:
    with path.open("w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)


def post_to_ghl(rows: list[dict[str, Any]], webhook_url: str, bearer: str | None) -> None:
    headers = {"Content-Type": "application/json"}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"

    payload = {
        "source": "booksy",
        "generated_at": dt.datetime.utcnow().isoformat() + "Z",
        "count": len(rows),
        "appointments": rows,
    }
    log.info(f"Enviando {len(rows)} cita(s) al webhook de GoHighLevel…")
    r = requests.post(webhook_url, headers=headers, json=payload, timeout=30)
    if r.status_code >= 400:
        log.error(f"GHL webhook devolvió {r.status_code}: {r.text[:300]}")
        r.raise_for_status()
    log.info(f"GHL OK ({r.status_code}).")


# -------------------------- ALERTAS -------------------------------------

def notify_session_problem(message: str) -> None:
    """
    Envía un aviso cuando hay que regenerar la sesión a mano (CAPTCHA, login
    bloqueado, etc.). Soporta dos canales independientes:

    - GHL_NOTIFY_WEBHOOK: webhook que recibe un JSON con el problema.
    - NOTIFY_EMAIL_TO + SMTP_*: si están definidas, manda un email simple.

    Si no hay nada configurado, solo deja el WARNING en el log.
    """
    log.warning(f"AVISO DE SESIÓN: {message}")

    # Webhook de notificación
    notify_url = os.environ.get("GHL_NOTIFY_WEBHOOK")
    if notify_url:
        try:
            requests.post(
                notify_url,
                json={
                    "source": "booksy",
                    "alert": "session_needs_refresh",
                    "message": message,
                    "ts": dt.datetime.utcnow().isoformat() + "Z",
                },
                timeout=15,
            )
        except Exception as e:
            log.error(f"No se pudo notificar por webhook: {e}")

    # Email (opcional, requiere SMTP_HOST/PORT/USER/PASS y NOTIFY_EMAIL_TO)
    to_email = os.environ.get("NOTIFY_EMAIL_TO")
    smtp_host = os.environ.get("SMTP_HOST")
    if to_email and smtp_host:
        try:
            import smtplib
            from email.message import EmailMessage

            msg = EmailMessage()
            msg["Subject"] = "[Booksy] La sesión necesita renovación manual"
            msg["From"] = os.environ.get("SMTP_USER", "noreply@example.com")
            msg["To"] = to_email
            msg.set_content(
                f"{message}\n\n"
                "Ejecuta `python init_session.py` desde un equipo con UI y "
                "copia el storage_state.json al servidor para reanudar."
            )
            with smtplib.SMTP(smtp_host, int(os.environ.get("SMTP_PORT", "587"))) as s:
                s.starttls()
                user = os.environ.get("SMTP_USER")
                pw = os.environ.get("SMTP_PASS")
                if user and pw:
                    s.login(user, pw)
                s.send_message(msg)
            log.info(f"Aviso por email enviado a {to_email}.")
        except Exception as e:
            log.error(f"No se pudo enviar email: {e}")


# -------------------------- MAIN ----------------------------------------

def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--days", type=int, default=int(env("BOOKSY_DAYS", "3")))
    p.add_argument("--start-offset", type=int, default=int(env("BOOKSY_START_OFFSET", "0")))
    p.add_argument("--no-ghl", action="store_true")
    p.add_argument("--enrich-email", action="store_true",
                   default=os.environ.get("BOOKSY_ENRICH_EMAIL") == "1")
    p.add_argument("--headful", action="store_true")
    p.add_argument("--slow", action="store_true")
    p.add_argument("--storage-state",
                   default=env("STORAGE_STATE_PATH", "storage_state.json"),
                   help="Ruta al archivo de sesión persistida (default storage_state.json).")
    p.add_argument("--no-storage", action="store_true",
                   help="Ignora storage_state y siempre hace login con credenciales.")
    p.add_argument("--user-data-dir",
                   default=env("BOOKSY_USER_DATA_DIR",
                               str(Path(__file__).resolve().parent / "chrome_profile")),
                   help="Carpeta del perfil persistente de Chrome (default ./chrome_profile).")
    p.add_argument("--channel",
                   default=env("BOOKSY_CHROME_CHANNEL", "chrome"),
                   help="Canal de Chrome: 'chrome' (recomendado) o vacío para Chromium "
                        "bundled (default 'chrome').")
    args = p.parse_args()

    biz = env("BOOKSY_BUSINESS_ID", required=True)
    out_dir = Path(env("OUTPUT_DIR", str(Path.cwd())))
    out_dir.mkdir(parents=True, exist_ok=True)

    storage_path = Path(args.storage_state).expanduser().resolve()
    use_storage = not args.no_storage and storage_path.exists()

    today = dt.date.today()
    days = [today + dt.timedelta(days=args.start_offset + i) for i in range(args.days)]
    log.info(f"Rango: {days[0].isoformat()} → {days[-1].isoformat()} ({len(days)} día/s)")
    log.info(f"Storage state: {'usar ' + str(storage_path) if use_storage else 'login con credenciales'}")

    # Stealth init script: borra los rastros más obvios de automatización.
    # Sólo lo aplicamos cuando hace falta (ej. Chromium bundled). Con Chrome
    # real este JS sobra e incluso puede ser contraproducente.
    STEALTH_INIT_JS = r"""
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
    """

    user_data_dir = Path(args.user_data_dir).expanduser().resolve()
    user_data_dir.mkdir(parents=True, exist_ok=True)
    log.info(f"User data dir: {user_data_dir}")
    log.info(f"Modo: {'headful' if args.headful else 'headless'}, canal: {args.channel or 'chromium'}")

    rows: list[dict[str, Any]] = []
    with sync_playwright() as pw:
        # Estrategia: launch_persistent_context con perfil real de Chrome.
        # Importante: NO sobreescribimos user_agent, locale, timezone ni headers
        # cuando usamos channel="chrome". Cualquier override crea una
        # inconsistencia (UA vs TLS fingerprint, etc.) que DataDome detecta.
        # Le dejamos a Chrome real que ponga sus valores nativos de tu sistema.
        launch_kwargs: dict = dict(
            user_data_dir=str(user_data_dir),
            headless=not args.headful,
            slow_mo=400 if args.slow else 0,
            viewport={"width": 1400, "height": 900},
            args=[
                "--disable-blink-features=AutomationControlled",
            ],
        )
        if args.channel:
            launch_kwargs["channel"] = args.channel
        else:
            # Sólo con Chromium bundled forzamos un UA realista, porque su UA
            # por defecto contiene "HeadlessChrome" y delata el bot.
            launch_kwargs["user_agent"] = (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/127.0.0.0 Safari/537.36"
            )
            launch_kwargs["locale"] = "es-ES"
            launch_kwargs["timezone_id"] = "Europe/Madrid"

        try:
            context: BrowserContext = pw.chromium.launch_persistent_context(**launch_kwargs)
        except Exception as e:
            # Si Chrome real no está disponible (típico en servidores Linux
            # sin instalar google-chrome-stable), caer a Chromium bundled.
            if args.channel:
                log.warning(f"No pude abrir Chrome ({args.channel}): {e}. "
                            f"Reintento con Chromium bundled.")
                launch_kwargs.pop("channel", None)
                context = pw.chromium.launch_persistent_context(**launch_kwargs)
            else:
                raise

        context.add_init_script(STEALTH_INIT_JS)

        # Si tenemos storage_state.json, cargarlo encima del perfil:
        # las cookies/localStorage del archivo sobreescriben las del perfil
        # vacío y nos saltamos el login en la primera ejecución del cron.
        if use_storage:
            try:
                state = json.loads(storage_path.read_text(encoding="utf-8"))
                cookies = state.get("cookies", [])
                if cookies:
                    context.add_cookies(cookies)
                    log.info(f"{len(cookies)} cookie(s) inyectadas desde storage_state.")
            except Exception as e:
                log.warning(f"No se pudieron inyectar cookies de storage_state: {e}")

        page: Page = context.pages[0] if context.pages else context.new_page()

        try:
            # Validar sesión: si storage_state cargado pero ha caducado, hacemos login fresh
            need_login = True
            if use_storage:
                if is_logged_in(page, biz):
                    need_login = False
                    log.info("Sesión persistida válida ✔")
                else:
                    log.warning("Sesión persistida caducada, re-autenticando…")

            if need_login:
                email = env("BOOKSY_EMAIL", required=True)
                password = env("BOOKSY_PASSWORD", required=True)
                try:
                    login_with_credentials(page, email, password)
                except CaptchaRequired as e:
                    notify_session_problem(str(e))
                    log.error("Saliendo sin extraer citas. Renueva la sesión manualmente.")
                    return 3
                # Guardar la nueva sesión inmediatamente para la siguiente ejecución
                save_storage_state(context, storage_path)

            for day in days:
                rows.extend(scrape_day(page, biz, day))

            seen = set()
            unique: list[dict[str, Any]] = []
            for r in rows:
                k = (r["fecha"], r["hora_inicio"], r["cliente"], r["id_cita"])
                if k in seen:
                    continue
                seen.add(k)
                unique.append(r)
            log.info(f"{len(rows)} totales, {len(unique)} únicas tras dedup.")

            if args.enrich_email:
                log.info("Enriqueciendo emails (puede tardar)…")
                for r in unique:
                    r["email"] = enrich_email_for_appointment(page, biz, r["id_cita"])

            # Refrescar storage_state al final si todo fue bien (cookies pueden haber rotado)
            if not args.no_storage:
                save_storage_state(context, storage_path)

        finally:
            context.close()

    stamp = today.strftime("%Y%m%d")
    csv_path = out_dir / f"citas_booksy_{stamp}.csv"
    json_path = out_dir / f"citas_booksy_{stamp}.json"
    write_csv(unique, csv_path)
    write_json(unique, json_path)
    log.info(f"CSV → {csv_path}")
    log.info(f"JSON → {json_path}")

    if not args.no_ghl:
        webhook = env("GHL_WEBHOOK_URL", required=True)
        token = env("GHL_BEARER_TOKEN")
        post_to_ghl(unique, webhook, token)
    else:
        log.info("Modo --no-ghl: no se envía nada al CRM.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
