# Booksy → GoHighLevel — instalación en Linux

Script que cada mañana se loguea en Booksy Pro, extrae las citas de los próximos
N días (default 3) y las envía a un webhook de GoHighLevel.

## 1. Requisitos del sistema

Linux con Python 3.10+. En Debian / Ubuntu:

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip
```

## 2. Instalación

```bash
sudo mkdir -p /opt/booksy
sudo chown "$USER" /opt/booksy
cd /opt/booksy

# Copia los archivos del paquete (booksy_to_ghl.py, init_session.py,
# requirements.txt, .env.example) — por ejemplo desde tu Mac:
#   scp -r ~/proyectos/booksy-ghl/* user@servidor:/opt/booksy/

python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# Chromium headless + librerías del SO
python -m playwright install chromium
sudo "$PWD/venv/bin/python" -m playwright install-deps chromium
```

## 3. Configuración

```bash
cp .env.example .env
chmod 600 .env
nano .env
```

Variables clave:

| Variable | Para qué sirve |
| --- | --- |
| `BOOKSY_EMAIL` / `BOOKSY_PASSWORD` | Credenciales — se usan solo en el primer login o como fallback cuando `storage_state.json` caduca |
| `BOOKSY_BUSINESS_ID` | Número de la URL del calendario (`/pro/es-es/<ID>/calendar…`). En tu caso `75868`. |
| `STORAGE_STATE_PATH` | Ruta al archivo con la sesión guardada |
| `GHL_WEBHOOK_URL` | URL del Inbound Webhook de HighLevel |
| `OUTPUT_DIR` | Carpeta donde se escriben los CSV/JSON |
| `BOOKSY_DAYS` | Cuántos días extraer (default 3) |
| `BOOKSY_START_OFFSET` | 0 = empezar hoy, 1 = empezar mañana |
| `BOOKSY_ENRICH_EMAIL` | 1 = leer email de cada cliente (lento, casi siempre vacío) |

## 4. Persistencia de sesión (storage_state)

El script soporta dos modos de autenticación:

- **Modo storage_state (recomendado para cron)**: una vez generado el archivo
  `storage_state.json`, el script lo carga al arrancar Chromium y se salta el
  login. Las cookies y `localStorage` quedan persistidos. **Cron lo soporta sin
  problema** porque no requiere ninguna interacción de usuario.
- **Modo credenciales (fallback)**: si el `storage_state.json` no existe o ha
  caducado, el script cae automáticamente a hacer login con
  `BOOKSY_EMAIL`/`BOOKSY_PASSWORD` del `.env` y **regenera** el archivo de
  sesión para la siguiente ejecución. Es el seguro automático: cron seguirá
  funcionando aunque las cookies expiren.

### Generar el storage_state la primera vez

Lo ideal es hacerlo desde un equipo con UI (tu Mac):

```bash
cd ~/proyectos/booksy-ghl
source venv/bin/activate

python init_session.py --output ~/proyectos/booksy-ghl/storage_state.json
```

Lo que va a pasar:
1. Se abre Chromium con la pantalla de login de Booksy.
2. Te logueas a mano (email + contraseña + captcha si lo pide).
3. Cuando veas el calendario, vuelves a la terminal y pulsas Enter.
4. Se guarda `storage_state.json` con los permisos `600`.

Después copia ese archivo al servidor Linux:

```bash
scp ~/proyectos/booksy-ghl/storage_state.json user@servidor:/opt/booksy/storage_state.json
ssh user@servidor 'chmod 600 /opt/booksy/storage_state.json'
```

A partir de aquí, el cron en Linux usará esa sesión sin pedir nada.

### ¿Cuánto dura la sesión?

Booksy no documenta su política de expiración pero en la práctica las sesiones
de paneles profesionales duran **semanas o meses**, mientras la página se siga
visitando. Como el script visita Booksy todos los días, las cookies se renuevan
en cada ejecución y rara vez caducan.

Aun así, si caducan algún día:
- El script lo detecta (intenta abrir el calendario, le redirige al login).
- Hace login automático con `.env` (necesitas tener email + contraseña ahí).
- Guarda un `storage_state.json` nuevo y sigue.

Si quieres prescindir totalmente de tener la contraseña en el `.env`, puedes
dejar `BOOKSY_PASSWORD` vacío. Mientras la sesión esté viva el cron seguirá
funcionando; cuando caduque el script fallará (con un mensaje claro) y tú
ejecutarás `init_session.py` manualmente para regenerarla.

### Crear el webhook en GoHighLevel

1. **Automation → Workflows → New Workflow** en tu sub-cuenta.
2. Trigger: **Inbound Webhook**.
3. Copia la URL en `GHL_WEBHOOK_URL` del `.env`.
4. Acción: lee los campos del JSON. El payload es:

```json
{
  "source": "booksy",
  "generated_at": "2026-05-07T08:00:01Z",
  "count": 6,
  "appointments": [
    {
      "fecha": "2026-05-08",
      "dia": "Viernes",
      "hora_inicio": "10:00",
      "hora_fin": "11:00",
      "cliente": "Rosa Ruiz KR",
      "servicio": "Oferta Clivel Bodysculpt Bono Ya Pagado",
      "empleado": "Natalia",
      "email": "",
      "id_cita": "243472298"
    }
  ]
}
```

Si quieres que cada cita dispare un workflow individual, modifica `post_to_ghl`
para hacer un POST por cita.

## 5. Probar manualmente

```bash
cd /opt/booksy
source venv/bin/activate
set -a; source .env; set +a

