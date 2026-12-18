"""
Servidor local de la Plataforma de Google Ads.

Además de servir los archivos estáticos y el endpoint /api/fetch (descarga
de páginas del lado del servidor para el Generador de copys, evitando el
bloqueo CORS del navegador), este servidor ahora protege la app con
usuario/contraseña:

- Registro abierto: cualquiera con el link puede crear su cuenta en /login.
- Contraseñas guardadas con hash + salt (PBKDF2-SHA256), nunca en texto
  plano, en una base SQLite local (`data.db`, se crea sola al arrancar).
- Sesión por cookie httpOnly + SameSite=Lax, válida 14 días.
- Todo lo que no sea la pantalla de login/registro (`/login`) o los
  endpoints de esa pantalla requiere sesión válida — si no la hay, la app
  redirige a /login.

Nota de seguridad: esto es suficiente para uso interno en red local/
localhost, tal como corre hoy. Si esta app se llega a exponer en una red
compartida o en internet, hace falta HTTPS + cookie "Secure", y probablemente
cerrar el registro abierto (dar de alta cuentas a mano) — ver README.md.

Correr con:
    python3 server.py
"""

import contextlib
from concurrent.futures import ThreadPoolExecutor
import datetime
import hashlib
import http.cookies
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import zoneinfo
from collections import defaultdict
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import account_audit
import bigquery_client
import claude_client
import hoteles_ia
import negativos_ia
import google_ads_client
import twofa

# Igual que el estándar, pero las tareas heredan la sección y el usuario del contador de uso de Google Ads.
ThreadPoolExecutor = google_ads_client.ThreadPoolExecutor

PORT = int(os.environ.get("PORT", 8642))
TIMEOUT_SECONDS = 15
MAX_BYTES = 5_000_000  # 5 MB — suficiente para una página, evita descargas gigantes

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# DATA_DIR es configurable para que en producción la base de datos viva en un
# volumen persistente separado del código (ver Dockerfile) — en local, sin la
# variable de entorno, sigue guardándose junto a server.py como siempre.
DATA_DIR = os.environ.get("DATA_DIR", BASE_DIR)
DB_PATH = os.path.join(DATA_DIR, "data.db")

# En producción (detrás de HTTPS) la cookie de sesión debe llevar el atributo
# Secure — en local (http://localhost) un navegador la ignoraría y rompería
# el login, así que solo se activa si PMH_SECURE_COOKIES=1 (ver Dockerfile).
SECURE_COOKIES = os.environ.get("PMH_SECURE_COOKIES") == "1"

SESSION_COOKIE = "pmh_session"
SESSION_TTL_SECONDS = 60 * 60 * 24 * 14  # 14 días
PBKDF2_ITERATIONS = 200_000
# 6 era muy corto — con el rate limiting ya puesto (8 intentos/5min por IP)
# una contraseña de 10+ caracteres hace que la fuerza bruta, incluso
# offline si algún día se filtrara la base, tome muchísimo más tiempo.
MIN_PASSWORD_LENGTH = 10
# El username se pinta sin más filtro que escapeHtml() en varias pantallas
# (Administración, sidebar). escapeHtml() ya neutraliza cualquier intento de
# XSS ahí, pero esto es una segunda capa: sin esta validación, cualquiera
# podría registrar un username con comillas/backticks/espacios raros — no
# es explotable hoy, pero alcanza con que un futuro cambio olvide escapar en
# algún lugar nuevo. Se permiten letras, números, y . _ @ + - (cubre tanto
# usuarios tipo "cesar.vasquez" como usernames que son un email).
USERNAME_RE = re.compile(r"^[a-zA-Z0-9._@+-]{3,100}$")

# El rate limiting de login (_login_limiter) es por IP y vive en memoria —
# no protege contra fuerza bruta distribuida (muchas IPs distintas probando
# la misma cuenta) y se resetea en cada redeploy. Este bloqueo es por
# cuenta, se guarda en la base (sobrevive redeploys), y es independiente
# de la IP de quien lo intente.
LOGIN_LOCKOUT_THRESHOLD = 5
LOGIN_LOCKOUT_SECONDS = 15 * 60

# Código de invitación para poder registrarse — ahora que la API de Google
# Ads está conectada de verdad (lectura Y escritura sobre cuentas reales de
# clientes), el registro abierto dejó de ser aceptable: cualquiera con el
# link podía crear una cuenta y, sin ningún control adicional, leer/escribir
# en cualquiera de las 1100+ cuentas del MCC. Fail-secure: si esta variable
# no está configurada, el registro queda CERRADO (no hay registro abierto
# por default) — hay que setearla explícitamente para permitir altas nuevas.
REGISTRATION_CODE = os.environ.get("PMH_REGISTRATION_CODE")

# Usuarios con acceso a TODAS las cuentas del MCC sin restricción — el resto
# de usuarios (por default, cualquiera nuevo) solo puede leer/escribir en
# las cuentas que se le asignen explícitamente en user_account_access (ver
# init_db). Se sincroniza en cada arranque, así que basta con actualizar
# esta variable en Railway y redesplegar para agregar o quitar admins.
ADMIN_USERNAMES = {u.strip().lower() for u in os.environ.get("PMH_ADMIN_USERNAMES", "").split(",") if u.strip()}

# Cualquier admin puede borrar a otro admin (protección contra eso: ninguna,
# es un modelo de confianza entre pares) — EXCEPTO a las cuentas listadas
# acá, que /api/admin/users/delete rechaza siempre sin importar quién esté
# logueado. La única forma de borrarlas de verdad es sacarlas primero de
# esta variable en Railway y redesplegar.
SUPER_ADMIN_USERNAMES = {u.strip().lower() for u in os.environ.get("PMH_SUPER_ADMIN_USERNAMES", "").split(",") if u.strip()}

# Usuarios a los que se les quita la doble autenticación en el próximo arranque (salida de emergencia; ver init_db).
# Se usa solo si alguien se quedó sin su teléfono ni códigos y no hay otro super admin que pueda quitársela; la
# variable debe retirarse de Railway después del reingreso, o la 2FA se borraría en cada reinicio.
# Con PMH_2FA_REQUIRE_ALL=1 la doble autenticación es obligatoria para TODOS los usuarios, no solo para
# administradores y super admin. Apagada por defecto: se enciende y se apaga desde Railway sin tocar código
# (al apagarla, quien ya activó su 2FA la conserva; solo deja de exigirse a quien no la tiene).
TWOFA_REQUIRE_ALL = os.environ.get("PMH_2FA_REQUIRE_ALL", "").strip().lower() in ("1", "true", "si", "sí", "yes")
TWOFA_EMERGENCY_RESET = {u.strip().lower() for u in os.environ.get("PMH_2FA_EMERGENCY_RESET", "").split(",") if u.strip()}


# ---------------------------------------------------------------------------
# Rate limiting — en memoria, ventana deslizante. Suficiente para un solo
# proceso (como corre hoy); si algún día esto corre con más de una réplica,
# cada réplica llevaría su propia cuenta y el límite real efectivo sería
# más alto — para eso haría falta un store compartido (ej. Redis), no vale
# la pena la dependencia mientras siga siendo un solo proceso.
# ---------------------------------------------------------------------------

class RateLimiter:
    def __init__(self):
        self._hits = defaultdict(list)
        self._lock = threading.Lock()

    def allow(self, key, max_requests, window_seconds):
        now = time.time()
        with self._lock:
            hits = self._hits[key]
            cutoff = now - window_seconds
            while hits and hits[0] < cutoff:
                hits.pop(0)
            if len(hits) >= max_requests:
                return False
            hits.append(now)
            return True


# Login/registro: por IP, porque todavía no hay sesión con la que identificar
# a quién está intentando entrar. Límite generoso para no estorbar a alguien
# que se equivoca de contraseña un par de veces, pero suficiente para frenar
# fuerza bruta automatizada (8 intentos / 5 min ≈ 96/hora como máximo).
_login_limiter = RateLimiter()
_register_limiter = RateLimiter()
LOGIN_RATE_LIMIT = (8, 300)
REGISTER_RATE_LIMIT = (5, 300)

# Endpoints de escritura real (negativos, ajuste de ROAS): por usuario ya
# autenticado, no por IP — para que una sesión comprometida o un script
# desatendido no pueda automatizar cambios reales sobre las cuentas de
# clientes sin límite. 30/min alcanza de sobra para uso normal (cada llamada
# ya sube una lista completa de términos, no una por término).
_write_limiter = RateLimiter()

# Cuentas que cuelgan de cada sub-MCC (para el acceso por MCC). Recorrer un
# MCC grande son varias consultas a Google Ads, así que se cachea unos
# minutos: una cuenta nueva del hotel aparece sola en ese plazo, y una que
# se saque del MCC deja de ser accesible en ese mismo plazo.
MCC_MEMBERS_TTL_SECONDS = 600
_mcc_members_cache = {}
_mcc_members_lock = threading.Lock()


def get_mcc_member_ids(mcc_customer_id):
    """Set de customer_id de las cuentas hoja debajo de un sub-MCC, o None si
    no se pudo consultar (fail-secure: quien llama debe tratarlo como "sin
    acceso", y un fallo NO se cachea para reintentar en la próxima llamada)."""
    now = time.time()
    with _mcc_members_lock:
        hit = _mcc_members_cache.get(mcc_customer_id)
        if hit and hit[0] > now:
            return hit[1]
    try:
        members = {a["id"] for a in google_ads_client.list_mcc_group_accounts(mcc_customer_id)}
    except Exception as e:  # noqa: BLE001
        print(f"[mcc-access] no se pudo resolver el MCC {mcc_customer_id}: {str(e)[:200]}", flush=True)
        return None
    with _mcc_members_lock:
        _mcc_members_cache[mcc_customer_id] = (now + MCC_MEMBERS_TTL_SECONDS, members)
    return members
WRITE_RATE_LIMIT = (30, 60)
# Anuncios nuevos: cuentas por tanda (cada una es una escritura real al aplicar, y el tope por minuto es AD_WRITE_RATE_LIMIT).
AD_CREATE_MAX_ACCOUNTS = 40
PMAX_CREATE_MAX_TARGETS = 120  # grupos de recursos por tanda: una cuenta puede tener varias campañas de Performance Max marcadas
MAX_REQUEST_BYTES = 48 * 1024 * 1024  # las imágenes de Performance Max viajan en base64 dentro del JSON
# Los anuncios tienen su propio tope de escrituras (una por cuenta): una tanda de 40 cuentas cabe con margen y el resto de
# escrituras de la plataforma sigue con WRITE_RATE_LIMIT.
AD_WRITE_RATE_LIMIT = (60, 60)
# Presupuestos mensuales de cuenta (Ritmo de consumo): filas por petición (el navegador parte los archivos grandes en tandas) y
# tope de propuestas enviadas a Google por usuario y minuto. Cada propuesta es una escritura real de Google Ads.
BUDGET_MAX_ROWS = 30
BUDGET_WRITE_RATE_LIMIT = (60, 60)
# Anuncios nuevos por plantilla: tope de anuncios por cuenta y por tanda, y tamaño de una plantilla guardada.
AD_BULK_MAX_PER_ACCOUNT = 300
AD_BULK_MAX_TOTAL = 1500
AD_TEMPLATE_MAX_CHARS = 60000
AD_TEMPLATE_MAX_COUNT = 200
# Programación de activar o pausar anuncios o grupos de recursos: la hora es la de cada cuenta; si no se pudo ejecutar a tiempo
# (reinicio, caída del servidor, cuota o error pasajero de Google), se reintenta hasta el margen de su acción y, pasado ese
# margen, no se ejecuta. Decisión de la persona dueña (2026-11-26): activar 6 h (activar tarde puede ser peor que no
# activar) y pausar 24 h (pausar tarde sigue siendo mejor que no pausar: los anuncios seguirían gastando).
SCHEDULE_CATCHUP_SECONDS = 6 * 3600
SCHEDULE_CATCHUP_PAUSE_SECONDS = 24 * 3600


def _schedule_catchup_seconds(action):
    return SCHEDULE_CATCHUP_PAUSE_SECONDS if action == "PAUSED" else SCHEDULE_CATCHUP_SECONDS


SCHEDULE_RETRY_SECONDS = 300
SCHEDULE_MAX_ATTEMPTS = 3
SCHEDULE_MAX_PENDING = 100
SCHEDULER_INTERVAL_SECONDS = max(5, int(os.environ.get("PMH_SCHEDULER_INTERVAL_SECONDS", "60") or 60))

# Análisis con IA (Claude): cada llamada cuesta dinero real en la API de
# Anthropic, a diferencia del resto de endpoints — límite mucho más
# conservador que el de escritura normal. Por usuario, no por IP.
_ai_limiter = RateLimiter()
AI_RATE_LIMIT = (10, 3600)
# Generador de copys con IA: su propio tope por usuario (hasta 2 llamadas a Claude por generación).
_copy_limiter = RateLimiter()
COPY_RATE_LIMIT = (10, 3600)
# Textos de Anuncios nuevos con IA (solo super admin): hasta 2 llamadas a Claude por generación.
AD_TEXT_AI_RATE_LIMIT = (20, 3600)
# Cada auditoría hace ~12 consultas a Google Ads, que comparten la cuota del
# developer token de todo el equipo — por eso su propio tope por usuario.
_audit_limiter = RateLimiter()
AUDIT_RATE_LIMIT = (10, 3600)
# Auditoría de varias cuentas: cada cuenta del lote es una auditoría; el lote es de hasta 20 y el
# navegador las pide una por una, así que el tope por hora es mayor, pero sigue siendo por usuario.
_audit_batch_limiter = RateLimiter()
AUDIT_BATCH_RATE_LIMIT = (40, 3600)
# Campañas > Dónde invertir: una petición de solo lectura por cuenta (seis consultas a Google), hasta 200 cuentas por hora y usuario.
_invest_limiter = RateLimiter()
INVEST_RATE_LIMIT = (200, 3600)
# Ranking de precio de Hoteles: una consulta de solo lectura por cuenta, hasta 150 cuentas por hora y usuario.
_hotel_rank_limiter = RateLimiter()
_hotel_itin_limiter = RateLimiter()
HOTEL_RANK_RATE_LIMIT = (150, 3600)
HOTEL_ITIN_RATE_LIMIT = (120, 3600)

# /api/change-password verifica una contraseña actual, igual que el login —
# por usuario ya autenticado (no por IP), para frenar fuerza bruta contra la
# contraseña vigente sin depender del límite de /api/login.
_change_password_limiter = RateLimiter()
CHANGE_PASSWORD_RATE_LIMIT = (8, 300)

# Doble autenticación (TOTP, ver twofa.py). El segundo paso del login se limita por IP (todavía no hay
# sesión) y además cuenta fallos por usuario (twofa_failed → bloqueo temporal, igual que la contraseña);
# la activación y el resto de acciones de seguridad se limitan por usuario con sesión. Cada «desafío»
# (lo que sigue a una contraseña correcta) dura 5 minutos y admite 5 intentos.
_twofa_login_limiter = RateLimiter()
TWOFA_LOGIN_RATE_LIMIT = (10, 300)
_twofa_setup_limiter = RateLimiter()
TWOFA_SETUP_RATE_LIMIT = (12, 600)
TWOFA_CHALLENGE_SECONDS = 300
TWOFA_MAX_ATTEMPTS = 5
# Mientras un administrador no active su 2FA, el servidor solo le deja usar estas rutas (todo lo demás
# de /api/ responde 403): ocultar el menú en el navegador no basta.
TWOFA_SETUP_ALLOWED_PATHS = {
    "/api/me", "/api/logout", "/api/language", "/api/change-password", "/api/login", "/api/login/2fa", "/api/register",
}

SUPPORTED_LANGUAGES = ("es", "en")  # idiomas de la interfaz

# Rutas que no requieren sesión (la pantalla de login/registro y sus llamadas).
PUBLIC_PATHS = {"/login", "/login.html", "/login.js", "/styles.css", "/i18n.js", "/i18n-en.js"}

# Único listado de archivos servibles — evita que SimpleHTTPRequestHandler
# exponga por accidente server.py, data.db (tiene los hashes de contraseña)
# o cualquier otro archivo de la carpeta.
STATIC_FILES = {
    "/": "index.html",
    "/index.html": "index.html",
    "/app.js": "app.js",
    "/engine.js": "engine.js",
    "/i18n.js": "i18n.js",
    "/i18n-en.js": "i18n-en.js",
    "/styles.css": "styles.css",
    "/login": "login.html",
    "/login.html": "login.html",
    "/login.js": "login.js",
    "/styles-roiback.css": "styles-roiback.css",
    # Librerías de terceros servidas desde aquí (ver webapp/vendor/LEEME.md): así la página no depende
    # de que unpkg o jsdelivr respondan para poder pintarse.
    "/vendor/lucide.min.js": "vendor/lucide.min.js",
    "/vendor/xlsx.full.min.js": "vendor/xlsx.full.min.js",
    "/vendor/chart.umd.min.js": "vendor/chart.umd.min.js",
    "/vendor/chartjs-plugin-datalabels.min.js": "vendor/chartjs-plugin-datalabels.min.js",
    "/vendor/qrcode.js": "vendor/qrcode.js",
}
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
}


# ---------------------------------------------------------------------------
# Base de datos — usuarios y sesiones
# ---------------------------------------------------------------------------

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def save_audit_history(user_id, customer_id, simulated, report, ctx, days):
    sc = report["score"]
    findings = [{"id": f["id"], "severity": f["severity"], "title": f["title"]} for f in report["findings"]]
    conn = get_db()
    try:
        conn.execute(
            """INSERT INTO audit_history (customer_id, account_name, user_id, simulated, created_at, days, rules_version,
                   goal, target, score_total, label, critical, warnings, info, area_scores, findings)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (customer_id, (report.get("meta") or {}).get("account_name") or "", user_id, 1 if simulated else 0, time.time(), days,
             account_audit.RULES_VERSION, ctx.get("goal"), ctx.get("target"), sc["total"], sc["label"], sc["critical"], sc["warnings"],
             sc["info"], json.dumps({a: v["score"] for a, v in sc["by_area"].items()}, ensure_ascii=False),
             json.dumps(findings, ensure_ascii=False)),
        )
        conn.commit()
    finally:
        conn.close()


def load_audit_history(customer_id, simulated, limit=50):
    """Las últimas `limit` auditorías de la cuenta, de la más vieja a la más nueva."""
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM audit_history WHERE customer_id = ? AND simulated = ? ORDER BY created_at DESC, id DESC LIMIT ?",
            (customer_id, 1 if simulated else 0, limit),
        ).fetchall()
    finally:
        conn.close()
    out = []
    for r in reversed(rows):
        out.append({
            "id": r["id"], "at": datetime.datetime.fromtimestamp(r["created_at"]).isoformat(timespec="seconds"),
            "days": r["days"], "rules_version": r["rules_version"], "goal": r["goal"], "target": r["target"],
            "score": r["score_total"], "label": r["label"], "critical": r["critical"], "warnings": r["warnings"], "info": r["info"],
            "areas": json.loads(r["area_scores"] or "{}"), "findings": json.loads(r["findings"] or "[]"),
        })
    return out


def init_db():
    conn = get_db()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                salt TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
            """
        )
        # is_admin no estaba en el esquema original — las bases ya existentes
        # (producción incluida) necesitan la migración explícita; CREATE
        # TABLE IF NOT EXISTS no le agrega columnas a una tabla que ya existe.
        try:
            conn.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError:
            pass  # ya existe, de un arranque anterior
        # Bloqueo de cuenta tras varios intentos fallidos de login seguidos —
        # ver LOGIN_LOCKOUT_THRESHOLD/LOGIN_LOCKOUT_SECONDS y _handle_login.
        try:
            conn.execute("ALTER TABLE users ADD COLUMN failed_login_attempts INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute("ALTER TABLE users ADD COLUMN locked_until REAL")
        except sqlite3.OperationalError:
            pass
        # Se activa cuando un admin restablece la contraseña de alguien (ver
        # _handle_admin_reset_password) — obliga a definir una contraseña
        # propia antes de poder usar el resto de la app, para que la temporal
        # que le pasaron por fuera de la plataforma no quede como definitiva.
        try:
            conn.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError:
            pass
        # Último ingreso exitoso (login o registro, que también deja logueado
        # de una vez) — se muestra en Administración para saber quién ha
        # entrado y cuándo fue la última vez. NULL para cuentas creadas antes
        # de este campo que nunca volvieron a entrar.
        try:
            conn.execute("ALTER TABLE users ADD COLUMN last_login_at REAL")
        except sqlite3.OperationalError:
            pass
        # Doble autenticación (TOTP, ver twofa.py): el secreto se guarda CIFRADO con PMH_2FA_KEY; el pendiente
        # es el de una activación que todavía no se confirmó con un código. totp_last_step impide reutilizar
        # un código; twofa_failed cuenta los códigos errados seguidos (aparte de los intentos de contraseña,
        # para que volver a poner la contraseña no reinicie el conteo).
        for ddl in (
            "ALTER TABLE users ADD COLUMN totp_secret_enc TEXT",
            "ALTER TABLE users ADD COLUMN totp_pending_enc TEXT",
            "ALTER TABLE users ADD COLUMN totp_enabled INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE users ADD COLUMN totp_last_step INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE users ADD COLUMN twofa_failed INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE users ADD COLUMN totp_enabled_at REAL",
        ):
            try:
                conn.execute(ddl)
            except sqlite3.OperationalError:
                pass
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS login_challenges (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS recovery_codes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                code_hash TEXT NOT NULL,
                used_at REAL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_recovery_codes_user ON recovery_codes(user_id)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS twofa_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                actor_id INTEGER,
                target_id INTEGER,
                event TEXT NOT NULL
            )
            """
        )
        # Idioma de la interfaz que eligió la persona ('es' o 'en'). NULL = todavía no eligió: el navegador
        # decide y, si ya había elegido ahí, se guarda en cuanto entra.
        try:
            conn.execute("ALTER TABLE users ADD COLUMN language TEXT")
        except sqlite3.OperationalError:
            pass
        # Qué cuenta de Google Ads (customer_id) puede tocar cada usuario que
        # NO sea admin — sin ninguna fila acá, un usuario no-admin no puede
        # leer ni escribir en ninguna cuenta (fail-secure: antes de esto,
        # cualquier usuario autenticado podía tocar cualquiera de las 1100+
        # cuentas del MCC con solo mandar el customer_id).
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_account_access (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                customer_id TEXT NOT NULL,
                account_name TEXT,
                created_at REAL NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id),
                UNIQUE(user_id, customer_id)
            )
            """
        )
        # Acceso por MCC: en vez de una fila por cuenta, el usuario queda
        # ligado a un sub-MCC (una marca de hotel) y puede tocar TODAS las
        # cuentas que cuelguen de él, incluidas las que se abran después —
        # la pertenencia se resuelve contra Google Ads al momento de chequear
        # (con caché corto), no se copia a user_account_access.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_mcc_access (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                mcc_customer_id TEXT NOT NULL,
                mcc_name TEXT,
                created_at REAL NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id),
                UNIQUE(user_id, mcc_customer_id)
            )
            """
        )
        # Qué cuentas quiere vigilar cada usuario en "Ritmo de consumo" —
        # independiente de user_account_access (permiso para tocar/leer una
        # cuenta): un admin puede acceder a cualquiera de las 1100+ cuentas
        # del MCC pero eso no significa que quiera verlas TODAS en este
        # tablero, así que acá cada quien arma su propia lista.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_pacing_watchlist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                customer_id TEXT NOT NULL,
                account_name TEXT,
                created_at REAL NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id),
                UNIQUE(user_id, customer_id)
            )
            """
        )
        # MCCs completos agregados desde "Agregar un MCC completo" (Ritmo de consumo)
        # y qué cuentas trajo cada uno, para poder listarlos y quitar uno entero
        # con una "X" sin tocar las cuentas que el usuario agregó a mano.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_pacing_mcc_groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                group_customer_id TEXT NOT NULL,
                group_name TEXT,
                created_at REAL NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id),
                UNIQUE(user_id, group_customer_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_pacing_mcc_group_accounts (
                user_id INTEGER NOT NULL,
                group_customer_id TEXT NOT NULL,
                customer_id TEXT NOT NULL,
                PRIMARY KEY(user_id, group_customer_id, customer_id)
            )
            """
        )
        # Pausas y activaciones de campañas hechas desde la sección Campañas: quién, cuándo y de qué estado a cuál.
        # Recomendaciones automáticas pausadas o reactivadas desde la Auditoría: quién, cuándo, cuenta y tipo.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS recommendation_subscription_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                user_id INTEGER,
                customer_id TEXT NOT NULL,
                rec_type TEXT NOT NULL,
                new_status TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS campaign_budget_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                user_id INTEGER,
                customer_id TEXT NOT NULL,
                campaign_id TEXT NOT NULL,
                campaign_name TEXT,
                old_budget REAL,
                new_budget REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS account_budget_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                user_id INTEGER,
                customer_id TEXT NOT NULL,
                month TEXT NOT NULL,
                action TEXT NOT NULL,
                old_limit REAL,
                new_limit REAL NOT NULL,
                currency TEXT,
                proposal TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS campaign_status_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                user_id INTEGER,
                customer_id TEXT NOT NULL,
                campaign_id TEXT NOT NULL,
                campaign_name TEXT,
                old_status TEXT,
                new_status TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ad_creation_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                user_id INTEGER,
                customer_id TEXT NOT NULL,
                campaign_id TEXT,
                campaign_name TEXT,
                ad_group_id TEXT NOT NULL,
                ad_group_name TEXT,
                ad_id TEXT,
                final_url TEXT,
                headlines TEXT,
                descriptions TEXT
            )
            """
        )
        # Grupos de recursos de Performance Max creados desde Anuncios nuevos (siempre pausados): una fila por cuenta.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pmax_creation_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                user_id INTEGER,
                customer_id TEXT NOT NULL,
                campaign_id TEXT,
                campaign_name TEXT,
                asset_group_id TEXT,
                asset_group_name TEXT,
                final_url TEXT,
                headlines TEXT,
                long_headlines TEXT,
                descriptions TEXT,
                business_name TEXT,
                images INTEGER,
                videos INTEGER
            )
            """
        )
        # Señales copiadas a cada grupo de recursos nuevo (JSON {themes, audience, source_name}); las bases que ya existían necesitan la migración.
        try:
            conn.execute("ALTER TABLE pmax_creation_log ADD COLUMN signals TEXT")
        except sqlite3.OperationalError:
            pass  # ya existe, de un arranque anterior
        # Posiciones fijadas (pin) de cada anuncio creado, como JSON {"h": [0, 1, ...], "d": [...]}; las bases que ya
        # existían (producción) necesitan la migración explícita.
        try:
            conn.execute("ALTER TABLE ad_creation_log ADD COLUMN pins TEXT")
        except sqlite3.OperationalError:
            pass  # ya existe, de un arranque anterior
        # Activar o pausar anuncios por etiqueta (Anuncios nuevos): una fila por anuncio cambiado.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ad_status_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                user_id INTEGER,
                customer_id TEXT NOT NULL,
                ad_group_id TEXT NOT NULL,
                ad_id TEXT NOT NULL,
                campaign_name TEXT,
                ad_group_name TEXT,
                label TEXT,
                old_status TEXT,
                new_status TEXT NOT NULL,
                source TEXT,
                schedule_id INTEGER
            )
            """
        )
        # Programaciones de activar o pausar por etiqueta (Anuncios nuevos): qué, cuándo (hora de cada cuenta) y cómo salió.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ad_schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                user_id INTEGER,
                mcc_id TEXT NOT NULL,
                mcc_name TEXT,
                label TEXT NOT NULL,
                action TEXT NOT NULL,
                run_date TEXT NOT NULL,
                run_time TEXT NOT NULL,
                accounts TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ad_schedule_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                schedule_id INTEGER NOT NULL,
                customer_id TEXT NOT NULL,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                started_at REAL,
                finished_at REAL,
                ok_count INTEGER NOT NULL DEFAULT 0,
                skipped_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                message TEXT,
                UNIQUE (schedule_id, customer_id)
            )
            """
        )
        # Programaciones de grupos de recursos de Performance Max: misma tabla, con `kind` ('label' o 'asset_group'); en las de
        # grupos de recursos, cada cuenta de `accounts` lleva su lista `groups`. Las bases que ya existían necesitan la migración.
        try:
            conn.execute("ALTER TABLE ad_schedules ADD COLUMN kind TEXT NOT NULL DEFAULT 'label'")
        except sqlite3.OperationalError:
            pass  # ya existe, de un arranque anterior
        # Activar o pausar grupos de recursos de Performance Max (a mano o programado): una fila por grupo cambiado.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS asset_group_status_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                user_id INTEGER,
                customer_id TEXT NOT NULL,
                campaign_id TEXT,
                campaign_name TEXT,
                asset_group_id TEXT NOT NULL,
                asset_group_name TEXT,
                old_status TEXT,
                new_status TEXT NOT NULL,
                source TEXT,
                schedule_id INTEGER
            )
            """
        )
        # Fotos de los grupos de recursos de Performance Max que estaban ACTIVOS en un momento (para saber, después, cuáles eran).
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pmax_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                user_id INTEGER,
                name TEXT NOT NULL,
                mcc_id TEXT NOT NULL,
                mcc_name TEXT,
                n_accounts INTEGER NOT NULL DEFAULT 0,
                n_groups INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pmax_snapshot_groups (
                snapshot_id INTEGER NOT NULL,
                customer_id TEXT NOT NULL,
                customer_name TEXT,
                campaign_id TEXT NOT NULL,
                campaign_name TEXT,
                asset_group_id TEXT NOT NULL,
                asset_group_name TEXT,
                PRIMARY KEY (snapshot_id, customer_id, asset_group_id)
            )
            """
        )
        # Plantillas de Anuncios nuevos (textos por idioma, variables y etiqueta): compartidas entre super admins.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ad_templates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                user_id INTEGER,
                name TEXT NOT NULL,
                data TEXT NOT NULL
            )
            """
        )
        # Historial de la Auditoría de cuenta: una fila por auditoría, con el puntaje, el
        # puntaje por área y los hallazgos (id, gravedad, título) para poder mostrar la
        # tendencia y qué cambió entre una auditoría y la anterior. Se lee por cuenta de
        # Google Ads (customer_id), no por usuario: lo ve quien tenga acceso a la cuenta.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_id TEXT NOT NULL,
                account_name TEXT,
                user_id INTEGER,
                simulated INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                days INTEGER NOT NULL,
                rules_version INTEGER NOT NULL,
                goal TEXT,
                target REAL,
                score_total INTEGER NOT NULL,
                label TEXT,
                critical INTEGER NOT NULL DEFAULT 0,
                warnings INTEGER NOT NULL DEFAULT 0,
                info INTEGER NOT NULL DEFAULT 0,
                area_scores TEXT,
                findings TEXT
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_history_customer ON audit_history(customer_id, created_at)")
        # Historial de negativas subidas desde la plataforma: una fila por subida y una por negativa creada (con su
        # resource_name de Google Ads), para poder ver qué se subió, quién y cuándo, y deshacerlo.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS neg_uploads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                user_id INTEGER,
                customer_id TEXT NOT NULL,
                origen TEXT NOT NULL DEFAULT 'reglas',
                created INTEGER NOT NULL DEFAULT 0,
                undone_at REAL,
                undone_by INTEGER
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS neg_upload_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                upload_id INTEGER NOT NULL,
                campaign_id TEXT NOT NULL,
                campaign_name TEXT,
                text TEXT NOT NULL,
                match_type TEXT NOT NULL,
                resource_name TEXT NOT NULL,
                removed_at REAL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_neg_uploads_customer ON neg_uploads(customer_id, created_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_neg_upload_items_upload ON neg_upload_items(upload_id)")
        # Consumo de la IA (Claude) por usuario, por día y por función: llamados, tokens y costo estimado en USD.
        # El día es el de Colombia (UTC-5), no el del servidor.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_usage (
                day TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                feature TEXT NOT NULL,
                calls INTEGER NOT NULL DEFAULT 0,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cost_usd REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (day, user_id, feature)
            )
            """
        )
        # Uso de la API de Google Ads por hora (hora de Colombia), sección (ruta /api/... o «programador»), usuario
        # (0 = tarea de fondo o sin sesión) y tipo de llamada. Se vacía desde el contador en memoria cada 30 s.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gads_usage (
                hour TEXT NOT NULL,
                feature TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                requests INTEGER NOT NULL DEFAULT 0,
                operations INTEGER NOT NULL DEFAULT 0,
                limited INTEGER NOT NULL DEFAULT 0,
                errors INTEGER NOT NULL DEFAULT 0,
                blocked INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (hour, feature, user_id, kind)
            )
            """
        )
        # PMH_ADMIN_USERNAMES es solo un piso mínimo garantizado en cada
        # arranque (para nunca quedar sin ningún admin) — SOLO sube a admin
        # a esos usernames, nunca baja a nadie. Bajar el flag a alguien más
        # ahora se hace desde el panel (/api/admin/users/set-admin), y esa
        # decisión debe sobrevivir el próximo deploy/restart, no revertirse.
        if ADMIN_USERNAMES:
            placeholders = ",".join("?" for _ in ADMIN_USERNAMES)
            conn.execute(f"UPDATE users SET is_admin = 1 WHERE username IN ({placeholders})", tuple(ADMIN_USERNAMES))
        # Salida de emergencia de la doble autenticación: si el ÚNICO super admin pierde el teléfono y los
        # códigos de recuperación, nadie puede quitarle la 2FA desde la plataforma. Quien controla Railway
        # pone sus usuarios en PMH_2FA_EMERGENCY_RESET y redespliega: en ese arranque se les borra la 2FA (y
        # sus sesiones y bloqueos); entran con la contraseña, la activan de nuevo y se quita la variable.
        if TWOFA_EMERGENCY_RESET:
            placeholders = ",".join("?" for _ in TWOFA_EMERGENCY_RESET)
            names = tuple(TWOFA_EMERGENCY_RESET)
            ids = [r["id"] for r in conn.execute(f"SELECT id FROM users WHERE username IN ({placeholders})", names).fetchall()]
            for uid in ids:
                conn.execute(
                    "UPDATE users SET totp_enabled = 0, totp_secret_enc = NULL, totp_pending_enc = NULL, totp_last_step = 0, "
                    "twofa_failed = 0, failed_login_attempts = 0, locked_until = NULL, totp_enabled_at = NULL WHERE id = ?",
                    (uid,),
                )
                conn.execute("DELETE FROM recovery_codes WHERE user_id = ?", (uid,))
                conn.execute("DELETE FROM login_challenges WHERE user_id = ?", (uid,))
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))
                _twofa_log(conn, None, uid, "emergency_reset")
        conn.commit()
    finally:
        conn.close()


_COLOMBIA_TZ = datetime.timezone(datetime.timedelta(hours=-5))
AI_USAGE_FEATURES = ("negativizacion", "auditoria", "rendimiento", "copys", "hoteles", "anuncios")


def store_ai_usage(user_id, feature, calls, input_tokens, output_tokens, cost_usd):
    day = datetime.datetime.now(_COLOMBIA_TZ).strftime("%Y-%m-%d")
    conn = get_db()
    try:
        conn.execute(
            """
            INSERT INTO ai_usage (day, user_id, feature, calls, input_tokens, output_tokens, cost_usd)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(day, user_id, feature) DO UPDATE SET
                calls = calls + excluded.calls,
                input_tokens = input_tokens + excluded.input_tokens,
                output_tokens = output_tokens + excluded.output_tokens,
                cost_usd = cost_usd + excluded.cost_usd
            """,
            (day, user_id, feature, calls, input_tokens, output_tokens, cost_usd),
        )
        conn.commit()
    finally:
        conn.close()


GADS_USAGE_FLUSH_SECONDS = 30
GADS_USAGE_KEEP_DAYS = 30


def flush_gads_usage():
    """Pasa el contador de uso de Google Ads de la memoria a la base. Si no se puede guardar, lo devuelve a la memoria."""
    rows = google_ads_client.drain_usage()
    if not rows:
        return
    try:
        conn = get_db()
        try:
            conn.executemany(
                """
                INSERT INTO gads_usage (hour, feature, user_id, kind, requests, operations, limited, errors, blocked)
                VALUES (:hour, :feature, :user_id, :kind, :requests, :operations, :limited, :errors, :blocked)
                ON CONFLICT(hour, feature, user_id, kind) DO UPDATE SET
                    requests = requests + excluded.requests,
                    operations = operations + excluded.operations,
                    limited = limited + excluded.limited,
                    errors = errors + excluded.errors,
                    blocked = blocked + excluded.blocked
                """,
                rows,
            )
            cutoff = (datetime.datetime.now(_COLOMBIA_TZ) - datetime.timedelta(days=GADS_USAGE_KEEP_DAYS)).strftime("%Y-%m-%d %H")
            conn.execute("DELETE FROM gads_usage WHERE hour < ?", (cutoff,))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 — contar el uso nunca debe afectar a la plataforma
        google_ads_client.return_usage(rows)
        print(f"[gads-usage] no se pudo guardar el uso: {' '.join(str(e).split())[:200]}", flush=True)


def _gads_usage_loop():
    while True:
        time.sleep(GADS_USAGE_FLUSH_SECONDS)
        flush_gads_usage()


def _gads_feature_for_path(path):
    """Sección a la que se le cuenta el uso de Google Ads: la ruta /api/... sin el prefijo (sin datos de la persona)."""
    if path.startswith("/api/"):
        return re.sub(r"[^a-zA-Z0-9/_-]", "", path[5:])[:60] or "otros"
    return "otros"


def _ai_language(user):
    """Idioma en que Claude escribe sus respuestas: el que la persona eligió en la plataforma. El inglés es solo para
    super admin (igual que el interruptor); a cualquiera más se le responde en español."""
    if user and user.get("language") == "en" and str(user.get("username", "")).lower() in SUPER_ADMIN_USERNAMES:
        return "en"
    return "es"


