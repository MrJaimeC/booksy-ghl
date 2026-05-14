# Booksy → GoHighLevel

Automatiza la extracción diaria de citas de **Booksy Pro** y las envía al CRM
**GoHighLevel** mediante un Inbound Webhook.

> **TL;DR**: una vez al inicio extraes los tokens de tu sesión Booksy desde
> Chrome (`extract_tokens.py`), y a partir de ahí el cron diario llama a la API
> interna de Booksy con `requests` (sin navegador, sin DataDome, sin captcha).

---

## ¿Qué hace?

1. Lee el calendario de Booksy de los próximos N días (default 3).
2. Saca por cada cita: fecha, día de la semana, hora inicio/fin, cliente,
   teléfono, servicio, empleado, `id_cita`, y opcionalmente email.
3. Deduplica por `(fecha, hora, cliente, id_cita)`.
4. Guarda `citas_booksy_YYYYMMDD.csv` y `.json` en `OUTPUT_DIR`.
5. Hace `POST` con un JSON al webhook de GoHighLevel.

Si la sesión de Booksy caduca (días o semanas de uso), el script:

- Detecta el `401`, sale con código de salida 3.
- Opcionalmente avisa por webhook (`GHL_NOTIFY_WEBHOOK`) o email (`SMTP_*`).
- Solo tienes que volver a lanzar `extract_tokens.py` desde tu Mac con Chrome
  abierto y logueado.

---

## Arquitectura

```
            ┌──────────────────────────────────────────┐
            │  TU MAC (una vez cada cierto tiempo)     │
            │  Chrome con sesión Booksy ya iniciada    │
            │              │                            │
            │  extract_tokens.py  ──▶  tokens.json     │
            └──────────┬───────────────────────────────┘
                       │ scp tokens.json
                       ▼
            ┌──────────────────────────────────────────┐
            │  SERVIDOR LINUX (cron diario 08:00)       │
            │                                          │
            │  booksy_api.py                           │
            │     │                                    │
            │     ├──▶ HTTPS GET  api.booksy.com       │
            │     │                                    │
            │     ├──▶ CSV / JSON local                │
            │     │                                    │
            │     └──▶ POST GoHighLevel webhook        │
            └──────────────────────────────────────────┘
```

Sin Playwright en el cron. Sin DataDome. Sin captcha.

---

## Archivos del proyecto

| Archivo | Para qué sirve |
| --- | --- |
| `booksy_api.py` | **Script principal del cron**. Llama a la API de Booksy con los tokens guardados y envía el JSON a GoHighLevel. |
| `extract_tokens.py` | Conecta a Chrome (CDP) y captura los tokens de la sesión activa en `tokens.json`. Se lanza desde tu Mac cada vez que caduca la sesión. |
| `discover_api.py` | (Opcional / debug) Captura todas las XHR de la SPA de Booksy en `api_capture.json`. Útil para ver qué cambió si Booksy mueve los endpoints. |
| `requirements.txt` | Dependencias Python. |
| `.env.example` | Plantilla de configuración. Cópiala a `.env`. |
| `tokens.json` | (Generado) Headers + cookies de tu sesión Booksy. **Permisos 600**. |
| `booksy_to_ghl.py` + `init_session.py` + `run_local.sh` | Flujo antiguo (DOM scraping con Playwright). Se mantienen como fallback pero **no se usan en el cron**. |

---

## 1. Instalación

Necesitas Python 3.10+ y, **solo en tu Mac**, Google Chrome.

