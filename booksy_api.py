#!/usr/bin/env python3
"""
booksy_api.py
=============
Cliente HTTP-puro contra la API de Booksy. Sustituye a booksy_to_ghl.py
para el cron diario: sin navegador, sin Playwright, sin DataDome — solo
requests contra la API que la SPA del calendario usa por dentro.

Lee tokens.json (generado por extract_tokens.py la primera vez), llama
al endpoint del calendario para los próximos N días, deduplica las citas
y las envía a un webhook de GoHighLevel.

USO:
    # primera vez:
    python extract_tokens.py     # genera tokens.json (con Chrome abierto)
    python booksy_api.py --no-ghl --days 3      # prueba sin enviar
    python booksy_api.py --days 3                # producción

ARGS principales:
    --days N              Cuántos días extraer (default 3, también via BOOKSY_DAYS).
    --start-offset N      0 = empezar hoy (default), 1 = mañana.
    --no-ghl              No envía nada al webhook, solo guarda CSV/JSON.
    --tokens PATH         Ruta a tokens.json (default ./tokens.json).

EXIT CODES:
    0  OK
    2  Falta variable de entorno requerida.
    3  Token caducado / 401 (regenera con extract_tokens.py).
    4  Error inesperado.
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

# Cargar .env automáticamente si existe (en la carpeta del script o en cwd).
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
    load_dotenv()  # también lo intenta desde el cwd
except ImportError:
    pass


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("booksy-api")


def env(name: str, default: str | None = None, required: bool = False) -> str | None:
    val = os.environ.get(name, default)
    if required and not val:
        log.error(f"Falta variable de entorno: {name}")
        sys.exit(2)
    return val


# -------------------------- TOKENS --------------------------------------

def load_tokens(path: Path) -> dict:
    if not path.exists():
        log.error(f"No existe {path}. Lanza primero `python extract_tokens.py`.")
        sys.exit(2)
    return json.loads(path.read_text(encoding="utf-8"))


def cookies_to_dict(cookies: list[dict]) -> dict[str, str]:
    return {c["name"]: c["value"] for c in cookies if c.get("name")}


# -------------------------- API CLIENT ----------------------------------

API_BASE = "https://es.booksy.com/core/v2/business_api/me"


def get_resources(session: requests.Session, biz: str) -> dict[int, str]:
    """Devuelve {staffer_id: nombre} para mapear citas → empleado."""
    url = f"{API_BASE}/businesses/{biz}/resources"
    r = session.get(url, timeout=30)
    if r.status_code == 401:
        raise SessionExpired("Token caducado al pedir resources")
    r.raise_for_status()
    data = r.json()
    out: dict[int, str] = {}
    for res in data.get("resources", []):
        if res.get("type") == "S":  # S = Staffer (empleado), R = Resource (sala/recurso)
            out[res["id"]] = (res.get("name") or "").strip()
    return out


def get_calendar_day(session: requests.Session, biz: str, day: dt.date) -> dict:
    ymd = day.isoformat()
    url = f"{API_BASE}/businesses/{biz}/calendar"
    params = {
        "start_date": ymd,
        "end_date": ymd,
        "include_unconfirmed": "true",
        "version": "3",
        "resources_per_page": "5",
    }
    r = session.get(url, params=params, timeout=30)
    if r.status_code == 401:
        raise SessionExpired(f"Token caducado al pedir calendario {ymd}")
    r.raise_for_status()
    return r.json()


def get_appointment_detail(session: requests.Session, biz: str, appt_uid: int) -> dict | None:
    """Trae el detalle de la cita — incluye datos de cliente con email."""
    url = f"{API_BASE}/businesses/{biz}/appointments/{appt_uid}/"
    try:
        r = session.get(url, timeout=20)
        if r.status_code == 401:
            raise SessionExpired(f"Token caducado al pedir cita {appt_uid}")
        if r.status_code >= 400:
            return None
        return r.json()
    except SessionExpired:
        raise
    except Exception as e:
        log.warning(f"No pude pedir detalle de {appt_uid}: {e}")
        return None


class SessionExpired(Exception):
    pass


# -------------------------- PARSEO --------------------------------------

DAYS_ES = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]


def booking_to_row(
    booking: dict,
    extra_customer: dict | None,
    staffers: dict[int, str],
) -> dict[str, Any] | None:
    """
    Convierte un booking del payload del calendario en una fila para CSV/GHL.
    Devuelve None si la booking no tiene cliente (bloqueos, descansos, etc.).

    El booking del calendario YA trae customer.{id,name,phone} directamente,
    así que no hace falta pedir el endpoint de detalle salvo que quieras email
    (opt-in con --with-email; suele venir como "LOCKED" para clientes de
    marketplace, así que rara vez merece la pena).
    """
    booked_from = booking.get("booked_from", "")  # "2026-05-08T10:00"
    booked_till = booking.get("booked_till", "")
    if "T" not in booked_from:
        return None
    fecha, hora_inicio = booked_from.split("T", 1)
    _, hora_fin = booked_till.split("T", 1) if "T" in booked_till else ("", "")

    # Cliente — viene directamente en booking.customer
    cust = booking.get("customer") or {}
    cliente = (cust.get("name") or "").strip()
    if not cliente:
        # bookings sin cliente (tiempo bloqueado, etc.) los saltamos
        return None
    telefono = (cust.get("phone") or "").strip()
    email = ""
    if extra_customer:
        # Datos de detalle (solo si --with-email): pueden ser "LOCKED"
        e = extra_customer.get("email", "")
        if e and e != "LOCKED":
            email = e
        if not telefono:
            cell = extra_customer.get("cell_phone", "")
            if cell and cell != "LOCKED":
                telefono = cell

    # Servicio
    service = (booking.get("service") or {}).get("name", "")

    # Empleado: en el booking, "resources" lista IDs de staffer y de sala/recurso.
    # Buscamos el primer resource que sea un empleado conocido.
    staffer = ""
    for res in booking.get("resources") or []:
        rid = res.get("id")
        if rid in staffers:
            staffer = staffers[rid]
            break

    try:
        weekday = dt.date.fromisoformat(fecha).weekday()
        dia = DAYS_ES[weekday]
    except Exception:
        dia = ""

    return {
        "fecha": fecha,
        "dia": dia,
        "hora_inicio": hora_inicio[:5],
        "hora_fin": hora_fin[:5],
        "cliente": cliente,
        "servicio": service,
        "empleado": staffer,
        "email": email,
        "telefono": telefono,
        "id_cita": str(booking.get("appointment_uid") or booking.get("id") or ""),
    }


# -------------------------- SALIDA --------------------------------------

CSV_HEADERS = [
    "fecha", "dia", "hora_inicio", "hora_fin",
    "cliente", "servicio", "empleado", "email", "telefono", "id_cita",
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
        log.error(f"GHL devolvió {r.status_code}: {r.text[:300]}")
        r.raise_for_status()
    log.info(f"GHL OK ({r.status_code}).")


def notify_session_problem(message: str) -> None:
    log.warning(f"AVISO DE SESIÓN: {message}")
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
            log.error(f"No pude notificar por webhook: {e}")


# -------------------------- MAIN ----------------------------------------

def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--days", type=int, default=int(env("BOOKSY_DAYS", "3")))
    p.add_argument("--start-offset", type=int, default=int(env("BOOKSY_START_OFFSET", "0")))
    p.add_argument("--no-ghl", action="store_true")
    p.add_argument("--tokens", default=env("BOOKSY_TOKENS_PATH", "tokens.json"))
    p.add_argument("--with-email", action="store_true",
                   help="Pide el endpoint de detalle por cita para sacar email "
                        "(lento, normalmente devuelve LOCKED para clientes de "
                        "marketplace; default: no).")
    args = p.parse_args()

    biz = env("BOOKSY_BUSINESS_ID", required=True)
    out_dir = Path(env("OUTPUT_DIR", str(Path.cwd())))
    out_dir.mkdir(parents=True, exist_ok=True)

    tokens = load_tokens(Path(args.tokens).expanduser().resolve())
    if tokens.get("biz") and str(tokens["biz"]) != str(biz):
        log.warning(f"tokens.biz={tokens['biz']} pero BOOKSY_BUSINESS_ID={biz}. Uso el del .env.")

    today = dt.date.today()
    days = [today + dt.timedelta(days=args.start_offset + i) for i in range(args.days)]
    log.info(f"Rango: {days[0]} → {days[-1]} ({len(days)} día/s)")

    session = requests.Session()
    session.headers.update(tokens.get("headers", {}))
    for c in tokens.get("cookies", []):
        try:
            session.cookies.set(
                c["name"], c["value"],
                domain=c.get("domain"), path=c.get("path", "/"),
            )
        except Exception:
            pass

    rows: list[dict[str, Any]] = []
    detail_cache: dict[int, dict] = {}

    try:
        log.info("Pidiendo lista de empleados…")
        staffers = get_resources(session, biz)
        log.info(f"  {len(staffers)} empleado(s) activos.")

        for day in days:
            log.info(f"  → {day}")
            data = get_calendar_day(session, biz, day)
            bookings = data.get("bookings") or {}
            log.info(f"     {len(bookings)} booking(s) en payload.")

            for bid, b in bookings.items():
                # Solo bookings de cliente (type "B"). El resto son bloqueos.
                if (b.get("type") or "").upper() != "B":
                    continue

                extra = None
                if args.with_email:
                    appt_uid = b.get("appointment_uid")
                    if appt_uid:
                        if appt_uid not in detail_cache:
                            d = get_appointment_detail(session, biz, appt_uid)
                            # En el detalle, el cliente "real" está en
                            # customer.business_customer (con email/cell_phone)
                            if d and isinstance(d.get("customer"), dict):
                                bc = d["customer"].get("business_customer") or {}
                                detail_cache[appt_uid] = bc
                            else:
                                detail_cache[appt_uid] = {}
                        extra = detail_cache[appt_uid]

                row = booking_to_row(b, extra, staffers)
                if row:
                    rows.append(row)

    except SessionExpired as e:
        notify_session_problem(str(e))
        log.error(
            "El token de Booksy ha caducado. Regenéralo con:\n"
            "  1) Lanza Chrome con --remote-debugging-port=9222\n"
            "  2) Logueate en Booksy en esa ventana\n"
            "  3) python extract_tokens.py"
        )
        return 3
    except requests.HTTPError as e:
        log.error(f"Error HTTP: {e}")
        return 4

    # Dedup
    seen = set()
    unique: list[dict[str, Any]] = []
    for r in rows:
        k = (r["fecha"], r["hora_inicio"], r["cliente"], r["id_cita"])
        if k in seen:
            continue
        seen.add(k)
        unique.append(r)
    log.info(f"{len(rows)} totales, {len(unique)} únicas tras dedup.")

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