@contextlib.contextmanager
def track_ai_usage(user_id, feature):
    """Anota los tokens que gaste lo que corra dentro del bloque (incluso si termina con error) en ai_usage.
    Un fallo al guardar el consumo nunca debe tumbar la respuesta al usuario."""
    claude_client.begin_usage()
    try:
        yield
    finally:
        rec = claude_client.end_usage()
        if rec["calls"]:
            try:
                store_ai_usage(user_id, feature, rec["calls"], rec["input"], rec["output"], rec["cost_usd"])
            except Exception as e:  # noqa: BLE001
                print(f"[ai-usage] no se pudo guardar el consumo: {' '.join(str(e).split())[:200]}", flush=True)


def store_neg_upload(user_id, customer_id, origen, created_items):
    """Guarda una subida de negativas con cada negativa creada. Devuelve el id, o None si no había nada."""
    if not created_items:
        return None
    conn = get_db()
    try:
        cur = conn.execute(
            "INSERT INTO neg_uploads (created_at, user_id, customer_id, origen, created) VALUES (?, ?, ?, ?, ?)",
            (time.time(), user_id, str(customer_id), origen, len(created_items)),
        )
        upload_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO neg_upload_items (upload_id, campaign_id, campaign_name, text, match_type, resource_name) VALUES (?, ?, ?, ?, ?, ?)",
            [(upload_id, str(i["campaign_id"]), i.get("campaign_name") or "", i["term"], i["match_type"], i["resource_name"]) for i in created_items],
        )
        conn.commit()
        return upload_id
    finally:
        conn.close()


def store_campaign_budget_change(user_id, customer_id, campaign_id, campaign_name, old_budget, new_budget):
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO campaign_budget_log (created_at, user_id, customer_id, campaign_id, campaign_name, old_budget, new_budget) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (time.time(), user_id, str(customer_id), str(campaign_id), (campaign_name or "")[:200], old_budget, new_budget),
        )
        conn.commit()
    finally:
        conn.close()


def store_account_budget_change(user_id, customer_id, month, action, old_limit, new_limit, currency, proposal):
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO account_budget_log (created_at, user_id, customer_id, month, action, old_limit, new_limit, currency, proposal) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (time.time(), user_id, str(customer_id), month, action, old_limit, new_limit, (currency or "")[:8], (proposal or "")[:200]),
        )
        conn.commit()
    finally:
        conn.close()


def store_campaign_status_change(user_id, customer_id, campaign_id, campaign_name, old_status, new_status):
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO campaign_status_log (created_at, user_id, customer_id, campaign_id, campaign_name, old_status, new_status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (time.time(), user_id, str(customer_id), str(campaign_id), (campaign_name or "")[:200], old_status, new_status),
        )
        conn.commit()
    finally:
        conn.close()


def _pins_json(head_pins, desc_pins):
    """JSON de las posiciones fijadas, o None si el anuncio no fija ninguna."""
    if any(head_pins or []) or any(desc_pins or []):
        return json.dumps({"h": list(head_pins or []), "d": list(desc_pins or [])})
    return None


def store_ad_creation(user_id, customer_id, result, ad_group_id, final_url, headlines, descriptions, head_pins=None, desc_pins=None):
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO ad_creation_log (created_at, user_id, customer_id, campaign_id, campaign_name, ad_group_id, "
            "ad_group_name, ad_id, final_url, headlines, descriptions, pins) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (time.time(), user_id, str(customer_id), str(result.get("campaign_id") or ""), (result.get("campaign_name") or "")[:200],
             str(ad_group_id), (result.get("ad_group_name") or "")[:200], str(result.get("ad_id") or ""), (final_url or "")[:2000],
             json.dumps(headlines, ensure_ascii=False), json.dumps(descriptions, ensure_ascii=False), _pins_json(head_pins, desc_pins)),
        )
        conn.commit()
    finally:
        conn.close()


def store_pmax_creation(user_id, customer_id, result, name, business_name, heads, longs, descs, n_images, n_videos, signals=None):
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO pmax_creation_log (created_at, user_id, customer_id, campaign_id, campaign_name, asset_group_id, asset_group_name, "
            "final_url, headlines, long_headlines, descriptions, business_name, images, videos, signals) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (time.time(), user_id, str(customer_id), str(result.get("campaign_id") or ""), (result.get("campaign_name") or "")[:200],
             str(result.get("asset_group_id") or ""), name[:200], (result.get("url") or "")[:2000], json.dumps(heads, ensure_ascii=False),
             json.dumps(longs, ensure_ascii=False), json.dumps(descs, ensure_ascii=False), business_name, n_images, n_videos,
             json.dumps(signals, ensure_ascii=False) if signals else None),
        )
        conn.commit()
    finally:
        conn.close()


def store_ad_creation_bulk(user_id, customer_id, rows, label):
    """Registra cada anuncio creado por plantilla (mismo registro que ad_creation_log, con la etiqueta en la URL no: va aparte)."""
    conn = get_db()
    try:
        now = time.time()
        conn.executemany(
            "INSERT INTO ad_creation_log (created_at, user_id, customer_id, campaign_id, campaign_name, ad_group_id, "
            "ad_group_name, ad_id, final_url, headlines, descriptions, pins) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(now, user_id, str(customer_id), str(r["result"].get("campaign_id") or ""), (r["result"].get("campaign_name") or "")[:200],
              str(r["ad_group_id"]), (r["result"].get("ad_group_name") or "")[:200], str(r["result"].get("ad_id") or ""),
              (r["final_url"] or "")[:2000], json.dumps(r["headlines"], ensure_ascii=False),
              json.dumps(r["descriptions"], ensure_ascii=False), _pins_json(r.get("head_pins"), r.get("desc_pins"))) for r in rows],
        )
        conn.commit()
    finally:
        conn.close()


PMAX_SNAPSHOT_MAX = 100


def list_pmax_snapshots():
    conn = get_db()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT id, created_at, name, mcc_id, mcc_name, n_accounts, n_groups FROM pmax_snapshots ORDER BY id DESC LIMIT ?", (PMAX_SNAPSHOT_MAX,)).fetchall()]
    finally:
        conn.close()


def get_pmax_snapshot(snapshot_id):
    conn = get_db()
    try:
        head = conn.execute("SELECT id, created_at, name, mcc_id, mcc_name, n_accounts, n_groups FROM pmax_snapshots WHERE id = ?", (snapshot_id,)).fetchone()
        if not head:
            return None
        rows = conn.execute(
            "SELECT customer_id, customer_name, campaign_id, campaign_name, asset_group_id, asset_group_name FROM pmax_snapshot_groups WHERE snapshot_id = ? "
            "ORDER BY customer_name, campaign_name, asset_group_name", (snapshot_id,)).fetchall()
        return {**dict(head), "groups": [{"customer_id": r["customer_id"], "customer_name": r["customer_name"], "campaign_id": r["campaign_id"],
                                          "campaign_name": r["campaign_name"], "asset_group_id": r["asset_group_id"], "name": r["asset_group_name"]} for r in rows]}
    finally:
        conn.close()