```bash
cd ~/proyectos/booksy-ghl
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

`extract_tokens.py` y `discover_api.py` usan Playwright, así que la primera vez:

```bash
python -m playwright install chromium
```

(Chromium se instala como **fallback** por si no encontramos Chrome real.
`extract_tokens.py` se conecta a tu Chrome ya abierto vía CDP, no abre uno
nuevo, así que en realidad Chromium casi nunca se usa.)

---

## 2. Configuración

```bash
cp .env.example .env
chmod 600 .env
```

Edita `.env`:

| Variable | Para qué sirve | Obligatoria |
| --- | --- | --- |
| `BOOKSY_BUSINESS_ID` | ID del negocio (sale en la URL del calendario, `…/pro/es-es/<ID>/calendar`). En tu caso `75868`. | sí |
| `GHL_WEBHOOK_URL` | URL del Inbound Webhook de GoHighLevel. | sí (salvo `--no-ghl`) |
| `GHL_BEARER_TOKEN` | Bearer opcional si tu webhook lo exige. | no |
| `GHL_NOTIFY_WEBHOOK` | Webhook de aviso cuando el token caduca. | no |
| `OUTPUT_DIR` | Carpeta donde se escriben CSV/JSON. Default: el directorio actual. | no |
| `BOOKSY_DAYS` | Cuántos días extraer. Default 3. | no |
| `BOOKSY_START_OFFSET` | 0 = empezar hoy (default), 1 = mañana. | no |
| `BOOKSY_TOKENS_PATH` | Ruta al `tokens.json`. Default `./tokens.json`. | no |

Las variables que sobran del flujo antiguo (`BOOKSY_PASSWORD`, `STORAGE_STATE_PATH`,
`BOOKSY_CHROME_CHANNEL`…) puedes dejarlas vacías; el script HTTP las ignora.

---

## 3. Generar `tokens.json` la primera vez

Esto solo se hace **desde tu Mac** y solo cuando la sesión de Booksy ha caducado
(la primera vez de todas, y después una vez cada varias semanas/meses).

### 3.1. Cierra TODO Chrome

Cmd+Q sobre Chrome. No basta con cerrar la ventana.

### 3.2. Lanza Chrome con puerto de depuración y perfil dedicado

```bash
/Applications/Google\ Chrome.app/Contents/MacOS/Google\ Chrome \
  --remote-debugging-port=9222 \
  --user-data-dir="$HOME/proyectos/booksy-ghl/chrome_profile"
```

Se abre una ventana de Chrome con un perfil totalmente separado (no te pisa tus
pestañas habituales).

### 3.3. Loguéate en Booksy

Ve a `https://booksy.com/pro/es-es/75868/calendar`, te logueas, y comprueba que
ves el calendario con tus citas.

### 3.4. Lanza el extractor

```bash
cd ~/proyectos/booksy-ghl
source venv/bin/activate
python extract_tokens.py
```

Salida esperada:

```
▶ Pestaña: https://booksy.com/pro/es-es/75868/calendar?...
✔ Guardado /Users/.../tokens.json
  · headers capturados: ['accept-language', 'user-agent', 'x-access-token', ...]
  · cookies de booksy:  31
```

`tokens.json` queda con permisos `600`. **Trátalo como una contraseña.**

---

## 4. Probar en local sin enviar a GHL

```bash
python booksy_api.py --no-ghl --days 3
```

Verás algo como:

```
[INFO] Rango: 2026-05-08 → 2026-05-10 (3 día/s)
[INFO] Pidiendo lista de empleados…
[INFO]   3 empleado(s) activos.
[INFO]   → 2026-05-08
[INFO]      12 booking(s) en payload.
…
[INFO] 18 totales, 18 únicas tras dedup.
[INFO] CSV → ./citas_booksy_20260508.csv
[INFO] JSON → ./citas_booksy_20260508.json
[INFO] Modo --no-ghl: no se envía nada al CRM.
```

Abre el CSV y comprueba que están las citas de los próximos 3 días.

### Argumentos CLI de `booksy_api.py`

| Flag | Qué hace |
| --- | --- |
| `--days N` | Días a extraer (default 3, también `BOOKSY_DAYS`). |
| `--start-offset N` | 0 = hoy (default), 1 = mañana. |
| `--no-ghl` | No envía nada al webhook, solo escribe CSV/JSON. |
| `--with-email` | Pide el endpoint de detalle de cada cita para sacar el email. **Lento** (una llamada por cita) y casi siempre devuelve `LOCKED` para clientes de marketplace. Default: off. |
| `--tokens PATH` | Ruta a `tokens.json` (default `./tokens.json`). |