# prueba sin enviar a GHL para validar el scraping
python booksy_to_ghl.py --no-ghl --days 3

# prueba completa
python booksy_to_ghl.py
```

## 6. Programar ejecución diaria a las 08:00

```bash
crontab -e
```

```cron
# Booksy → GoHighLevel todas las mañanas a las 08:00
0 8 * * *  cd /opt/booksy && set -a && . /opt/booksy/.env && set +a && /opt/booksy/venv/bin/python booksy_to_ghl.py >> /var/log/booksy.log 2>&1
```

`set -a; . .env; set +a` carga las variables del `.env` en el entorno de cron
(cron NO hereda tu shell).

## 7. CAPTCHA y anti-bot

El script **no intenta saltar CAPTCHAs**: si Booksy muestra uno, no se
resuelve automáticamente. En la práctica esto rara vez es un problema porque:

1. CAPTCHA solo aparece en el login. Con `storage_state.json` el cron no
   pasa por el login casi nunca.
2. La sesión se refresca cada día al ejecutarse y dura semanas/meses.
3. El script va con User-Agent realista, viewport coherente, locale `es-ES`,
   timezone `Europe/Madrid` y desactiva el flag `AutomationControlled` para
   que el navegador no se delate como headless.

Si algún día sí aparece CAPTCHA al hacer login (porque la sesión caducó y
el fallback intentó autenticarse), el script:

1. Lo detecta con heurísticas sobre el DOM (recaptcha/hcaptcha/cloudflare).
2. **No** intenta resolverlo.
3. **Te avisa** por uno de estos canales (configura el que quieras):
   - `GHL_NOTIFY_WEBHOOK` → webhook de HighLevel que te puede mandar SMS/email.
   - `NOTIFY_EMAIL_TO` + `SMTP_*` → email directo.
   - Si no configuras nada, queda solo un WARNING en el log.
4. Sale con código 3 sin extraer datos esa ejecución.
5. Tú entras a tu Mac, lanzas `python init_session.py`, te logueas a mano,
   `scp` el `storage_state.json` al servidor y el cron del día siguiente
   ya funciona.

## 8. Notas y limitaciones

- **Email del cliente**: Booksy oculta los datos de contacto cuando el cliente
  reserva por marketplace (`Número de teléfono bloqueado`, email vacío).
  El campo email se incluye en el CSV/JSON aunque esté vacío.
- **Selectores CSS**: las clases tipo `_card_x81jj_10` son CSS modules con
  hash. Si Booksy actualiza su frontend pueden cambiar. Actualiza los
  selectores en `EXTRACT_JS` si el script deja de encontrar tarjetas.
- **TZ del servidor**: el script ya pasa `Europe/Madrid` al contexto del
  navegador. La fecha del cron usa la del SO: `sudo timedatectl set-timezone Europe/Madrid`.
- **Logs**: `>> /var/log/booksy.log 2>&1` deja histórico. Rota con logrotate.
- **Permisos del storage_state**: el script lo crea con `0600` automáticamente.

## 8. Archivos del proyecto

```
booksy-ghl/
├── booksy_to_ghl.py     # script principal (con persistencia de sesión)
├── init_session.py      # genera storage_state.json a mano (1 sola vez)
├── requirements.txt     # dependencias Python
├── .env.example         # plantilla de configuración
├── INSTALL.md           # esta guía
└── README.md            # resumen rápido
```