def create_pmax_snapshot(user_id, name, mcc_id, mcc_name, rows, n_accounts):
    conn = get_db()
    try:
        if conn.execute("SELECT COUNT(*) AS n FROM pmax_snapshots").fetchone()["n"] >= PMAX_SNAPSHOT_MAX:
            raise ValueError(f"Ya hay {PMAX_SNAPSHOT_MAX} fotos guardadas: borra alguna primero.")
        cur = conn.execute("INSERT INTO pmax_snapshots (created_at, user_id, name, mcc_id, mcc_name, n_accounts, n_groups) VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (time.time(), user_id, name, mcc_id, mcc_name, n_accounts, len(rows)))
        sid = cur.lastrowid
        conn.executemany(
            "INSERT OR IGNORE INTO pmax_snapshot_groups (snapshot_id, customer_id, customer_name, campaign_id, campaign_name, asset_group_id, asset_group_name) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(sid, r["customer_id"], r["customer_name"][:200], r["campaign_id"], r["campaign_name"][:200], r["asset_group_id"], r["name"][:200]) for r in rows])
        conn.commit()
        return sid
    finally:
        conn.close()


def delete_pmax_snapshot(snapshot_id):
    conn = get_db()
    try:
        conn.execute("DELETE FROM pmax_snapshot_groups WHERE snapshot_id = ?", (snapshot_id,))
        cur = conn.execute("DELETE FROM pmax_snapshots WHERE id = ?", (snapshot_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def store_asset_group_status_changes(user_id, customer_id, rows, new_status, source="manual", schedule_id=None):
    conn = get_db()
    try:
        now = time.time()
        conn.executemany(
            "INSERT INTO asset_group_status_log (created_at, user_id, customer_id, campaign_id, campaign_name, asset_group_id, asset_group_name, "
            "old_status, new_status, source, schedule_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(now, user_id, str(customer_id), str(r["campaign_id"]), (r.get("campaign_name") or "")[:200], str(r["asset_group_id"]),
              (r.get("asset_group_name") or "")[:200], r.get("old_status") or "", new_status, source, schedule_id) for r in rows],
        )
        conn.commit()
    finally:
        conn.close()


def store_ad_status_changes(user_id, customer_id, rows, label, new_status, source="manual", schedule_id=None):
    conn = get_db()
    try:
        now = time.time()
        conn.executemany(
            "INSERT INTO ad_status_log (created_at, user_id, customer_id, ad_group_id, ad_id, campaign_name, ad_group_name, label, "
            "old_status, new_status, source, schedule_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(now, user_id, str(customer_id), str(r["ad_group_id"]), str(r["ad_id"]), (r.get("campaign_name") or "")[:200],
              (r.get("ad_group_name") or "")[:200], label, r.get("old_status") or "", new_status, source, schedule_id) for r in rows],
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Programador de «activar o pausar por etiqueta». Una tarea de fondo revisa cada SCHEDULER_INTERVAL_SECONDS las
# programaciones pendientes y, cuando llega la hora de una cuenta (en su propia zona horaria), activa o pausa los
# anuncios que siguen llevando la etiqueta. Antes de aplicar valida con Google (igual que la vista previa manual) y solo
# aplica lo aceptado; cada ejecución por cuenta queda en ad_schedule_runs y cada cambio en ad_status_log.
# ---------------------------------------------------------------------------
def _schedule_local_target(run_date, run_time):
    return datetime.datetime.strptime(f"{run_date} {run_time}", "%Y-%m-%d %H:%M")


def _schedule_account_clock(acc, run_date, run_time, now_utc=None):
    """(ya es la hora, segundos de retraso) para una cuenta, con la hora local de esa cuenta."""
    now_utc = now_utc or datetime.datetime.now(datetime.timezone.utc)
    tz = zoneinfo.ZoneInfo(acc["tz"])
    local_now = now_utc.astimezone(tz).replace(tzinfo=None)
    late = (local_now - _schedule_local_target(run_date, run_time)).total_seconds()
    return late >= 0, late


def _schedule_user_row(user_id):
    conn = get_db()
    try:
        return conn.execute("SELECT id, username, is_admin FROM users WHERE id = ?", (user_id,)).fetchone()
    finally:
        conn.close()


def _schedule_user_can_access(user, customer_id):
    if user["is_admin"]:
        return True
    conn = get_db()
    try:
        return conn.execute("SELECT 1 FROM user_account_access WHERE user_id = ? AND customer_id = ?", (user["id"], customer_id)).fetchone() is not None
    finally:
        conn.close()


def _schedule_save_run(schedule_id, customer_id, status, ok=0, skipped=0, failed=0, message="", permanent=False, retry=False):
    """`retry`: fallo pasajero (cuota, error de Google, corte): queda «con error» pero el intento no cuenta, para que nunca llegue
    al tope y se vuelva a intentar hasta el margen de la acción."""
    conn = get_db()
    try:
        attempts_sql = ", attempts = ?" if permanent else (", attempts = MAX(attempts - 1, 0)" if retry else "")
        params = [status, time.time(), ok, skipped, failed, (message or "")[:400]]
        if permanent:
            params.append(SCHEDULE_MAX_ATTEMPTS)
        params += [schedule_id, customer_id]
        conn.execute(
            f"UPDATE ad_schedule_runs SET status = ?, finished_at = ?, ok_count = ?, skipped_count = ?, failed_count = ?, message = ?{attempts_sql} "
            "WHERE schedule_id = ? AND customer_id = ?", params)
        conn.commit()
    finally:
        conn.close()


def _schedule_execute_account(sched, acc):
    """Aplica la programación a una cuenta. Devuelve (estado final, ok, omitidos, fallidos, mensaje, permanente)."""
    user = _schedule_user_row(sched["user_id"])
    if not user or not (user["is_admin"] or user["username"].lower() in SUPER_ADMIN_USERNAMES):
        return "error", 0, 0, 0, "Quien programó esto ya no es administrador: no se ejecutó.", True
    cid = acc["id"]
    simulated = not google_ads_client.is_configured()
    if not simulated:
        members = get_mcc_member_ids(sched["mcc_id"])
        if members is None:
            quota = google_ads_client.quota_wait_message()
            if quota:  # no se pudo leer porque Google agotó la cuota: se reintenta sin gastar un intento
                return "retry", 0, 0, 0, quota, False
            return "error", 0, 0, 0, "No se pudo leer las cuentas del MCC.", False
        if cid not in members:
            return "error", 0, 0, 0, "La cuenta ya no pertenece al MCC.", True
        if not _schedule_user_can_access(user, cid):
            return "error", 0, 0, 0, "Quien programó esto ya no tiene acceso a la cuenta.", True
    if (sched.get("kind") or "label") == "asset_group":
        return _schedule_execute_asset_groups(sched, acc, simulated)
    fetch = google_ads_client.simulated_label_ads if simulated else google_ads_client.fetch_label_ads
    change = google_ads_client.simulated_set_label_ads_status if simulated else google_ads_client.set_label_ads_status
    data = fetch(cid, sched["label"])
    items = [{"ad_group_id": a["ad_group_id"], "ad_id": a["ad_id"]} for a in data["ads"]]
    if not items:
        return "done", 0, 0, 0, "Ningún anuncio llevaba la etiqueta.", False
    # Vista previa: Google valida y solo se aplica lo aceptado.
    checked = change(cid, items, sched["label"], sched["action"], validate_only=True)
    to_apply = [it for it, r in zip(items, checked) if r.get("ok")]
    skipped = sum(1 for r in checked if not r.get("ok") and r.get("skipped"))
    failed_msgs = [r.get("error") for r in checked if not r.get("ok") and not r.get("skipped")]
    ok = 0
    applied = []
    if to_apply:
        applied = change(cid, to_apply, sched["label"], sched["action"], validate_only=False)
        done_rows = [{"ad_group_id": it["ad_group_id"], "ad_id": it["ad_id"], "campaign_name": r.get("campaign_name"),
                      "ad_group_name": r.get("ad_group_name"), "old_status": r.get("old_status")}
                     for it, r in zip(to_apply, applied) if r.get("ok")]
        ok = len(done_rows)
        skipped += sum(1 for r in applied if not r.get("ok") and r.get("skipped"))
        failed_msgs += [r.get("error") for r in applied if not r.get("ok") and not r.get("skipped")]
        if done_rows:
            try:
                store_ad_status_changes(sched["user_id"], cid, done_rows, sched["label"], sched["action"], source="programado", schedule_id=sched["id"])
            except Exception as e:  # noqa: BLE001 — el cambio ya quedó en Google Ads; un fallo del registro no debe ocultarlo
                print(f"[ad-status-log] {e}", flush=True)
    msg = " · ".join(dict.fromkeys(m for m in failed_msgs if m))[:300]
    if any(r.get("transient") for r in list(checked) + list(applied)):
        return "retry", ok, skipped, len(failed_msgs), msg, False  # cuota o error pasajero de Google: se reintenta más tarde
    return "done", ok, skipped, len(failed_msgs), msg, False


def _schedule_execute_asset_groups(sched, acc, simulated):
    """Programación de grupos de recursos de Performance Max: los grupos elegidos al programar. Antes de aplicar se valida con
    Google y solo se cambia lo aplicable en ese momento. Devuelve lo mismo que _schedule_execute_account."""
    cid = acc["id"]
    items = [{"campaign_id": g["campaign_id"], "asset_group_id": g["asset_group_id"]} for g in (acc.get("groups") or [])]
    if not items:
        return "done", 0, 0, 0, "No había grupos de recursos que cambiar.", False
    change = google_ads_client.simulated_set_asset_groups_status if simulated else google_ads_client.set_asset_groups_status
    checked = change(cid, items, sched["action"], validate_only=True)
    to_apply = [it for it, r in zip(items, checked) if r.get("ok")]
    skipped = sum(1 for r in checked if not r.get("ok") and r.get("skipped"))
    failed_msgs = [r.get("error") for r in checked if not r.get("ok") and not r.get("skipped")]
    ok = 0
    applied = []
    if to_apply:
        applied = change(cid, to_apply, sched["action"], validate_only=False)
        done_rows = [{"campaign_id": it["campaign_id"], "asset_group_id": it["asset_group_id"], "campaign_name": r.get("campaign_name"),
                      "asset_group_name": r.get("asset_group_name"), "old_status": r.get("old_status")}
                     for it, r in zip(to_apply, applied) if r.get("ok")]
        ok = len(done_rows)
        skipped += sum(1 for r in applied if not r.get("ok") and r.get("skipped"))
        failed_msgs += [r.get("error") for r in applied if not r.get("ok") and not r.get("skipped")]
        if done_rows:
            try:
                store_asset_group_status_changes(sched["user_id"], cid, done_rows, sched["action"], source="programado", schedule_id=sched["id"])
            except Exception as e:  # noqa: BLE001 — el cambio ya quedó en Google Ads; un fallo del registro no debe ocultarlo
                print(f"[asset-group-status-log] {e}", flush=True)
    msg = " · ".join(dict.fromkeys(m for m in failed_msgs if m))[:300]
    if any(r.get("transient") for r in list(checked) + list(applied)):
        return "retry", ok, skipped, len(failed_msgs), msg, False  # cuota o error pasajero de Google: se reintenta más tarde
    return "done", ok, skipped, len(failed_msgs), msg, False


def scheduler_tick():
    """Una pasada del programador: ejecuta lo que ya llegó a su hora y no se ha ejecutado."""
    conn = get_db()
    try:
        scheds = [dict(r) for r in conn.execute("SELECT * FROM ad_schedules WHERE status = 'pending'").fetchall()]
        runs = {(r["schedule_id"], r["customer_id"]): dict(r) for r in conn.execute("SELECT * FROM ad_schedule_runs").fetchall()}
    finally:
        conn.close()
    now = time.time()
    for sched in scheds:
        try:
            accounts = json.loads(sched["accounts"])
        except ValueError:
            continue
        for acc in accounts:
            run = runs.get((sched["id"], acc["id"]))
            if run and (run["status"] in ("done", "missed") or (run["status"] == "error" and (run["attempts"] >= SCHEDULE_MAX_ATTEMPTS or now - (run["finished_at"] or 0) < SCHEDULE_RETRY_SECONDS))):
                continue
            if run and run["status"] == "running" and now - (run["started_at"] or 0) < 900:
                continue
            try:
                due, late = _schedule_account_clock(acc, sched["run_date"], sched["run_time"])
            except Exception as e:  # noqa: BLE001 — zona horaria inválida o no disponible
                due, late = False, 0
                print(f"[scheduler] zona horaria de {acc.get('id')}: {e}", flush=True)
            if not due:
                continue
            conn = get_db()
            try:
                catchup = _schedule_catchup_seconds(sched["action"])
                if late > catchup:
                    missed_msg = f"No se ejecutó: el servidor o Google no permitieron hacerlo dentro del margen de {catchup // 3600} horas."
                    conn.execute("INSERT OR IGNORE INTO ad_schedule_runs (schedule_id, customer_id, status, attempts, finished_at, message) VALUES (?, ?, 'missed', 0, ?, ?)",
                                 (sched["id"], acc["id"], now, missed_msg))
                    # Si ya había intentos con error pasajero, el registro existe: se cierra como «no se ejecutó» en vez de quedar «en curso».
                    conn.execute("UPDATE ad_schedule_runs SET status = 'missed', finished_at = ?, message = ? WHERE schedule_id = ? AND customer_id = ? AND status NOT IN ('done', 'missed')",
                                 (now, missed_msg, sched["id"], acc["id"]))
                    conn.commit()
                    continue
                if not run:
                    try:
                        conn.execute("INSERT INTO ad_schedule_runs (schedule_id, customer_id, status, attempts, started_at) VALUES (?, ?, 'running', 1, ?)", (sched["id"], acc["id"], now))
                        conn.commit()
                    except sqlite3.IntegrityError:
                        continue
                else:
                    cur = conn.execute("UPDATE ad_schedule_runs SET status = 'running', attempts = attempts + 1, started_at = ? WHERE schedule_id = ? AND customer_id = ? AND status = ? AND attempts = ?",
                                       (now, sched["id"], acc["id"], run["status"], run["attempts"]))
                    conn.commit()
                    if cur.rowcount != 1:
                        continue
            finally:
                conn.close()
            try:
                status, ok, skipped, failed, msg, permanent = _schedule_execute_account(sched, acc)
            except Exception as e:  # noqa: BLE001 — un fallo en una cuenta no debe frenar a las demás
                print(f"[scheduler] cuenta {acc['id']}: {' '.join(str(e).split())[:300]}", flush=True)
                status = "retry" if google_ads_client.is_transient_error(e) else "error"
                ok, skipped, failed, msg, permanent = 0, 0, 0, google_ads_client.google_error_text(e), False
            # Lo cambiado en intentos anteriores (que luego se reintentó por un fallo pasajero) se suma, y ya no cuenta como «omitido».
            prev_ok = (run or {}).get("ok_count") or 0
            if prev_ok:
                ok += prev_ok
                if status == "done":
                    skipped = max(0, skipped - prev_ok)
            if status == "retry":
                print(f"[scheduler] cuenta {acc['id']}: fallo pasajero de Google, se reintenta (no cuenta como intento).", flush=True)
                _schedule_save_run(sched["id"], acc["id"], "error", ok, skipped, failed, msg, False, retry=True)
            else:
                _schedule_save_run(sched["id"], acc["id"], status, ok, skipped, failed, msg, permanent)


def _scheduler_loop():
    while True:
        try:
            google_ads_client.begin_usage_context("programador")
            scheduler_tick()
        except Exception as e:  # noqa: BLE001 — la tarea de fondo nunca debe morir
            print(f"[scheduler] {' '.join(str(e).split())[:300]}", flush=True)
        time.sleep(SCHEDULER_INTERVAL_SECONDS)


def list_ad_schedules(limit=100):
    conn = get_db()
    try:
        scheds = [dict(r) for r in conn.execute("SELECT * FROM ad_schedules ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]
        runs = {}
        for r in conn.execute("SELECT * FROM ad_schedule_runs").fetchall():
            runs.setdefault(r["schedule_id"], {})[r["customer_id"]] = dict(r)
    finally:
        conn.close()
    out = []
    for sc in scheds:
        try:
            accounts = json.loads(sc["accounts"])
        except ValueError:
            accounts = []
        rows = []
        for acc in accounts:
            run = runs.get(sc["id"], {}).get(acc["id"])
            terminal = bool(run) and (run["status"] in ("done", "missed") or (run["status"] == "error" and run["attempts"] >= SCHEDULE_MAX_ATTEMPTS))
            rows.append({"id": acc["id"], "name": acc.get("name") or acc["id"], "tz": acc.get("tz"), "terminal": terminal,
                         "status": run["status"] if run else "pending", "attempts": run["attempts"] if run else 0,
                         "ok": run["ok_count"] if run else 0, "skipped": run["skipped_count"] if run else 0,
                         "failed": run["failed_count"] if run else 0, "message": (run["message"] or "") if run else ""})
        if sc["status"] == "cancelled":
            overall = "cancelled"
        elif rows and all(r["terminal"] for r in rows):
            overall = "finished_with_errors" if any(r["status"] in ("error", "missed") or r["failed"] for r in rows) else "finished"
        elif any(r["status"] in ("running", "done", "missed", "error") for r in rows):
            overall = "in_progress"
        else:
            overall = "pending"
        out.append({"id": sc["id"], "created_at": sc["created_at"], "mcc_id": sc["mcc_id"], "mcc_name": sc["mcc_name"], "label": sc["label"],
                    "kind": sc.get("kind") or "label", "targets": sum(len(a.get("groups") or []) for a in accounts),
                    "action": sc["action"], "run_date": sc["run_date"], "run_time": sc["run_time"], "status": overall, "accounts": rows})
    return out


def create_ad_schedule(user_id, mcc_id, mcc_name, label, action, run_date, run_time, accounts, kind="label"):
    conn = get_db()
    try:
        pending = conn.execute("SELECT COUNT(*) AS n FROM ad_schedules WHERE status = 'pending'").fetchone()["n"]
        if pending >= SCHEDULE_MAX_PENDING:
            raise ValueError(f"Ya hay {SCHEDULE_MAX_PENDING} programaciones pendientes: cancela alguna primero.")
        cur = conn.execute(
            "INSERT INTO ad_schedules (created_at, user_id, mcc_id, mcc_name, label, action, run_date, run_time, accounts, kind) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (time.time(), user_id, mcc_id, mcc_name, label, action, run_date, run_time, json.dumps(accounts, ensure_ascii=False), kind))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def cancel_ad_schedule(schedule_id):
    conn = get_db()
    try:
        cur = conn.execute("UPDATE ad_schedules SET status = 'cancelled' WHERE id = ? AND status = 'pending'", (schedule_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def list_ad_templates():
    conn = get_db()
    try:
        rows = conn.execute("SELECT id, name, updated_at, data FROM ad_templates ORDER BY name COLLATE NOCASE").fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        try:
            data = json.loads(r["data"])
        except ValueError:
            continue
        out.append({"id": r["id"], "name": r["name"], "updated_at": r["updated_at"], "data": data})
    return out


def save_ad_template(user_id, name, data):
    """Crea la plantilla o, si ya hay una con ese nombre (sin distinguir mayúsculas), la reemplaza. Devuelve su id."""
    blob = json.dumps(data, ensure_ascii=False)
    conn = get_db()
    try:
        now = time.time()
        row = conn.execute("SELECT id FROM ad_templates WHERE name = ? COLLATE NOCASE", (name,)).fetchone()
        if row:
            conn.execute("UPDATE ad_templates SET updated_at = ?, user_id = ?, name = ?, data = ? WHERE id = ?", (now, user_id, name, blob, row["id"]))
            tid = row["id"]
        else:
            count = conn.execute("SELECT COUNT(*) AS n FROM ad_templates").fetchone()["n"]
            if count >= AD_TEMPLATE_MAX_COUNT:
                raise ValueError(f"Ya hay {AD_TEMPLATE_MAX_COUNT} plantillas guardadas: borra alguna primero.")
            cur = conn.execute("INSERT INTO ad_templates (created_at, updated_at, user_id, name, data) VALUES (?, ?, ?, ?, ?)", (now, now, user_id, name, blob))
            tid = cur.lastrowid
        conn.commit()
        return tid
    finally:
        conn.close()


def delete_ad_template(template_id):
    conn = get_db()
    try:
        cur = conn.execute("DELETE FROM ad_templates WHERE id = ?", (template_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def store_recommendation_subscription_change(user_id, customer_id, types, new_status):
    conn = get_db()
    try:
        now = time.time()
        conn.executemany(
            "INSERT INTO recommendation_subscription_log (created_at, user_id, customer_id, rec_type, new_status) VALUES (?, ?, ?, ?, ?)",
            [(now, user_id, str(customer_id), t, new_status) for t in types],
        )
        conn.commit()
    finally:
        conn.close()


# --------------------------------------------------- doble autenticación ---
def _twofa_log(conn, actor_id, target_id, event):
    conn.execute(
        "INSERT INTO twofa_log (created_at, actor_id, target_id, event) VALUES (?, ?, ?, ?)",
        (time.time(), actor_id, target_id, event),
    )


def _twofa_new_challenge(conn, user_id):
    token = secrets.token_urlsafe(32)
    now = time.time()
    conn.execute("DELETE FROM login_challenges WHERE expires_at < ?", (now,))
    conn.execute(
        "INSERT INTO login_challenges (token_hash, user_id, created_at, expires_at, attempts) VALUES (?, ?, ?, ?, 0)",
        (hashlib.sha256(token.encode("utf-8")).hexdigest(), user_id, now, now + TWOFA_CHALLENGE_SECONDS),
    )
    return token


def _twofa_verify_factor(conn, user_id, code):
    """Valida un código TOTP o un código de recuperación y lo CONSUME (no sirve dos veces).
    Devuelve ('totp'|'recovery', None) si es válido, o (None, 'bad'|'unavailable') si no. El que llama hace commit."""
    row = conn.execute("SELECT totp_secret_enc, totp_last_step FROM users WHERE id = ?", (user_id,)).fetchone()
    if not row or not row["totp_secret_enc"]:
        return None, "bad"
    if twofa.looks_like_totp(code):
        secret = twofa.decrypt_secret(row["totp_secret_enc"])
        if secret is None:
            return None, "unavailable"
        step = twofa.verify_code(secret, code, row["totp_last_step"] or 0)
        if step is None:
            return None, "bad"
        # La condición en el UPDATE cierra la carrera de dos peticiones con el mismo código a la vez.
        cur = conn.execute(
            "UPDATE users SET totp_last_step = ? WHERE id = ? AND totp_last_step < ?", (step, user_id, step)
        )
        return ("totp", None) if cur.rowcount == 1 else (None, "bad")
    normalized = twofa.normalize_recovery_code(code)
    if normalized is None:
        return None, "bad"
    cur = conn.execute(
        "UPDATE recovery_codes SET used_at = ? WHERE user_id = ? AND code_hash = ? AND used_at IS NULL",
        (time.time(), user_id, twofa.hash_recovery_code(normalized)),
    )
    return ("recovery", None) if cur.rowcount == 1 else (None, "bad")


def _twofa_recovery_left(conn, user_id):
    return conn.execute(
        "SELECT COUNT(*) FROM recovery_codes WHERE user_id = ? AND used_at IS NULL", (user_id,)
    ).fetchone()[0]


def _twofa_replace_recovery_codes(conn, user_id):
    codes = twofa.new_recovery_codes()
    conn.execute("DELETE FROM recovery_codes WHERE user_id = ?", (user_id,))
    for c in codes:
        conn.execute(
            "INSERT INTO recovery_codes (user_id, code_hash) VALUES (?, ?)", (user_id, twofa.hash_recovery_code(c))
        )
    return codes


def hash_password(password, salt_hex=None):
    salt_hex = salt_hex or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), PBKDF2_ITERATIONS
    ).hex()
    return salt_hex, digest


def verify_password(password, salt_hex, expected_hash):
    _, digest = hash_password(password, salt_hex)
    return secrets.compare_digest(digest, expected_hash)



# /api/fetch descarga páginas a pedido de un usuario: sin este control podría usarse para que el servidor
# consulte direcciones internas (localhost, la red privada de Railway, el servicio de metadatos de la nube).
def _url_is_public(url):
    try:
        parts = urlparse(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not host or port not in (None, 80, 443):
        return False
    try:
        infos = socket.getaddrinfo(host, port or (443 if parts.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            return False
    return True


class _PublicOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _url_is_public(newurl):
            raise urllib.error.URLError("la página redirige a una dirección no permitida")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_PUBLIC_ONLY_OPENER = urllib.request.build_opener(_PublicOnlyRedirect)

class Handler(SimpleHTTPRequestHandler):
    # -------------------------------------------------------------- GET ---
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        google_ads_client.begin_usage_context(_gads_feature_for_path(path))
        if path.startswith("/api/") and not self._twofa_setup_gate_ok(path):
            return

        if path == "/api/fetch":
            if not self._require_auth_json():
                return
            self._handle_fetch(parse_qs(parsed.query))
            return

        if path == "/api/me":
            self._handle_me()
            return

        if path == "/api/2fa/status":
            self._handle_twofa_status()
            return

        if path == "/api/google-ads/status":
            if not self._require_auth_json():
                return
            self._send_json(200, {"configured": google_ads_client.is_configured()})
            return

        if path == "/api/google-ads/accounts":
            if not self._require_auth_json():
                return
            self._handle_google_ads_accounts()
            return

        if path == "/api/google-ads/pacing":
            if not self._require_auth_json():
                return
            self._handle_google_ads_pacing(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/pacing/watchlist":
            if not self._require_auth_json():
                return
            self._handle_pacing_watchlist()
            return

        if path == "/api/google-ads/pacing/mcc-groups":
            if not self._require_auth_json():
                return
            self._handle_pacing_mcc_groups()
            return

        if path == "/api/google-ads/pacing/account-spend-daily":
            if not self._require_auth_json():
                return
            self._handle_pacing_account_spend_daily(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/pacing/account-campaigns":
            if not self._require_auth_json():
                return
            self._handle_pacing_account_campaigns(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/monthly-budgets/log":
            if not self._require_ads_json():
                return
            self._handle_monthly_budgets_log()
            return

        if path == "/api/bigquery/explore":
            self._handle_bigquery_explore(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/audit-history":
            self._handle_audit_history(parse_qs(parsed.query))
            return
        if path == "/api/google-ads/mcc-groups":
            if not self._require_auth_json():
                return
            self._handle_mcc_groups()
            return

        if path == "/api/google-ads/mcc-group-accounts":
            if not self._require_auth_json():
                return
            self._handle_mcc_group_accounts(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/campaigns":
            if not self._require_auth_json():
                return
            self._handle_google_ads_campaigns(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/search-terms":
            if not self._require_auth_json():
                return
            self._handle_google_ads_search_terms(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/campaign-list":
            if not self._require_auth_json():
                return
            self._handle_google_ads_campaign_list(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/impression-share-daily":
            if not self._require_auth_json():
                return
            self._handle_google_ads_impression_share_daily(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/roas":
            if not self._require_auth_json():
                return
            self._handle_google_ads_roas(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/campaigns-overview":
            # Campañas está abierta a todos los usuarios con sesión desde 2026-11-18; cada handler valida el acceso a la cuenta.
            if not self._require_auth_json():
                return
            self._handle_google_ads_campaigns_overview(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/campaigns-windows":
            # Campañas está abierta a todos los usuarios con sesión desde 2026-11-18; cada handler valida el acceso a la cuenta.
            if not self._require_auth_json():
                return
            self._handle_google_ads_campaigns_windows(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/campaign-daily":
            # Campañas está abierta a todos los usuarios con sesión desde 2026-11-18; cada handler valida el acceso a la cuenta.
            if not self._require_auth_json():
                return
            self._handle_google_ads_campaign_daily(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/campaign-breakdown":
            # Campañas está abierta a todos los usuarios con sesión desde 2026-11-18; cada handler valida el acceso a la cuenta.
            if not self._require_auth_json():
                return
            self._handle_google_ads_campaign_breakdown(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/campaign-insight":
            # Campañas está abierta a todos los usuarios con sesión desde 2026-11-18; cada handler valida el acceso a la cuenta.
            if not self._require_auth_json():
                return
            self._handle_google_ads_campaign_insight(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/account-changes":
            if not self._require_auth_json():
                return
            self._handle_google_ads_account_changes(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/conversion-labels":
            if not self._require_auth_json():
                return
            self._handle_google_ads_conversion_labels(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/audiences":
            if not self._require_super_admin_json():
                return
            self._handle_google_ads_audiences(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/ad-targets":
            if not self._require_ads_json():
                return
            self._handle_google_ads_ad_targets(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/ad-groups-bulk":
            if not self._require_ads_json():
                return
            self._handle_google_ads_ad_groups_bulk(parse_qs(parsed.query))
            return

        if path == "/api/pmax-snapshots":
            if not self._require_ads_json():
                return
            sid = (parse_qs(parsed.query).get("id") or [""])[0].strip()
            if sid:
                snap = get_pmax_snapshot(int(sid)) if sid.isdigit() else None
                if not snap:
                    self._send_json(404, {"error": "La foto ya no existe."})
                    return
                self._send_json(200, {"snapshot": snap})
            else:
                self._send_json(200, {"snapshots": list_pmax_snapshots()})
            return

        if path == "/api/ad-schedules":
            if not self._require_ads_json():
                return
            self._send_json(200, {"schedules": list_ad_schedules(), "interval_seconds": SCHEDULER_INTERVAL_SECONDS,
                                  "catchup_hours": SCHEDULE_CATCHUP_SECONDS // 3600,
                                  "catchup_hours_pause": SCHEDULE_CATCHUP_PAUSE_SECONDS // 3600})
            return

        if path == "/api/google-ads/label-ads":
            if not self._require_ads_json():
                return
            self._handle_google_ads_label_ads(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/pmax-campaigns":
            if not self._require_ads_json():
                return
            self._handle_google_ads_pmax_campaigns(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/pmax-signal-source":
            if not self._require_ads_json():
                return
            self._handle_google_ads_pmax_signal_source(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/pmax-video-source":
            if not self._require_ads_json():
                return
            self._handle_google_ads_pmax_video_source(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/pmax-asset-groups":
            if not self._require_ads_json():
                return
            self._handle_google_ads_pmax_asset_groups(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/label-candidates":
            if not self._require_ads_json():
                return
            self._handle_google_ads_label_candidates(parse_qs(parsed.query))
            return

        if path == "/api/ad-templates":
            if not self._require_ads_json():
                return
            self._send_json(200, {"templates": list_ad_templates()})
            return

        if path == "/api/google-ads/hotel-campaigns":
            if not self._require_super_admin_json():
                return
            self._handle_google_ads_hotel_campaigns(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/hotel-itinerary":
            if not self._require_super_admin_json():
                return
            self._handle_google_ads_hotel_itinerary(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/hotel-price-account":
            if not self._require_super_admin_json():
                return
            self._handle_google_ads_hotel_price_account(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/hotel-share-monthly":
            if not self._require_super_admin_json():
                return
            self._handle_google_ads_hotel_share_monthly(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/hotel-modifiers":
            if not self._require_super_admin_json():
                return
            self._handle_google_ads_hotel_modifiers(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/hotel-price":
            if not self._require_super_admin_json():
                return
            self._handle_google_ads_hotel_price(parse_qs(parsed.query))
            return

        # Historial de negativas subidas desde la plataforma (en afinado: solo super admin).
        if path == "/api/google-ads/negative-uploads":
            if not self._require_super_admin_json():
                return
            self._handle_negative_uploads(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/recommendations":
            if not self._require_auth_json():
                return
            self._handle_google_ads_recommendations(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/ai-max":
            if not self._require_auth_json():
                return
            self._handle_google_ads_ai_max(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/ai-max-served":
            if not self._require_auth_json():
                return
            self._handle_google_ads_ai_max_served(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/ai-max-created":
            if not self._require_auth_json():
                return
            self._handle_google_ads_ai_max_created(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/ai-max-url-exclusions":
            if not self._require_auth_json():
                return
            self._handle_google_ads_ai_max_url_exclusions(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/content-exclusions":
            if not self._require_auth_json():
                return
            self._handle_google_ads_content_exclusions(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/keyword-planner/geo-search":
            if not self._require_auth_json():
                return
            self._handle_keyword_planner_geo_search(parse_qs(parsed.query))
            return

        if path == "/api/google-ads/keyword-planner/languages":
            if not self._require_auth_json():
                return
            self._handle_keyword_planner_languages(parse_qs(parsed.query))
            return

        # Listado de cuentas registradas (sin contraseñas) — solo admins.
        if path == "/api/admin/users":
            if not self._require_admin_json():
                return
            self._handle_admin_users()
            return

        # Consumo de la IA por usuario, día y función — solo super admin (el costo no lo ven los demás admins).
        if path == "/api/admin/ai-usage":
            if not self._require_super_admin_json():
                return
            self._handle_admin_ai_usage(parse_qs(parsed.query))
            return

        # Uso de la API de Google Ads (solicitudes, operaciones, 429) por sección, usuario y hora — solo super admin.
        if path == "/api/admin/gads-usage":
            if not self._require_super_admin_json():
                return
            self._handle_admin_gads_usage(parse_qs(parsed.query))
            return

        # Qué customer_id de Google Ads puede tocar un usuario — solo admins.
        if path == "/api/admin/access":
            if not self._require_admin_json():
                return
            self._handle_admin_access(parse_qs(parsed.query))
            return

        filename = STATIC_FILES.get(path)
        if filename is None:
            self.send_error(404, "No encontrado")
            return

        if path not in PUBLIC_PATHS:
            if not self._require_auth_redirect():
                return

        self._serve_file(filename)

    # ------------------------------------------------------------- POST ---
    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        google_ads_client.begin_usage_context(_gads_feature_for_path(path))
        if path.startswith("/api/") and not self._twofa_setup_gate_ok(path):
            return
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length > MAX_REQUEST_BYTES:
            self._send_json(413, {"error": "La petición es demasiado grande."})
            return
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send_json(400, {"error": "Cuerpo de la petición inválido."})
            return

        if path == "/api/register":
            self._handle_register(payload)
        elif path == "/api/login":
            self._handle_login(payload)
        elif path == "/api/logout":
            self._handle_logout()
        elif path == "/api/login/2fa":
            self._handle_login_2fa(payload)
        elif path == "/api/2fa/setup/start":
            self._handle_twofa_setup_start(payload)
        elif path == "/api/2fa/setup/confirm":
            self._handle_twofa_setup_confirm(payload)
        elif path == "/api/2fa/disable":
            self._handle_twofa_disable(payload)
        elif path == "/api/2fa/recovery/regenerate":
            self._handle_twofa_recovery_regenerate(payload)
        elif path == "/api/admin/users/reset-2fa":
            if not self._require_admin_json():
                return
            self._handle_admin_reset_2fa(payload)
        elif path == "/api/language":
            self._handle_set_language(payload)
        elif path == "/api/google-ads/pacing/watchlist/add":
            if not self._require_auth_json():
                return
            self._handle_pacing_watchlist_add(payload)
        elif path == "/api/google-ads/pacing/watchlist/remove":
            if not self._require_auth_json():
                return
            self._handle_pacing_watchlist_remove(payload)
        elif path == "/api/google-ads/pacing/watchlist/clear":
            if not self._require_auth_json():
                return
            self._handle_pacing_watchlist_clear()
        elif path == "/api/google-ads/pacing/watchlist/add-mcc-group":
            if not self._require_auth_json():
                return
            self._handle_pacing_watchlist_add_mcc_group(payload)
        elif path == "/api/google-ads/pacing/watchlist/remove-mcc-group":
            if not self._require_auth_json():
                return
            self._handle_pacing_watchlist_remove_mcc_group(payload)
        elif path == "/api/google-ads/pacing/campaign-budget-adjust":
            if not self._require_auth_json():
                return
            self._handle_pacing_campaign_budget_adjust(payload)
        elif path == "/api/google-ads/monthly-budgets/preview":
            # Presupuestos mensuales de cuenta: administradores y super admins (cambian límites de gasto reales).
            if not self._require_ads_json():
                return
            self._handle_monthly_budgets_preview(payload)
        elif path == "/api/google-ads/monthly-budgets/apply":
            if not self._require_ads_json():
                return
            self._handle_monthly_budgets_apply(payload)
        elif path == "/api/google-ads/negative-keywords":
            if not self._require_auth_json():
                return
            self._handle_google_ads_negative_keywords(payload)
        elif path == "/api/google-ads/roas-adjust":
            if not self._require_auth_json():
                return
            self._handle_google_ads_roas_adjust(payload)
        elif path == "/api/google-ads/negative-uploads/undo":
            if not self._require_super_admin_json():
                return
            self._handle_negative_uploads_undo(payload)
        elif path == "/api/google-ads/campaign-status":
            # Desde 2026-11-18, para todos los usuarios con sesión: el manejador valida el acceso a la cuenta y aplica el límite de escrituras.
            if not self._require_auth_json():
                return
            self._handle_google_ads_campaign_status(payload)
        elif path == "/api/google-ads/campaign-budget":
            # Desde 2026-11-18, para todos los usuarios con sesión: el manejador valida el acceso a la cuenta y aplica el límite de escrituras.
            if not self._require_auth_json():
                return
            self._handle_google_ads_campaign_budget(payload)
        elif path == "/api/google-ads/recommendation-subscriptions":
            # Pausar o reactivar recomendaciones automáticas desde la Auditoría: para todos los usuarios con sesión
            # (cada cuenta valida el acceso del usuario).
            self._handle_recommendation_subscriptions(payload)
        elif path == "/api/google-ads/ads-create":
            # Anuncios nuevos en varias cuentas de un MCC: solo super admin (el servidor responde 403 a los demás).
            if not self._require_ads_json():
                return
            self._handle_google_ads_ads_create(payload)
        elif path == "/api/google-ads/ads-create-bulk":
            # Anuncios nuevos por plantilla en todos los grupos de varias cuentas de un MCC: solo super admin.
            if not self._require_ads_json():
                return
            self._handle_google_ads_ads_create_bulk(payload)
        elif path == "/api/google-ads/label-ads-status":
            # Activar o pausar anuncios por etiqueta (manual, con vista previa): solo super admin.
            if not self._require_ads_json():
                return
            self._handle_google_ads_label_ads_status(payload)
        elif path == "/api/google-ads/pmax-create":
            # Crear un grupo de recursos de Performance Max (siempre pausado), con vista previa: solo super admin.
            if not self._require_ads_json():
                return
            self._handle_google_ads_pmax_create(payload)
        elif path == "/api/google-ads/pmax-asset-groups-status":
            # Activar o pausar grupos de recursos de Performance Max (manual, con vista previa): solo super admin.
            if not self._require_ads_json():
                return
            self._handle_google_ads_pmax_asset_groups_status(payload)
        elif path == "/api/google-ads/label-ads-add":
            # Poner una etiqueta a anuncios activos que ya existen (no cambia su estado), con vista previa: solo super admin.
            if not self._require_ads_json():
                return
            self._handle_google_ads_label_ads_add(payload)
        elif path == "/api/google-ads/label-ads-remove":
            # Eliminar (irreversible) anuncios pausados por etiqueta, con vista previa: solo super admin.
            if not self._require_ads_json():
                return
            self._handle_google_ads_label_ads_remove(payload)
        elif path == "/api/pmax-snapshots":
            if not self._require_ads_json():
                return
            self._handle_pmax_snapshot_create(payload)
        elif path == "/api/pmax-snapshots/delete":
            if not self._require_ads_json():
                return
            try:
                sid = int(payload.get("id"))
            except (TypeError, ValueError):
                self._send_json(400, {"error": "Foto inválida."})
                return
            if not delete_pmax_snapshot(sid):
                self._send_json(404, {"error": "La foto ya no existe."})
                return
            self._send_json(200, {"snapshots": list_pmax_snapshots()})
        elif path == "/api/ad-schedules":
            if not self._require_ads_json():
                return
            self._handle_ad_schedule_create(payload)
        elif path == "/api/ad-schedules/cancel":
            if not self._require_ads_json():
                return
            self._handle_ad_schedule_cancel(payload)
        elif path == "/api/ad-templates":
            if not self._require_ads_json():
                return
            self._handle_ad_template_save(payload)
        elif path == "/api/ad-templates/delete":
            if not self._require_ads_json():
                return
            self._handle_ad_template_delete(payload)
        elif path == "/api/google-ads/hotel-modifiers-apply":
            if not self._require_super_admin_json():
                return
            self._handle_google_ads_hotel_modifiers_apply(payload)
        elif path == "/api/google-ads/ai-max-toggle":
            if not self._require_auth_json():
                return
            self._handle_google_ads_ai_max_toggle(payload)
        elif path == "/api/google-ads/ai-max-url-exclusions/apply":
            if not self._require_auth_json():
                return
            self._handle_google_ads_ai_max_url_exclusions_apply(payload)
        elif path == "/api/google-ads/ai-max-url-exclusions/remove":
            if not self._require_auth_json():
                return
            self._handle_google_ads_ai_max_url_exclusions_remove(payload)
        elif path == "/api/google-ads/content-exclusions/add-labels":
            if not self._require_auth_json():
                return
            self._handle_google_ads_content_exclusions_add_labels(payload)
        elif path == "/api/google-ads/content-exclusions/add-app-category":
            if not self._require_auth_json():
                return
            self._handle_google_ads_content_exclusions_add_app_category(payload)
        elif path == "/api/google-ads/content-exclusions/remove":
            if not self._require_auth_json():
                return
            self._handle_google_ads_content_exclusions_remove(payload)
        elif path == "/api/google-ads/keyword-planner/ideas":
            if not self._require_auth_json():
                return
            self._handle_keyword_planner_ideas(payload)
        elif path == "/api/google-ads/keyword-planner/historical":
            if not self._require_auth_json():
                return
            self._handle_keyword_planner_historical(payload)
        elif path == "/api/google-ads/keyword-planner/forecast":
            if not self._require_auth_json():
                return
            self._handle_keyword_planner_forecast(payload)
        elif path == "/api/google-ads/recommendations/apply":
            if not self._require_auth_json():
                return
            self._handle_google_ads_recommendation_apply(payload)
        elif path == "/api/google-ads/recommendations/dismiss":
            if not self._require_auth_json():
                return
            self._handle_google_ads_recommendation_dismiss(payload)
        elif path == "/api/google-ads/audit":
            if not self._require_auth_json():
                return
            self._handle_google_ads_audit(payload)
        elif path == "/api/ai/analizar-auditoria":
            # Abierto a todos los usuarios con sesión desde 2026-11-01 (antes: solo admins).
            # El costo se acota con AI_RATE_LIMIT, por usuario.
            if not self._require_auth_json():
                return
            self._handle_ai_analizar_auditoria(payload)
        elif path == "/api/ai/analizar-rendimiento":
            # Igual que el de la auditoría: todos los usuarios con sesión, con el mismo tope por hora.
            if not self._require_auth_json():
                return
            self._handle_ai_analizar_rendimiento(payload)
        elif path == "/api/ai/analizar-negativos":
            # En afinado (2026-11-05): solo super admin, como Hoteles. Luego se abre con _require_auth_json.
            if not self._require_super_admin_json():
                return
            self._handle_ai_analizar_negativos(payload)
        elif path == "/api/ai/analizar-hotel":
            # Sección Hoteles en afinado: solo super admin, como el resto de Hoteles.
            if not self._require_super_admin_json():
                return
            self._handle_ai_analizar_hotel(payload)
        elif path == "/api/negativos/palabras":
            # Sin IA ni costo; en afinado (2026-11-05): solo super admin, como la pestaña "Con IA".
            if not self._require_super_admin_json():
                return
            self._handle_negativos_palabras(payload)
        elif path == "/api/ai/anuncios-textos":
            if not self._require_ads_json():
                return
            self._handle_ai_anuncios_textos(payload)
        elif path == "/api/ai/pmax-textos":
            if not self._require_ads_json():
                return
            self._handle_ai_pmax_textos(payload)
        elif path == "/api/ai/generar-copys":
            # Solo administradores mientras se afinan los textos (2026-11-01); luego se abre con _require_auth_json.
            if not self._require_admin_json():
                return
            self._handle_ai_generar_copys(payload)
        elif path == "/api/admin/users/delete":
            if not self._require_admin_json():
                return
            self._handle_admin_delete_user(payload)
        elif path == "/api/admin/users/set-admin":
            if not self._require_admin_json():
                return
            self._handle_admin_set_admin(payload)
        elif path == "/api/admin/access/grant":
            if not self._require_admin_json():
                return
            self._handle_admin_access_grant(payload)
        elif path == "/api/admin/access/revoke":
            if not self._require_admin_json():
                return
            self._handle_admin_access_revoke(payload)
        elif path == "/api/admin/access/grant-mcc":
            if not self._require_admin_json():
                return
            self._handle_admin_access_grant_mcc(payload)
        elif path == "/api/admin/access/revoke-mcc":
            if not self._require_admin_json():
                return
            self._handle_admin_access_revoke_mcc(payload)
        elif path == "/api/admin/users/reset-password":
            if not self._require_admin_json():
                return
            self._handle_admin_reset_password(payload)
        elif path == "/api/change-password":
            if not self._require_auth_json():
                return
            self._handle_change_password(payload)
        else:
            self.send_error(404, "No encontrado")

    # --------------------------------------------------------- estáticos ---
    # Segunda capa de defensa además de escapeHtml() en el JS: aunque algún
    # render se le olvidara escapar un valor, esta CSP bloquea <script>,
    # atributos onerror=/onclick=, y javascript: URLs igual (no permite
    # 'unsafe-inline' en script-src). style-src sí necesita 'unsafe-inline'
    # por el <style> embebido de login.html. frame-ancestors 'none' impide
    # que otra página te meta en un iframe (clickjacking).
    def _send_security_headers(self):
        csp = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; "
            "img-src 'self' data:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'none'; "
            "form-action 'self'"
        )
        self.send_header("Content-Security-Policy", csp)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")

    def _serve_file(self, filename):
        path = os.path.join(BASE_DIR, filename)
        try:
            with open(path, "rb") as f:
                content = f.read()
        except OSError:
            self.send_error(404, "No encontrado")
            return
        ext = os.path.splitext(filename)[1]
        content_type = CONTENT_TYPES.get(ext, "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        if filename.startswith("vendor/"):
            # Versiones fijas de librerías: el navegador las guarda una semana y no las vuelve a pedir.
            self.send_header("Cache-Control", "private, max-age=604800")
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(content)

    # Railway (y cualquier proxy/balanceador delante del proceso) hace que
    # self.client_address sea la IP del proxy, no la del visitante real —
    # X-Forwarded-For trae la IP real como primer valor de la lista.
    def _client_ip(self):
        fwd = self.headers.get("X-Forwarded-For")
        if fwd:
            return fwd.split(",")[0].strip()
        return self.client_address[0]

    # -------------------------------------------------------------- auth ---
    def _get_session_token(self):
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        jar = http.cookies.SimpleCookie()
        jar.load(raw)
        morsel = jar.get(SESSION_COOKIE)
        return morsel.value if morsel else None

    # Un administrador sin 2FA activada (con el servidor ya configurado para exigirla) solo puede usar las
    # rutas de TWOFA_SETUP_ALLOWED_PATHS y /api/2fa/*. Se revisa aquí, una sola vez por petición, en vez de
    # en cada endpoint: así una ruta nueva no puede quedar sin protección por olvido.
    def _twofa_setup_gate_ok(self, path):
        if not twofa.configured() or not self._get_session_token():
            return True
        if path in TWOFA_SETUP_ALLOWED_PATHS or path.startswith("/api/2fa/"):
            return True
        user = self._get_current_user()
        if user and user["must_setup_2fa"]:
            self._send_json(403, {
                "error": "Antes de continuar debes activar la doble autenticación en tu cuenta.",
                "code": "2fa_setup_required",
            })
            return False
        return True

    def _get_current_user(self):
        token = self._get_session_token()
        if not token:
            return None
        conn = get_db()
        try:
            row = conn.execute(
                "SELECT users.id AS id, users.username AS username, users.is_admin AS is_admin, "
                "users.must_change_password AS must_change_password, users.language AS language, "
                "users.totp_enabled AS totp_enabled, "
                "sessions.expires_at AS expires_at "
                "FROM sessions JOIN users ON users.id = sessions.user_id "
                "WHERE sessions.token = ?",
                (token,),
            ).fetchone()
        finally:
            conn.close()
        if not row or row["expires_at"] < time.time():
            return None
        google_ads_client.set_usage_user(row["id"])
        is_admin = bool(row["is_admin"])
        required = twofa.configured() and (
            TWOFA_REQUIRE_ALL or is_admin or row["username"].lower() in SUPER_ADMIN_USERNAMES
        )
        return {
            "id": row["id"], "username": row["username"], "is_admin": is_admin,
            "must_change_password": bool(row["must_change_password"]),
            "language": row["language"] if row["language"] in SUPPORTED_LANGUAGES else None,
            "totp_enabled": bool(row["totp_enabled"]),
            # Administradores y super admin deben tener 2FA (y todos, con PMH_2FA_REQUIRE_ALL), si hay PMH_2FA_KEY.
            "twofa_required": required,
            "must_setup_2fa": required and not bool(row["totp_enabled"]),
        }

    # Un usuario admin (PMH_ADMIN_USERNAMES) puede tocar cualquier cuenta;
    # el resto solo las que tenga en user_account_access. Sin filas ahí,
    # no puede tocar ninguna — fail-secure.
    def _user_can_access_account(self, user, customer_id):
        if user["is_admin"]:
            return True
        conn = get_db()
        try:
            row = conn.execute(
                "SELECT 1 FROM user_account_access WHERE user_id = ? AND customer_id = ?",
                (user["id"], customer_id),
            ).fetchone()
        finally:
            conn.close()
        if row is not None:
            return True
        # Sin acceso directo: probar los MCC a los que el usuario está ligado.
        for mcc_id in self._get_user_mcc_ids(user["id"]):
            members = get_mcc_member_ids(mcc_id)
            if members is not None and customer_id in members:
                return True
        return False

    def _get_user_mcc_ids(self, user_id):
        conn = get_db()
        try:
            rows = conn.execute(
                "SELECT mcc_customer_id FROM user_mcc_access WHERE user_id = ?", (user_id,)
            ).fetchall()
        finally:
            conn.close()
        return [r["mcc_customer_id"] for r in rows]

    def _get_user_account_ids(self, user_id):
        conn = get_db()
        try:
            rows = conn.execute(
                "SELECT customer_id FROM user_account_access WHERE user_id = ?", (user_id,)
            ).fetchall()
        finally:
            conn.close()
        ids = {r["customer_id"] for r in rows}
        for mcc_id in self._get_user_mcc_ids(user_id):
            members = get_mcc_member_ids(mcc_id)
            if members:
                ids |= members
        return ids

    # Como _require_auth_json, pero además exige is_admin — para los
    # endpoints de administración (usuarios, permisos de cuenta). Devuelve
    # el usuario si pasa, o None (y ya mandó la respuesta de error) si no.
    def _require_admin_json(self):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return None
        if not user["is_admin"]:
            self._send_json(403, {"error": "Esta acción requiere permisos de administrador."})
            return None
        return user

    # Funciones en afinado (p. ej. Hoteles): solo las ve y usa un super admin.
    # El menú oculto en el navegador no basta — el servidor también lo exige.
    # Anuncios nuevos (abierta a administradores desde 2026-11-23): administradores y super admins. El resto recibe 403.
    def _require_ads_json(self):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return None
        if not user["is_admin"] and user["username"].lower() not in SUPER_ADMIN_USERNAMES:
            self._send_json(403, {"error": "Esta sección es solo para administradores."})
            return None
        return user

    def _require_super_admin_json(self):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return None
        if user["username"].lower() not in SUPER_ADMIN_USERNAMES:
            self._send_json(403, {"error": "Esta sección todavía no está disponible para tu usuario."})
            return None
        return user

    def _require_auth_redirect(self):
        if self._get_current_user():
            return True
        self.send_response(302)
        self.send_header("Location", "/login")
        self._send_security_headers()
        self.end_headers()
        return False

    def _require_auth_json(self):
        if self._get_current_user():
            return True
        self._send_json(401, {"error": "No autenticado."})
        return False

    def _handle_me(self):
        user = self._get_current_user()
        if user:
            self._send_json(200, {
                "authenticated": True, "username": user["username"], "is_admin": user["is_admin"],
                "is_super_admin": user["username"].lower() in SUPER_ADMIN_USERNAMES,
                "must_change_password": user["must_change_password"],
                "twofa_available": twofa.configured(), "twofa_enabled": user["totp_enabled"],
                "twofa_required": user["twofa_required"], "must_setup_2fa": user["must_setup_2fa"],
                # El interruptor de idioma es solo para super admin por ahora.
                "language": user["language"] if user["username"].lower() in SUPER_ADMIN_USERNAMES else None,
            })
        else:
            self._send_json(200, {"authenticated": False})

    def _handle_set_language(self, payload):
        # Guarda el idioma de la interfaz de la persona (cada una elige el suyo con un clic).
        # Por ahora solo para super admin: el resto de usuarios sigue en español.
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if user["username"].lower() not in SUPER_ADMIN_USERNAMES:
            self._send_json(403, {"error": "El cambio de idioma aún no está disponible para tu usuario."})
            return
        language = str(payload.get("language") or "").strip().lower()
        if language not in SUPPORTED_LANGUAGES:
            self._send_json(400, {"error": "Idioma no válido."})
            return
        conn = get_db()
        try:
            conn.execute("UPDATE users SET language = ? WHERE id = ?", (language, user["id"]))
            conn.commit()
        finally:
            conn.close()
        self._send_json(200, {"ok": True, "language": language})

    def _handle_admin_ai_usage(self, query):
        try:
            days = max(1, min(120, int((query.get("days") or ["30"])[0])))
        except ValueError:
            days = 30
        since = (datetime.datetime.now(_COLOMBIA_TZ) - datetime.timedelta(days=days - 1)).strftime("%Y-%m-%d")
        conn = get_db()
        try:
            rows = conn.execute(
                """
                SELECT a.day, a.user_id, COALESCE(u.username, '(usuario borrado)') AS username, a.feature,
                       a.calls, a.input_tokens, a.output_tokens, a.cost_usd
                FROM ai_usage a LEFT JOIN users u ON u.id = a.user_id
                WHERE a.day >= ?
                ORDER BY a.day DESC, username, a.feature
                """,
                (since,),
            ).fetchall()
        finally:
            conn.close()
        price_in, price_out = claude_client.PRICES_PER_MILLION.get(claude_client.MODEL, (0.0, 0.0))
        self._send_json(200, {
            "days": days, "since": since, "model": claude_client.MODEL,
            "price_input_per_million": price_in, "price_output_per_million": price_out,
            "timezone": "America/Bogota (UTC-5)",
            "rows": [dict(r) for r in rows],
        })

    def _handle_admin_gads_usage(self, query):
        try:
            hours = max(1, min(24 * GADS_USAGE_KEEP_DAYS, int((query.get("hours") or ["24"])[0])))
        except ValueError:
            hours = 24
        flush_gads_usage()  # incluye lo que aún estaba en memoria
        since = (datetime.datetime.now(_COLOMBIA_TZ) - datetime.timedelta(hours=hours - 1)).strftime("%Y-%m-%d %H")
        conn = get_db()
        try:
            rows = conn.execute(
                """
                SELECT g.hour, g.feature, g.user_id,
                       CASE WHEN g.user_id = 0 THEN '(tarea de fondo o sin sesión)'
                            ELSE COALESCE(u.username, '(usuario borrado)') END AS username,
                       g.kind, g.requests, g.operations, g.limited, g.errors, g.blocked
                FROM gads_usage g LEFT JOIN users u ON u.id = g.user_id
                WHERE g.hour >= ?
                ORDER BY g.hour DESC, g.feature
                """,
                (since,),
            ).fetchall()
        finally:
            conn.close()
        self._send_json(200, {
            "hours": hours, "since": since, "timezone": "America/Bogota (UTC-5)",
            "quota": google_ads_client.quota_state(),
            "rows": [dict(r) for r in rows],
        })

    def _handle_admin_users(self):
        conn = get_db()
        try:
            rows = conn.execute(
                "SELECT id, username, created_at, last_login_at, is_admin, totp_enabled FROM users ORDER BY created_at"
            ).fetchall()
        finally:
            conn.close()
        users = [
            {
                "id": r["id"], "username": r["username"], "created_at": r["created_at"],
                "last_login_at": r["last_login_at"], "totp_enabled": bool(r["totp_enabled"]),
                "twofa_required": twofa.configured() and (
                    TWOFA_REQUIRE_ALL or bool(r["is_admin"]) or r["username"].lower() in SUPER_ADMIN_USERNAMES
                ),
                "is_admin": bool(r["is_admin"]), "is_super_admin": r["username"].lower() in SUPER_ADMIN_USERNAMES,
            }
            for r in rows
        ]
        self._send_json(200, {"users": users})

    # Borra una cuenta y cualquier sesión activa que tenga — sin la fila en
    # `users`, _get_current_user() ya no puede resolver esa sesión (el JOIN
    # con sessions deja de matchear), así que el logout es inmediato aunque
    # tenga el navegador abierto. Con el registro cerrado (PMH_REGISTRATION_CODE),
    # la única forma de volver a entrar es que alguien la registre de nuevo
    # con el código de invitación.
    def _handle_admin_delete_user(self, payload):
        username = (payload.get("username") or "").strip().lower()
        if not username:
            self._send_json(400, {"error": "Falta el username a borrar."})
            return
        if username in SUPER_ADMIN_USERNAMES:
            self._send_json(403, {"error": "Esta cuenta es super administrador y no se puede borrar."})
            return
        conn = get_db()
        try:
            row = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
            if not row:
                self._send_json(404, {"error": "No existe esa cuenta."})
                return
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (row["id"],))
            conn.execute("DELETE FROM user_account_access WHERE user_id = ?", (row["id"],))
            conn.execute("DELETE FROM user_mcc_access WHERE user_id = ?", (row["id"],))
            conn.execute("DELETE FROM recovery_codes WHERE user_id = ?", (row["id"],))
            conn.execute("DELETE FROM login_challenges WHERE user_id = ?", (row["id"],))
            conn.execute("DELETE FROM users WHERE id = ?", (row["id"],))
            conn.commit()
        finally:
            conn.close()
        self._send_json(200, {"ok": True, "deleted": username})

    # Da o quita permisos de administrador a un usuario desde el panel.
    # PMH_SUPER_ADMIN_USERNAMES nunca se puede bajar acá (siempre debe poder
    # administrar) y nadie puede quitarse sus propios permisos por accidente
    # — en ambos casos pedimos que lo haga otro administrador.
    def _handle_admin_set_admin(self, payload):
        requester = self._get_current_user()
        user_id = payload.get("user_id")
        make_admin = bool(payload.get("is_admin"))
        if not user_id:
            self._send_json(400, {"error": "Falta user_id."})
            return
        conn = get_db()
        try:
            target = conn.execute("SELECT id, username FROM users WHERE id = ?", (user_id,)).fetchone()
            if not target:
                self._send_json(404, {"error": "No existe ese usuario."})
                return
            if not make_admin and target["username"].lower() in SUPER_ADMIN_USERNAMES:
                self._send_json(403, {"error": "Esta cuenta es super administrador y no se le puede quitar el permiso de administrador."})
                return
            if not make_admin and target["id"] == requester["id"]:
                self._send_json(403, {"error": "No puedes quitarte tus propios permisos de administrador — pide a otro administrador que lo haga."})
                return
            conn.execute("UPDATE users SET is_admin = ? WHERE id = ?", (1 if make_admin else 0, target["id"]))
            conn.commit()
        finally:
            conn.close()
        self._send_json(200, {"ok": True, "username": target["username"], "is_admin": make_admin})

    # Lista los grants de acceso a cuentas de Google Ads — de un usuario si
    # se pasa user_id, o todos los grants de todos los usuarios si no (para
    # tener una vista completa de "quién puede tocar qué" de un vistazo).
    def _handle_admin_access(self, query):
        user_id = (query.get("user_id") or [""])[0].strip()
        conn = get_db()
        try:
            if user_id:
                rows = conn.execute(
                    "SELECT user_account_access.user_id, users.username, user_account_access.customer_id, "
                    "user_account_access.account_name, user_account_access.created_at "
                    "FROM user_account_access JOIN users ON users.id = user_account_access.user_id "
                    "WHERE user_account_access.user_id = ? ORDER BY user_account_access.created_at",
                    (user_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT user_account_access.user_id, users.username, user_account_access.customer_id, "
                    "user_account_access.account_name, user_account_access.created_at "
                    "FROM user_account_access JOIN users ON users.id = user_account_access.user_id "
                    "ORDER BY users.username, user_account_access.created_at"
                ).fetchall()
            mcc_sql = (
                "SELECT user_mcc_access.user_id, users.username, user_mcc_access.mcc_customer_id, "
                "user_mcc_access.mcc_name, user_mcc_access.created_at "
                "FROM user_mcc_access JOIN users ON users.id = user_mcc_access.user_id "
            )
            if user_id:
                mcc_rows = conn.execute(mcc_sql + "WHERE user_mcc_access.user_id = ? ORDER BY user_mcc_access.created_at", (user_id,)).fetchall()
            else:
                mcc_rows = conn.execute(mcc_sql + "ORDER BY users.username, user_mcc_access.created_at").fetchall()
        finally:
            conn.close()
        access = [
            {
                "user_id": r["user_id"], "username": r["username"],
                "customer_id": r["customer_id"], "account_name": r["account_name"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]
        mcc_access = [
            {
                "user_id": r["user_id"], "username": r["username"],
                "mcc_customer_id": r["mcc_customer_id"], "mcc_name": r["mcc_name"],
                "created_at": r["created_at"],
            }
            for r in mcc_rows
        ]
        self._send_json(200, {"access": access, "mcc_access": mcc_access})

    # Le da a un usuario acceso a una cuenta de Google Ads puntual —
    # account_name es opcional, solo para que la lista de arriba sea legible
    # sin tener que volver a consultar la API por el nombre.
    def _handle_admin_access_grant(self, payload):
        user_id = payload.get("user_id")
        customer_id = str(payload.get("customer_id") or "").strip()
        account_name = payload.get("account_name")
        if not user_id or not customer_id.isdigit():
            self._send_json(400, {"error": "Faltan user_id o customer_id (customer_id debe ser numérico)."})
            return
        conn = get_db()
        try:
            exists = conn.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
            if not exists:
                self._send_json(404, {"error": "No existe ese usuario."})
                return
            conn.execute(
                "INSERT OR IGNORE INTO user_account_access (user_id, customer_id, account_name, created_at) "
                "VALUES (?, ?, ?, ?)",
                (user_id, customer_id, account_name, time.time()),
            )
            conn.commit()
        finally:
            conn.close()
        self._send_json(200, {"ok": True})

    # Liga a un usuario a un sub-MCC completo (una marca de hotel): ve y toca
    # todas las cuentas que cuelguen de él, también las futuras. Solo se
    # aceptan sub-MCCs (nunca el MCC raíz, que daría acceso a las 1100+
    # cuentas) y, con la API configurada, el ID debe existir de verdad.
    def _handle_admin_access_grant_mcc(self, payload):
        user_id = payload.get("user_id")
        mcc_id = str(payload.get("mcc_customer_id") or "").strip()
        mcc_name = payload.get("mcc_name")
        if not user_id or not mcc_id.isdigit():
            self._send_json(400, {"error": "Faltan user_id o mcc_customer_id (debe ser numérico)."})
            return
        if google_ads_client.is_configured():
            try:
                groups = {g["id"]: g["name"] for g in google_ads_client.list_mcc_groups()}
            except Exception as e:  # noqa: BLE001
                self._send_google_ads_error(e)
                return
            if mcc_id not in groups:
                self._send_json(400, {"error": "Ese ID no es un sub-MCC de la cuenta administradora."})
                return
            mcc_name = mcc_name or groups[mcc_id]
        conn = get_db()
        try:
            target = conn.execute("SELECT id, is_admin FROM users WHERE id = ?", (user_id,)).fetchone()
            if not target:
                self._send_json(404, {"error": "No existe ese usuario."})
                return
            conn.execute(
                "INSERT OR IGNORE INTO user_mcc_access (user_id, mcc_customer_id, mcc_name, created_at) "
                "VALUES (?, ?, ?, ?)",
                (user_id, mcc_id, mcc_name, time.time()),
            )
            conn.commit()
        finally:
            conn.close()
        self._send_json(200, {"ok": True})

    def _handle_admin_access_revoke_mcc(self, payload):
        user_id = payload.get("user_id")
        mcc_id = str(payload.get("mcc_customer_id") or "").strip()
        if not user_id or not mcc_id:
            self._send_json(400, {"error": "Faltan user_id o mcc_customer_id."})
            return
        conn = get_db()
        try:
            conn.execute(
                "DELETE FROM user_mcc_access WHERE user_id = ? AND mcc_customer_id = ?",
                (user_id, mcc_id),
            )
            conn.commit()
        finally:
            conn.close()
        self._send_json(200, {"ok": True})

    def _handle_admin_access_revoke(self, payload):
        user_id = payload.get("user_id")
        customer_id = str(payload.get("customer_id") or "").strip()
        if not user_id or not customer_id:
            self._send_json(400, {"error": "Faltan user_id o customer_id."})
            return
        conn = get_db()
        try:
            conn.execute(
                "DELETE FROM user_account_access WHERE user_id = ? AND customer_id = ?",
                (user_id, customer_id),
            )
            conn.commit()
        finally:
            conn.close()
        self._send_json(200, {"ok": True})

    # Genera una contraseña temporal para otro usuario (ej. la olvidó y no
    # hay forma de recuperarla — se guarda con hash, nadie puede leerla). El
    # admin debe pasársela por fuera de la plataforma (Slack, en persona,
    # etc.); la app la muestra una sola vez en esta respuesta y nunca vuelve
    # a quedar accesible. must_change_password fuerza a que la primera acción
    # tras iniciar sesión con la temporal sea definir una propia — ver
    # _handle_change_password y el gate en app.js. También cierra cualquier
    # sesión abierta que tuviera esa cuenta y le quita el bloqueo por
    # intentos fallidos, si lo tenía.
    #
    # Restablecer la contraseña de un super admin exige que quien lo pide
    # también lo sea — un admin normal no puede tomar el control de una
    # cuenta con más privilegios que la suya reseteándole la contraseña.
    def _handle_admin_reset_password(self, payload):
        requester = self._get_current_user()
        user_id = payload.get("user_id")
        if not user_id:
            self._send_json(400, {"error": "Falta user_id."})
            return
        conn = get_db()
        try:
            target = conn.execute("SELECT id, username FROM users WHERE id = ?", (user_id,)).fetchone()
            if not target:
                self._send_json(404, {"error": "No existe ese usuario."})
                return
            target_is_super_admin = target["username"].lower() in SUPER_ADMIN_USERNAMES
            requester_is_super_admin = requester["username"].lower() in SUPER_ADMIN_USERNAMES
            if target_is_super_admin and not requester_is_super_admin:
                self._send_json(403, {"error": "Solo un super administrador puede restablecer la contraseña de otro super administrador."})
                return

            temp_password = secrets.token_urlsafe(12)
            salt_hex, pw_hash = hash_password(temp_password)
            conn.execute(
                "UPDATE users SET salt = ?, password_hash = ?, must_change_password = 1, "
                "failed_login_attempts = 0, locked_until = NULL WHERE id = ?",
                (salt_hex, pw_hash, target["id"]),
            )
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (target["id"],))
            conn.commit()
        finally:
            conn.close()
        self._send_json(200, {"ok": True, "username": target["username"], "temp_password": temp_password})

    # Cambio de contraseña por el propio usuario — lo usa tanto el flujo
    # forzado tras un reset de admin (ver arriba) como un cambio voluntario
    # en cualquier momento. Exige la contraseña actual para no permitir que
    # una sesión robada (ej. una pestaña abierta) cambie la contraseña sin
    # saberla.
    def _handle_change_password(self, payload):
        user = self._get_current_user()
        if not _change_password_limiter.allow(f"user:{user['id']}", *CHANGE_PASSWORD_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiados intentos. Espera unos minutos y vuelve a intentar."})
            return
        current_password = payload.get("current_password") or ""
        new_password = payload.get("new_password") or ""
        if len(new_password) < MIN_PASSWORD_LENGTH:
            self._send_json(400, {"error": f"La nueva contraseña debe tener al menos {MIN_PASSWORD_LENGTH} caracteres."})
            return
        conn = get_db()
        try:
            row = conn.execute("SELECT salt, password_hash FROM users WHERE id = ?", (user["id"],)).fetchone()
            if not row or not verify_password(current_password, row["salt"], row["password_hash"]):
                self._send_json(401, {"error": "La contraseña actual no es correcta."})
                return
            salt_hex, pw_hash = hash_password(new_password)
            conn.execute(
                "UPDATE users SET salt = ?, password_hash = ?, must_change_password = 0 WHERE id = ?",
                (salt_hex, pw_hash, user["id"]),
            )
            conn.commit()
        finally:
            conn.close()
        self._send_json(200, {"ok": True})

    def _handle_register(self, payload):
        if not _register_limiter.allow(self._client_ip(), *REGISTER_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiados intentos de registro. Espera unos minutos y vuelve a intentar."})
            return
        username = (payload.get("username") or "").strip().lower()
        password = payload.get("password") or ""
        code = str(payload.get("code") or "")
        # secrets.compare_digest evita filtrar por temporización si el código
        # es correcto o no (aunque acá el impacto es menor, es el mismo
        # criterio que ya se usa para comparar contraseñas).
        if not REGISTRATION_CODE or not secrets.compare_digest(code, REGISTRATION_CODE):
            self._send_json(403, {"error": "Código de invitación inválido o registro cerrado. Pide el código a quien administra la plataforma."})
            return
        if not USERNAME_RE.match(username):
            self._send_json(400, {"error": "El usuario debe tener entre 3 y 100 caracteres, y solo letras, números, o . _ @ + -"})
            return
        if len(password) < MIN_PASSWORD_LENGTH:
            self._send_json(400, {"error": f"La contraseña debe tener al menos {MIN_PASSWORD_LENGTH} caracteres."})
            return

        conn = get_db()
        try:
            existing = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
            if existing:
                self._send_json(409, {"error": "Ese usuario ya existe. Prueba iniciar sesión."})
                return
            salt_hex, pw_hash = hash_password(password)
            now = time.time()
            cur = conn.execute(
                "INSERT INTO users (username, salt, password_hash, created_at, last_login_at) VALUES (?, ?, ?, ?, ?)",
                (username, salt_hex, pw_hash, now, now),
            )
            conn.commit()
            user_id = cur.lastrowid
        finally:
            conn.close()
        self._start_session(user_id, username)

    def _handle_login(self, payload):
        if not _login_limiter.allow(self._client_ip(), *LOGIN_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiados intentos. Espera unos minutos y vuelve a intentar."})
            return
        username = (payload.get("username") or "").strip().lower()
        password = payload.get("password") or ""
        conn = get_db()
        try:
            row = conn.execute(
                "SELECT id, salt, password_hash, failed_login_attempts, locked_until, must_change_password, totp_enabled "
                "FROM users WHERE username = ?",
                (username,),
            ).fetchone()
            now = time.time()
            locked = bool(row and row["locked_until"] and row["locked_until"] > now)
            # verify_password corre siempre que el usuario existe, esté
            # bloqueado o no — si se saltara la verificación solo cuando está
            # bloqueado, el tiempo de respuesta (PBKDF2 es la parte lenta)
            # delataría qué cuentas existen y cuáles están bloqueadas, el
            # mismo problema de enumeración que el mensaje genérico de abajo
            # ya evita.
            verified = bool(row) and verify_password(password, row["salt"], row["password_hash"])
            ok = verified and not locked
            # Con 2FA activa, una contraseña correcta todavía no es un ingreso: el último ingreso se anota
            # recién al validar el segundo paso (ver _handle_login_2fa).
            needs_2fa = ok and bool(row["totp_enabled"])
            challenge = None
            if row and not locked:
                if verified:
                    if needs_2fa:
                        conn.execute("UPDATE users SET failed_login_attempts = 0 WHERE id = ?", (row["id"],))
                        if twofa.configured():
                            challenge = _twofa_new_challenge(conn, row["id"])
                    else:
                        conn.execute(
                            "UPDATE users SET failed_login_attempts = 0, locked_until = NULL, last_login_at = ? WHERE id = ?",
                            (now, row["id"]),
                        )
                else:
                    attempts = row["failed_login_attempts"] + 1
                    if attempts >= LOGIN_LOCKOUT_THRESHOLD:
                        conn.execute(
                            "UPDATE users SET failed_login_attempts = 0, locked_until = ? WHERE id = ?",
                            (now + LOGIN_LOCKOUT_SECONDS, row["id"]),
                        )
                    else:
                        conn.execute(
                            "UPDATE users SET failed_login_attempts = ? WHERE id = ?", (attempts, row["id"])
                        )
                conn.commit()
        finally:
            conn.close()
        # Mismo mensaje si el usuario no existe, la contraseña está mal, o la
        # cuenta está bloqueada por intentos fallidos — para no filtrar ni
        # qué usuarios existen ni cuáles están bloqueados ahora mismo.
        if not ok:
            self._send_json(401, {"error": "Usuario o contraseña incorrectos."})
            return
        if needs_2fa:
            if challenge is None:
                # Tiene 2FA pero el servidor perdió PMH_2FA_KEY: no se puede verificar el código. Se niega
                # el ingreso (fail-secure) en vez de dejar pasar solo con la contraseña.
                self._send_json(503, {"error": "La doble autenticación no está disponible en este momento. Avisa a quien administra la plataforma."})
                return
            self._send_json(200, {"ok": True, "needs_2fa": True, "challenge": challenge})
            return
        self._start_session(row["id"], username, must_change_password=bool(row["must_change_password"]))

    # ------------------------------------------------ doble autenticación ---
    _TWOFA_UNAVAILABLE = "La doble autenticación no está disponible en este momento. Avisa a quien administra la plataforma."

    # Segundo paso del login: la persona ya puso bien su contraseña (hay un «desafío» vigente) y ahora
    # escribe el código de su app o uno de recuperación. Solo aquí se crea la sesión.
    def _handle_login_2fa(self, payload):
        if not twofa.configured():
            self._send_json(503, {"error": self._TWOFA_UNAVAILABLE})
            return
        if not _twofa_login_limiter.allow(self._client_ip(), *TWOFA_LOGIN_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiados intentos. Espera unos minutos y vuelve a intentar."})
            return
        token = str(payload.get("challenge") or "")
        code = str(payload.get("code") or "")
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        expired = {"error": "La verificación expiró. Vuelve a iniciar sesión con tu usuario y contraseña.", "expired": True}
        conn = get_db()
        try:
            now = time.time()
            ch = conn.execute(
                "SELECT user_id, expires_at, attempts FROM login_challenges WHERE token_hash = ?", (token_hash,)
            ).fetchone()
            if not ch or ch["expires_at"] < now:
                if ch:
                    conn.execute("DELETE FROM login_challenges WHERE token_hash = ?", (token_hash,))
                    conn.commit()
                self._send_json(401, expired)
                return
            user = conn.execute(
                "SELECT id, username, must_change_password, locked_until, twofa_failed, totp_enabled FROM users WHERE id = ?",
                (ch["user_id"],),
            ).fetchone()
            if not user or not user["totp_enabled"]:
                conn.execute("DELETE FROM login_challenges WHERE token_hash = ?", (token_hash,))
                conn.commit()
                self._send_json(401, expired)
                return
            if user["locked_until"] and user["locked_until"] > now:
                self._send_json(429, {"error": "Demasiados intentos fallidos. Espera unos minutos y vuelve a intentar."})
                return
            kind, why = _twofa_verify_factor(conn, user["id"], code)
            if kind is None:
                if why == "unavailable":
                    conn.commit()
                    self._send_json(503, {"error": self._TWOFA_UNAVAILABLE})
                    return
                attempts = ch["attempts"] + 1
                if attempts >= TWOFA_MAX_ATTEMPTS:
                    conn.execute("DELETE FROM login_challenges WHERE token_hash = ?", (token_hash,))
                else:
                    conn.execute("UPDATE login_challenges SET attempts = ? WHERE token_hash = ?", (attempts, token_hash))
                failed = (user["twofa_failed"] or 0) + 1
                if failed >= LOGIN_LOCKOUT_THRESHOLD:
                    conn.execute(
                        "UPDATE users SET twofa_failed = 0, locked_until = ? WHERE id = ?",
                        (now + LOGIN_LOCKOUT_SECONDS, user["id"]),
                    )
                    conn.execute("DELETE FROM login_challenges WHERE user_id = ?", (user["id"],))
                else:
                    conn.execute("UPDATE users SET twofa_failed = ? WHERE id = ?", (failed, user["id"]))
                conn.commit()
                self._send_json(401, {"error": "El código no es correcto."})
                return
            conn.execute("DELETE FROM login_challenges WHERE user_id = ?", (user["id"],))
            conn.execute(
                "UPDATE users SET twofa_failed = 0, failed_login_attempts = 0, locked_until = NULL, last_login_at = ? WHERE id = ?",
                (now, user["id"]),
            )
            extra = {}
            if kind == "recovery":
                _twofa_log(conn, user["id"], user["id"], "login_recovery_code")
                extra = {"recovery_used": True, "recovery_left": _twofa_recovery_left(conn, user["id"])}
            conn.commit()
        finally:
            conn.close()
        self._start_session(user["id"], user["username"], must_change_password=bool(user["must_change_password"]), extra=extra)

    def _twofa_user_or_401(self):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return None
        return user

    def _twofa_setup_allowed(self, user):
        if not twofa.configured():
            self._send_json(503, {"error": "La doble autenticación no está configurada en el servidor."})
            return False
        if not _twofa_setup_limiter.allow(f"user:{user['id']}", *TWOFA_SETUP_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiados intentos. Espera unos minutos y vuelve a intentar."})
            return False
        return True

    # Vuelve a pedir la contraseña Y un código de la app para las acciones delicadas de alguien que ya
    # tiene 2FA (cambiar de teléfono, desactivarla, pedir códigos de recuperación nuevos): así una sesión
    # abierta y olvidada no basta para cambiarlas.
    def _twofa_reauth(self, conn, user, payload):
        row = conn.execute("SELECT salt, password_hash FROM users WHERE id = ?", (user["id"],)).fetchone()
        if not row or not verify_password(payload.get("password") or "", row["salt"], row["password_hash"]):
            return 401, "La contraseña no es correcta."
        kind, why = _twofa_verify_factor(conn, user["id"], str(payload.get("code") or ""))
        if kind is None:
            if why == "unavailable":
                return 503, self._TWOFA_UNAVAILABLE
            return 401, "El código no es correcto."
        return None

    def _handle_twofa_status(self):
        user = self._twofa_user_or_401()
        if not user:
            return
        conn = get_db()
        try:
            row = conn.execute("SELECT totp_enabled_at FROM users WHERE id = ?", (user["id"],)).fetchone()
            left = _twofa_recovery_left(conn, user["id"]) if user["totp_enabled"] else 0
        finally:
            conn.close()
        self._send_json(200, {
            "available": twofa.configured(), "enabled": user["totp_enabled"], "required": user["twofa_required"],
            "enabled_at": row["totp_enabled_at"] if row else None, "recovery_left": left,
        })

    # Paso 1 de la activación: genera un secreto nuevo (pendiente, todavía no vale para entrar) y lo
    # devuelve una sola vez para el QR. Si ya tiene 2FA (cambio de teléfono), exige contraseña y código.
    def _handle_twofa_setup_start(self, payload):
        user = self._twofa_user_or_401()
        if not user or not self._twofa_setup_allowed(user):
            return
        conn = get_db()
        try:
            if user["totp_enabled"]:
                err = self._twofa_reauth(conn, user, payload)
                conn.commit()
                if err:
                    self._send_json(err[0], {"error": err[1]})
                    return
            secret = twofa.new_secret()
            conn.execute("UPDATE users SET totp_pending_enc = ? WHERE id = ?", (twofa.encrypt_secret(secret), user["id"]))
            conn.commit()
        finally:
            conn.close()
        self._send_json(200, {"ok": True, "secret": secret, "otpauth_uri": twofa.otpauth_uri(secret, user["username"])})

    # Paso 2: la persona escribe el primer código que le muestra su app. Solo entonces la 2FA queda activa y
    # se entregan, una única vez, los códigos de recuperación.
    def _handle_twofa_setup_confirm(self, payload):
        user = self._twofa_user_or_401()
        if not user or not self._twofa_setup_allowed(user):
            return
        conn = get_db()
        try:
            row = conn.execute("SELECT totp_pending_enc FROM users WHERE id = ?", (user["id"],)).fetchone()
            pending = twofa.decrypt_secret(row["totp_pending_enc"]) if row and row["totp_pending_enc"] else None
            if pending is None:
                self._send_json(400, {"error": "Primero genera el código QR y escanéalo con tu app."})
                return
            step = twofa.verify_code(pending, str(payload.get("code") or ""), 0)
            if step is None:
                self._send_json(400, {"error": "El código no es correcto. Revisa que la hora de tu teléfono sea automática e inténtalo con el código que muestra ahora la app."})
                return
            conn.execute(
                "UPDATE users SET totp_secret_enc = totp_pending_enc, totp_pending_enc = NULL, totp_enabled = 1, "
                "totp_last_step = ?, twofa_failed = 0, totp_enabled_at = ? WHERE id = ?",
                (step, time.time(), user["id"]),
            )
            codes = _twofa_replace_recovery_codes(conn, user["id"])
            # Cualquier otra sesión abierta de esta cuenta se cierra: entró sin segundo paso.
            token = self._get_session_token()
            conn.execute("DELETE FROM sessions WHERE user_id = ? AND token != ?", (user["id"], token or ""))
            _twofa_log(conn, user["id"], user["id"], "reconfigured" if user["totp_enabled"] else "enabled")
            conn.commit()
        finally:
            conn.close()
        self._send_json(200, {"ok": True, "recovery_codes": codes})

    def _handle_twofa_disable(self, payload):
        user = self._twofa_user_or_401()
        if not user or not self._twofa_setup_allowed(user):
            return
        if user["twofa_required"]:
            self._send_json(403, {"error": "La doble autenticación es obligatoria en tu cuenta, así que no se puede desactivar. Si cambiaste de teléfono, usa «Cambiar de teléfono»."})
            return
        if not user["totp_enabled"]:
            self._send_json(400, {"error": "La doble autenticación no está activada."})
            return
        conn = get_db()
        try:
            err = self._twofa_reauth(conn, user, payload)
            if err:
                conn.commit()
                self._send_json(err[0], {"error": err[1]})
                return
            conn.execute(
                "UPDATE users SET totp_enabled = 0, totp_secret_enc = NULL, totp_pending_enc = NULL, totp_last_step = 0, "
                "twofa_failed = 0, totp_enabled_at = NULL WHERE id = ?",
                (user["id"],),
            )
            conn.execute("DELETE FROM recovery_codes WHERE user_id = ?", (user["id"],))
            _twofa_log(conn, user["id"], user["id"], "disabled")
            conn.commit()
        finally:
            conn.close()
        self._send_json(200, {"ok": True})

    def _handle_twofa_recovery_regenerate(self, payload):
        user = self._twofa_user_or_401()
        if not user or not self._twofa_setup_allowed(user):
            return
        if not user["totp_enabled"]:
            self._send_json(400, {"error": "La doble autenticación no está activada."})
            return
        conn = get_db()
        try:
            err = self._twofa_reauth(conn, user, payload)
            if err:
                conn.commit()
                self._send_json(err[0], {"error": err[1]})
                return
            codes = _twofa_replace_recovery_codes(conn, user["id"])
            _twofa_log(conn, user["id"], user["id"], "recovery_regenerated")
            conn.commit()
        finally:
            conn.close()
        self._send_json(200, {"ok": True, "recovery_codes": codes})

    # Quita la 2FA de otra persona (perdió el teléfono y los códigos de recuperación). Mismas reglas que el
    # reinicio de contraseña: solo un super admin puede hacerlo sobre otro super admin. Cierra sus sesiones;
    # si su rol la exige, tendrá que activarla de nuevo al volver a entrar.
    def _handle_admin_reset_2fa(self, payload):
        requester = self._get_current_user()
        user_id = payload.get("user_id")
        if not user_id:
            self._send_json(400, {"error": "Falta user_id."})
            return
        conn = get_db()
        try:
            target = conn.execute("SELECT id, username FROM users WHERE id = ?", (user_id,)).fetchone()
            if not target:
                self._send_json(404, {"error": "No existe ese usuario."})
                return
            if target["id"] == requester["id"]:
                self._send_json(403, {"error": "Para cambiar tu propio teléfono usa la sección Seguridad."})
                return
            if target["username"].lower() in SUPER_ADMIN_USERNAMES and requester["username"].lower() not in SUPER_ADMIN_USERNAMES:
                self._send_json(403, {"error": "Solo un super administrador puede quitar la doble autenticación de otro super administrador."})
                return
            # También le quita el bloqueo temporal: quien pierde el teléfono suele haber fallado varios códigos.
            conn.execute(
                "UPDATE users SET totp_enabled = 0, totp_secret_enc = NULL, totp_pending_enc = NULL, totp_last_step = 0, "
                "twofa_failed = 0, failed_login_attempts = 0, locked_until = NULL, totp_enabled_at = NULL WHERE id = ?",
                (target["id"],),
            )
            conn.execute("DELETE FROM recovery_codes WHERE user_id = ?", (target["id"],))
            conn.execute("DELETE FROM login_challenges WHERE user_id = ?", (target["id"],))
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (target["id"],))
            _twofa_log(conn, requester["id"], target["id"], "admin_reset")
            conn.commit()
        finally:
            conn.close()
        self._send_json(200, {"ok": True, "username": target["username"]})

    def _handle_logout(self):
        token = self._get_session_token()
        if token:
            conn = get_db()
            try:
                conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
                conn.commit()
            finally:
                conn.close()
        jar = http.cookies.SimpleCookie()
        jar[SESSION_COOKIE] = ""
        jar[SESSION_COOKIE]["path"] = "/"
        jar[SESSION_COOKIE]["max-age"] = 0
        if SECURE_COOKIES:
            jar[SESSION_COOKIE]["secure"] = True
        self._send_json(200, {"ok": True}, extra_headers=[("Set-Cookie", jar[SESSION_COOKIE].OutputString())])

    def _start_session(self, user_id, username, must_change_password=False, extra=None):
        token = secrets.token_urlsafe(32)
        now = time.time()
        conn = get_db()
        try:
            conn.execute(
                "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (token, user_id, now, now + SESSION_TTL_SECONDS),
            )
            conn.commit()
        finally:
            conn.close()
        jar = http.cookies.SimpleCookie()
        jar[SESSION_COOKIE] = token
        jar[SESSION_COOKIE]["path"] = "/"
        jar[SESSION_COOKIE]["httponly"] = True
        jar[SESSION_COOKIE]["samesite"] = "Lax"
        jar[SESSION_COOKIE]["max-age"] = SESSION_TTL_SECONDS
        if SECURE_COOKIES:
            jar[SESSION_COOKIE]["secure"] = True
        self._send_json(
            200,
            dict({"ok": True, "username": username, "must_change_password": must_change_password}, **(extra or {})),
            extra_headers=[("Set-Cookie", jar[SESSION_COOKIE].OutputString())],
        )

    # ------------------------------------------------------ API Google Ads ---
    # Mientras GOOGLE_ADS_* no esté configurado en el entorno (developer
    # token pendiente de aprobación de Google), estos endpoints sirven datos
    # simulados en vez de fallar — así se puede construir y probar todo el
    # flujo (selector de cuenta, rango de fechas, tabla) desde ya. La
    # respuesta siempre incluye "simulated" para que la interfaz avise.
    def _handle_google_ads_accounts(self):
        if not google_ads_client.is_configured():
            self._send_json(200, {"accounts": google_ads_client.SIMULATED_ACCOUNTS, "simulated": True})
            return
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        try:
            accounts = google_ads_client.list_client_accounts()
            # Un usuario no-admin solo ve, en el selector, las cuentas que ya
            # tiene asignadas — evita que navegue/descubra IDs de cuentas de
            # clientes a las que no tiene acceso, aunque igual no podría usarlos
            # (los demás endpoints los rechazan por separado).
            if not user["is_admin"]:
                allowed_ids = self._get_user_account_ids(user["id"])
                accounts = [a for a in accounts if a["id"] in allowed_ids]
            self._send_json(200, {"accounts": accounts, "simulated": False})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    # ---- Ritmo de consumo ---------------------------------------------
    # Qué cuentas vigila cada usuario vive en user_pacing_watchlist, aparte
    # de user_account_access (permiso de lectura/escritura) — ver el
    # comentario en init_db. El flujo de "a cuáles tengo acceso para poder
    # agregarlas" sigue siendo /api/google-ads/accounts de siempre.

    def _handle_pacing_watchlist(self):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        conn = get_db()
        try:
            rows = conn.execute(
                "SELECT customer_id, account_name FROM user_pacing_watchlist WHERE user_id = ? ORDER BY created_at",
                (user["id"],),
            ).fetchall()
            # MCCs completos agregados, con cuántas de sus cuentas siguen vigiladas.
            groups = conn.execute(
                """
                SELECT g.group_customer_id, g.group_name,
                       (SELECT COUNT(*) FROM user_pacing_mcc_group_accounts ga
                         JOIN user_pacing_watchlist w
                           ON w.user_id = ga.user_id AND w.customer_id = ga.customer_id
                        WHERE ga.user_id = g.user_id AND ga.group_customer_id = g.group_customer_id) AS watched
                FROM user_pacing_mcc_groups g
                WHERE g.user_id = ? ORDER BY g.created_at
                """,
                (user["id"],),
            ).fetchall()
            # Cuentas de cada MCC que siguen vigiladas (sirve para filtrar Campañas por MCC).
            group_accounts = {}
            for r in conn.execute(
                """
                SELECT ga.group_customer_id, ga.customer_id
                FROM user_pacing_mcc_group_accounts ga
                JOIN user_pacing_watchlist w ON w.user_id = ga.user_id AND w.customer_id = ga.customer_id
                WHERE ga.user_id = ?
                """,
                (user["id"],),
            ).fetchall():
                group_accounts.setdefault(r["group_customer_id"], []).append(r["customer_id"])
        finally:
            conn.close()
        self._send_json(200, {
            "watchlist": [{"customer_id": r["customer_id"], "account_name": r["account_name"]} for r in rows],
            "mcc_groups": [
                {
                    "group_customer_id": g["group_customer_id"], "group_name": g["group_name"], "watched": g["watched"],
                    "account_ids": group_accounts.get(g["group_customer_id"], []),
                }
                for g in groups
            ],
        })

    def _handle_pacing_watchlist_add(self, payload):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        customer_id = str(payload.get("customer_id") or "").strip()
        account_name = payload.get("account_name")
        if not customer_id.isdigit():
            self._send_json(400, {"error": "customer_id debe ser numérico."})
            return
        # Mismo criterio fail-secure que el resto de los endpoints: aunque
        # esto es de solo lectura, no dejamos vigilar una cuenta a la que no
        # se tiene acceso — pero solo aplica con la API real conectada; en
        # modo simulado (is_configured() False) ninguna otra pantalla
        # restringe las 2 cuentas de ejemplo, así que esta tampoco debería.
        if google_ads_client.is_configured() and not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        conn = get_db()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO user_pacing_watchlist (user_id, customer_id, account_name, created_at) "
                "VALUES (?, ?, ?, ?)",
                (user["id"], customer_id, account_name, time.time()),
            )
            conn.commit()
        finally:
            conn.close()
        self._send_json(200, {"ok": True})

    def _handle_pacing_watchlist_remove(self, payload):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        customer_id = str(payload.get("customer_id") or "").strip()
        if not customer_id:
            self._send_json(400, {"error": "Falta customer_id."})
            return
        conn = get_db()
        try:
            conn.execute(
                "DELETE FROM user_pacing_watchlist WHERE user_id = ? AND customer_id = ?",
                (user["id"], customer_id),
            )
            conn.commit()
        finally:
            conn.close()
        self._send_json(200, {"ok": True})

    def _handle_pacing_watchlist_clear(self):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        conn = get_db()
        try:
            conn.execute("DELETE FROM user_pacing_watchlist WHERE user_id = ?", (user["id"],))
            conn.execute("DELETE FROM user_pacing_mcc_groups WHERE user_id = ?", (user["id"],))
            conn.execute("DELETE FROM user_pacing_mcc_group_accounts WHERE user_id = ?", (user["id"],))
            conn.commit()
        finally:
            conn.close()
        self._send_json(200, {"ok": True})

    def _handle_google_ads_pacing(self, query=None):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        # month_from / month_to (AAAA-MM) para ver un mes ya cerrado, o la
        # suma de varios meses seguidos; sin ellos (o con el mes en curso en
        # ambos) es el ritmo de hoy de siempre.
        month_from = month_to = None
        q = query or {}
        # «Actualizar»: salta la caché de 30 min (el cliente igual limita a una lectura por minuto y cuenta).
        force_refresh = (q.get("refresh") or [""])[0] == "1"
        raw_from = (q.get("month_from") or [""])[0].strip()
        raw_to = (q.get("month_to") or [""])[0].strip()
        if raw_from or raw_to:
            parsed_months = []
            for raw in (raw_from, raw_to):
                m = re.match(r"^(\d{4})-(\d{2})$", raw)
                if not m or not 1 <= int(m.group(2)) <= 12:
                    self._send_json(400, {"error": "month_from y month_to deben tener formato AAAA-MM."})
                    return
                parsed_months.append((int(m.group(1)), int(m.group(2))))
            month_from, month_to = parsed_months
            today = datetime.date.today()
            if month_to > (today.year, today.month):
                self._send_json(400, {"error": "No se puede consultar un mes futuro."})
                return
            if month_from > month_to:
                self._send_json(400, {"error": "month_from no puede ser posterior a month_to."})
                return
            span = (month_to[0] - month_from[0]) * 12 + month_to[1] - month_from[1] + 1
            if span > 24:
                self._send_json(400, {"error": "El rango máximo es de 24 meses."})
                return
        conn = get_db()
        try:
            watched = conn.execute(
                "SELECT customer_id, account_name FROM user_pacing_watchlist WHERE user_id = ? ORDER BY created_at",
                (user["id"],),
            ).fetchall()
        finally:
            conn.close()

        simulated = not google_ads_client.is_configured()
        rows = []
        quota_msg = None  # si Google agotó la cuota, el resto de las cuentas ni se consulta: llevaría el mismo error
        for w in watched:
            customer_id = w["customer_id"]
            name = w["account_name"] or f"Cuenta {customer_id}"
            if quota_msg:
                rows.append({"customer_id": customer_id, "account_name": name, "error": quota_msg})
                continue
            try:
                if simulated:
                    pacing = google_ads_client.simulated_account_pacing(customer_id, month_from, month_to)
                elif not self._user_can_access_account(user, customer_id):
                    # Pudo haber perdido el acceso después de agregarla a vigilar.
                    rows.append({
                        "customer_id": customer_id, "account_name": name,
                        "error": "Ya no tienes acceso a esta cuenta.",
                    })
                    continue
                else:
                    pacing = google_ads_client.fetch_account_pacing(customer_id, month_from, month_to, force=force_refresh)
                rows.append({"customer_id": customer_id, "account_name": name, "error": None, **pacing,
                             "currency": "USD" if simulated else google_ads_client.fetch_customer_currency(customer_id)})
            except Exception as e:  # noqa: BLE001 — una cuenta con error no debe tumbar el resto del tablero
                quota_msg = google_ads_client.quota_message_for(str(e))
                if quota_msg:
                    print("[pacing-error] cuota de Google agotada: se dejan de consultar las demás cuentas vigiladas.", flush=True)
                    rows.append({"customer_id": customer_id, "account_name": name, "error": quota_msg})
                    continue
                print(f"[pacing-error] customer_id={customer_id} {' '.join(str(e).split())}", flush=True)
                rows.append({
                    "customer_id": customer_id, "account_name": name,
                    "error": "No se pudo traer el ritmo de esta cuenta.",
                })
        self._send_json(200, {"rows": rows, "simulated": simulated})

    # Campañas activas de una cuenta vigilada, con KPIs del mes en curso y
    # su presupuesto diario — para poder ajustarlo sin salir de Ritmo de
    # consumo. Lectura: cualquier usuario con acceso a la cuenta. El ajuste
    # en sí (POST más abajo) es la única escritura real de esta sección.
    def _handle_pacing_account_campaigns(self, query):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        customer_id = (query.get("customer_id") or [""])[0].strip()
        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not google_ads_client.is_configured():
            self._send_json(200, {"rows": google_ads_client.simulated_account_campaigns_budget(customer_id), "simulated": True, "currency": "USD"})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        try:
            rows = google_ads_client.fetch_account_campaigns_budget(customer_id)
            self._send_json(200, {"rows": rows, "simulated": False, "currency": google_ads_client.fetch_customer_currency(customer_id)})
        except Exception as e:  # noqa: BLE001
            self._send_google_ads_error(e)

    def _handle_pacing_account_spend_daily(self, query):
        # Gasto diario del mes en curso y ajustes de presupuesto de una cuenta, para la gráfica de la ventana de campañas. Solo lectura.
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        customer_id = (query.get("customer_id") or [""])[0].strip()
        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not google_ads_client.is_configured():
            self._send_json(200, {**google_ads_client.simulated_account_spend_daily(customer_id), "simulated": True, "currency": "USD"})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        try:
            data = google_ads_client.fetch_account_spend_daily(customer_id)
            self._send_json(200, {**data, "simulated": False, "currency": google_ads_client.fetch_customer_currency(customer_id)})
        except Exception as e:  # noqa: BLE001
            self._send_google_ads_error(e)

    def _handle_pacing_campaign_budget_adjust(self, payload):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not _write_limiter.allow(f"user:{user['id']}", *WRITE_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiadas escrituras seguidas. Espera un minuto y vuelve a intentar."})
            return
        customer_id = str(payload.get("customer_id") or "").strip()
        budget_resource_name = str(payload.get("budget_resource_name") or "").strip()
        validate_only = payload.get("validate_only", True) is not False
        try:
            new_daily_budget = float(payload.get("new_daily_budget"))
        except (TypeError, ValueError):
            self._send_json(400, {"error": "new_daily_budget debe ser un número."})
            return

        if not customer_id or not budget_resource_name:
            self._send_json(400, {"error": "Faltan customer_id o budget_resource_name."})
            return

        if not google_ads_client.is_configured():
            try:
                result = google_ads_client.simulated_update_campaign_daily_budget(new_daily_budget, validate_only)
                self._send_json(200, result)
            except ValueError as e:
                self._send_json(400, {"error": str(e)})
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            result = google_ads_client.update_campaign_daily_budget(customer_id, budget_resource_name, new_daily_budget, validate_only)
            self._send_json(200, result)
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            self._send_google_ads_error(e)

    # --- Presupuestos mensuales de cuenta (Ritmo de consumo → pestaña «Presupuestos mensuales») ---------------------------
    def _monthly_budget_rows(self, payload, user):
        """Valida las filas del cuerpo: devuelve (filas válidas por cuenta, filas con error). Una fila: customer_id, month, amount."""
        rows = payload.get("rows")
        if not isinstance(rows, list) or not rows:
            self._send_json(400, {"error": "Faltan las filas (rows)."})
            return None
        if len(rows) > BUDGET_MAX_ROWS:
            self._send_json(400, {"error": f"Máximo {BUDGET_MAX_ROWS} filas por envío."})
            return None
        simulated = not google_ads_client.is_configured()
        good, bad, seen = [], [], set()
        for raw in rows:
            raw = raw if isinstance(raw, dict) else {}
            cid = re.sub(r"[\s-]", "", str(raw.get("customer_id") or ""))
            month = str(raw.get("month") or "").strip()
            entry = {"customer_id": cid, "month": month, "amount": raw.get("amount"), "idx": raw.get("idx")}
            try:
                if not cid.isdigit():
                    raise ValueError("El ID de la cuenta no es válido.")
                google_ads_client.mb_month_bounds(month)
                entry["amount"] = google_ads_client.mb_parse_amount(raw.get("amount"))
                if (cid, month) in seen:
                    raise ValueError("Esa cuenta y ese mes aparecen más de una vez.")
                seen.add((cid, month))
                if not simulated and not self._user_can_access_account(user, cid):
                    raise ValueError("No tienes acceso a esta cuenta de Google Ads.")
            except ValueError as e:
                bad.append({**entry, "action": "blocked", "reason": str(e), "invalid": True})
                continue
            entry["expected_action"] = str(raw.get("action") or "")
            try:
                entry["expected_current_limit"] = float(raw["current_limit"]) if raw.get("current_limit") not in (None, "") else None
            except (TypeError, ValueError):
                entry["expected_current_limit"] = None
            good.append(entry)
        return good, bad

    def _handle_monthly_budgets_preview(self, payload):
        user = self._get_current_user()
        parsed = self._monthly_budget_rows(payload, user)
        if parsed is None:
            return
        good, bad = parsed
        simulated = not google_ads_client.is_configured()
        by_account = {}
        for r in good:
            by_account.setdefault(r["customer_id"], []).append(r)

        def work(cid):
            items = [(r["month"], r["amount"]) for r in by_account[cid]]
            try:
                if simulated:
                    plans = google_ads_client.simulated_preview_monthly_budgets(cid, items)
                else:
                    plans = google_ads_client.preview_monthly_budgets(cid, items)
                for plan, r in zip(plans, by_account[cid]):
                    plan["idx"] = r["idx"]
                return cid, plans, None
            except ValueError as e:
                return cid, None, str(e)
            except Exception as e:  # noqa: BLE001
                print(f"[google-ads-error] presupuestos mensuales (vista previa): {' '.join(str(e).split())[:300]}", flush=True)
                return cid, None, google_ads_client._mb_google_message(e)

        results = list(bad)
        with ThreadPoolExecutor(max_workers=6) as pool:
            for cid, plans, error in pool.map(work, list(by_account)):
                if error:
                    results.extend({**r, "action": "blocked", "reason": error, "invalid": True} for r in by_account[cid])
                else:
                    results.extend(plans)
        self._send_json(200, {"rows": results, "simulated": simulated})

    def _handle_monthly_budgets_apply(self, payload):
        user = self._get_current_user()
        parsed = self._monthly_budget_rows(payload, user)
        if parsed is None:
            return
        good, bad = parsed
        simulated = not google_ads_client.is_configured()
        results = [{**r, "status": "error", "message": r["reason"]} for r in bad]
        # Las propuestas de una cuenta van en orden de mes y de una en una (Google acepta una por petición).
        for r in sorted(good, key=lambda x: (x["customer_id"], x["month"])):
            out = {"customer_id": r["customer_id"], "month": r["month"], "amount": r["amount"], "idx": r["idx"]}
            if not _write_limiter.allow(f"user:{user['id']}:budgets", *BUDGET_WRITE_RATE_LIMIT):
                results.append({**out, "status": "error", "message": "Demasiadas escrituras seguidas: espera un minuto y vuelve a enviar esta fila."})
                continue
            try:
                if simulated:
                    plan = google_ads_client.simulated_apply_monthly_budget(
                        r["customer_id"], r["month"], r["amount"], r["expected_action"], r["expected_current_limit"])
                else:
                    plan = google_ads_client.apply_monthly_budget(
                        r["customer_id"], r["month"], r["amount"], r["expected_action"], r["expected_current_limit"])
            except ValueError as e:
                results.append({**out, "status": "error", "message": str(e)})
                continue
            except Exception as e:  # noqa: BLE001
                print(f"[google-ads-error] presupuestos mensuales (envío): {' '.join(str(e).split())[:300]}", flush=True)
                results.append({**out, "status": "error", "message": google_ads_client._mb_google_message(e)})
                continue
            try:
                store_account_budget_change(user["id"], r["customer_id"], r["month"], plan["action"], plan["current_limit"],
                                            plan["amount"], plan["currency"], plan.get("proposal"))
            except Exception as e:  # noqa: BLE001 — la propuesta ya se envió: un fallo del registro no debe ocultarlo
                print(f"[budget-log] no se pudo guardar el registro: {' '.join(str(e).split())[:200]}", flush=True)
            results.append({**out, "status": "sent", "action": plan["action"], "currency": plan["currency"],
                            "previous": plan["current_limit"], "proposal": plan.get("proposal") or ""})
        self._send_json(200, {"rows": results, "simulated": simulated})

    def _handle_monthly_budgets_log(self):
        conn = get_db()
        try:
            rows = conn.execute(
                """
                SELECT l.created_at, u.username, l.customer_id, l.month, l.action, l.old_limit, l.new_limit, l.currency
                FROM account_budget_log l LEFT JOIN users u ON u.id = l.user_id
                ORDER BY l.created_at DESC, l.id DESC LIMIT 60
                """
            ).fetchall()
        finally:
            conn.close()
        self._send_json(200, {"log": [
            {"created_at": r["created_at"], "username": r["username"] or "", "customer_id": r["customer_id"], "month": r["month"],
             "action": r["action"], "old_limit": r["old_limit"], "new_limit": r["new_limit"], "currency": r["currency"] or ""}
            for r in rows]})

    # Diagnóstico de BigQuery (solo administradores): sin parámetros prueba la
    # conexión y lista datasets; con `dataset` lista sus tablas; con `dataset`
    # y `table` devuelve el esquema. Sirve para descubrir dónde están las
    # reservas antes de construir consultas. Solo lectura.
    def _handle_bigquery_explore(self, query):
        user = self._require_admin_json()
        if not user:
            return
        if not bigquery_client.is_configured():
            self._send_json(200, {
                "configured": False,
                "error": "BigQuery no está configurado: faltan BIGQUERY_PROJECT_ID y/o BIGQUERY_REFRESH_TOKEN.",
            })
            return
        dataset = (query.get("dataset") or [""])[0].strip()
        table = (query.get("table") or [""])[0].strip()
        project = (query.get("project") or [""])[0].strip() or None
        try:
            if dataset and table:
                result = bigquery_client.get_table_schema(dataset, table, project)
            elif dataset:
                result = {"tables": bigquery_client.list_tables(dataset, project)}
            else:
                result = bigquery_client.check_connection()
            self._send_json(200, {"configured": True, **result})
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            self._send_json(502, {"error": str(e)})

    # Sub-MCCs del MCC — usado tanto por Ritmo de consumo (agregar todas sus
    # cuentas a la vez) como por el selector de cuenta de ROAS (filtrar la
    # lista a solo las cuentas de una marca, en vez de buscar entre miles).
    # Solo para administradores: ver los nombres de TODAS las agrupaciones
    # de clientes del MCC no es algo que cualquier usuario no-admin deba
    # poder explorar (mismo criterio que "Buscar en las cuentas del MCC" en
    # Administración).
    def _handle_mcc_groups(self):
        user = self._require_admin_json()
        if not user:
            return
        if not google_ads_client.is_configured():
            self._send_json(200, {"groups": google_ads_client.SIMULATED_MCC_GROUPS, "simulated": True})
            return
        try:
            groups = google_ads_client.list_mcc_groups()
            self._send_json(200, {"groups": groups, "simulated": False})
        except Exception as e:  # noqa: BLE001
            self._send_google_ads_error(e)

    def _handle_pacing_mcc_groups(self):
        """MCCs que se pueden agregar de un jalón a Ritmo de consumo: un admin ve todos
        los sub-MCCs; un usuario común solo los que tiene asignados en Administración."""
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not google_ads_client.is_configured():
            self._send_json(200, {"groups": [], "simulated": True})
            return
        if user["is_admin"]:
            try:
                groups = google_ads_client.list_mcc_groups()
            except Exception as e:  # noqa: BLE001
                self._send_google_ads_error(e)
                return
            self._send_json(200, {"groups": groups, "simulated": False})
            return
        conn = get_db()
        try:
            rows = conn.execute(
                "SELECT mcc_customer_id, mcc_name FROM user_mcc_access WHERE user_id = ? ORDER BY mcc_name",
                (user["id"],),
            ).fetchall()
        finally:
            conn.close()
        self._send_json(200, {
            "groups": [{"id": r["mcc_customer_id"], "name": r["mcc_name"] or r["mcc_customer_id"]} for r in rows],
            "simulated": False,
        })

    def _handle_mcc_group_accounts(self, query):
        user = self._require_admin_json()
        if not user:
            return
        group_customer_id = (query.get("group_customer_id") or [""])[0].strip()
        if not group_customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro group_customer_id."})
            return
        if not google_ads_client.is_configured():
            self._send_json(200, {"accounts": google_ads_client.SIMULATED_ACCOUNTS, "simulated": True})
            return
        try:
            accounts = google_ads_client.list_mcc_group_accounts(group_customer_id)
            self._send_json(200, {"accounts": accounts, "simulated": False})
        except Exception as e:  # noqa: BLE001
            self._send_google_ads_error(e)

    def _handle_pacing_watchlist_add_mcc_group(self, payload):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        group_customer_id = str(payload.get("group_customer_id") or "").strip()
        if not group_customer_id.isdigit():
            self._send_json(400, {"error": "group_customer_id debe ser numérico."})
            return
        # Un usuario común solo puede agregar los MCCs que tiene asignados (fail-secure).
        if not user["is_admin"] and group_customer_id not in self._get_user_mcc_ids(user["id"]):
            self._send_json(403, {"error": "No tienes acceso a este MCC."})
            return
        if not google_ads_client.is_configured():
            self._send_json(400, {"error": "La API de Google Ads no está configurada."})
            return
        try:
            accounts = google_ads_client.list_mcc_group_accounts(group_customer_id)
        except Exception as e:  # noqa: BLE001
            self._send_google_ads_error(e)
            return
        group_name = str(payload.get("group_name") or "").strip()[:200] or None
        conn = get_db()
        try:
            added = 0
            for acc in accounts:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO user_pacing_watchlist (user_id, customer_id, account_name, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (user["id"], acc["id"], acc["name"], time.time()),
                )
                if cur.rowcount:
                    added += 1
                conn.execute(
                    "INSERT OR IGNORE INTO user_pacing_mcc_group_accounts (user_id, group_customer_id, customer_id) "
                    "VALUES (?, ?, ?)",
                    (user["id"], group_customer_id, acc["id"]),
                )
            # Si el MCC ya estaba en la lista solo se actualiza el nombre.
            conn.execute(
                "INSERT INTO user_pacing_mcc_groups (user_id, group_customer_id, group_name, created_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(user_id, group_customer_id) DO UPDATE SET group_name = COALESCE(excluded.group_name, group_name)",
                (user["id"], group_customer_id, group_name, time.time()),
            )
            conn.commit()
        finally:
            conn.close()
        self._send_json(200, {"ok": True, "found": len(accounts), "added": added})

    def _handle_pacing_watchlist_remove_mcc_group(self, payload):
        """Quita un MCC de la lista y deja de vigilar sus cuentas, salvo las que
        otro MCC de la lista también trae. No toca nada en Google Ads."""
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        group_customer_id = str(payload.get("group_customer_id") or "").strip()
        if not group_customer_id.isdigit():
            self._send_json(400, {"error": "group_customer_id debe ser numérico."})
            return
        conn = get_db()
        try:
            # Qué cuentas se van (las del MCC que ningún otro MCC de la lista trae y que
            # siguen vigiladas): se devuelven para que la pantalla las quite sin recargar todo.
            removed_ids = [
                r["customer_id"] for r in conn.execute(
                    """
                    SELECT w.customer_id FROM user_pacing_watchlist w
                    WHERE w.user_id = ?
                      AND w.customer_id IN (
                          SELECT customer_id FROM user_pacing_mcc_group_accounts
                          WHERE user_id = ? AND group_customer_id = ?
                      )
                      AND w.customer_id NOT IN (
                          SELECT customer_id FROM user_pacing_mcc_group_accounts
                          WHERE user_id = ? AND group_customer_id <> ?
                      )
                    """,
                    (user["id"], user["id"], group_customer_id, user["id"], group_customer_id),
                ).fetchall()
            ]
            for cid in removed_ids:
                conn.execute(
                    "DELETE FROM user_pacing_watchlist WHERE user_id = ? AND customer_id = ?",
                    (user["id"], cid),
                )
            removed = len(removed_ids)
            conn.execute(
                "DELETE FROM user_pacing_mcc_group_accounts WHERE user_id = ? AND group_customer_id = ?",
                (user["id"], group_customer_id),
            )
            conn.execute(
                "DELETE FROM user_pacing_mcc_groups WHERE user_id = ? AND group_customer_id = ?",
                (user["id"], group_customer_id),
            )
            conn.commit()
        finally:
            conn.close()
        self._send_json(200, {"ok": True, "removed": removed, "removed_ids": removed_ids})

    def _handle_google_ads_campaigns(self, query):
        customer_id = (query.get("customer_id") or [""])[0].strip()
        date_from = (query.get("date_from") or [""])[0].strip()
        date_to = (query.get("date_to") or [""])[0].strip()
        only_active = (query.get("only_active") or [""])[0].strip() == "1"
        date_pattern = re.compile(r"^\d{4}-\d{2}-\d{2}$")

        if not google_ads_client.is_configured():
            self._send_json(200, {"rows": google_ads_client.simulated_campaign_rows(only_active), "simulated": True, "currency": "USD"})
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not date_pattern.match(date_from) or not date_pattern.match(date_to):
            self._send_json(400, {"error": "date_from y date_to deben tener formato AAAA-MM-DD."})
            return

        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            rows = google_ads_client.fetch_campaign_rows(customer_id, date_from, date_to, only_active)
            # La moneda se manda para que la comparación de varias cuentas no mezcle euros con pesos.
            self._send_json(200, {"rows": rows, "simulated": False, "currency": google_ads_client.fetch_customer_currency(customer_id)})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_google_ads_search_terms(self, query):
        customer_id = (query.get("customer_id") or [""])[0].strip()
        date_from = (query.get("date_from") or [""])[0].strip()
        date_to = (query.get("date_to") or [""])[0].strip()
        date_pattern = re.compile(r"^\d{4}-\d{2}-\d{2}$")

        # pmax_terms=1 (pestaña "Con IA"): términos reales de Performance Max con costo, en vez de categorías.
        pmax_terms = (query.get("pmax_terms") or [""])[0].strip() == "1"

        if not google_ads_client.is_configured():
            pmax_rows = google_ads_client.simulated_pmax_search_terms() if pmax_terms else google_ads_client.simulated_pmax_search_term_insights()
            rows = google_ads_client.simulated_search_terms() + pmax_rows
            self._send_json(200, {"rows": rows, "simulated": True, "currency": "USD"})
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not date_pattern.match(date_from) or not date_pattern.match(date_to):
            self._send_json(400, {"error": "date_from y date_to deben tener formato AAAA-MM-DD."})
            return

        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            rows = google_ads_client.fetch_search_terms(customer_id, date_from, date_to)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)
            return

        # Categorías de Performance Max — recurso distinto (ver
        # fetch_pmax_search_term_insights), no cuentas sin campañas PMax lo
        # necesitan; si falla, no debe tumbar el reporte de términos Search
        # que sí funcionó.
        pmax_fallback = False
        if pmax_terms:
            try:
                rows = rows + google_ads_client.fetch_pmax_search_terms(customer_id, date_from, date_to)
            except Exception as e:  # noqa: BLE001 — si falla la vista de términos, se cae a las categorías de siempre
                print(f"[pmax-terms] {' '.join(str(e).split())[:200]}", flush=True)
                pmax_fallback = True
        if not pmax_terms or pmax_fallback:
            try:
                rows = rows + google_ads_client.fetch_pmax_search_term_insights(customer_id, date_from, date_to)
            except Exception:
                pass

        self._send_json(200, {"rows": rows, "simulated": False, "pmax_fallback": pmax_fallback, "currency": google_ads_client.fetch_customer_currency(customer_id)})

    def _handle_google_ads_campaigns_overview(self, query):
        # Sección Campañas: todas las campañas de una cuenta (activas y pausadas) con sus KPIs del rango.
        customer_id = (query.get("customer_id") or [""])[0].strip()
        date_from = (query.get("date_from") or [""])[0].strip()
        date_to = (query.get("date_to") or [""])[0].strip()
        date_pattern = re.compile(r"^\d{4}-\d{2}-\d{2}$")

        if not google_ads_client.is_configured():
            self._send_json(200, {"campaigns": google_ads_client.simulated_campaigns_overview(), "simulated": True, "currency": "USD"})
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not date_pattern.match(date_from) or not date_pattern.match(date_to):
            self._send_json(400, {"error": "date_from y date_to deben tener formato AAAA-MM-DD."})
            return

        user = self._get_current_user()
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            campaigns = google_ads_client.fetch_campaigns_overview(customer_id, date_from, date_to)
            self._send_json(200, {"campaigns": campaigns, "simulated": False, "currency": google_ads_client.fetch_customer_currency(customer_id)})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_google_ads_campaigns_windows(self, query):
        # Campañas > Dónde invertir: las ventanas de 7, 14 y 30 días de todas las campañas de una cuenta (solo lectura).
        customer_id = (query.get("customer_id") or [""])[0].strip()
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not _invest_limiter.allow(f"user:{user['id']}", *INVEST_RATE_LIMIT):
            self._send_json(429, {"error": f"Alcanzaste el límite de {INVEST_RATE_LIMIT[0]} cuentas por hora en «Dónde invertir»."})
            return
        if not google_ads_client.is_configured():
            self._send_json(200, {**google_ads_client.simulated_campaign_windows(customer_id or "0"), "pacing": google_ads_client.simulated_account_pacing(customer_id or "0"), "simulated": True})
            return
        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        try:
            data = google_ads_client.fetch_campaign_windows(customer_id)
            # El ritmo del mes es un dato de apoyo: si falla, la vista sigue funcionando sin él.
            try:
                pacing = google_ads_client.fetch_account_pacing_light(customer_id)
            except Exception as e:  # noqa: BLE001
                print(f"[invest-pacing] customer_id={customer_id} {' '.join(str(e).split())[:200]}", flush=True)
                pacing = None
            self._send_json(200, {**data, "pacing": pacing, "simulated": False})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_google_ads_campaign_daily(self, query):
        # Detalle de una campaña en Campañas: la serie día a día para sus gráficas.
        customer_id = (query.get("customer_id") or [""])[0].strip()
        campaign_id = (query.get("campaign_id") or [""])[0].strip()
        date_from = (query.get("date_from") or [""])[0].strip()
        date_to = (query.get("date_to") or [""])[0].strip()
        date_pattern = re.compile(r"^\d{4}-\d{2}-\d{2}$")

        if not campaign_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido campaign_id."})
            return
        if not date_pattern.match(date_from) or not date_pattern.match(date_to):
            self._send_json(400, {"error": "date_from y date_to deben tener formato AAAA-MM-DD."})
            return
        try:
            span = (datetime.date.fromisoformat(date_to) - datetime.date.fromisoformat(date_from)).days
        except ValueError:
            self._send_json(400, {"error": "Fechas inválidas."})
            return
        if span < 0 or span > 366:
            self._send_json(400, {"error": "El rango debe ir de 1 a 366 días."})
            return

        if not google_ads_client.is_configured():
            self._send_json(200, {"days": google_ads_client.simulated_campaign_daily(campaign_id, date_from, date_to), "simulated": True, "currency": "USD"})
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        user = self._get_current_user()
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            days = google_ads_client.fetch_campaign_daily(customer_id, campaign_id, date_from, date_to)
            self._send_json(200, {"days": days, "simulated": False, "currency": google_ads_client.fetch_customer_currency(customer_id)})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_google_ads_campaign_breakdown(self, query):
        # Detalle de una campaña en Campañas: sus grupos activos y a dónde se dirige, con KPIs del rango.
        customer_id = (query.get("customer_id") or [""])[0].strip()
        campaign_id = (query.get("campaign_id") or [""])[0].strip()
        channel_type = (query.get("channel_type") or [""])[0].strip()
        date_from = (query.get("date_from") or [""])[0].strip()
        date_to = (query.get("date_to") or [""])[0].strip()
        date_pattern = re.compile(r"^\d{4}-\d{2}-\d{2}$")

        if not campaign_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido campaign_id."})
            return
        if not date_pattern.match(date_from) or not date_pattern.match(date_to):
            self._send_json(400, {"error": "date_from y date_to deben tener formato AAAA-MM-DD."})
            return

        if not google_ads_client.is_configured():
            data = google_ads_client.simulated_campaign_breakdown(campaign_id) or {"groups": {"kind": "ad_group", "groups": []}, "targeting": {"locations": [], "radii": [], "languages": [], "geo_target_type": None}}
            self._send_json(200, {**data, **google_ads_client.simulated_breakdown_previous(campaign_id), "errors": {}, "simulated": True, "currency": "USD"})
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        user = self._get_current_user()
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        out = {"groups": None, "targeting": None, "errors": {}, "simulated": False,
               "currency": google_ads_client.fetch_customer_currency(customer_id)}
        # Periodo anterior (opcional) para mostrar la variación de cada grupo y de cada ubicación.
        prev_from = (query.get("prev_from") or [""])[0].strip()
        prev_to = (query.get("prev_to") or [""])[0].strip()
        if date_pattern.match(prev_from) and date_pattern.match(prev_to):
            try:
                prev = google_ads_client.fetch_campaign_groups(customer_id, campaign_id, channel_type, prev_from, prev_to)
                out["prev_groups"] = {g["id"]: g for g in prev["groups"]}
            except Exception:  # noqa: BLE001 — sin comparación las tablas se ven igual
                out["prev_groups"] = {}
            try:
                out["prev_locations"] = google_ads_client.fetch_campaign_location_metrics(customer_id, campaign_id, prev_from, prev_to)
            except Exception:  # noqa: BLE001
                out["prev_locations"] = {}
        failures = []
        try:
            out["groups"] = google_ads_client.fetch_campaign_groups(customer_id, campaign_id, channel_type, date_from, date_to)
        except Exception as e:  # noqa: BLE001
            failures.append(("groups", e))
        try:
            out["targeting"] = google_ads_client.fetch_campaign_targeting(customer_id, campaign_id, date_from, date_to)
        except Exception as e:  # noqa: BLE001
            failures.append(("targeting", e))
        if len(failures) == 2:
            # Si fallaron las dos, es un problema general de la API: se responde igual que el resto de reportes.
            self._send_google_ads_error(failures[0][1])
            return
        for name, exc in failures:
            out["errors"][name] = " ".join(str(exc).split())[:300]
        self._send_json(200, out)

    def _handle_google_ads_campaign_insight(self, query):
        # Pestañas del detalle de una campaña (resumen y comparación, segmentos, palabras clave, posición).
        customer_id = (query.get("customer_id") or [""])[0].strip()
        campaign_id = (query.get("campaign_id") or [""])[0].strip()
        view = (query.get("view") or [""])[0].strip()
        date_from = (query.get("date_from") or [""])[0].strip()
        date_to = (query.get("date_to") or [""])[0].strip()
        prev_from = (query.get("prev_from") or [""])[0].strip()
        prev_to = (query.get("prev_to") or [""])[0].strip()
        date_pattern = re.compile(r"^\d{4}-\d{2}-\d{2}$")

        if view not in ("context", "segments", "keywords", "position", "keyword_daily", "channels"):
            self._send_json(400, {"error": "Vista desconocida."})
            return
        if not campaign_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido campaign_id."})
            return
        if not date_pattern.match(date_from) or not date_pattern.match(date_to):
            self._send_json(400, {"error": "date_from y date_to deben tener formato AAAA-MM-DD."})
            return
        has_prev = bool(date_pattern.match(prev_from) and date_pattern.match(prev_to))
        if view == "keyword_daily":
            try:
                span = (datetime.date.fromisoformat(date_to) - datetime.date.fromisoformat(date_from)).days
            except ValueError:
                span = -1
            if span < 0 or span > 62:
                self._send_json(400, {"error": "El rango de la evolución de palabras clave debe ser de 1 a 63 días."})
                return

        if not google_ads_client.is_configured():
            if view == "keyword_daily":
                data = google_ads_client.simulated_campaign_keyword_daily(campaign_id, date_from, date_to)
            else:
                data = google_ads_client.simulated_campaign_insight(view, campaign_id)
            self._send_json(200, {"data": data, "simulated": True, "currency": "USD"})
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        user = self._get_current_user()
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            if view == "context":
                data = google_ads_client.fetch_campaign_context(customer_id, campaign_id, date_from, date_to, prev_from if has_prev else None, prev_to if has_prev else None)
            elif view == "segments":
                data = google_ads_client.fetch_campaign_segments(customer_id, campaign_id, date_from, date_to)
            elif view == "keywords":
                data = google_ads_client.fetch_campaign_keywords(customer_id, campaign_id, date_from, date_to)
            elif view == "channels":
                data = google_ads_client.fetch_campaign_channels(customer_id, campaign_id, date_from, date_to, prev_from if has_prev else None, prev_to if has_prev else None)
            elif view == "keyword_daily":
                data = google_ads_client.fetch_campaign_keyword_daily(customer_id, campaign_id, date_from, date_to)
            else:
                data = google_ads_client.fetch_campaign_position(customer_id, campaign_id, date_from, date_to, prev_from if has_prev else None, prev_to if has_prev else None)
            self._send_json(200, {"data": data, "simulated": False, "currency": google_ads_client.fetch_customer_currency(customer_id)})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_google_ads_account_changes(self, query):
        # Historial de cambios de una cuenta (change_event, últimos 30 días como máximo). Solo lectura.
        customer_id = (query.get("customer_id") or [""])[0].strip()
        days_raw = (query.get("days") or ["30"])[0].strip()
        if not days_raw.isdigit() or not 1 <= int(days_raw) <= 30:
            self._send_json(400, {"error": "days debe ser un número entre 1 y 30 (Google solo guarda 30 días de cambios)."})
            return
        days = int(days_raw)

        if not google_ads_client.is_configured():
            self._send_json(200, {**google_ads_client.simulated_account_changes(days), "simulated": True, "currency": "USD"})
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        user = self._get_current_user()
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        try:
            data = google_ads_client.fetch_account_changes(customer_id, days)
            self._send_json(200, {**data, "simulated": False, "currency": google_ads_client.fetch_customer_currency(customer_id)})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_google_ads_conversion_labels(self, query):
        # Acciones de conversión de una cuenta con su ID de conversión (AW-) y su etiqueta (label). Solo lectura.
        customer_id = (query.get("customer_id") or [""])[0].strip()

        if not google_ads_client.is_configured():
            self._send_json(200, {**google_ads_client.simulated_conversion_labels(), "simulated": True})
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        user = self._get_current_user()
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        try:
            data = google_ads_client.fetch_conversion_labels(customer_id)
            self._send_json(200, {**data, "simulated": False})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_google_ads_audiences(self, query):
        # Sección Audiencias (solo lectura): listas, dónde se usa cada audiencia y su rendimiento en el rango.
        customer_id = (query.get("customer_id") or [""])[0].strip()
        date_from = (query.get("date_from") or [""])[0].strip()
        date_to = (query.get("date_to") or [""])[0].strip()
        date_pattern = re.compile(r"^\d{4}-\d{2}-\d{2}$")

        if not google_ads_client.is_configured():
            self._send_json(200, {**google_ads_client.simulated_account_audiences(date_from, date_to), "simulated": True, "currency": "USD"})
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not date_pattern.match(date_from) or not date_pattern.match(date_to):
            self._send_json(400, {"error": "date_from y date_to deben tener formato AAAA-MM-DD."})
            return
        user = self._get_current_user()
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        try:
            data = google_ads_client.fetch_account_audiences(customer_id, date_from, date_to)
            self._send_json(200, {**data, "simulated": False, "currency": google_ads_client.fetch_customer_currency(customer_id)})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_google_ads_campaign_budget(self, payload):
        # Sube o baja el presupuesto diario de UNA campaña desde Campañas > Dónde invertir. Escribe de verdad en Google Ads cuando
        # validate_only es false. El servidor relee el presupuesto actual, rechaza los compartidos y limita el cambio a ±30 %.
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not _write_limiter.allow(f"user:{user['id']}", *WRITE_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiadas escrituras seguidas. Espera un minuto y vuelve a intentar."})
            return
        customer_id = str(payload.get("customer_id") or "").strip()
        campaign_id = str(payload.get("campaign_id") or "").strip()
        validate_only = payload.get("validate_only", True) is not False
        try:
            new_budget = float(payload.get("new_daily_budget"))
        except (TypeError, ValueError):
            self._send_json(400, {"error": "new_daily_budget debe ser un número."})
            return
        expected = payload.get("expected_current_budget")
        try:
            expected = float(expected) if expected is not None else None
        except (TypeError, ValueError):
            expected = None
        if not campaign_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido campaign_id."})
            return

        if not google_ads_client.is_configured():
            try:
                self._send_json(200, google_ads_client.simulated_adjust_campaign_budget(campaign_id, new_budget, validate_only, expected))
            except ValueError as e:
                self._send_json(400, {"error": str(e)})
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            result = google_ads_client.adjust_campaign_budget(customer_id, campaign_id, new_budget, validate_only, expected)
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
            return
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)
            return
        if not validate_only:
            try:
                store_campaign_budget_change(user["id"], customer_id, campaign_id, result.get("campaign_name"), result.get("old_daily_budget"), new_budget)
            except Exception as e:  # noqa: BLE001 — el cambio ya quedó en Google Ads; un fallo del registro no debe ocultarlo
                print(f"[campaign-budget-log] {e}", flush=True)
        self._send_json(200, result)

    def _handle_google_ads_campaign_status(self, payload):
        # Pausa o activa una campaña. Escribe de verdad en Google Ads cuando validate_only es false.
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not _write_limiter.allow(f"user:{user['id']}", *WRITE_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiadas escrituras seguidas. Espera un minuto y vuelve a intentar."})
            return
        customer_id = str(payload.get("customer_id") or "").strip()
        campaign_id = str(payload.get("campaign_id") or "").strip()
        status = str(payload.get("status") or "").strip()
        old_status = str(payload.get("old_status") or "").strip()[:20]
        campaign_name = str(payload.get("campaign_name") or "")
        validate_only = payload.get("validate_only", True) is not False

        if status not in google_ads_client.CAMPAIGN_STATUS_VALUES:
            self._send_json(400, {"error": "El estado debe ser ENABLED o PAUSED."})
            return
        if not campaign_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido campaign_id."})
            return

        if not google_ads_client.is_configured():
            self._send_json(200, google_ads_client.simulated_update_campaign_status(campaign_id, status, validate_only))
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            result = google_ads_client.update_campaign_status(customer_id, campaign_id, status, validate_only)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)
            return
        if not validate_only:
            try:
                store_campaign_status_change(user["id"], customer_id, campaign_id, campaign_name, old_status, status)
            except Exception as e:  # noqa: BLE001 — el cambio ya quedó en Google Ads; un fallo del registro no debe ocultarlo
                print(f"[campaign-status-log] {e}", flush=True)
        self._send_json(200, result)

    def _handle_google_ads_ad_targets(self, query):
        # Campañas Search y grupos de anuncios activos de una cuenta, y la URL que ya usan sus anuncios (para crear anuncios nuevos).
        user = self._get_current_user()
        customer_id = (query.get("customer_id") or [""])[0].strip()
        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not google_ads_client.is_configured():
            self._send_json(200, {**google_ads_client.simulated_ad_targets(customer_id), "simulated": True})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        try:
            data = google_ads_client.fetch_ad_targets(customer_id)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)
            return
        self._send_json(200, {**data, "simulated": False})

    def _handle_google_ads_ads_create(self, payload):
        # Crea (o valida sin crear) el mismo anuncio de búsqueda adaptable, PAUSADO, en varias cuentas de un MCC.
        user = self._get_current_user()
        validate_only = payload.get("validate_only", True) is not False
        mcc_id = str(payload.get("mcc_id") or "").strip()
        raw_items = payload.get("items")
        if not mcc_id.isdigit():
            self._send_json(400, {"error": "Elige primero el MCC."})
            return
        if not isinstance(raw_items, list) or not raw_items:
            self._send_json(400, {"error": "Elige al menos una cuenta."})
            return
        if len(raw_items) > AD_CREATE_MAX_ACCOUNTS:
            self._send_json(400, {"error": f"Máximo {AD_CREATE_MAX_ACCOUNTS} cuentas por vez."})
            return
        try:
            heads, descs, path1, path2, head_pins, desc_pins = google_ads_client.clean_rsa_texts_with_pins(
                payload.get("headlines"), payload.get("descriptions"), payload.get("path1"), payload.get("path2"),
                payload.get("headline_pins"), payload.get("description_pins"))
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
            return
        items, seen = [], set()
        for it in raw_items:
            it = it if isinstance(it, dict) else {}
            cid = str(it.get("customer_id") or "").strip()
            gid = str(it.get("ad_group_id") or "").strip()
            if not cid.isdigit() or not gid.isdigit():
                self._send_json(400, {"error": "Cada cuenta necesita su campaña y su grupo de anuncios."})
                return
            if cid in seen:
                self._send_json(400, {"error": "Una cuenta no puede repetirse en la misma tanda."})
                return
            seen.add(cid)
            items.append({"customer_id": cid, "ad_group_id": gid, "final_url": str(it.get("final_url") or "").strip(),
                          "url_confirmed": it.get("url_confirmed") is True})
        simulated = not google_ads_client.is_configured()
        members = None
        if not simulated:
            members = get_mcc_member_ids(mcc_id)
            if members is None:
                self._send_json(502, {"error": "No se pudo leer las cuentas de ese MCC. Intenta de nuevo."})
                return
        results = [None] * len(items)
        to_run = []
        for i, it in enumerate(items):
            cid = it["customer_id"]
            if members is not None and cid not in members:
                results[i] = {"customer_id": cid, "ok": False, "error": "Esta cuenta no pertenece al MCC elegido."}
            elif not simulated and not self._user_can_access_account(user, cid):
                results[i] = {"customer_id": cid, "ok": False, "error": "No tienes acceso a esta cuenta de Google Ads."}
            elif not validate_only and not _write_limiter.allow(f"user:{user['id']}:ads", *AD_WRITE_RATE_LIMIT):
                results[i] = {"customer_id": cid, "ok": False, "error": "Demasiadas escrituras seguidas: espera un minuto y vuelve a intentar con esta cuenta."}
            else:
                to_run.append(i)
        fn = google_ads_client.simulated_create_responsive_search_ad if simulated else google_ads_client.create_responsive_search_ad

        def run(i):
            it = items[i]
            try:
                r = fn(it["customer_id"], it["ad_group_id"], heads, descs, path1, path2, it["final_url"],
                       url_confirmed=it["url_confirmed"], validate_only=validate_only, head_pins=head_pins, desc_pins=desc_pins)
                return i, {"customer_id": it["customer_id"], "ok": True, "campaign_name": r.get("campaign_name"),
                           "ad_group_name": r.get("ad_group_name"), "ad_id": r.get("ad_id"), "url_known": r.get("url_known"), "_r": r}
            except Exception as e:  # noqa: BLE001 — un fallo en una cuenta no debe frenar a las demás
                if not isinstance(e, ValueError):
                    print(f"[google-ads-error] ads-create {' '.join(str(e).split())[:300]}", flush=True)
                return i, {"customer_id": it["customer_id"], "ok": False, "error": google_ads_client.google_error_text(e)}

        if to_run:
            with ThreadPoolExecutor(max_workers=4) as pool:
                for i, res in pool.map(run, to_run):
                    results[i] = res
        out = []
        for i, res in enumerate(results):
            r = res.pop("_r", None)
            if r and not validate_only:
                try:
                    store_ad_creation(user["id"], items[i]["customer_id"], r, items[i]["ad_group_id"], items[i]["final_url"], heads, descs, head_pins, desc_pins)
                except Exception as e:  # noqa: BLE001 — el anuncio ya quedó en Google Ads; un fallo del registro no debe ocultarlo
                    print(f"[ad-creation-log] {e}", flush=True)
            out.append(res)
        self._send_json(200, {"validate_only": validate_only, "simulated": simulated, "results": out,
                              "ok_count": sum(1 for r in out if r.get("ok")), "error_count": sum(1 for r in out if not r.get("ok"))})

    def _handle_google_ads_ad_groups_bulk(self, query):
        # Todos los grupos activos de campañas Search activas de una cuenta, con URL de referencia, RSA activos y etiqueta previa.
        user = self._get_current_user()
        customer_id = (query.get("customer_id") or [""])[0].strip()
        label = (query.get("label") or [""])[0]
        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        try:
            label = google_ads_client.clean_ad_label(label) if label.strip() else ""
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
            return
        if not google_ads_client.is_configured():
            self._send_json(200, {**google_ads_client.simulated_bulk_ad_groups(customer_id, label), "simulated": True})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        try:
            data = google_ads_client.fetch_bulk_ad_groups(customer_id, label)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)
            return
        self._send_json(200, {**data, "simulated": False})

    def _handle_google_ads_ads_create_bulk(self, payload):
        # Crea (o valida sin crear) anuncios PAUSADOS por plantilla: cada cuenta trae sus grupos y, por grupo, sus textos y su URL.
        user = self._get_current_user()
        validate_only = payload.get("validate_only", True) is not False
        mcc_id = str(payload.get("mcc_id") or "").strip()
        raw_accounts = payload.get("accounts")
        if not mcc_id.isdigit():
            self._send_json(400, {"error": "Elige primero el MCC."})
            return
        try:
            label = google_ads_client.clean_ad_label(payload.get("label"))
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
            return
        if not isinstance(raw_accounts, list) or not raw_accounts:
            self._send_json(400, {"error": "Elige al menos una cuenta."})
            return
        if len(raw_accounts) > AD_CREATE_MAX_ACCOUNTS:
            self._send_json(400, {"error": f"Máximo {AD_CREATE_MAX_ACCOUNTS} cuentas por vez."})
            return
        accounts, seen_acc, total = [], set(), 0
        for acc in raw_accounts:
            acc = acc if isinstance(acc, dict) else {}
            cid = str(acc.get("customer_id") or "").strip()
            raw_ads = acc.get("ads")
            if not cid.isdigit() or not isinstance(raw_ads, list) or not raw_ads:
                self._send_json(400, {"error": "Cada cuenta necesita al menos un grupo de anuncios."})
                return
            if cid in seen_acc:
                self._send_json(400, {"error": "Una cuenta no puede repetirse en la misma tanda."})
                return
            seen_acc.add(cid)
            if len(raw_ads) > AD_BULK_MAX_PER_ACCOUNT:
                self._send_json(400, {"error": f"Máximo {AD_BULK_MAX_PER_ACCOUNT} anuncios por cuenta en cada tanda."})
                return
            total += len(raw_ads)
            if total > AD_BULK_MAX_TOTAL:
                self._send_json(400, {"error": f"Máximo {AD_BULK_MAX_TOTAL} anuncios por tanda."})
                return
            ads = []
            for a in raw_ads:
                a = a if isinstance(a, dict) else {}
                gid = str(a.get("ad_group_id") or "").strip()
                if not gid.isdigit():
                    self._send_json(400, {"error": "Cada anuncio necesita su grupo de anuncios."})
                    return
                try:
                    heads, descs, path1, path2, hpins, dpins = google_ads_client.clean_rsa_texts_with_pins(
                        a.get("headlines"), a.get("descriptions"), payload.get("path1"), payload.get("path2"),
                        a.get("headline_pins"), a.get("description_pins"))
                except ValueError as e:
                    self._send_json(400, {"error": str(e)})
                    return
                ads.append({"ad_group_id": gid, "final_url": str(a.get("final_url") or "").strip(), "headlines": heads, "descriptions": descs,
                            "head_pins": hpins, "desc_pins": dpins, "custom_url": a.get("custom_url") is True,
                            "path1": path1, "path2": path2})
            accounts.append({"customer_id": cid, "ads": ads})
        simulated = not google_ads_client.is_configured()
        members = None
        if not simulated:
            members = get_mcc_member_ids(mcc_id)
            if members is None:
                self._send_json(502, {"error": "No se pudo leer las cuentas de ese MCC. Intenta de nuevo."})
                return
        results = [None] * len(accounts)
        to_run = []
        for i, acc in enumerate(accounts):
            cid = acc["customer_id"]
            if members is not None and cid not in members:
                results[i] = {"customer_id": cid, "ok": False, "error": "Esta cuenta no pertenece al MCC elegido."}
            elif not simulated and not self._user_can_access_account(user, cid):
                results[i] = {"customer_id": cid, "ok": False, "error": "No tienes acceso a esta cuenta de Google Ads."}
            elif not validate_only and not _write_limiter.allow(f"user:{user['id']}:ads", *AD_WRITE_RATE_LIMIT):
                results[i] = {"customer_id": cid, "ok": False, "error": "Demasiadas escrituras seguidas: espera un minuto y vuelve a intentar con esta cuenta."}
            else:
                to_run.append(i)
        fn = google_ads_client.simulated_create_bulk_responsive_search_ads if simulated else google_ads_client.create_bulk_responsive_search_ads

        def run(i):
            acc = accounts[i]
            try:
                return i, {"customer_id": acc["customer_id"], "ok": True, "items": fn(acc["customer_id"], acc["ads"], label, validate_only=validate_only)}
            except Exception as e:  # noqa: BLE001 — un fallo en una cuenta no debe frenar a las demás
                if not isinstance(e, ValueError):
                    print(f"[google-ads-error] ads-create-bulk {' '.join(str(e).split())[:300]}", flush=True)
                return i, {"customer_id": acc["customer_id"], "ok": False, "error": google_ads_client.google_error_text(e)}

        if to_run:
            with ThreadPoolExecutor(max_workers=4) as pool:
                for i, res in pool.map(run, to_run):
                    results[i] = res
        ok_count = error_count = 0
        for i, res in enumerate(results):
            if not res.get("ok"):
                error_count += len(accounts[i]["ads"])
                continue
            items = res["items"]
            ok_count += sum(1 for x in items if x.get("ok"))
            error_count += sum(1 for x in items if not x.get("ok"))
            if not validate_only:
                logged = [{"result": it, "ad_group_id": accounts[i]["ads"][j]["ad_group_id"], "final_url": accounts[i]["ads"][j]["final_url"],
                           "headlines": accounts[i]["ads"][j]["headlines"], "descriptions": accounts[i]["ads"][j]["descriptions"],
                           "head_pins": accounts[i]["ads"][j]["head_pins"], "desc_pins": accounts[i]["ads"][j]["desc_pins"]}
                          for j, it in enumerate(items) if it.get("ok")]
                if logged:
                    try:
                        store_ad_creation_bulk(user["id"], accounts[i]["customer_id"], logged, label)
                    except Exception as e:  # noqa: BLE001 — los anuncios ya quedaron en Google Ads; un fallo del registro no debe ocultarlos
                        print(f"[ad-creation-log] {e}", flush=True)
        self._send_json(200, {"validate_only": validate_only, "simulated": simulated, "label": label, "results": results,
                              "ok_count": ok_count, "error_count": error_count})

    def _handle_google_ads_label_ads(self, query):
        # Anuncios adaptables de una cuenta que llevan la etiqueta, con su estado y el de su grupo y campaña.
        user = self._get_current_user()
        customer_id = (query.get("customer_id") or [""])[0].strip()
        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        try:
            label = google_ads_client.clean_ad_label((query.get("label") or [""])[0])
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
            return
        if not google_ads_client.is_configured():
            self._send_json(200, {**google_ads_client.simulated_label_ads(customer_id, label), "simulated": True})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        try:
            data = google_ads_client.fetch_label_ads(customer_id, label)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)
            return
        self._send_json(200, {**data, "simulated": False})

    def _handle_google_ads_pmax_campaigns(self, query):
        # Campañas Performance Max activas de una cuenta, con la URL de sus grupos de recursos y los nombres que ya usan.
        user = self._get_current_user()
        customer_id = (query.get("customer_id") or [""])[0].strip()
        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not google_ads_client.is_configured():
            self._send_json(200, {**google_ads_client.simulated_pmax_campaigns(customer_id), "simulated": True})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        try:
            data = google_ads_client.fetch_pmax_campaigns(customer_id)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)
            return
        self._send_json(200, {**data, "simulated": False})

    def _handle_google_ads_pmax_signal_source(self, query):
        # El grupo de recursos con más conversiones de la cuenta (30 días) y las señales que se le copiarían a un grupo nuevo. Solo lectura.
        user = self._get_current_user()
        customer_id = (query.get("customer_id") or [""])[0].strip()
        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not google_ads_client.is_configured():
            self._send_json(200, {**google_ads_client.simulated_pmax_signal_source(customer_id), "simulated": True})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        try:
            data = google_ads_client.fetch_pmax_signal_source(customer_id)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)
            return
        self._send_json(200, {**data, "simulated": False})

    def _handle_google_ads_pmax_video_source(self, query):
        # De qué grupo se copiarían los videos a un grupo nuevo de cada campaña PMax indicada (primero la misma campaña y, si no hay, la cuenta). Solo lectura.
        user = self._get_current_user()
        customer_id = (query.get("customer_id") or [""])[0].strip()
        camp_ids = [c.strip() for c in ((query.get("campaign_ids") or [""])[0]).split(",") if c.strip()]
        if not customer_id.isdigit() or not camp_ids or not all(c.isdigit() for c in camp_ids) or len(camp_ids) > 200:
            self._send_json(400, {"error": "Faltan o son inválidos los parámetros customer_id y campaign_ids."})
            return
        simulated = not google_ads_client.is_configured()
        if not simulated and not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        try:
            groups = (google_ads_client.simulated_pmax_video_data if simulated else google_ads_client.fetch_pmax_video_data)(customer_id)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)
            return
        self._send_json(200, {"campaigns": google_ads_client.pmax_video_sources_public(groups, camp_ids), "simulated": simulated})

    def _handle_google_ads_pmax_asset_groups(self, query):
        # Grupos de recursos de las campañas PMax activas de una cuenta, con su estado y si los creó la plataforma.
        user = self._get_current_user()
        customer_id = (query.get("customer_id") or [""])[0].strip()
        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        simulated = not google_ads_client.is_configured()
        if not simulated and not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        try:
            data = google_ads_client.simulated_pmax_asset_groups(customer_id) if simulated else google_ads_client.fetch_pmax_asset_groups(customer_id)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)
            return
        conn = get_db()
        try:
            made = {r["asset_group_id"] for r in conn.execute("SELECT asset_group_id FROM pmax_creation_log WHERE customer_id = ? AND asset_group_id != ''", (customer_id,)).fetchall()}
        finally:
            conn.close()
        for g in data["groups"]:
            g["by_platform"] = g["asset_group_id"] in made
        self._send_json(200, {**data, "simulated": simulated})

    def _handle_google_ads_pmax_asset_groups_status(self, payload):
        # Activa o pausa (o solo valida) grupos de recursos de Performance Max, en varias cuentas de un MCC.
        user = self._get_current_user()
        validate_only = payload.get("validate_only", True) is not False
        mcc_id = str(payload.get("mcc_id") or "").strip()
        status = str(payload.get("status") or "").strip()
        raw_accounts = payload.get("accounts")
        if not mcc_id.isdigit():
            self._send_json(400, {"error": "Elige primero el MCC."})
            return
        if status not in google_ads_client.AD_STATUS_VALUES:
            self._send_json(400, {"error": "Elige si se activan o se pausan los grupos de recursos."})
            return
        if not isinstance(raw_accounts, list) or not raw_accounts:
            self._send_json(400, {"error": "Elige al menos una cuenta."})
            return
        if len(raw_accounts) > AD_CREATE_MAX_ACCOUNTS:
            self._send_json(400, {"error": f"Máximo {AD_CREATE_MAX_ACCOUNTS} cuentas por vez."})
            return
        accounts, seen_acc, total = [], set(), 0
        for acc in raw_accounts:
            acc = acc if isinstance(acc, dict) else {}
            cid = str(acc.get("customer_id") or "").strip()
            raw_groups = acc.get("groups")
            if not cid.isdigit() or not isinstance(raw_groups, list) or not raw_groups:
                self._send_json(400, {"error": "Cada cuenta necesita al menos un grupo de recursos."})
                return
            if cid in seen_acc:
                self._send_json(400, {"error": "Una cuenta no puede repetirse en la misma tanda."})
                return
            seen_acc.add(cid)
            if len(raw_groups) > AD_BULK_MAX_PER_ACCOUNT:
                self._send_json(400, {"error": f"Máximo {AD_BULK_MAX_PER_ACCOUNT} grupos de recursos por cuenta en cada tanda."})
                return
            total += len(raw_groups)
            if total > AD_BULK_MAX_TOTAL:
                self._send_json(400, {"error": f"Máximo {AD_BULK_MAX_TOTAL} grupos de recursos por tanda."})
                return
            groups, seen_g = [], set()
            for g in raw_groups:
                g = g if isinstance(g, dict) else {}
                camp_id, gid = str(g.get("campaign_id") or "").strip(), str(g.get("asset_group_id") or "").strip()
                if not camp_id.isdigit() or not gid.isdigit():
                    self._send_json(400, {"error": "Cada grupo de recursos necesita su campaña y su ID."})
                    return
                if (camp_id, gid) in seen_g:
                    self._send_json(400, {"error": "Un grupo de recursos no puede repetirse en la misma tanda."})
                    return
                seen_g.add((camp_id, gid))
                groups.append({"campaign_id": camp_id, "asset_group_id": gid})
            accounts.append({"customer_id": cid, "groups": groups})
        simulated = not google_ads_client.is_configured()
        members = None
        if not simulated:
            members = get_mcc_member_ids(mcc_id)
            if members is None:
                self._send_json(502, {"error": "No se pudo leer las cuentas de ese MCC. Intenta de nuevo."})
                return
        results = [None] * len(accounts)
        to_run = []
        for i, acc in enumerate(accounts):
            cid = acc["customer_id"]
            if members is not None and cid not in members:
                results[i] = {"customer_id": cid, "ok": False, "error": "Esta cuenta no pertenece al MCC elegido."}
            elif not simulated and not self._user_can_access_account(user, cid):
                results[i] = {"customer_id": cid, "ok": False, "error": "No tienes acceso a esta cuenta de Google Ads."}
            elif not validate_only and not _write_limiter.allow(f"user:{user['id']}:ads", *AD_WRITE_RATE_LIMIT):
                results[i] = {"customer_id": cid, "ok": False, "error": "Demasiadas escrituras seguidas: espera un minuto y vuelve a intentar con esta cuenta."}
            else:
                to_run.append(i)
        fn = google_ads_client.simulated_set_asset_groups_status if simulated else google_ads_client.set_asset_groups_status

        def run(i):
            acc = accounts[i]
            try:
                return i, {"customer_id": acc["customer_id"], "ok": True, "items": fn(acc["customer_id"], acc["groups"], status, validate_only=validate_only)}
            except Exception as e:  # noqa: BLE001 — un fallo en una cuenta no debe frenar a las demás
                if not isinstance(e, ValueError):
                    print(f"[google-ads-error] pmax-asset-groups-status {' '.join(str(e).split())[:300]}", flush=True)
                return i, {"customer_id": acc["customer_id"], "ok": False, "error": google_ads_client.google_error_text(e)}

        if to_run:
            with ThreadPoolExecutor(max_workers=4) as pool:
                for i, res in pool.map(run, to_run):
                    results[i] = res
        ok_count = error_count = 0
        for i, res in enumerate(results):
            if not res.get("ok"):
                error_count += len(accounts[i]["groups"])
                continue
            items = res["items"]
            ok_count += sum(1 for x in items if x.get("ok"))
            error_count += sum(1 for x in items if not x.get("ok"))
            if not validate_only:
                changed = [{"campaign_id": accounts[i]["groups"][j]["campaign_id"], "asset_group_id": accounts[i]["groups"][j]["asset_group_id"],
                            "campaign_name": it.get("campaign_name"), "asset_group_name": it.get("asset_group_name"), "old_status": it.get("old_status")}
                           for j, it in enumerate(items) if it.get("ok")]
                if changed:
                    try:
                        store_asset_group_status_changes(user["id"], accounts[i]["customer_id"], changed, status)
                    except Exception as e:  # noqa: BLE001 — el cambio ya quedó en Google Ads; un fallo del registro no debe ocultarlo
                        print(f"[asset-group-status-log] {e}", flush=True)
        self._send_json(200, {"validate_only": validate_only, "simulated": simulated, "status": status, "results": results,
                              "ok_count": ok_count, "error_count": error_count})

    def _handle_pmax_snapshot_create(self, payload):
        # Guarda una «foto» de los grupos de recursos ACTIVOS de las cuentas elegidas (leídos en vivo de Google Ads, no del navegador).
        user = self._get_current_user()
        mcc_id = str(payload.get("mcc_id") or "").strip()
        mcc_name = " ".join(str(payload.get("mcc_name") or "").split())[:120]
        name = " ".join(str(payload.get("name") or "").split())[:80]
        raw_accounts = payload.get("accounts")
        if not mcc_id.isdigit():
            self._send_json(400, {"error": "Elige primero el MCC."})
            return
        if len(name) < 2:
            self._send_json(400, {"error": "Ponle un nombre a la foto (por ejemplo «Antes de Black Friday»)."})
            return
        if not isinstance(raw_accounts, list) or not raw_accounts:
            self._send_json(400, {"error": "Elige al menos una cuenta."})
            return
        if len(raw_accounts) > AD_CREATE_MAX_ACCOUNTS:
            self._send_json(400, {"error": f"Máximo {AD_CREATE_MAX_ACCOUNTS} cuentas por vez."})
            return
        accounts, seen = [], set()
        for a in raw_accounts:
            a = a if isinstance(a, dict) else {}
            cid = str(a.get("id") or "").strip()
            if not cid.isdigit() or cid in seen:
                self._send_json(400, {"error": "Las cuentas son inválidas o están repetidas."})
                return
            seen.add(cid)
            accounts.append((cid, " ".join(str(a.get("name") or "").split())[:120] or cid))
        simulated = not google_ads_client.is_configured()
        if not simulated:
            members = get_mcc_member_ids(mcc_id)
            if members is None:
                self._send_json(502, {"error": "No se pudo leer las cuentas de ese MCC. Intenta de nuevo."})
                return
            for cid, _n in accounts:
                if cid not in members:
                    self._send_json(400, {"error": "Una de las cuentas no pertenece al MCC elegido."})
                    return
                if not self._user_can_access_account(user, cid):
                    self._send_json(403, {"error": "No tienes acceso a una de las cuentas de Google Ads."})
                    return
        fetch = google_ads_client.simulated_pmax_asset_groups if simulated else google_ads_client.fetch_pmax_asset_groups

        def read(item):
            cid, cname = item
            try:
                return [{"customer_id": cid, "customer_name": cname, **g} for g in fetch(cid)["groups"] if g["status"] == "ENABLED"], False
            except Exception as e:  # noqa: BLE001
                print(f"[google-ads-error] pmax-snapshot {' '.join(str(e).split())[:300]}", flush=True)
                return [], True

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(read, accounts))
        failed = sum(1 for _r, bad in results if bad)
        if failed:
            self._send_json(502, {"error": f"No se pudo leer los grupos de recursos de {failed} cuenta(s). No se guardó la foto; intenta de nuevo."})
            return
        rows = [g for r, _bad in results for g in r]
        if not rows:
            self._send_json(400, {"error": "Ninguna de las cuentas tiene grupos de recursos activos en campañas de Performance Max activas."})
            return
        try:
            sid = create_pmax_snapshot(user["id"], name, mcc_id, mcc_name, rows, len(accounts))
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
            return
        self._send_json(200, {"id": sid, "n_groups": len(rows), "snapshots": list_pmax_snapshots()})

    def _handle_google_ads_pmax_create(self, payload):
        # Crea (o valida sin crear) UN grupo de recursos PAUSADO de Performance Max en una campaña ya activa de cada cuenta.
        user = self._get_current_user()
        validate_only = payload.get("validate_only", True) is not False
        mcc_id = str(payload.get("mcc_id") or "").strip()
        raw_accounts = payload.get("accounts")
        if not mcc_id.isdigit():
            self._send_json(400, {"error": "Elige primero el MCC."})
            return
        if not isinstance(raw_accounts, list) or not raw_accounts:
            self._send_json(400, {"error": "Elige al menos una cuenta."})
            return
        if len(raw_accounts) > PMAX_CREATE_MAX_TARGETS:
            self._send_json(400, {"error": f"Máximo {PMAX_CREATE_MAX_TARGETS} grupos de recursos por tanda."})
            return
        if len({str((a or {}).get("customer_id") or "").strip() for a in raw_accounts if isinstance(a, dict)}) > AD_CREATE_MAX_ACCOUNTS:
            self._send_json(400, {"error": f"Máximo {AD_CREATE_MAX_ACCOUNTS} cuentas por vez."})
            return
        copy_signals = payload.get("copy_signals") is True
        try:
            images = google_ads_client.clean_pmax_images(payload.get("images"))
            video_ids = google_ads_client.clean_pmax_videos(payload.get("videos"))
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
            return
        # Copiar los videos del grupo con más conversiones solo cuando la persona no escribió ninguno: los suyos mandan.
        copy_videos = payload.get("copy_videos") is True and not video_ids
        accounts, seen_acc = [], set()
        for acc in raw_accounts:
            acc = acc if isinstance(acc, dict) else {}
            cid, camp = str(acc.get("customer_id") or "").strip(), str(acc.get("campaign_id") or "").strip()
            if not cid.isdigit() or not camp.isdigit():
                self._send_json(400, {"error": "Cada cuenta necesita su campaña de Performance Max."})
                return
            if (cid, camp) in seen_acc:
                self._send_json(400, {"error": "Una campaña no puede repetirse en la misma tanda."})
                return
            seen_acc.add((cid, camp))
            try:
                name, biz, heads, longs, descs = google_ads_client.clean_pmax_texts(
                    acc.get("name"), acc.get("business_name"), acc.get("headlines"), acc.get("long_headlines"), acc.get("descriptions"))
            except ValueError as e:
                self._send_json(400, {"error": f"Cuenta {cid}: {e}"})
                return
            accounts.append({"customer_id": cid, "campaign_id": camp, "name": name, "business_name": biz, "heads": heads, "longs": longs, "descs": descs})
        simulated = not google_ads_client.is_configured()
        members = None
        if not simulated:
            members = get_mcc_member_ids(mcc_id)
            if members is None:
                self._send_json(502, {"error": "No se pudo leer las cuentas de ese MCC. Intenta de nuevo."})
                return
        results = [None] * len(accounts)
        to_run = []
        for i, acc in enumerate(accounts):
            cid = acc["customer_id"]
            if members is not None and cid not in members:
                results[i] = {"customer_id": cid, "ok": False, "error": "Esta cuenta no pertenece al MCC elegido."}
            elif not simulated and not self._user_can_access_account(user, cid):
                results[i] = {"customer_id": cid, "ok": False, "error": "No tienes acceso a esta cuenta de Google Ads."}
            elif not validate_only and not _write_limiter.allow(f"user:{user['id']}:ads", *AD_WRITE_RATE_LIMIT):
                results[i] = {"customer_id": cid, "ok": False, "error": "Demasiadas escrituras seguidas: espera un minuto y vuelve a intentar con esta cuenta."}
            else:
                to_run.append(i)
        fn = google_ads_client.simulated_create_pmax_asset_group if simulated else google_ads_client.create_pmax_asset_group

        def run_one(i, signals, video_groups=None):
            acc = accounts[i]
            try:
                # Los videos a copiar salen de la misma campaña y, si ahí no hay, de la cuenta; sin ninguno el grupo se crea sin videos.
                videos = None
                if video_groups is not None:
                    pick = google_ads_client.pick_pmax_video_source(video_groups, acc["campaign_id"])
                    videos = pick if pick.get("source") else None
                r = fn(acc["customer_id"], acc["campaign_id"], acc["name"], acc["business_name"], acc["heads"], acc["longs"], acc["descs"],
                       images, video_ids, validate_only=validate_only, signals=signals, videos=videos)
                return i, {"customer_id": acc["customer_id"], "ok": True, "campaign_name": r.get("campaign_name"),
                           "asset_group_id": r.get("asset_group_id"), "url": r.get("url"), "signals": r.get("signals"), "videos": r.get("videos"), "_r": r}
            except Exception as e:  # noqa: BLE001 — un fallo en una campaña no debe frenar a las demás
                if not isinstance(e, ValueError):
                    print(f"[google-ads-error] pmax-create {google_ads_client.google_error_text(e, limit=1200, detailed=True)}", flush=True)
                return i, {"customer_id": acc["customer_id"], "ok": False, "error": google_ads_client.google_error_text(e, limit=900, detailed=True)}

        def run_account(indices):
            # Las campañas de una misma cuenta van una tras otra: comparten las mismas imágenes y no deben crearse a la vez.
            signals = None
            if copy_signals:
                # Se vuelve a leer en vivo, una vez por cuenta: el grupo con más conversiones y sus señales. Si no se puede leer,
                # el grupo no se crea sin señales a escondidas: cada campaña de la cuenta falla con el motivo.
                try:
                    signals = (google_ads_client.simulated_pmax_signal_source if simulated else google_ads_client.fetch_pmax_signal_source)(accounts[indices[0]]["customer_id"])
                except Exception as e:  # noqa: BLE001
                    if not isinstance(e, ValueError):
                        print(f"[google-ads-error] pmax-signal-source {' '.join(str(e).split())[:300]}", flush=True)
                    msg = "No se pudieron leer las señales de la cuenta: " + google_ads_client.google_error_text(e)
                    return [(i, {"customer_id": accounts[i]["customer_id"], "ok": False, "error": msg}) for i in indices]
                if not (signals or {}).get("source") or not signals.get("themes") or not signals.get("audience"):
                    msg = "Ningún grupo de la cuenta tiene temas de búsqueda y audiencia que copiar: no se creó el grupo."
                    return [(i, {"customer_id": accounts[i]["customer_id"], "ok": False, "error": msg}) for i in indices]
            video_groups = None
            if copy_videos:
                # Una lectura por cuenta (todos sus grupos y videos); cada campaña elige después su origen. Si no se puede leer, no se
                # crea nada sin avisar: cada campaña de la cuenta falla con el motivo.
                try:
                    video_groups = (google_ads_client.simulated_pmax_video_data if simulated else google_ads_client.fetch_pmax_video_data)(accounts[indices[0]]["customer_id"])
                except Exception as e:  # noqa: BLE001
                    if not isinstance(e, ValueError):
                        print(f"[google-ads-error] pmax-video-source {' '.join(str(e).split())[:300]}", flush=True)
                    msg = "No se pudieron leer los videos de la cuenta: " + google_ads_client.google_error_text(e)
                    return [(i, {"customer_id": accounts[i]["customer_id"], "ok": False, "error": msg}) for i in indices]
            return [run_one(i, signals, video_groups) for i in indices]

        if to_run:
            by_account = {}
            for i in to_run:
                by_account.setdefault(accounts[i]["customer_id"], []).append(i)
            with ThreadPoolExecutor(max_workers=4) as pool:
                for pairs in pool.map(run_account, by_account.values()):
                    for i, res in pairs:
                        results[i] = res
        out = []
        for i, res in enumerate(results):
            r = res.pop("_r", None)
            if r and not validate_only:
                a = accounts[i]
                try:
                    store_pmax_creation(user["id"], a["customer_id"], r, a["name"], a["business_name"], a["heads"], a["longs"], a["descs"], len(images), len(video_ids) + int((res.get("videos") or {}).get("count") or 0), res.get("signals"))
                except Exception as e:  # noqa: BLE001 — el grupo ya quedó en Google Ads; un fallo del registro no debe ocultarlo
                    print(f"[pmax-creation-log] {e}", flush=True)
            out.append(res)
        self._send_json(200, {"validate_only": validate_only, "simulated": simulated, "results": out,
                              "ok_count": sum(1 for r in out if r.get("ok")), "error_count": sum(1 for r in out if not r.get("ok"))})

    def _handle_google_ads_label_candidates(self, query):
        # Anuncios adaptables ACTIVOS de campañas Search activas de una cuenta, con si ya llevan la etiqueta (para etiquetarlos).
        user = self._get_current_user()
        customer_id = (query.get("customer_id") or [""])[0].strip()
        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        try:
            label = google_ads_client.clean_ad_label((query.get("label") or [""])[0])
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
            return
        if not google_ads_client.is_configured():
            self._send_json(200, {**google_ads_client.simulated_labelable_ads(customer_id, label), "simulated": True})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        try:
            data = google_ads_client.fetch_labelable_ads(customer_id, label)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)
            return
        self._send_json(200, {**data, "simulated": False})

    def _handle_google_ads_label_ads_status(self, payload):
        # Activa o pausa (o solo valida) anuncios que llevan la etiqueta, en varias cuentas de un MCC.
        user = self._get_current_user()
        validate_only = payload.get("validate_only", True) is not False
        mcc_id = str(payload.get("mcc_id") or "").strip()
        status = str(payload.get("status") or "").strip()
        raw_accounts = payload.get("accounts")
        if not mcc_id.isdigit():
            self._send_json(400, {"error": "Elige primero el MCC."})
            return
        if status not in google_ads_client.AD_STATUS_VALUES:
            self._send_json(400, {"error": "Elige si se activan o se pausan los anuncios."})
            return
        try:
            label = google_ads_client.clean_ad_label(payload.get("label"))
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
            return
        if not isinstance(raw_accounts, list) or not raw_accounts:
            self._send_json(400, {"error": "Elige al menos una cuenta."})
            return
        if len(raw_accounts) > AD_CREATE_MAX_ACCOUNTS:
            self._send_json(400, {"error": f"Máximo {AD_CREATE_MAX_ACCOUNTS} cuentas por vez."})
            return
        accounts, seen_acc, total = [], set(), 0
        for acc in raw_accounts:
            acc = acc if isinstance(acc, dict) else {}
            cid = str(acc.get("customer_id") or "").strip()
            raw_ads = acc.get("ads")
            if not cid.isdigit() or not isinstance(raw_ads, list) or not raw_ads:
                self._send_json(400, {"error": "Cada cuenta necesita al menos un anuncio."})
                return
            if cid in seen_acc:
                self._send_json(400, {"error": "Una cuenta no puede repetirse en la misma tanda."})
                return
            seen_acc.add(cid)
            if len(raw_ads) > AD_BULK_MAX_PER_ACCOUNT:
                self._send_json(400, {"error": f"Máximo {AD_BULK_MAX_PER_ACCOUNT} anuncios por cuenta en cada tanda."})
                return
            total += len(raw_ads)
            if total > AD_BULK_MAX_TOTAL:
                self._send_json(400, {"error": f"Máximo {AD_BULK_MAX_TOTAL} anuncios por tanda."})
                return
            ads, seen_ads = [], set()
            for a in raw_ads:
                a = a if isinstance(a, dict) else {}
                gid, aid = str(a.get("ad_group_id") or "").strip(), str(a.get("ad_id") or "").strip()
                if not gid.isdigit() or not aid.isdigit():
                    self._send_json(400, {"error": "Cada anuncio necesita su grupo de anuncios y su ID."})
                    return
                if (gid, aid) in seen_ads:
                    self._send_json(400, {"error": "Un anuncio no puede repetirse en la misma tanda."})
                    return
                seen_ads.add((gid, aid))
                ads.append({"ad_group_id": gid, "ad_id": aid})
            accounts.append({"customer_id": cid, "ads": ads})
        simulated = not google_ads_client.is_configured()
        members = None
        if not simulated:
            members = get_mcc_member_ids(mcc_id)
            if members is None:
                self._send_json(502, {"error": "No se pudo leer las cuentas de ese MCC. Intenta de nuevo."})
                return
        results = [None] * len(accounts)
        to_run = []
        for i, acc in enumerate(accounts):
            cid = acc["customer_id"]
            if members is not None and cid not in members:
                results[i] = {"customer_id": cid, "ok": False, "error": "Esta cuenta no pertenece al MCC elegido."}
            elif not simulated and not self._user_can_access_account(user, cid):
                results[i] = {"customer_id": cid, "ok": False, "error": "No tienes acceso a esta cuenta de Google Ads."}
            elif not validate_only and not _write_limiter.allow(f"user:{user['id']}:ads", *AD_WRITE_RATE_LIMIT):
                results[i] = {"customer_id": cid, "ok": False, "error": "Demasiadas escrituras seguidas: espera un minuto y vuelve a intentar con esta cuenta."}
            else:
                to_run.append(i)
        fn = google_ads_client.simulated_set_label_ads_status if simulated else google_ads_client.set_label_ads_status

        def run(i):
            acc = accounts[i]
            try:
                return i, {"customer_id": acc["customer_id"], "ok": True, "items": fn(acc["customer_id"], acc["ads"], label, status, validate_only=validate_only)}
            except Exception as e:  # noqa: BLE001 — un fallo en una cuenta no debe frenar a las demás
                if not isinstance(e, ValueError):
                    print(f"[google-ads-error] label-ads-status {' '.join(str(e).split())[:300]}", flush=True)
                return i, {"customer_id": acc["customer_id"], "ok": False, "error": google_ads_client.google_error_text(e)}

        if to_run:
            with ThreadPoolExecutor(max_workers=4) as pool:
                for i, res in pool.map(run, to_run):
                    results[i] = res
        ok_count = error_count = 0
        for i, res in enumerate(results):
            if not res.get("ok"):
                error_count += len(accounts[i]["ads"])
                continue
            items = res["items"]
            ok_count += sum(1 for x in items if x.get("ok"))
            error_count += sum(1 for x in items if not x.get("ok"))
            if not validate_only:
                changed = [{"ad_group_id": accounts[i]["ads"][j]["ad_group_id"], "ad_id": accounts[i]["ads"][j]["ad_id"],
                            "campaign_name": it.get("campaign_name"), "ad_group_name": it.get("ad_group_name"), "old_status": it.get("old_status")}
                           for j, it in enumerate(items) if it.get("ok")]
                if changed:
                    try:
                        store_ad_status_changes(user["id"], accounts[i]["customer_id"], changed, label, status)
                    except Exception as e:  # noqa: BLE001 — el cambio ya quedó en Google Ads; un fallo del registro no debe ocultarlo
                        print(f"[ad-status-log] {e}", flush=True)
        self._send_json(200, {"validate_only": validate_only, "simulated": simulated, "label": label, "status": status, "results": results,
                              "ok_count": ok_count, "error_count": error_count})

    def _handle_google_ads_label_ads_remove(self, payload):
        # ELIMINA (o solo valida) anuncios PAUSADOS que llevan la etiqueta, en varias cuentas de un MCC. Es irreversible; después, si
        # la etiqueta ya no la usa nada en la cuenta, también se elimina.
        user = self._get_current_user()
        validate_only = payload.get("validate_only", True) is not False
        mcc_id = str(payload.get("mcc_id") or "").strip()
        raw_accounts = payload.get("accounts")
        if not mcc_id.isdigit():
            self._send_json(400, {"error": "Elige primero el MCC."})
            return
        try:
            label = google_ads_client.clean_ad_label(payload.get("label"))
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
            return
        if not isinstance(raw_accounts, list) or not raw_accounts:
            self._send_json(400, {"error": "Elige al menos una cuenta."})
            return
        if len(raw_accounts) > AD_CREATE_MAX_ACCOUNTS:
            self._send_json(400, {"error": f"Máximo {AD_CREATE_MAX_ACCOUNTS} cuentas por vez."})
            return
        accounts, seen_acc, total = [], set(), 0
        for acc in raw_accounts:
            acc = acc if isinstance(acc, dict) else {}
            cid = str(acc.get("customer_id") or "").strip()
            raw_ads = acc.get("ads")
            if not cid.isdigit() or not isinstance(raw_ads, list) or not raw_ads:
                self._send_json(400, {"error": "Cada cuenta necesita al menos un anuncio."})
                return
            if cid in seen_acc:
                self._send_json(400, {"error": "Una cuenta no puede repetirse en la misma tanda."})
                return
            seen_acc.add(cid)
            if len(raw_ads) > AD_BULK_MAX_PER_ACCOUNT:
                self._send_json(400, {"error": f"Máximo {AD_BULK_MAX_PER_ACCOUNT} anuncios por cuenta en cada tanda."})
                return
            total += len(raw_ads)
            if total > AD_BULK_MAX_TOTAL:
                self._send_json(400, {"error": f"Máximo {AD_BULK_MAX_TOTAL} anuncios por tanda."})
                return
            ads, seen_ads = [], set()
            for a in raw_ads:
                a = a if isinstance(a, dict) else {}
                gid, aid = str(a.get("ad_group_id") or "").strip(), str(a.get("ad_id") or "").strip()
                if not gid.isdigit() or not aid.isdigit():
                    self._send_json(400, {"error": "Cada anuncio necesita su grupo de anuncios y su ID."})
                    return
                if (gid, aid) in seen_ads:
                    self._send_json(400, {"error": "Un anuncio no puede repetirse en la misma tanda."})
                    return
                seen_ads.add((gid, aid))
                ads.append({"ad_group_id": gid, "ad_id": aid})
            accounts.append({"customer_id": cid, "ads": ads})
        simulated = not google_ads_client.is_configured()
        members = None
        if not simulated:
            members = get_mcc_member_ids(mcc_id)
            if members is None:
                self._send_json(502, {"error": "No se pudo leer las cuentas de ese MCC. Intenta de nuevo."})
                return
        results = [None] * len(accounts)
        to_run = []
        for i, acc in enumerate(accounts):
            cid = acc["customer_id"]
            if members is not None and cid not in members:
                results[i] = {"customer_id": cid, "ok": False, "error": "Esta cuenta no pertenece al MCC elegido."}
            elif not simulated and not self._user_can_access_account(user, cid):
                results[i] = {"customer_id": cid, "ok": False, "error": "No tienes acceso a esta cuenta de Google Ads."}
            elif not validate_only and not _write_limiter.allow(f"user:{user['id']}:ads", *AD_WRITE_RATE_LIMIT):
                results[i] = {"customer_id": cid, "ok": False, "error": "Demasiadas escrituras seguidas: espera un minuto y vuelve a intentar con esta cuenta."}
            else:
                to_run.append(i)
        fn = google_ads_client.simulated_remove_label_ads if simulated else google_ads_client.remove_label_ads
        label_fn = google_ads_client.simulated_delete_label_if_unused if simulated else google_ads_client.delete_label_if_unused

        def run(i):
            acc = accounts[i]
            try:
                items = fn(acc["customer_id"], acc["ads"], label, validate_only=validate_only)
                out = {"customer_id": acc["customer_id"], "ok": True, "items": items}
                if not validate_only and any(x.get("ok") for x in items):
                    out["label_deleted"], out["label_note"] = label_fn(acc["customer_id"], label)
                return i, out
            except Exception as e:  # noqa: BLE001 — un fallo en una cuenta no debe frenar a las demás
                if not isinstance(e, ValueError):
                    print(f"[google-ads-error] label-ads-remove {' '.join(str(e).split())[:300]}", flush=True)
                return i, {"customer_id": acc["customer_id"], "ok": False, "error": google_ads_client.google_error_text(e)}

        if to_run:
            with ThreadPoolExecutor(max_workers=4) as pool:
                for i, res in pool.map(run, to_run):
                    results[i] = res
        ok_count = error_count = 0
        for i, res in enumerate(results):
            if not res.get("ok"):
                error_count += len(accounts[i]["ads"])
                continue
            items = res["items"]
            ok_count += sum(1 for x in items if x.get("ok"))
            error_count += sum(1 for x in items if not x.get("ok"))
            if not validate_only:
                changed = [{"ad_group_id": accounts[i]["ads"][j]["ad_group_id"], "ad_id": accounts[i]["ads"][j]["ad_id"],
                            "campaign_name": it.get("campaign_name"), "ad_group_name": it.get("ad_group_name"), "old_status": it.get("old_status")}
                           for j, it in enumerate(items) if it.get("ok")]
                if changed:
                    try:
                        store_ad_status_changes(user["id"], accounts[i]["customer_id"], changed, label, "REMOVED")
                    except Exception as e:  # noqa: BLE001 — el cambio ya quedó en Google Ads; un fallo del registro no debe ocultarlo
                        print(f"[ad-status-log] {e}", flush=True)
        self._send_json(200, {"validate_only": validate_only, "simulated": simulated, "label": label, "results": results,
                              "ok_count": ok_count, "error_count": error_count})

    def _handle_google_ads_label_ads_add(self, payload):
        # PONE la etiqueta (o solo valida) a anuncios adaptables ACTIVOS que ya existen, en varias cuentas de un MCC. No cambia el
        # estado de ningún anuncio; el servidor relee en vivo que sigan activos, en campañas y grupos activos Search, y sin la etiqueta.
        user = self._get_current_user()
        validate_only = payload.get("validate_only", True) is not False
        mcc_id = str(payload.get("mcc_id") or "").strip()
        raw_accounts = payload.get("accounts")
        if not mcc_id.isdigit():
            self._send_json(400, {"error": "Elige primero el MCC."})
            return
        try:
            label = google_ads_client.clean_ad_label(payload.get("label"))
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
            return
        if not isinstance(raw_accounts, list) or not raw_accounts:
            self._send_json(400, {"error": "Elige al menos una cuenta."})
            return
        if len(raw_accounts) > AD_CREATE_MAX_ACCOUNTS:
            self._send_json(400, {"error": f"Máximo {AD_CREATE_MAX_ACCOUNTS} cuentas por vez."})
            return
        accounts, seen_acc, total = [], set(), 0
        for acc in raw_accounts:
            acc = acc if isinstance(acc, dict) else {}
            cid = str(acc.get("customer_id") or "").strip()
            raw_ads = acc.get("ads")
            if not cid.isdigit() or not isinstance(raw_ads, list) or not raw_ads:
                self._send_json(400, {"error": "Cada cuenta necesita al menos un anuncio."})
                return
            if cid in seen_acc:
                self._send_json(400, {"error": "Una cuenta no puede repetirse en la misma tanda."})
                return
            seen_acc.add(cid)
            if len(raw_ads) > AD_BULK_MAX_PER_ACCOUNT:
                self._send_json(400, {"error": f"Máximo {AD_BULK_MAX_PER_ACCOUNT} anuncios por cuenta en cada tanda."})
                return
            total += len(raw_ads)
            if total > AD_BULK_MAX_TOTAL:
                self._send_json(400, {"error": f"Máximo {AD_BULK_MAX_TOTAL} anuncios por tanda."})
                return
            ads, seen_ads = [], set()
            for a in raw_ads:
                a = a if isinstance(a, dict) else {}
                gid, aid = str(a.get("ad_group_id") or "").strip(), str(a.get("ad_id") or "").strip()
                if not gid.isdigit() or not aid.isdigit():
                    self._send_json(400, {"error": "Cada anuncio necesita su grupo de anuncios y su ID."})
                    return
                if (gid, aid) in seen_ads:
                    self._send_json(400, {"error": "Un anuncio no puede repetirse en la misma tanda."})
                    return
                seen_ads.add((gid, aid))
                ads.append({"ad_group_id": gid, "ad_id": aid})
            accounts.append({"customer_id": cid, "ads": ads})
        simulated = not google_ads_client.is_configured()
        members = None
        if not simulated:
            members = get_mcc_member_ids(mcc_id)
            if members is None:
                self._send_json(502, {"error": "No se pudo leer las cuentas de ese MCC. Intenta de nuevo."})
                return
        results = [None] * len(accounts)
        to_run = []
        for i, acc in enumerate(accounts):
            cid = acc["customer_id"]
            if members is not None and cid not in members:
                results[i] = {"customer_id": cid, "ok": False, "error": "Esta cuenta no pertenece al MCC elegido."}
            elif not simulated and not self._user_can_access_account(user, cid):
                results[i] = {"customer_id": cid, "ok": False, "error": "No tienes acceso a esta cuenta de Google Ads."}
            elif not validate_only and not _write_limiter.allow(f"user:{user['id']}:ads", *AD_WRITE_RATE_LIMIT):
                results[i] = {"customer_id": cid, "ok": False, "error": "Demasiadas escrituras seguidas: espera un minuto y vuelve a intentar con esta cuenta."}
            else:
                to_run.append(i)
        fn = google_ads_client.simulated_add_label_to_ads if simulated else google_ads_client.add_label_to_ads

        def run(i):
            acc = accounts[i]
            try:
                items, note = fn(acc["customer_id"], acc["ads"], label, validate_only=validate_only)
                return i, {"customer_id": acc["customer_id"], "ok": True, "items": items, "label_note": note}
            except Exception as e:  # noqa: BLE001 — un fallo en una cuenta no debe frenar a las demás
                if not isinstance(e, ValueError):
                    print(f"[google-ads-error] label-ads-add {' '.join(str(e).split())[:300]}", flush=True)
                return i, {"customer_id": acc["customer_id"], "ok": False, "error": google_ads_client.google_error_text(e)}

        if to_run:
            with ThreadPoolExecutor(max_workers=4) as pool:
                for i, res in pool.map(run, to_run):
                    results[i] = res
        ok_count = error_count = 0
        for i, res in enumerate(results):
            if not res.get("ok"):
                error_count += len(accounts[i]["ads"])
                continue
            items = res["items"]
            ok_count += sum(1 for x in items if x.get("ok"))
            error_count += sum(1 for x in items if not x.get("ok"))
            if not validate_only:
                changed = [{"ad_group_id": accounts[i]["ads"][j]["ad_group_id"], "ad_id": accounts[i]["ads"][j]["ad_id"],
                            "campaign_name": it.get("campaign_name"), "ad_group_name": it.get("ad_group_name"), "old_status": it.get("old_status")}
                           for j, it in enumerate(items) if it.get("ok")]
                if changed:
                    try:
                        store_ad_status_changes(user["id"], accounts[i]["customer_id"], changed, label, "LABELED")
                    except Exception as e:  # noqa: BLE001 — el cambio ya quedó en Google Ads; un fallo del registro no debe ocultarlo
                        print(f"[ad-status-log] {e}", flush=True)
        self._send_json(200, {"validate_only": validate_only, "simulated": simulated, "label": label, "results": results,
                              "ok_count": ok_count, "error_count": error_count})

    def _handle_ad_schedule_create(self, payload):
        # Programa activar o pausar los anuncios de una etiqueta en varias cuentas de un MCC, a una fecha y hora (la de cada cuenta).
        user = self._get_current_user()
        mcc_id = str(payload.get("mcc_id") or "").strip()
        mcc_name = " ".join(str(payload.get("mcc_name") or "").split())[:120]
        action = str(payload.get("action") or "").strip()
        run_date = str(payload.get("run_date") or "").strip()
        run_time = str(payload.get("run_time") or "").strip()
        raw_accounts = payload.get("accounts")
        if not mcc_id.isdigit():
            self._send_json(400, {"error": "Elige primero el MCC."})
            return
        if action not in google_ads_client.AD_STATUS_VALUES:
            self._send_json(400, {"error": "Elige si se activan o se pausan los anuncios."})
            return
        kind = "asset_group" if payload.get("kind") == "asset_group" else "label"
        if kind == "asset_group":
            label = ""
        else:
            try:
                label = google_ads_client.clean_ad_label(payload.get("label"))
            except ValueError as e:
                self._send_json(400, {"error": str(e)})
                return
        try:
            target = _schedule_local_target(run_date, run_time)
        except ValueError:
            self._send_json(400, {"error": "Elige una fecha y una hora válidas."})
            return
        now_naive_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        # La hora es la de cada cuenta (de UTC-12 a UTC+14): una fecha más vieja que eso ya pasó en todas las cuentas.
        if target < now_naive_utc - datetime.timedelta(hours=14) or target > now_naive_utc + datetime.timedelta(days=366):
            self._send_json(400, {"error": "La fecha y la hora ya pasaron o están a más de un año."})
            return
        if not isinstance(raw_accounts, list) or not raw_accounts:
            self._send_json(400, {"error": "Elige al menos una cuenta."})
            return
        if len(raw_accounts) > AD_CREATE_MAX_ACCOUNTS:
            self._send_json(400, {"error": f"Máximo {AD_CREATE_MAX_ACCOUNTS} cuentas por vez."})
            return
        ids, seen, groups_by_id = [], set(), {}
        for a in raw_accounts:
            a = a if isinstance(a, dict) else {}
            cid = str(a.get("id") or "").strip()
            if not cid.isdigit() or cid in seen:
                self._send_json(400, {"error": "Las cuentas son inválidas o están repetidas."})
                return
            seen.add(cid)
            ids.append((cid, " ".join(str(a.get("name") or "").split())[:120] or cid))
            if kind == "asset_group":
                raw_groups = a.get("groups")
                if not isinstance(raw_groups, list) or not raw_groups:
                    self._send_json(400, {"error": "Cada cuenta necesita al menos un grupo de recursos."})
                    return
                if len(raw_groups) > AD_BULK_MAX_PER_ACCOUNT:
                    self._send_json(400, {"error": f"Máximo {AD_BULK_MAX_PER_ACCOUNT} grupos de recursos por cuenta."})
                    return
                clean_groups, seen_g = [], set()
                for gr in raw_groups:
                    gr = gr if isinstance(gr, dict) else {}
                    camp_id, gid = str(gr.get("campaign_id") or "").strip(), str(gr.get("asset_group_id") or "").strip()
                    if not camp_id.isdigit() or not gid.isdigit() or (camp_id, gid) in seen_g:
                        self._send_json(400, {"error": "Los grupos de recursos son inválidos o están repetidos."})
                        return
                    seen_g.add((camp_id, gid))
                    clean_groups.append({"campaign_id": camp_id, "asset_group_id": gid})
                groups_by_id[cid] = clean_groups
        simulated = not google_ads_client.is_configured()
        if not simulated:
            members = get_mcc_member_ids(mcc_id)
            if members is None:
                self._send_json(502, {"error": "No se pudo leer las cuentas de ese MCC. Intenta de nuevo."})
                return
            for cid, _name in ids:
                if cid not in members:
                    self._send_json(400, {"error": "Una de las cuentas no pertenece al MCC elegido."})
                    return
                if not self._user_can_access_account(user, cid):
                    self._send_json(403, {"error": "No tienes acceso a una de las cuentas de Google Ads."})
                    return
        fetch_tz = google_ads_client.simulated_account_timezone if simulated else google_ads_client.fetch_account_timezone

        def tz_of(item):
            cid, name = item
            try:
                tz = fetch_tz(cid)
                zoneinfo.ZoneInfo(tz)  # falla si el servidor no tiene esa zona horaria
                return {"id": cid, "name": name, "tz": tz}, False
            except Exception as e:  # noqa: BLE001
                print(f"[scheduler] zona horaria de {cid}: {' '.join(str(e).split())[:200]}", flush=True)
                return None, True
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(tz_of, ids))
        bad = sum(1 for _acc, failed in results if failed)
        if bad:
            self._send_json(502, {"error": f"No se pudo leer la zona horaria de {bad} cuenta(s). Intenta de nuevo."})
            return
        try:
            accounts_saved = [acc for acc, _ in results]
            if kind == "asset_group":
                for acc in accounts_saved:
                    acc["groups"] = groups_by_id[acc["id"]]
            sid = create_ad_schedule(user["id"], mcc_id, mcc_name, label, action, run_date, run_time, accounts_saved, kind=kind)
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
            return
        self._send_json(200, {"id": sid, "schedules": list_ad_schedules()})

    def _handle_ad_schedule_cancel(self, payload):
        try:
            sid = int(payload.get("id"))
        except (TypeError, ValueError):
            self._send_json(400, {"error": "Programación inválida."})
            return
        if not cancel_ad_schedule(sid):
            self._send_json(404, {"error": "La programación ya no está pendiente."})
            return
        self._send_json(200, {"schedules": list_ad_schedules()})

    def _handle_ad_template_save(self, payload):
        user = self._get_current_user()
        name = " ".join(str(payload.get("name") or "").split())
        data = payload.get("data")
        if not name or len(name) > 80:
            self._send_json(400, {"error": "Ponle un nombre a la plantilla (hasta 80 caracteres)."})
            return
        if not isinstance(data, dict) or len(json.dumps(data, ensure_ascii=False)) > AD_TEMPLATE_MAX_CHARS:
            self._send_json(400, {"error": "La plantilla es inválida o demasiado grande."})
            return
        try:
            tid = save_ad_template(user["id"], name, data)
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
            return
        self._send_json(200, {"id": tid, "templates": list_ad_templates()})

    def _handle_ad_template_delete(self, payload):
        try:
            tid = int(payload.get("id"))
        except (TypeError, ValueError):
            self._send_json(400, {"error": "Plantilla inválida."})
            return
        if not delete_ad_template(tid):
            self._send_json(404, {"error": "La plantilla ya no existe."})
            return
        self._send_json(200, {"templates": list_ad_templates()})

    def _handle_recommendation_subscriptions(self, payload):
        # Pausa o reactiva recomendaciones automáticas de una cuenta. Escribe de verdad en Google Ads cuando validate_only es false.
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not _write_limiter.allow(f"user:{user['id']}", *WRITE_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiadas escrituras seguidas. Espera un minuto y vuelve a intentar."})
            return
        customer_id = str(payload.get("customer_id") or "").strip()
        status = str(payload.get("status") or "").strip()
        raw_types = payload.get("types") if isinstance(payload.get("types"), list) else []
        types = [t for t in dict.fromkeys(str(x).strip() for x in raw_types) if t]
        validate_only = payload.get("validate_only", True) is not False
        if status not in google_ads_client.RECOMMENDATION_SUBSCRIPTION_STATUS_VALUES:
            self._send_json(400, {"error": "El estado debe ser ENABLED o PAUSED."})
            return
        if not types or len(types) > 20:
            self._send_json(400, {"error": "Elige entre 1 y 20 tipos de recomendación."})
            return
        # Solo los tipos que la auditoría conoce (los que puede aplicar Google solo); nada arbitrario llega a la API.
        unknown = [t for t in types if t not in account_audit.AUTO_APPLY_LABELS]
        if unknown:
            self._send_json(400, {"error": "Tipo de recomendación no reconocido: " + ", ".join(unknown[:3])})
            return
        if not google_ads_client.is_configured():
            self._send_json(200, google_ads_client.simulated_update_recommendation_subscriptions(types, status, validate_only))
            return
        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        try:
            result = google_ads_client.update_recommendation_subscriptions(customer_id, types, status, validate_only)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)
            return
        if not validate_only:
            try:
                store_recommendation_subscription_change(user["id"], customer_id, types, status)
            except Exception as e:  # noqa: BLE001 — el cambio ya quedó en Google Ads; un fallo del registro no debe ocultarlo
                print(f"[recommendation-subscription-log] {e}", flush=True)
        self._send_json(200, result)

    def _handle_google_ads_campaign_list(self, query):
        # Listado liviano de TODAS las campañas activas de la cuenta (no
        # solo las que tienen search terms) — search_term_view es Search-only
        # por diseño de Google, así que este endpoint es la única forma de
        # ver campañas Performance Max / Demand Gen / Display en Negativización.
        customer_id = (query.get("customer_id") or [""])[0].strip()

        if not google_ads_client.is_configured():
            self._send_json(200, {"campaigns": google_ads_client.simulated_account_campaigns(), "simulated": True})
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return

        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            campaigns = google_ads_client.fetch_account_campaigns(customer_id)
            self._send_json(200, {"campaigns": campaigns, "simulated": False})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_google_ads_impression_share_daily(self, query):
        # Serie diaria de Impression Share a nivel de cuenta, para el
        # gráfico de tendencia de Oportunidad de ingresos.
        customer_id = (query.get("customer_id") or [""])[0].strip()
        date_from = (query.get("date_from") or [""])[0].strip()
        date_to = (query.get("date_to") or [""])[0].strip()
        date_pattern = re.compile(r"^\d{4}-\d{2}-\d{2}$")

        if not date_pattern.match(date_from) or not date_pattern.match(date_to):
            self._send_json(400, {"error": "date_from y date_to deben tener formato AAAA-MM-DD."})
            return

        if not google_ads_client.is_configured():
            self._send_json(200, {"rows": google_ads_client.simulated_impression_share_daily(date_from, date_to), "simulated": True})
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return

        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            rows = google_ads_client.fetch_impression_share_daily(customer_id, date_from, date_to)
            self._send_json(200, {"rows": rows, "simulated": False})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_google_ads_roas(self, query):
        # ROAS logrado + ROAS objetivo por campaña, para la sección ROAS.
        customer_id = (query.get("customer_id") or [""])[0].strip()
        date_from = (query.get("date_from") or [""])[0].strip()
        date_to = (query.get("date_to") or [""])[0].strip()
        only_active = (query.get("only_active") or [""])[0].strip() == "1"
        date_pattern = re.compile(r"^\d{4}-\d{2}-\d{2}$")

        if not date_pattern.match(date_from) or not date_pattern.match(date_to):
            self._send_json(400, {"error": "date_from y date_to deben tener formato AAAA-MM-DD."})
            return

        if not google_ads_client.is_configured():
            self._send_json(200, {"rows": google_ads_client.simulated_roas_by_campaign(only_active), "simulated": True})
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return

        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            rows = google_ads_client.fetch_roas_by_campaign(customer_id, date_from, date_to, only_active)
            self._send_json(200, {"rows": rows, "simulated": False})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    # Recomendaciones propias de Google Ads (RecommendationService) + el
    # puntaje de optimización de la cuenta — de solo lectura, no el "Ask
    # Advisor" conversacional (ese no tiene API pública). No depende de un
    # rango de fechas, a diferencia del resto de /api/google-ads/*.
    def _handle_google_ads_recommendations(self, query):
        customer_id = (query.get("customer_id") or [""])[0].strip()

        if not google_ads_client.is_configured():
            self._send_json(200, {
                "rows": google_ads_client.simulated_recommendations(),
                "score": google_ads_client.simulated_optimization_score(),
                "simulated": True, "currency": "USD",
            })
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return

        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            rows = google_ads_client.fetch_recommendations(customer_id)
            score = google_ads_client.fetch_optimization_score(customer_id)
            self._send_json(200, {"rows": rows, "score": score, "simulated": False, "currency": google_ads_client.fetch_customer_currency(customer_id)})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    # Aplica/descarta una recomendación de Google Ads. A diferencia de
    # negative-keywords y roas-adjust, la API de recomendaciones NO soporta
    # validateOnly (confirmado contra el .proto real) — cada llamada aplica
    # o descarta de inmediato, sin vista previa posible del lado del
    # servidor. La confirmación por lo tanto corre del lado del cliente
    # (app.js pide confirmación explícita antes de llamar acá).
    def _handle_google_ads_recommendation_apply(self, payload):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not _write_limiter.allow(f"user:{user['id']}", *WRITE_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiadas escrituras seguidas. Espera un minuto y vuelve a intentar."})
            return
        customer_id = str(payload.get("customer_id") or "").strip()
        resource_name = str(payload.get("resource_name") or "").strip()
        if not resource_name:
            self._send_json(400, {"error": "Falta resource_name."})
            return

        if not google_ads_client.is_configured():
            self._send_json(200, google_ads_client.simulated_apply_recommendation(resource_name))
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            result = google_ads_client.apply_recommendation(customer_id, resource_name)
            self._send_json(200, result)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_google_ads_recommendation_dismiss(self, payload):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not _write_limiter.allow(f"user:{user['id']}", *WRITE_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiadas escrituras seguidas. Espera un minuto y vuelve a intentar."})
            return
        customer_id = str(payload.get("customer_id") or "").strip()
        resource_name = str(payload.get("resource_name") or "").strip()
        if not resource_name:
            self._send_json(400, {"error": "Falta resource_name."})
            return

        if not google_ads_client.is_configured():
            self._send_json(200, google_ads_client.simulated_dismiss_recommendation(resource_name))
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            result = google_ads_client.dismiss_recommendation(customer_id, resource_name)
            self._send_json(200, result)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    # Prueba interna de integración con Claude — el cliente manda el resumen
    # y los hallazgos que ya calculó localmente (engine.js) y recibe de
    # vuelta una lectura priorizada en prosa. No toca Google Ads ni datos de
    # cuenta reales, así que no necesita _user_can_access_account.
    # Auditoría de cuenta: solo lectura. Trae los datos con ~12 consultas,
    # corre las reglas de account_audit.py y devuelve hallazgos + puntaje.
    def _handle_google_ads_audit(self, payload):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if payload.get("batch") is True:
            # La auditoría de varias cuentas es solo para administradores (consume mucha cuota compartida de Google Ads).
            if not user["is_admin"]:
                self._send_json(403, {"error": "La auditoría de varias cuentas es solo para administradores."})
                return
            if not _audit_batch_limiter.allow(f"user:{user['id']}", *AUDIT_BATCH_RATE_LIMIT):
                self._send_json(429, {"error": f"Alcanzaste el límite de {AUDIT_BATCH_RATE_LIMIT[0]} auditorías por hora en lotes."})
                return
        elif not _audit_limiter.allow(f"user:{user['id']}", *AUDIT_RATE_LIMIT):
            self._send_json(429, {"error": "Alcanzaste el límite de auditorías por esta hora. Intenta más tarde."})
            return
        customer_id = str(payload.get("customer_id") or "").strip()
        try:
            days = int(payload.get("days") or 30)
        except (TypeError, ValueError):
            days = 30
        days = days if days in (30, 60, 90) else 30
        raw_ctx = payload.get("context") if isinstance(payload.get("context"), dict) else {}
        ctx = {k: str(raw_ctx.get(k) or "").strip()[:300] for k in
               ("hotel_name", "brand_campaign_words", "brand_terms", "hotel_feed")}
        ctx["goal"] = raw_ctx.get("goal") if raw_ctx.get("goal") in ("roas", "cpa", "volumen") else "volumen"
        try:
            ctx["target"] = float(raw_ctx.get("target") or 0)
        except (TypeError, ValueError):
            ctx["target"] = 0.0

        date_to = datetime.date.today() - datetime.timedelta(days=1)
        date_from = date_to - datetime.timedelta(days=days - 1)

        if not google_ads_client.is_configured():
            data, simulated = google_ads_client.simulated_audit_data(), True
        else:
            if not customer_id.isdigit():
                self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
                return
            if not self._user_can_access_account(user, customer_id):
                self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
                return
            try:
                data, simulated = google_ads_client.fetch_audit_data(customer_id, date_from.isoformat(), date_to.isoformat()), False
            except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
                self._send_google_ads_error(e)
                return

        report = account_audit.run_audit(data, ctx, days)
        report["meta"] = {
            "account_name": data.get("account_name") or "", "customer_id": customer_id,
            "date_from": date_from.isoformat(), "date_to": date_to.isoformat(),
            "generated_at": datetime.datetime.now().isoformat(timespec="seconds"), "context": ctx,
            "unavailable": data.get("unavailable") or {},
            "excluded_experiments": data.get("excluded_experiments") or [],
        }
        # Historial: se guarda esta auditoría y se devuelve la serie de la cuenta junto con el informe.
        # Si falla el guardado, el informe se entrega igual, solo sin tendencia.
        history_id = customer_id or "simulada"
        try:
            save_audit_history(user["id"], history_id, simulated, report, ctx, days)
            report["history"] = load_audit_history(history_id, simulated)
        except Exception as e:  # noqa: BLE001
            print(f"[audit-history-error] {e}", flush=True)
            report["history"] = []
        report["rules_version"] = account_audit.RULES_VERSION
        self._send_json(200, {"report": report, "simulated": simulated})

    def _handle_audit_history(self, query):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        customer_id = (query.get("customer_id") or [""])[0].strip()
        if not google_ads_client.is_configured():
            self._send_json(200, {"history": load_audit_history(customer_id or "simulada", True), "simulated": True})
            return
        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        self._send_json(200, {"history": load_audit_history(customer_id, False), "simulated": False})

    def _handle_ai_analizar_auditoria(self, payload):
        user = self._get_current_user()
        if not claude_client.is_configured():
            self._send_json(503, {"error": "La integración con Claude no está configurada en el servidor (falta ANTHROPIC_API_KEY)."})
            return
        if not _ai_limiter.allow(f"user:{user['id']}", *AI_RATE_LIMIT):
            self._send_json(429, {"error": "Alcanzaste el límite de análisis con IA por esta hora. Intenta más tarde."})
            return
        resumen, findings = payload.get("resumen"), payload.get("findings")
        if not isinstance(resumen, dict) or not isinstance(findings, list):
            self._send_json(400, {"error": "Faltan los datos de la auditoría (resumen/findings) para analizar."})
            return
        no_verificables = payload.get("no_verificables") if isinstance(payload.get("no_verificables"), list) else []
        contexto = payload.get("contexto") if isinstance(payload.get("contexto"), dict) else {}
        try:
            with track_ai_usage(user["id"], "auditoria"):
                narrativa = claude_client.analizar_auditoria(resumen, findings, no_verificables, contexto, lang=_ai_language(user))
            self._send_json(200, {"narrativa": narrativa})
        except Exception as e:  # noqa: BLE001
            print(f"[claude-error] {e}", flush=True)
            self._send_json(502, {"error": "No se pudo generar el análisis con IA. Intenta de nuevo en unos minutos."})

    def _handle_ai_analizar_rendimiento(self, payload):
        user = self._get_current_user()
        if not claude_client.is_configured():
            self._send_json(503, {"error": "La integración con Claude no está configurada en el servidor (falta ANTHROPIC_API_KEY)."})
            return
        if not _ai_limiter.allow(f"user:{user['id']}", *AI_RATE_LIMIT):
            self._send_json(429, {"error": "Alcanzaste el límite de análisis con IA por esta hora. Intenta más tarde."})
            return

        resumen = payload.get("resumen")
        recs = payload.get("recs")
        if not isinstance(resumen, dict) or not isinstance(recs, list):
            self._send_json(400, {"error": "Faltan datos de rendimiento (resumen/recs) para analizar."})
            return

        try:
            with track_ai_usage(user["id"], "rendimiento"):
                narrativa = claude_client.analizar_rendimiento(resumen, recs, lang=_ai_language(user))
            self._send_json(200, {"narrativa": narrativa})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            print(f"[claude-error] {e}", flush=True)
            self._send_json(502, {"error": "No se pudo generar el análisis con IA. Intenta de nuevo en unos minutos."})

    def _handle_negativos_palabras(self, payload):
        user = self._get_current_user()
        rows = payload.get("rows")
        if not isinstance(rows, list) or not rows:
            self._send_json(400, {"error": "Primero trae los términos de búsqueda: no hay nada que analizar."})
            return
        if len(rows) > negativos_ia.MAX_ROWS_ACCEPTED:
            self._send_json(400, {"error": f"Demasiados términos ({len(rows)}). Acorta el rango de fechas o elige una campaña."})
            return
        raw_ctx = payload.get("contexto") if isinstance(payload.get("contexto"), dict) else {}
        ctx = {k: str(raw_ctx.get(k) or "")[:600] for k in ("marca", "destino")}
        if not negativos_ia.split_lines(ctx["marca"]):
            self._send_json(400, {"error": "Escribe el nombre del hotel o la marca: se usa para que ninguna palabra sugerida la incluya."})
            return
        existing = negativos_ia.ExistingNegatives()
        positives = None
        customer_id = str(payload.get("customer_id") or "").strip()
        if google_ads_client.is_configured() and customer_id.isdigit() and self._user_can_access_account(user, customer_id):
            try:
                existing = negativos_ia.ExistingNegatives.from_sources(google_ads_client.fetch_negative_keyword_sources(customer_id))
            except Exception as e:  # noqa: BLE001
                print(f"[neg-palabras] no se pudieron leer las negativas existentes: {' '.join(str(e).split())[:200]}", flush=True)
            try:
                positives = negativos_ia.PositiveKeywords.from_rows(google_ads_client.fetch_positive_keywords(customer_id))
            except Exception as e:  # noqa: BLE001
                print(f"[neg-palabras] no se pudieron leer las palabras clave positivas: {' '.join(str(e).split())[:200]}", flush=True)
        try:
            kept, dropped_rows = negativos_ia.drop_blocked(rows, existing)
            terms = negativos_ia.aggregate_terms(kept)
        except (TypeError, ValueError):
            self._send_json(400, {"error": "Los términos traen valores inválidos (clics, costo o conversiones)."})
            return
        if not terms:
            self._send_json(400, {"error": "No hay términos de búsqueda reales para analizar."})
            return
        result = negativos_ia.ngram_report(terms, ctx, existing, positives)
        result["negativas_existentes"] = existing.total()
        result["negativas_fuentes"] = {**existing.counts, "errores": 0}
        result["ya_bloqueados"] = negativos_ia.summarize_dropped(dropped_rows)
        self._send_json(200, result)

    def _handle_ai_analizar_negativos(self, payload):
        user = self._get_current_user()
        if not claude_client.is_configured():
            self._send_json(503, {"error": "La integración con Claude no está configurada en el servidor (falta ANTHROPIC_API_KEY)."})
            return
        rows = payload.get("rows")
        if not isinstance(rows, list) or not rows:
            self._send_json(400, {"error": "Primero trae los términos de búsqueda: no hay nada que analizar."})
            return
        if len(rows) > negativos_ia.MAX_ROWS_ACCEPTED:
            self._send_json(400, {"error": f"Demasiados términos ({len(rows)}). Acorta el rango de fechas o elige una campaña."})
            return
        raw_ctx = payload.get("contexto") if isinstance(payload.get("contexto"), dict) else {}
        ctx = {k: str(raw_ctx.get(k) or "")[:600] for k in ("marca", "destino", "ofrece", "no_ofrece")}
        if not negativos_ia.split_lines(ctx["marca"]):
            self._send_json(400, {"error": "Escribe el nombre del hotel o la marca: se usa para que la IA nunca niegue búsquedas de tu propia marca."})
            return
        # Las negativas que la cuenta ya tiene (solo con Google Ads real y acceso a la cuenta): la IA no las repite,
        # el resultado omite las que ya existen en cada campaña y los términos que ya bloquean se sacan de la lista.
        existing = negativos_ia.ExistingNegatives()
        positives = None
        neg_errors = []
        customer_id = str(payload.get("customer_id") or "").strip()
        if google_ads_client.is_configured() and customer_id.isdigit() and self._user_can_access_account(user, customer_id):
            try:
                sources = google_ads_client.fetch_negative_keyword_sources(customer_id)
                existing = negativos_ia.ExistingNegatives.from_sources(sources)
                neg_errors = sources.get("errores", [])
            except Exception as e:  # noqa: BLE001 — sin esto el análisis igual sirve
                print(f"[neg-ia] no se pudieron leer las negativas existentes: {' '.join(str(e).split())[:200]}", flush=True)
                neg_errors = ["no se pudieron leer las negativas existentes"]
            for msg in neg_errors:
                print(f"[neg-ia] {msg}", flush=True)
            # Palabras clave positivas activas: para avisar si una negativa bloquearía alguna de las tuyas.
            try:
                positives = negativos_ia.PositiveKeywords.from_rows(google_ads_client.fetch_positive_keywords(customer_id))
            except Exception as e:  # noqa: BLE001 — sin esto el análisis igual sirve, pero sin esta comprobación
                print(f"[neg-ia] no se pudieron leer las palabras clave positivas: {' '.join(str(e).split())[:200]}", flush=True)
                positives = None
        try:
            rows, dropped_rows = negativos_ia.drop_blocked(rows, existing)
            terms = negativos_ia.aggregate_terms(rows)
        except (TypeError, ValueError):
            self._send_json(400, {"error": "Los términos traen valores inválidos (clics, costo o conversiones)."})
            return
        if not terms:
            if dropped_rows:
                self._send_json(400, {"error": "Todos los términos de este periodo ya están bloqueados por negativas que la cuenta tiene: no hay nada nuevo que analizar."})
            else:
                self._send_json(400, {"error": "No hay términos de búsqueda reales para analizar (las categorías de Performance Max no se analizan)."})
            return
        if not _ai_limiter.allow(f"user:{user['id']}", *AI_RATE_LIMIT):
            self._send_json(429, {"error": "Alcanzaste el límite de análisis con IA por esta hora. Intenta más tarde."})
            return
        try:
            chosen = negativos_ia.select_for_ai(terms)
            user_content = negativos_ia.build_user_content(ctx, chosen, existing.texts())
            with track_ai_usage(user["id"], "negativizacion"):
                ai = claude_client.analizar_negativos(user_content, lang=_ai_language(user))
            result = negativos_ia.build_result(ai, terms, chosen, ctx, existing, positives)
            result["negativas_existentes"] = existing.total()
            result["negativas_fuentes"] = {**existing.counts, "errores": len(neg_errors)}
            result["ya_bloqueados"] = negativos_ia.summarize_dropped(dropped_rows)
            self._send_json(200, result)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            print(f"[claude-error] neg-ia: {' '.join(str(e).split())[:300]}", flush=True)
            self._send_json(502, {"error": "No se pudo generar el análisis con IA. Intenta de nuevo en unos minutos."})

    def _handle_ai_analizar_hotel(self, payload):
        """Diagnóstico y propuesta de modificadores de una campaña de hotel. Solo lee y propone: aplicar pasa
        por el editor de tramos (vista previa de Google y confirmar)."""
        user = self._get_current_user()
        if not claude_client.is_configured():
            self._send_json(503, {"error": "La integración con Claude no está configurada en el servidor (falta ANTHROPIC_API_KEY)."})
            return
        customer_id = str(payload.get("customer_id") or "").strip()
        campaign_id = str(payload.get("campaign_id") or "").strip()
        date_from, date_to = str(payload.get("date_from") or "").strip(), str(payload.get("date_to") or "").strip()
        pattern = re.compile(r"^\d{4}-\d{2}-\d{2}$")
        if not pattern.match(date_from) or not pattern.match(date_to):
            self._send_json(400, {"error": "date_from y date_to deben tener formato AAAA-MM-DD."})
            return
        if not campaign_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido campaign_id."})
            return
        moneda = str(payload.get("moneda") or "")[:8]
        simulated = not google_ads_client.is_configured()
        try:
            if simulated:
                modifiers = google_ads_client.simulated_hotel_campaign_modifiers(campaign_id, date_from, date_to)
                price = google_ads_client.simulated_hotel_price(campaign_id, date_from, date_to)
            else:
                if not self._hotel_account_access(customer_id):
                    return
                modifiers = google_ads_client.fetch_hotel_campaign_modifiers(customer_id, campaign_id, date_from, date_to)
                try:
                    price = google_ads_client.fetch_hotel_price(customer_id, campaign_id, date_from, date_to)
                except Exception as e:  # noqa: BLE001 — sin el precio el análisis igual sirve
                    print(f"[hotel-ia] no se pudo leer el precio: {' '.join(str(e).split())[:200]}", flush=True)
                    price = None
        except ValueError as e:
            self._send_json(404, {"error": str(e)})
            return
        except Exception as e:  # noqa: BLE001
            self._send_google_ads_error(e)
            return
        if not _ai_limiter.allow(f"user:{user['id']}", *AI_RATE_LIMIT):
            self._send_json(429, {"error": "Alcanzaste el límite de análisis con IA por esta hora. Intenta más tarde."})
            return
        try:
            user_content, by_id = hoteles_ia.build_input(modifiers, price, moneda, date_from, date_to)
            if not by_id:
                self._send_json(400, {"error": "Esta campaña no tiene modificadores editables que analizar."})
                return
            with track_ai_usage(user["id"], "hoteles"):
                ai = claude_client.analizar_hotel(user_content, lang=_ai_language(user))
            locked = bool(modifiers.get("template_locked"))
            result = hoteles_ia.build_result(ai, modifiers, price, by_id, locked)
            result["campaign_id"] = campaign_id
            result["simulated"] = simulated
            self._send_json(200, result)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            print(f"[claude-error] hotel-ia: {' '.join(str(e).split())[:300]}", flush=True)
            self._send_json(502, {"error": "No se pudo generar el análisis con IA. Intenta de nuevo en unos minutos."})

    def _handle_ai_anuncios_textos(self, payload):
        # Títulos y descripciones de Anuncios nuevos redactados por IA a partir de las indicaciones de la persona.
        user = self._get_current_user()
        if not claude_client.is_configured():
            self._send_json(503, {"error": "La integración con Claude no está configurada en el servidor (falta ANTHROPIC_API_KEY)."})
            return
        mode = "plantilla" if payload.get("mode") == "plantilla" else "simple"
        idioma = str(payload.get("idioma") or "es").lower()
        if not re.fullmatch(r"[a-z]{2}", idioma):
            idioma = "es"
        brief = " ".join(str(payload.get("indicaciones") or "").split())
        if len(brief) < 15:
            self._send_json(400, {"error": "Escribe las indicaciones: qué debe tener en cuenta el anuncio (hotel o destino, oferta, fechas, servicios, público…)."})
            return
        if len(brief) > claude_client.ADTEXT_BRIEF_MAX:
            self._send_json(400, {"error": f"Las indicaciones pasan de {claude_client.ADTEXT_BRIEF_MAX} caracteres."})
            return
        variables = {}
        if mode == "plantilla" and isinstance(payload.get("variables"), dict):
            for k, v in list(payload["variables"].items())[:20]:
                key = re.sub(r"[^A-Za-z0-9_]", "", str(k or ""))[:20].upper()
                if key:
                    variables[key] = str(v or "")[:60]
        if not _copy_limiter.allow(f"user:{user['id']}:ads-ia", *AD_TEXT_AI_RATE_LIMIT):
            self._send_json(429, {"error": "Alcanzaste el límite de generaciones con IA por esta hora. Intenta más tarde."})
            return
        try:
            with track_ai_usage(user["id"], "anuncios"):
                result = claude_client.generar_textos_anuncio(brief, idioma, mode, variables)
            self._send_json(200, result)
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            print(f"[claude-error] anuncios-textos: {' '.join(str(e).split())[:300]}", flush=True)
            self._send_json(502, {"error": "No se pudo generar los textos con IA. Intenta de nuevo en unos minutos."})

    def _handle_ai_pmax_textos(self, payload):
        # Títulos, títulos largos y descripciones del grupo de recursos de Performance Max redactados por IA.
        user = self._get_current_user()
        if not claude_client.is_configured():
            self._send_json(503, {"error": "La integración con Claude no está configurada en el servidor (falta ANTHROPIC_API_KEY)."})
            return
        idioma = str(payload.get("idioma") or "es").lower()
        if not re.fullmatch(r"[a-z]{2}", idioma):
            idioma = "es"
        brief = " ".join(str(payload.get("indicaciones") or "").split())
        if len(brief) < 15:
            self._send_json(400, {"error": "Escribe las indicaciones: qué debe tener en cuenta el grupo de recursos (hotel o destino, oferta, fechas, servicios, público…)."})
            return
        if len(brief) > claude_client.ADTEXT_BRIEF_MAX:
            self._send_json(400, {"error": f"Las indicaciones pasan de {claude_client.ADTEXT_BRIEF_MAX} caracteres."})
            return
        if not _copy_limiter.allow(f"user:{user['id']}:pmax-ia", *AD_TEXT_AI_RATE_LIMIT):
            self._send_json(429, {"error": "Alcanzaste el límite de generaciones con IA por esta hora. Intenta más tarde."})
            return
        try:
            with track_ai_usage(user["id"], "anuncios"):
                result = claude_client.generar_textos_pmax(brief, idioma)
            self._send_json(200, result)
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            print(f"[claude-error] pmax-textos: {' '.join(str(e).split())[:300]}", flush=True)
            self._send_json(502, {"error": "No se pudo generar los textos con IA. Intenta de nuevo en unos minutos."})

    def _handle_ai_generar_copys(self, payload):
        user = self._get_current_user()
        if not claude_client.is_configured():
            self._send_json(503, {"error": "La integración con Claude no está configurada en el servidor (falta ANTHROPIC_API_KEY)."})
            return
        formato = payload.get("formato")
        if formato not in claude_client.COPY_FORMATS:
            self._send_json(400, {"error": "Elige un formato: Search, Performance Max, Demand Gen, YouTube o Meta."})
            return
        signals = payload.get("signals")
        if not isinstance(signals, dict) or not (signals.get("title") or signals.get("h1") or signals.get("meta_description")):
            self._send_json(400, {"error": "Primero analiza una página: faltan los datos de la página (título, encabezado o descripción)."})
            return
        if not _copy_limiter.allow(f"user:{user['id']}", *COPY_RATE_LIMIT):
            self._send_json(429, {"error": "Alcanzaste el límite de generaciones con IA por esta hora. Intenta más tarde."})
            return
        idioma = payload.get("idioma") if payload.get("idioma") in claude_client.COPY_LANGUAGES else "es"
        keywords = str(payload.get("keywords") or "")[:300]
        # Recorta lo que se manda a Claude: listas largas del sitio no aportan y cuestan tokens.
        trimmed = {
            "title": str(signals.get("title") or "")[:200], "meta_description": str(signals.get("meta_description") or "")[:400],
            "h1": str(signals.get("h1") or "")[:200], "brand": str(signals.get("brand") or "")[:100],
            "keyword": str(signals.get("keyword") or "")[:150], "domain": str(signals.get("domain") or "")[:100],
        }
        for key, n, width in (("h2s", 10, 150), ("li_texts", 30, 120), ("cta_texts", 15, 60), ("offers", 10, 80)):
            raw = signals.get(key)
            trimmed[key] = [str(x)[:width] for x in raw[:n]] if isinstance(raw, list) else []
        try:
            with track_ai_usage(user["id"], "copys"):
                result = claude_client.generar_copys(formato, trimmed, idioma, keywords)
            self._send_json(200, result)
        except Exception as e:  # noqa: BLE001
            print(f"[claude-error] copys: {e}", flush=True)
            self._send_json(502, {"error": "No se pudo generar el copy con IA. Intenta de nuevo en unos minutos."})

    # Escritura real sobre la cuenta del cliente — a diferencia de todos los
    # demás endpoints de /api/google-ads/, este modifica Google Ads. Por
    # default (validate_only ausente o true) SIEMPRE valida sin aplicar; el
    # llamador tiene que pedir explícitamente validate_only=false para que
    # el cambio quede escrito de verdad.
    def _handle_google_ads_negative_keywords(self, payload):
        user = self._get_current_user()
        if not user:  # la sesión se venció justo entre el chequeo de auth y acá — caso raro
            self._send_json(401, {"error": "No autenticado."})
            return
        if not _write_limiter.allow(f"user:{user['id']}", *WRITE_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiadas escrituras seguidas. Espera un minuto y vuelve a intentar."})
            return
        customer_id = str(payload.get("customer_id") or "").strip()
        items = payload.get("items") or []
        validate_only = payload.get("validate_only", True) is not False

        if not isinstance(items, list) or not items:
            self._send_json(400, {"error": "Falta la lista de términos a subir."})
            return
        for item in items:
            if not isinstance(item, dict) or not item.get("campaign_id") or not item.get("term"):
                self._send_json(400, {"error": "Cada término debe traer campaign_id y term."})
                return
            if item.get("match_type", "EXACT") not in ("EXACT", "PHRASE"):
                self._send_json(400, {"error": "match_type debe ser EXACT o PHRASE."})
                return

        if not google_ads_client.is_configured():
            result = google_ads_client.simulated_push_negative_keywords(items, validate_only)
            self._record_neg_upload(user, customer_id, payload, result)
            self._send_json(200, result)
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            result = google_ads_client.push_negative_keywords(customer_id, items, validate_only)
            self._record_neg_upload(user, customer_id, payload, result)
            self._send_json(200, result)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    # Guarda en el historial lo que acaba de subir (solo subidas reales). Un fallo al guardar no debe tumbar la
    # respuesta: las negativas ya están en Google Ads. Siempre se retira created_items de lo que se manda al navegador.
    def _record_neg_upload(self, user, customer_id, payload, result):
        created_items = result.pop("created_items", None)
        if result.get("validate_only") or not created_items:
            return
        origen = payload.get("origen") if payload.get("origen") in ("ia", "reglas") else "reglas"
        try:
            store_neg_upload(user["id"], customer_id or "simulada", origen, created_items)
        except Exception as e:  # noqa: BLE001
            print(f"[neg-historial] no se pudo guardar la subida: {' '.join(str(e).split())[:200]}", flush=True)

    # Escritura real sobre la cuenta del cliente — ajusta el ROAS objetivo de
    # una campaña. Igual que negative-keywords, por default (validate_only
    # ausente o true) SIEMPRE valida sin aplicar.
    def _handle_google_ads_roas_adjust(self, payload):
        user = self._get_current_user()
        if not user:  # la sesión se venció justo entre el chequeo de auth y acá — caso raro
            self._send_json(401, {"error": "No autenticado."})
            return
        if not _write_limiter.allow(f"user:{user['id']}", *WRITE_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiadas escrituras seguidas. Espera un minuto y vuelve a intentar."})
            return
        customer_id = str(payload.get("customer_id") or "").strip()
        campaign_id = str(payload.get("campaign_id") or "").strip()
        bidding_strategy_type = str(payload.get("bidding_strategy_type") or "").strip()
        validate_only = payload.get("validate_only", True) is not False
        try:
            target_roas = float(payload.get("target_roas"))
        except (TypeError, ValueError):
            self._send_json(400, {"error": "target_roas debe ser un número."})
            return

        if not campaign_id or not bidding_strategy_type:
            self._send_json(400, {"error": "Faltan campaign_id o bidding_strategy_type."})
            return

        if not google_ads_client.is_configured():
            try:
                result = google_ads_client.simulated_update_campaign_target_roas(campaign_id, bidding_strategy_type, target_roas, validate_only)
                self._send_json(200, result)
            except ValueError as e:
                self._send_json(400, {"error": str(e)})
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            result = google_ads_client.update_campaign_target_roas(customer_id, campaign_id, bidding_strategy_type, target_roas, validate_only)
            self._send_json(200, result)
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    # ------------------------------------------------ Historial de negativas ---
    def _handle_negative_uploads(self, query):
        customer_id = (query.get("customer_id") or [""])[0].strip() or "simulada"
        if google_ads_client.is_configured():
            if not customer_id.isdigit():
                self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
                return
            user = self._get_current_user()
            if not self._user_can_access_account(user, customer_id):
                self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
                return
        conn = get_db()
        try:
            ups = conn.execute(
                """
                SELECT u.id, u.created_at, u.origen, u.created, u.undone_at, COALESCE(us.username, '(usuario borrado)') AS username
                FROM neg_uploads u LEFT JOIN users us ON us.id = u.user_id
                WHERE u.customer_id = ? ORDER BY u.created_at DESC LIMIT 40
                """,
                (customer_id,),
            ).fetchall()
            out = []
            for u in ups:
                items = conn.execute(
                    "SELECT campaign_name, campaign_id, text, match_type, removed_at FROM neg_upload_items WHERE upload_id = ? ORDER BY id LIMIT 300",
                    (u["id"],),
                ).fetchall()
                out.append({
                    "id": u["id"], "created_at": u["created_at"], "username": u["username"], "origen": u["origen"],
                    "created": u["created"], "undone_at": u["undone_at"],
                    "activas": sum(1 for i in items if i["removed_at"] is None),
                    "items": [{"campaign_name": i["campaign_name"], "campaign_id": i["campaign_id"], "text": i["text"],
                               "match_type": i["match_type"], "removed": i["removed_at"] is not None} for i in items],
                })
        finally:
            conn.close()
        self._send_json(200, {"uploads": out, "simulated": not google_ads_client.is_configured()})

    def _handle_negative_uploads_undo(self, payload):
        user = self._get_current_user()
        if not _write_limiter.allow(f"user:{user['id']}", *WRITE_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiadas escrituras seguidas. Espera un minuto y vuelve a intentar."})
            return
        customer_id = str(payload.get("customer_id") or "").strip() or "simulada"
        validate_only = payload.get("validate_only", True) is not False
        try:
            upload_id = int(payload.get("upload_id"))
        except (TypeError, ValueError):
            self._send_json(400, {"error": "Falta el upload_id."})
            return
        configured = google_ads_client.is_configured()
        if configured:
            if not customer_id.isdigit():
                self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
                return
            if not self._user_can_access_account(user, customer_id):
                self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
                return
        conn = get_db()
        try:
            up = conn.execute("SELECT id FROM neg_uploads WHERE id = ? AND customer_id = ?", (upload_id, customer_id)).fetchone()
            if not up:
                self._send_json(404, {"error": "No se encontró esa subida en esta cuenta."})
                return
            items = conn.execute(
                "SELECT id, resource_name FROM neg_upload_items WHERE upload_id = ? AND removed_at IS NULL", (upload_id,)
            ).fetchall()
        finally:
            conn.close()
        if not items:
            self._send_json(400, {"error": "Esa subida ya no tiene negativas activas que deshacer."})
            return
        try:
            if configured:
                result = google_ads_client.remove_campaign_negative_keywords(customer_id, [i["resource_name"] for i in items], validate_only)
            else:
                result = {"removed": len(items), "removed_names": [i["resource_name"] for i in items], "failed": [], "validate_only": validate_only, "simulated": True}
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
            return
        except Exception as e:  # noqa: BLE001
            self._send_google_ads_error(e)
            return
        if not validate_only and result["removed_names"]:
            gone = set(result["removed_names"])
            conn = get_db()
            try:
                conn.executemany("UPDATE neg_upload_items SET removed_at = ? WHERE id = ?", [(time.time(), i["id"]) for i in items if i["resource_name"] in gone])
                left = conn.execute("SELECT COUNT(*) FROM neg_upload_items WHERE upload_id = ? AND removed_at IS NULL", (upload_id,)).fetchone()[0]
                if left == 0:
                    conn.execute("UPDATE neg_uploads SET undone_at = ?, undone_by = ? WHERE id = ?", (time.time(), user["id"], upload_id))
                conn.commit()
            finally:
                conn.close()
            print(f"[neg-historial] user={user['id']} customer={customer_id} upload={upload_id} removed={result['removed']} failed={len(result['failed'])}", flush=True)
        result.pop("removed_names", None)
        self._send_json(200, result)

    # ------------------------------------------------------- Hoteles ---
    # Modificadores de oferta de campañas de hotel (AdGroupBidModifier). La
    # lectura devuelve el perfil actual por campaña con el rendimiento de cada
    # tramo; la escritura sigue el mismo patrón que ROAS/IA Max (vista previa
    # validada por Google y luego confirmar) y se rechaza en las cuentas con
    # plantilla externa de modificadores.
    def _hotel_dates(self, query):
        date_from = (query.get("date_from") or [""])[0].strip()
        date_to = (query.get("date_to") or [""])[0].strip()
        pattern = re.compile(r"^\d{4}-\d{2}-\d{2}$")
        if not pattern.match(date_from) or not pattern.match(date_to):
            self._send_json(400, {"error": "date_from y date_to deben tener formato AAAA-MM-DD."})
            return None
        return date_from, date_to

    def _hotel_account_access(self, customer_id):
        """Devuelve el usuario si puede tocar la cuenta; si no, responde el error y devuelve None."""
        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return None
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return None
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return None
        return user

    def _handle_google_ads_hotel_campaigns(self, query):
        customer_id = (query.get("customer_id") or [""])[0].strip()
        dates = self._hotel_dates(query)
        if not dates:
            return
        if not google_ads_client.is_configured():
            self._send_json(200, {**google_ads_client.simulated_hotel_campaigns(*dates), "simulated": True})
            return
        if not self._hotel_account_access(customer_id):
            return
        try:
            self._send_json(200, {**google_ads_client.fetch_hotel_campaigns(customer_id, *dates), "simulated": False})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_google_ads_hotel_modifiers(self, query):
        customer_id = (query.get("customer_id") or [""])[0].strip()
        campaign_id = (query.get("campaign_id") or [""])[0].strip()
        dates = self._hotel_dates(query)
        if not dates:
            return
        if not campaign_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro campaign_id."})
            return
        if not google_ads_client.is_configured():
            try:
                self._send_json(200, {**google_ads_client.simulated_hotel_campaign_modifiers(campaign_id, *dates), "simulated": True})
            except ValueError as e:
                self._send_json(404, {"error": str(e)})
            return
        if not self._hotel_account_access(customer_id):
            return
        try:
            self._send_json(200, {**google_ads_client.fetch_hotel_campaign_modifiers(customer_id, campaign_id, *dates), "simulated": False})
        except ValueError as e:
            self._send_json(404, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            self._send_google_ads_error(e)

    def _handle_google_ads_hotel_price(self, query):
        """Precio de una campaña de hotel frente a la competencia (solo lectura)."""
        customer_id = (query.get("customer_id") or [""])[0].strip()
        campaign_id = (query.get("campaign_id") or [""])[0].strip()
        dates = self._hotel_dates(query)
        if not dates:
            return
        if not campaign_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro campaign_id."})
            return
        if not google_ads_client.is_configured():
            try:
                self._send_json(200, {**google_ads_client.simulated_hotel_price(campaign_id, *dates), "simulated": True})
            except ValueError as e:
                self._send_json(404, {"error": str(e)})
            return
        if not self._hotel_account_access(customer_id):
            return
        try:
            self._send_json(200, {**google_ads_client.fetch_hotel_price(customer_id, campaign_id, *dates), "simulated": False})
        except Exception as e:  # noqa: BLE001
            self._send_google_ads_error(e)

    def _handle_google_ads_hotel_itinerary(self, query):
        """Hoteles > Anticipación y estadía: el rendimiento de las campañas de hotel de una cuenta por tramo de anticipación de la
        reserva, duración de la estadía y día de entrada. Solo lectura."""
        customer_id = (query.get("customer_id") or [""])[0].strip()
        dates = self._hotel_dates(query)
        if not dates:
            return
        try:
            span = (datetime.date.fromisoformat(dates[1]) - datetime.date.fromisoformat(dates[0])).days
        except ValueError:
            self._send_json(400, {"error": "Fechas inválidas."})
            return
        if span < 0 or span > 366:
            self._send_json(400, {"error": "El rango debe ir de 1 a 366 días."})
            return
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not _hotel_itin_limiter.allow(f"user:{user['id']}", *HOTEL_ITIN_RATE_LIMIT):
            self._send_json(429, {"error": f"Alcanzaste el límite de {HOTEL_ITIN_RATE_LIMIT[0]} consultas por hora en Anticipación y estadía."})
            return
        if not google_ads_client.is_configured():
            self._send_json(200, {**google_ads_client.simulated_hotel_itinerary(customer_id or "0", *dates), "simulated": True})
            return
        if not self._hotel_account_access(customer_id):
            return
        try:
            self._send_json(200, {**google_ads_client.fetch_hotel_itinerary(customer_id, *dates), "simulated": False})
        except Exception as e:  # noqa: BLE001
            self._send_google_ads_error(e)

    def _handle_google_ads_hotel_price_account(self, query):
        """Precio frente a la competencia de todas las campañas de hotel activas de una cuenta (ranking en varias
        cuentas). Solo lectura; el navegador lo pide cuenta por cuenta."""
        customer_id = (query.get("customer_id") or [""])[0].strip()
        dates = self._hotel_dates(query)
        if not dates:
            return
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not _hotel_rank_limiter.allow(f"user:{user['id']}", *HOTEL_RANK_RATE_LIMIT):
            self._send_json(429, {"error": f"Alcanzaste el límite de {HOTEL_RANK_RATE_LIMIT[0]} cuentas por hora en el ranking de precio."})
            return
        if not google_ads_client.is_configured():
            self._send_json(200, {**google_ads_client.simulated_hotel_price_account(customer_id or "0", *dates), "simulated": True})
            return
        if not self._hotel_account_access(customer_id):
            return
        try:
            self._send_json(200, {**google_ads_client.fetch_hotel_price_account(customer_id, *dates), "simulated": False})
        except Exception as e:  # noqa: BLE001
            self._send_google_ads_error(e)

    def _handle_google_ads_hotel_share_monthly(self, query):
        """Cuota de impresiones mes a mes de una cuenta (matriz por hotel y mes). Solo lectura; el navegador la pide cuenta por cuenta."""
        customer_id = (query.get("customer_id") or [""])[0].strip()
        month_from = (query.get("month_from") or [""])[0].strip()
        month_to = (query.get("month_to") or [""])[0].strip()
        try:
            google_ads_client._hotel_month_bounds(month_from, month_to)
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
            return
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not _hotel_rank_limiter.allow(f"user:{user['id']}", *HOTEL_RANK_RATE_LIMIT):
            self._send_json(429, {"error": f"Alcanzaste el límite de {HOTEL_RANK_RATE_LIMIT[0]} cuentas por hora en el ranking de Hoteles."})
            return
        if not google_ads_client.is_configured():
            self._send_json(200, {**google_ads_client.simulated_hotel_share_monthly(customer_id or "0", month_from, month_to), "simulated": True})
            return
        if not self._hotel_account_access(customer_id):
            return
        try:
            self._send_json(200, {**google_ads_client.fetch_hotel_share_monthly(customer_id, month_from, month_to), "simulated": False})
        except Exception as e:  # noqa: BLE001
            self._send_google_ads_error(e)

    def _handle_google_ads_hotel_modifiers_apply(self, payload):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not _write_limiter.allow(f"user:{user['id']}", *WRITE_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiadas escrituras seguidas. Espera un minuto y vuelve a intentar."})
            return
        customer_id = str(payload.get("customer_id") or "").strip()
        campaign_id = str(payload.get("campaign_id") or "").strip()
        changes = payload.get("changes")
        validate_only = payload.get("validate_only", True) is not False
        if not campaign_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido campaign_id."})
            return

        if not google_ads_client.is_configured():
            try:
                self._send_json(200, google_ads_client.simulated_update_hotel_campaign_modifiers(campaign_id, changes, validate_only))
            except ValueError as e:
                self._send_json(400, {"error": str(e)})
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        try:
            result = google_ads_client.update_hotel_campaign_modifiers(customer_id, campaign_id, changes, validate_only)
            if not validate_only:
                print(
                    f"[hotel-modifiers] user={user['id']} customer={customer_id} campaign={campaign_id} "
                    f"updated={result['updated']} created={result['created']} failed={result['failed_count']}",
                    flush=True,
                )
            self._send_json(200, result)
        except PermissionError as e:
            self._send_json(403, {"error": str(e), "template_locked": True})
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            self._send_google_ads_error(e)

    # ------------------------------------------------------- IA Max ---
    # Estado de AI Max por campaña Search. Sin rango de fechas — es
    # configuración de campaña, no una métrica de un periodo.
    def _handle_google_ads_ai_max(self, query):
        customer_id = (query.get("customer_id") or [""])[0].strip()
        only_active = (query.get("only_active") or [""])[0].strip() == "1"

        if not google_ads_client.is_configured():
            self._send_json(200, {"rows": google_ads_client.simulated_ai_max_status(only_active), "simulated": True})
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return

        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            rows = google_ads_client.fetch_ai_max_status(customer_id, only_active)
            self._send_json(200, {"rows": rows, "simulated": False})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_google_ads_ai_max_toggle(self, payload):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not _write_limiter.allow(f"user:{user['id']}", *WRITE_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiadas escrituras seguidas. Espera un minuto y vuelve a intentar."})
            return
        customer_id = str(payload.get("customer_id") or "").strip()
        campaign_id = str(payload.get("campaign_id") or "").strip()
        enable = bool(payload.get("enable"))
        validate_only = payload.get("validate_only", True) is not False

        if not campaign_id:
            self._send_json(400, {"error": "Falta campaign_id."})
            return

        if not google_ads_client.is_configured():
            result = google_ads_client.simulated_update_campaign_ai_max(campaign_id, enable, validate_only)
            self._send_json(200, result)
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            result = google_ads_client.update_campaign_ai_max(customer_id, campaign_id, enable, validate_only)
            self._send_json(200, result)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    # Trae, en una sola llamada, lo que AI Max sirvió de verdad (término +
    # landing page + titular) y los negativos reales ya escritos en la
    # cuenta — el cruce entre ambos se hace en el cliente
    # (engine.crossReferenceAiMaxServed), mismo criterio de "traer una vez,
    # cruzar/filtrar en el cliente" que ya usa el resto de la plataforma.
    def _handle_google_ads_ai_max_served(self, query):
        customer_id = (query.get("customer_id") or [""])[0].strip()
        campaign_id = (query.get("campaign_id") or [""])[0].strip()

        if not google_ads_client.is_configured():
            self._send_json(200, {
                "rows": google_ads_client.simulated_ai_max_served(campaign_id or None),
                "negatives": google_ads_client.simulated_account_negative_keywords(),
                "simulated": True, "currency": "USD",
            })
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return

        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            rows = google_ads_client.fetch_ai_max_served_combinations(customer_id, campaign_id or None)
            negatives = google_ads_client.fetch_account_negative_keywords(customer_id)
            self._send_json(200, {"rows": rows, "negatives": negatives, "simulated": False, "currency": google_ads_client.fetch_customer_currency(customer_id)})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_google_ads_ai_max_created(self, query):
        """Lo que creó IA Max: recursos automáticos, combinaciones término + página + titular, y páginas a las
        que mandó el tráfico. Solo lectura; cada reporte falla por separado para que uno caído no tumbe los otros."""
        customer_id = (query.get("customer_id") or [""])[0].strip()
        campaign_id = (query.get("campaign_id") or [""])[0].strip()
        try:
            days = int((query.get("days") or ["30"])[0])
        except ValueError:
            days = 30
        if days not in (7, 14, 30):
            days = 30

        if not google_ads_client.is_configured():
            data = google_ads_client.simulated_ai_max_created(campaign_id or None)
            data.update({"simulated": True, "days": days, "errors": {}, "currency": "USD"})
            self._send_json(200, data)
            return

        if not customer_id.isdigit() or (campaign_id and not campaign_id.isdigit()):
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return

        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        out = {"assets": [], "combinations": [], "combinations_total": 0, "pages": [], "pages_total": 0,
               "simulated": False, "days": days, "errors": {}, "currency": google_ads_client.fetch_customer_currency(customer_id)}
        failures = []
        try:
            out["assets"] = google_ads_client.fetch_ai_max_created_assets(customer_id, campaign_id or None, days)
        except Exception as e:  # noqa: BLE001
            failures.append(("assets", e))
        try:
            out["combinations"], out["combinations_total"] = google_ads_client.fetch_ai_max_combinations(customer_id, campaign_id or None, days)
        except Exception as e:  # noqa: BLE001
            failures.append(("combinations", e))
        try:
            out["pages"], out["pages_total"] = google_ads_client.fetch_ai_max_landing_pages(customer_id, campaign_id or None, days)
        except Exception as e:  # noqa: BLE001
            failures.append(("pages", e))
        if len(failures) == 3:
            # Si fallaron los tres, es un problema general de la API: se responde igual que el resto de reportes.
            self._send_google_ads_error(failures[0][1])
            return
        for name, exc in failures:
            out["errors"][name] = str(exc)[:300]
        self._send_json(200, out)

    @staticmethod
    def _ai_max_campaign_eligibility(status_rows):
        """Qué campañas aceptan exclusiones de página: necesitan AI Max, textos automáticos y expansión de URL prendidos."""
        out = []
        for r in status_rows:
            if not r.get("enabled"):
                reason = "AI Max está apagado"
            elif r.get("text_customization") != "OPTED_IN":
                reason = "los textos automáticos están apagados"
            elif r.get("final_url_expansion") != "OPTED_IN":
                reason = "la expansión de URL está apagada"
            else:
                reason = None
            out.append({"campaign_id": r["campaign_id"], "campaign_name": r["campaign_name"], "eligible": reason is None, "reason": reason})
        return out

    def _handle_google_ads_ai_max_url_exclusions(self, query):
        customer_id = (query.get("customer_id") or [""])[0].strip()
        if not google_ads_client.is_configured():
            self._send_json(200, {
                "rows": google_ads_client.simulated_ai_max_url_exclusions(),
                "campaigns": self._ai_max_campaign_eligibility(google_ads_client.simulated_ai_max_status(True)),
                "simulated": True,
            })
            return
        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        try:
            rows = google_ads_client.fetch_ai_max_url_exclusions(customer_id)
            campaigns = self._ai_max_campaign_eligibility(google_ads_client.fetch_ai_max_status(customer_id, only_active=True))
            self._send_json(200, {"rows": rows, "campaigns": campaigns, "simulated": False})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_google_ads_ai_max_url_exclusions_apply(self, payload):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not _write_limiter.allow(f"user:{user['id']}", *WRITE_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiadas escrituras seguidas. Espera un minuto y vuelve a intentar."})
            return
        customer_id = str(payload.get("customer_id") or "").strip()
        validate_only = payload.get("validate_only", True) is not False
        raw_items = payload.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            self._send_json(400, {"error": "No hay páginas para excluir."})
            return
        if len(raw_items) > 100:
            self._send_json(400, {"error": "Máximo 100 páginas por envío."})
            return

        items, invalid = [], []
        for i, it in enumerate(raw_items):
            campaign_id = str((it or {}).get("campaign_id") or "").strip()
            try:
                if not campaign_id.isdigit():
                    raise ValueError("Falta la campaña.")
                mode, value = google_ads_client.normalize_url_exclusion((it or {}).get("mode"), (it or {}).get("value"))
                items.append({"campaign_id": campaign_id, "campaign_name": str((it or {}).get("campaign_name") or ""), "mode": mode, "value": value})
            except ValueError as e:
                invalid.append({"index": i, "value": str((it or {}).get("value") or "")[:120], "error": str(e)})
        if invalid:
            self._send_json(400, {"error": f"{len(invalid)} página(s) no son válidas; corrígelas o quítalas de la lista.", "invalid": invalid})
            return

        if not google_ads_client.is_configured():
            self._send_json(200, google_ads_client.simulated_push_ai_max_url_exclusions(items, validate_only))
            return
        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            eligibility = {c["campaign_id"]: c for c in self._ai_max_campaign_eligibility(google_ads_client.fetch_ai_max_status(customer_id, only_active=True))}
            blocked = sorted({f"{eligibility[it['campaign_id']]['campaign_name']} ({eligibility[it['campaign_id']]['reason']})" if it["campaign_id"] in eligibility and not eligibility[it["campaign_id"]]["eligible"] else f"campaña {it['campaign_id']} (no es una campaña Search activa)" for it in items if it["campaign_id"] not in eligibility or not eligibility[it["campaign_id"]]["eligible"]})
            if blocked:
                self._send_json(400, {"error": "Estas campañas no aceptan exclusiones de página: " + "; ".join(blocked) + ". Las exclusiones solo funcionan con AI Max, textos automáticos y expansión de URL prendidos."})
                return
            existing = {(r["campaign_id"], r["mode"], r["value"]) for r in google_ads_client.fetch_ai_max_url_exclusions(customer_id)}
            fresh, skipped, seen = [], [], set()
            for it in items:
                key = (it["campaign_id"], it["mode"], it["value"])
                if key in existing or key in seen:
                    skipped.append(it["value"])
                else:
                    seen.add(key)
                    fresh.append(it)
            result = google_ads_client.push_ai_max_url_exclusions(customer_id, fresh, validate_only)
            result["skipped_duplicates"] = skipped
            self._send_json(200, result)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_google_ads_ai_max_url_exclusions_remove(self, payload):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not _write_limiter.allow(f"user:{user['id']}", *WRITE_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiadas escrituras seguidas. Espera un minuto y vuelve a intentar."})
            return
        customer_id = str(payload.get("customer_id") or "").strip()
        validate_only = payload.get("validate_only", False) is not False
        resource_names = payload.get("resource_names")
        if not isinstance(resource_names, list) or not resource_names or len(resource_names) > 100:
            self._send_json(400, {"error": "Indica entre 1 y 100 exclusiones para quitar."})
            return
        if not google_ads_client.is_configured():
            self._send_json(200, google_ads_client.simulated_remove_ai_max_url_exclusions(resource_names, validate_only))
            return
        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        try:
            self._send_json(200, google_ads_client.remove_ai_max_url_exclusions(customer_id, resource_names, validate_only))
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_google_ads_content_exclusions(self, query):
        customer_id = (query.get("customer_id") or [""])[0].strip()

        if not google_ads_client.is_configured():
            exclusions = google_ads_client.simulated_content_exclusions()
            self._send_json(200, {
                "content_labels": exclusions["content_labels"],
                "app_categories": exclusions["app_categories"],
                "app_categories_catalog": google_ads_client.simulated_mobile_app_categories(),
                "simulated": True,
            })
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return

        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            exclusions = google_ads_client.fetch_content_exclusions(customer_id)
            catalog = google_ads_client.fetch_mobile_app_categories(customer_id)
            catalog_by_resource = {c["resource_name"]: c["name"] for c in catalog}
            app_categories = [
                {**a, "name": catalog_by_resource.get(a["category_constant"], a["category_constant"])}
                for a in exclusions["app_categories"]
            ]
            self._send_json(200, {
                "content_labels": exclusions["content_labels"],
                "app_categories": app_categories,
                "app_categories_catalog": catalog,
                "simulated": False,
            })
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_google_ads_content_exclusions_add_labels(self, payload):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not _write_limiter.allow(f"user:{user['id']}", *WRITE_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiadas escrituras seguidas. Espera un minuto y vuelve a intentar."})
            return

        customer_id = str(payload.get("customer_id") or "").strip()
        content_label_types = payload.get("content_label_types") or []
        validate_only = bool(payload.get("validate_only", True))

        if not google_ads_client.is_configured():
            self._send_json(200, google_ads_client.simulated_add_content_label_exclusions(content_label_types, validate_only))
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            result = google_ads_client.add_content_label_exclusions(customer_id, content_label_types, validate_only)
            self._send_json(200, result)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_google_ads_content_exclusions_add_app_category(self, payload):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not _write_limiter.allow(f"user:{user['id']}", *WRITE_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiadas escrituras seguidas. Espera un minuto y vuelve a intentar."})
            return

        customer_id = str(payload.get("customer_id") or "").strip()
        category_resource_names = payload.get("category_resource_names") or []
        validate_only = bool(payload.get("validate_only", True))

        if not google_ads_client.is_configured():
            self._send_json(200, google_ads_client.simulated_add_app_category_exclusions(category_resource_names, validate_only))
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not category_resource_names:
            self._send_json(400, {"error": "Falta el parámetro category_resource_names."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            result = google_ads_client.add_app_category_exclusions(customer_id, category_resource_names, validate_only)
            self._send_json(200, result)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_google_ads_content_exclusions_remove(self, payload):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not _write_limiter.allow(f"user:{user['id']}", *WRITE_RATE_LIMIT):
            self._send_json(429, {"error": "Demasiadas escrituras seguidas. Espera un minuto y vuelve a intentar."})
            return

        customer_id = str(payload.get("customer_id") or "").strip()
        resource_name = str(payload.get("resource_name") or "").strip()
        validate_only = bool(payload.get("validate_only", True))

        if not google_ads_client.is_configured():
            self._send_json(200, google_ads_client.simulated_remove_customer_negative_criterion(resource_name, validate_only))
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not resource_name:
            self._send_json(400, {"error": "Falta el parámetro resource_name."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            result = google_ads_client.remove_customer_negative_criterion(customer_id, resource_name, validate_only)
            self._send_json(200, result)
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    # ---------------------------------------- Planificador de palabras clave ---
    # Todos de solo lectura — ninguno escribe en la cuenta, así que no llevan
    # validate_only ni _write_limiter (a diferencia de ROAS/Negativización/
    # IA Max/Exclusiones de contenido, que sí mutan algo real).
    def _handle_keyword_planner_geo_search(self, query):
        q = (query.get("q") or [""])[0].strip()
        if not google_ads_client.is_configured():
            self._send_json(200, {"results": google_ads_client.simulated_geo_target_suggestions(q), "simulated": True})
            return
        if not q:
            self._send_json(200, {"results": [], "simulated": False})
            return
        try:
            results = google_ads_client.fetch_geo_target_suggestions(q)
            self._send_json(200, {"results": results, "simulated": False})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_keyword_planner_languages(self, query):
        customer_id = (query.get("customer_id") or [""])[0].strip()
        if not google_ads_client.is_configured():
            self._send_json(200, {"languages": google_ads_client.simulated_targetable_languages(), "simulated": True})
            return
        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return
        try:
            languages = google_ads_client.fetch_targetable_languages(customer_id)
            self._send_json(200, {"languages": languages, "simulated": False})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_keyword_planner_ideas(self, payload):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        customer_id = str(payload.get("customer_id") or "").strip()
        seed_keywords = [str(k).strip() for k in (payload.get("seed_keywords") or []) if str(k).strip()]
        seed_url = str(payload.get("seed_url") or "").strip() or None
        geo_resource_names = payload.get("geo_resource_names") or []
        language_resource_name = str(payload.get("language_resource_name") or "").strip() or None
        network = str(payload.get("network") or "GOOGLE_SEARCH_AND_PARTNERS")
        include_adult = bool(payload.get("include_adult", False))

        if not google_ads_client.is_configured():
            self._send_json(200, {**google_ads_client.simulated_keyword_ideas(seed_keywords, seed_url), "simulated": True, "currency": "USD"})
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not seed_keywords and not seed_url:
            self._send_json(400, {"error": "Escribe al menos una keyword semilla o una URL."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            result = google_ads_client.fetch_keyword_ideas(
                customer_id, seed_keywords=seed_keywords or None, seed_url=seed_url,
                geo_resource_names=geo_resource_names or None, language_resource_name=language_resource_name,
                network=network, include_adult=include_adult,
            )
            self._send_json(200, {**result, "simulated": False, "currency": google_ads_client.fetch_customer_currency(customer_id)})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_keyword_planner_historical(self, payload):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        customer_id = str(payload.get("customer_id") or "").strip()
        keywords = [str(k).strip() for k in (payload.get("keywords") or []) if str(k).strip()]
        geo_resource_names = payload.get("geo_resource_names") or []
        language_resource_name = str(payload.get("language_resource_name") or "").strip() or None
        network = str(payload.get("network") or "GOOGLE_SEARCH_AND_PARTNERS")
        include_adult = bool(payload.get("include_adult", False))

        if not google_ads_client.is_configured():
            self._send_json(200, {**google_ads_client.simulated_keyword_historical_metrics(keywords), "simulated": True, "currency": "USD"})
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not keywords:
            self._send_json(400, {"error": "Escribe al menos una keyword."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            result = google_ads_client.fetch_keyword_historical_metrics(
                customer_id, keywords, geo_resource_names=geo_resource_names or None,
                language_resource_name=language_resource_name, network=network, include_adult=include_adult,
            )
            self._send_json(200, {**result, "simulated": False, "currency": google_ads_client.fetch_customer_currency(customer_id)})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            self._send_google_ads_error(e)

    def _handle_keyword_planner_forecast(self, payload):
        user = self._get_current_user()
        if not user:
            self._send_json(401, {"error": "No autenticado."})
            return
        customer_id = str(payload.get("customer_id") or "").strip()
        keywords = [str(k).strip() for k in (payload.get("keywords") or []) if str(k).strip()]
        match_type = str(payload.get("match_type") or "BROAD")
        geo_resource_names = payload.get("geo_resource_names") or []
        language_resource_names = payload.get("language_resource_names") or []
        bidding_mode = str(payload.get("bidding_mode") or "")
        start_date = str(payload.get("start_date") or "")
        end_date = str(payload.get("end_date") or "")
        daily_budget = payload.get("daily_budget")
        max_cpc_bid = payload.get("max_cpc_bid")
        daily_target_spend = payload.get("daily_target_spend")
        max_cpc_bid_ceiling = payload.get("max_cpc_bid_ceiling")
        # Google Ads exige el código en mayúsculas (ISO 4217, ej. "COP") — en
        # minúsculas Google lo rechaza con un 400 INVALID_ARGUMENT genérico
        # ("The input has an invalid value.", sin decir qué campo), confirmado
        # contra una cuenta real. Normalizamos acá para no depender de que el
        # usuario lo escriba bien.
        currency_code = str(payload.get("currency_code") or "").strip().upper() or None

        if not google_ads_client.is_configured():
            self._send_json(200, {
                **google_ads_client.simulated_keyword_forecast(
                    keywords, bidding_mode, start_date, end_date,
                    daily_budget=daily_budget, max_cpc_bid=max_cpc_bid,
                    daily_target_spend=daily_target_spend, max_cpc_bid_ceiling=max_cpc_bid_ceiling,
                ),
                "simulated": True,
            })
            return

        if not customer_id.isdigit():
            self._send_json(400, {"error": "Falta o es inválido el parámetro customer_id."})
            return
        if not keywords:
            self._send_json(400, {"error": "Escribe al menos una keyword."})
            return
        if not start_date or not end_date:
            self._send_json(400, {"error": "Falta el rango de fechas del pronóstico."})
            return
        if bidding_mode not in ("MANUAL_CPC", "MAXIMIZE_CLICKS", "MAXIMIZE_CONVERSIONS"):
            self._send_json(400, {"error": "Estrategia de puja inválida."})
            return
        if not self._user_can_access_account(user, customer_id):
            self._send_json(403, {"error": "No tienes acceso a esta cuenta de Google Ads."})
            return

        try:
            result = google_ads_client.fetch_keyword_forecast(
                customer_id, keywords, match_type, geo_resource_names or [], language_resource_names or [],
                bidding_mode, start_date, end_date,
                daily_budget=daily_budget, max_cpc_bid=max_cpc_bid,
                daily_target_spend=daily_target_spend, max_cpc_bid_ceiling=max_cpc_bid_ceiling,
                currency_code=currency_code,
            )
            self._send_json(200, {**result, "simulated": False})
        except Exception as e:  # noqa: BLE001 — nunca tumbar el server por un error de la API externa
            # El error de Google (ver _send_google_ads_error) casi nunca dice
            # qué campo es inválido — loguear los parámetros de la solicitud
            # es la única forma de diagnosticarlo sin tener que reproducirlo
            # a ciegas.
            print(
                f"[keyword-planner-forecast-params] customer_id={customer_id} keywords={keywords} "
                f"match_type={match_type} geo={geo_resource_names} lang={language_resource_names} "
                f"bidding_mode={bidding_mode} start={start_date} end={end_date} "
                f"daily_budget={daily_budget!r} max_cpc_bid={max_cpc_bid!r} "
                f"daily_target_spend={daily_target_spend!r} max_cpc_bid_ceiling={max_cpc_bid_ceiling!r} "
                f"currency_code={currency_code!r}",
                flush=True,
            )
            self._send_google_ads_error(e)

    # ------------------------------------------------- Generador de copys ---
    def _handle_fetch(self, query):
        url = (query.get("url") or [""])[0].strip()
        if not url:
            self._send_json(400, {"error": "Falta el parámetro url."})
            return
        if not url.lower().startswith(("http://", "https://")):
            self._send_json(400, {"error": "La URL debe empezar con http:// o https://."})
            return

        if not _url_is_public(url):
            self._send_json(400, {"error": "Esa dirección no está permitida: solo se pueden analizar páginas públicas de internet."})
            return

        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (compatible; PaidMediaHelper/1.0; "
                    "+internal-tool-copy-generator)"
                ),
                "Accept": "text/html,application/xhtml+xml",
            },
        )
        try:
            with _PUBLIC_ONLY_OPENER.open(req, timeout=TIMEOUT_SECONDS) as resp:
                raw = resp.read(MAX_BYTES)
                charset = resp.headers.get_content_charset() or "utf-8"
                html = raw.decode(charset, errors="replace")
                final_url = resp.geturl()
            self._send_json(200, {"html": html, "url": final_url})
        except urllib.error.HTTPError as e:
            self._send_json(502, {"error": f"El sitio respondió con estado {e.code}."})
        except urllib.error.URLError as e:
            self._send_json(502, {"error": f"No se pudo conectar al sitio: {e.reason}"})
        except TimeoutError:
            self._send_json(504, {"error": "El sitio tardó demasiado en responder."})
        except Exception as e:  # noqa: BLE001 — este endpoint siempre debe responder JSON, nunca tumbar el server
            self._send_json(502, {"error": f"No se pudo descargar la página: {e}"})

    # El error crudo que devuelve google_ads_client.py (RuntimeError con el
    # cuerpo completo de la respuesta de Google) puede traer texto de la
    # consulta GAQL, nombres de recursos internos, IDs de campaña, etc. —
    # nunca se le manda tal cual al navegador. Se imprime completo acá (queda
    # en los logs del servidor — `railway logs` en producción, la consola en
    # local) y al cliente se le manda un mensaje genérico, categorizado por
    # el código de estado HTTP de Google cuando se puede identificar en el
    # texto de la excepción (ver el formato "Google Ads API respondió {code}:
    # ..." en google_ads_client.py).
    def _send_google_ads_error(self, exc):
        detail = str(exc)
        # Railway (y otros recolectores de logs) parten un solo print() con
        # saltos de línea en una entrada POR LÍNEA, y no garantizan que lleguen
        # en orden cuando hay requests concurrentes — un JSON multilínea queda
        # imposible de leer (o reconstruir) en `railway logs`. Una sola línea
        # evita el problema de raíz.
        print(f"[google-ads-error] {' '.join(detail.split())}", flush=True)
        match = re.search(r"respondió (\d{3})", detail)
        status = match.group(1) if match else None
        if status == "400":
            message = "Google Ads rechazó la solicitud — revisa el ID de la cuenta y el rango de fechas."
        elif status in ("401", "403"):
            message = "La cuenta de Google Ads no tiene permiso para esta operación, o la conexión con Google expiró."
        elif status == "404":
            message = "No se encontró la cuenta o campaña indicada."
        elif status == "429":
            message = (google_ads_client.quota_message_for(detail)
                       or "Google Ads está limitando las solicitudes ahora mismo — espera un momento e intenta de nuevo.")
        elif status and status.startswith("5"):
            message = "Google Ads tuvo un problema temporal — intenta de nuevo en unos minutos."
        else:
            message = "No se pudo completar la operación con Google Ads. Si el problema sigue, revisa los logs del servidor."
        self._send_json(502, {"error": message})

    # --------------------------------------------------------------- json ---
    def _send_json(self, status, payload, extra_headers=None):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_security_headers()
        for key, value in extra_headers or []:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002 — silencia el log por request
        pass


if __name__ == "__main__":
    os.chdir(BASE_DIR)
    init_db()
    threading.Thread(target=_scheduler_loop, name="ad-scheduler", daemon=True).start()
    threading.Thread(target=_gads_usage_loop, name="gads-usage-flush", daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Paid Media Helper corriendo en http://localhost:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