### Códigos de salida

| Código | Significado |
| --- | --- |
| 0 | OK |
| 2 | Falta variable de entorno requerida (`BOOKSY_BUSINESS_ID`, `GHL_WEBHOOK_URL`…) |
| 3 | Token Booksy caducado (`401`). Regenera con `extract_tokens.py`. |
| 4 | Error HTTP inesperado |

---

## 5. Webhook en GoHighLevel

1. **Automation → Workflows → New Workflow** en tu sub-cuenta.
2. Trigger: **Inbound Webhook**.
3. Copia la URL en `GHL_WEBHOOK_URL` del `.env`.
4. Acción: lee los campos del JSON. El payload es:

```json
{
  "source": "booksy",
  "generated_at": "2026-05-08T08:00:01Z",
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
      "telefono": "+34 612 345 678",
      "id_cita": "243472298"
    }
  ]
}
```

Si quieres que cada cita dispare un workflow individual, modifica
`post_to_ghl()` para hacer un POST por cita.

---

## 6. Instalación en un servidor Linux con cron — paso a paso

> Probado en Debian 12 / Ubuntu 22.04. Para otras distros adapta el gestor
> de paquetes (`dnf`, `apk`…). En el servidor **NO** necesitas Chrome ni
> Playwright: el cron diario solo usa `booksy_api.py`, que es HTTP puro.

### Paso 1 — Conectarte al servidor

```bash
ssh tuusuario@servidor
```

### Paso 2 — Instalar Python y utilidades base

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip cron tzdata
```

Comprueba la versión (necesitas 3.10+):

```bash
python3 --version
```

### Paso 3 — Fijar zona horaria a Madrid

Importante para que la fecha del cron y la del CSV coincidan con tu negocio:

```bash
sudo timedatectl set-timezone Europe/Madrid
date    # comprueba que sale la hora local correcta
```

### Paso 4 — Crear la carpeta de la app

```bash
sudo mkdir -p /opt/booksy
sudo chown "$USER" /opt/booksy
```

### Paso 5 — Subir el código desde tu Mac al servidor

Primero genera el zip limpio en tu Mac (ver sección 8) y súbelo:

```bash
# en tu Mac
cd ~/proyectos
zip -r booksy-ghl.zip booksy-ghl \
  -x 'booksy-ghl/venv/*' \
  -x 'booksy-ghl/chrome_profile/*' \
  -x 'booksy-ghl/__pycache__/*' \
  -x 'booksy-ghl/.env' \
  -x 'booksy-ghl/tokens.json' \
  -x 'booksy-ghl/storage_state.json' \
  -x 'booksy-ghl/api_capture*' \
  -x 'booksy-ghl/citas_booksy_*' \
  -x 'booksy-ghl/.DS_Store'

scp booksy-ghl.zip tuusuario@servidor:/tmp/
```

Luego, ya en el servidor:

```bash
cd /opt/booksy
unzip /tmp/booksy-ghl.zip
mv booksy-ghl/* .
mv booksy-ghl/.env.example .   # mueve también el oculto si lo hay
rmdir booksy-ghl
ls -la                          # comprueba que están booksy_api.py, requirements.txt, .env.example
```

### Paso 6 — Crear el entorno virtual e instalar dependencias

```bash
cd /opt/booksy
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

> No lances `python -m playwright install` aquí. El cron diario no abre
> ningún navegador. Playwright solo está en `requirements.txt` por si en
> el futuro quisieras lanzar `discover_api.py` desde el propio servidor.

### Paso 7 — Configurar el `.env`

```bash
cp .env.example .env
chmod 600 .env
nano .env
```

Mínimo a rellenar:

- `BOOKSY_BUSINESS_ID=75868`
- `GHL_WEBHOOK_URL=https://services.leadconnectorhq.com/hooks/...`
- `OUTPUT_DIR=/var/log/booksy` (o donde quieras guardar los CSV/JSON)

Si vas a usar `OUTPUT_DIR=/var/log/booksy`, créalo:

```bash
sudo mkdir -p /var/log/booksy
sudo chown "$USER" /var/log/booksy
```

### Paso 8 — Subir `tokens.json` desde tu Mac al servidor

`tokens.json` se genera **en tu Mac** con `extract_tokens.py` (ver sección 3),
nunca en el servidor. Una vez generado:

```bash
# en tu Mac
scp ~/proyectos/booksy-ghl/tokens.json tuusuario@servidor:/opt/booksy/tokens.json
ssh tuusuario@servidor 'chmod 600 /opt/booksy/tokens.json'
```

### Paso 9 — Probar la ejecución a mano

```bash
cd /opt/booksy
source venv/bin/activate
set -a; source .env; set +a

# primera prueba sin enviar a GHL
python booksy_api.py --no-ghl --days 3
```

Tienes que ver `[INFO] CSV → ...` y `[INFO] N totales, N únicas tras dedup`
con citas reales. Abre el CSV (`cat /var/log/booksy/citas_booksy_*.csv`) para
comprobar que las filas tienen sentido.

Si todo bien, prueba el envío real al webhook:

```bash
python booksy_api.py --days 3
```

Tienes que ver `[INFO] GHL OK (200).` y la cita debe entrar en GoHighLevel.

### Paso 10 — Programar el cron

```bash
crontab -e
```

Añade esta línea (08:00 todos los días):

```cron
# Booksy → GoHighLevel todas las mañanas a las 08:00
0 8 * * *  cd /opt/booksy && set -a && . /opt/booksy/.env && set +a && /opt/booksy/venv/bin/python /opt/booksy/booksy_api.py >> /var/log/booksy.log 2>&1
```

Notas importantes:

- `set -a; . /opt/booksy/.env; set +a` carga las variables del `.env` en el
  entorno del cron (cron **no** hereda tu shell, así que sin esto faltaría
  `BOOKSY_BUSINESS_ID`, `GHL_WEBHOOK_URL`…).
- Las rutas en `crontab` son **absolutas a propósito**; cron arranca con un
  `PATH` mínimo.
- `>> /var/log/booksy.log 2>&1` deja histórico. Crea el log y dale permisos:

```bash
sudo touch /var/log/booksy.log
sudo chown "$USER" /var/log/booksy.log
```

### Paso 11 — Comprobar el log al día siguiente

```bash
tail -n 50 /var/log/booksy.log
```

Tienes que ver una entrada con la marca de tiempo de las 08:00.

### Paso 12 — Rotación del log (opcional pero recomendado)

```bash
sudo tee /etc/logrotate.d/booksy >/dev/null <<'EOF'
/var/log/booksy.log {
    weekly
    rotate 8
    compress
    missingok
    notifempty
    copytruncate
}
EOF
```

### Paso 13 — Avisos cuando el token caduque

Si la sesión de Booksy caduca, el cron sale con código 3. Para enterarte el
mismo día:

1. Crea un **segundo** Inbound Webhook en GoHighLevel (workflow distinto que
   te mande SMS o email).
2. Pon su URL en `.env` como `GHL_NOTIFY_WEBHOOK=...`.
3. Cuando ocurra el `401`, `booksy_api.py` hace `POST` a ese webhook con
   `{"alert": "session_needs_refresh"}` antes de salir.

Y para regenerar el token, repite los pasos de la sección 3 en tu Mac y
vuelve a hacer `scp tokens.json` del paso 8.

---

## 7. Renovar `tokens.json` cuando caduque

Cuando Booksy invalide la sesión (en la práctica pasa cada varias semanas), el
cron empezará a salir con código 3 y `[ERROR] El token de Booksy ha caducado`.
Para regenerarlo:

1. En tu Mac: cierra Chrome, lánzalo otra vez con
   `--remote-debugging-port=9222 --user-data-dir=...`.
2. Loguéate en Booksy.
3. `python extract_tokens.py` (genera `tokens.json` nuevo).
4. `scp tokens.json user@servidor:/opt/booksy/tokens.json`.

Listo. El cron del día siguiente vuelve a funcionar.

> **Truco**: configura `GHL_NOTIFY_WEBHOOK` con un Inbound Webhook de GHL que
> te mande SMS cuando reciba la alerta `session_needs_refresh`. Así te enteras
> el mismo día que caduca y no pierdes una semana de citas sin avisar.

---

## 8. Empaquetar el proyecto (sin `venv` ni `chrome_profile`)

Para mandar la carpeta a otra persona o subirla al servidor, lo limpio es
generar un zip que excluya el entorno virtual, el perfil de Chrome y los
artefactos generados. Desde la carpeta padre:

```bash
cd ~/proyectos
zip -r booksy-ghl.zip booksy-ghl \
  -x 'booksy-ghl/venv/*' \
  -x 'booksy-ghl/chrome_profile/*' \
  -x 'booksy-ghl/__pycache__/*' \
  -x 'booksy-ghl/*/__pycache__/*' \
  -x 'booksy-ghl/.env' \
  -x 'booksy-ghl/tokens.json' \
  -x 'booksy-ghl/storage_state.json' \
  -x 'booksy-ghl/api_capture*.json' \
  -x 'booksy-ghl/api_capture*.txt' \
  -x 'booksy-ghl/citas_booksy_*.csv' \
  -x 'booksy-ghl/citas_booksy_*.json' \
  -x 'booksy-ghl/.DS_Store' \
  -x 'booksy-ghl/*/.DS_Store'
```

Qué excluyo y por qué:

- `venv/` → cada máquina genera el suyo (tamaño y rutas absolutas no portables).
- `chrome_profile/` → cookies de tu Chrome, no debe viajar.
- `__pycache__/` → bytecode regenerable.
- `.env` → tiene secretos (manda `.env.example`).
- `tokens.json` / `storage_state.json` → sesión de Booksy, no debe viajar.
- `api_capture*.{json,txt}` → debug, pesados.
- `citas_booksy_*.{csv,json}` → datos de clientes, no deberían entrar en un zip
  para compartir.

Para comprobar antes de enviar:

```bash
unzip -l booksy-ghl.zip | head -40
```

Si prefieres `.tar.gz` (más ligero y nativo en Linux):

```bash
cd ~/proyectos
tar --exclude='booksy-ghl/venv' \
    --exclude='booksy-ghl/chrome_profile' \
    --exclude='booksy-ghl/__pycache__' \
    --exclude='booksy-ghl/.env' \
    --exclude='booksy-ghl/tokens.json' \
    --exclude='booksy-ghl/storage_state.json' \
    --exclude='booksy-ghl/api_capture*' \
    --exclude='booksy-ghl/citas_booksy_*' \
    --exclude='booksy-ghl/.DS_Store' \
    -czvf booksy-ghl.tar.gz booksy-ghl
```

---

## 9. Notas y limitaciones

- **Email del cliente**: cuando el cliente reserva por marketplace de Booksy,
  el email viene como `LOCKED`. El campo se incluye en el CSV/JSON aunque
  esté vacío. El teléfono sí suele venir.
- **Bloqueos / descansos**: las entradas del calendario que no son citas con
  cliente (tiempo bloqueado, breaks, etc.) se filtran automáticamente.
- **Cambios en la API de Booksy**: si algún día las llamadas dejan de
  funcionar (cambio de versión), lanza `discover_api.py` desde Chrome con
  CDP para volver a capturar los endpoints reales.
- **Permisos de archivos sensibles**: `.env` y `tokens.json` se crean con
  `0600`. No los versiones en git.
- **Zona horaria**: el script asume que el servidor está en `Europe/Madrid`.
  En Linux: `sudo timedatectl set-timezone Europe/Madrid`.
