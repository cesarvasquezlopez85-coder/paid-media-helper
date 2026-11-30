"""Doble autenticación (TOTP, RFC 6238) — solo biblioteca estándar de Python.

Este módulo no toca la base de datos ni el servidor: son funciones puras (generar el secreto, calcular y
verificar el código, cifrar el secreto en reposo y manejar los códigos de recuperación). `server.py` es el
que guarda y consulta los datos.

El secreto TOTP no se puede guardar con hash (hay que recuperarlo para calcular el código), así que se
guarda cifrado con una clave que vive solo en la variable de entorno PMH_2FA_KEY. Sin esa variable, la
doble autenticación queda desactivada por completo (ver `configured()`): nadie queda bloqueado por un
despliegue sin la clave.
"""

import base64
import hashlib
import hmac
import os
import secrets
import struct
import time
import urllib.parse

ISSUER = "Paid Media Helper"
STEP_SECONDS = 30
DIGITS = 6
SECRET_BYTES = 20  # 160 bits, el tamaño que usa RFC 4226 para HMAC-SHA1
WINDOW_STEPS = 1  # tolera un paso (30 s) de desfase de reloj hacia cada lado
RECOVERY_CODE_COUNT = 10
MIN_KEY_LENGTH = 32


# ---------------------------------------------------------------- clave ---
def _master_key():
    return os.environ.get("PMH_2FA_KEY", "").strip()


def configured():
    """True si hay clave de cifrado válida; si no, la 2FA no se ofrece ni se exige."""
    return len(_master_key()) >= MIN_KEY_LENGTH


def _derived(label):
    return hmac.new(_master_key().encode("utf-8"), b"pmh-2fa|" + label, hashlib.sha256).digest()


# ------------------------------------------------- cifrado del secreto ---
# Cifrado y autenticación con HMAC-SHA256 (flujo de claves en modo contador y etiqueta «cifrar y luego
# autenticar»): no hay AES en la biblioteca estándar. El secreto mide 20 bytes, así que basta un bloque.
def encrypt_secret(plain_b32):
    if not configured():
        raise RuntimeError("PMH_2FA_KEY no está configurada.")
    data = plain_b32.encode("ascii")
    nonce = secrets.token_bytes(16)
    stream = b""
    counter = 0
    while len(stream) < len(data):
        stream += hmac.new(_derived(b"enc"), nonce + struct.pack(">I", counter), hashlib.sha256).digest()
        counter += 1
    ct = bytes(a ^ b for a, b in zip(data, stream))
    tag = hmac.new(_derived(b"mac"), nonce + ct, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(nonce + ct + tag).decode("ascii")


def decrypt_secret(blob):
    """Devuelve el secreto en base32, o None si la clave cambió o el dato fue alterado."""
    if not configured() or not blob:
        return None
    try:
        raw = base64.urlsafe_b64decode(blob.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        return None
    if len(raw) < 16 + 1 + 32:
        return None
    nonce, ct, tag = raw[:16], raw[16:-32], raw[-32:]
    expected = hmac.new(_derived(b"mac"), nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected):
        return None
    stream = b""
    counter = 0
    while len(stream) < len(ct):
        stream += hmac.new(_derived(b"enc"), nonce + struct.pack(">I", counter), hashlib.sha256).digest()
        counter += 1
    return bytes(a ^ b for a, b in zip(ct, stream)).decode("ascii")


# ----------------------------------------------------------------- TOTP ---
def new_secret():
    return base64.b32encode(secrets.token_bytes(SECRET_BYTES)).decode("ascii").rstrip("=")


def _key_bytes(secret_b32):
    pad = "=" * (-len(secret_b32) % 8)
    return base64.b32decode(secret_b32.upper() + pad)


def code_at(secret_b32, step):
    """Código de 6 dígitos para un paso de tiempo (HOTP, RFC 4226, con SHA-1)."""
    digest = hmac.new(_key_bytes(secret_b32), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % (10 ** DIGITS)).zfill(DIGITS)


def current_step(now=None):
    return int((time.time() if now is None else now) // STEP_SECONDS)


def verify_code(secret_b32, code, last_used_step=0, now=None):
    """Verifica un código de 6 dígitos. Devuelve el paso aceptado o None.

    Solo acepta pasos MAYORES a `last_used_step`: un mismo código no sirve dos veces (si alguien lo vio
    por encima del hombro, no le sirve después de que su dueño ya entró)."""
    code = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(code) != DIGITS:
        return None
    base = current_step(now)
    accepted = None
    for delta in range(-WINDOW_STEPS, WINDOW_STEPS + 1):
        step = base + delta
        # Se recorren todos los pasos sin cortar al primero que coincide, para que el tiempo de respuesta
        # no dependa de cuál acertó.
        if hmac.compare_digest(code_at(secret_b32, step), code) and step > last_used_step:
            accepted = step
    return accepted


def otpauth_uri(secret_b32, username):
    label = urllib.parse.quote(f"{ISSUER}:{username}", safe="")
    query = urllib.parse.urlencode({
        "secret": secret_b32, "issuer": ISSUER, "algorithm": "SHA1", "digits": DIGITS, "period": STEP_SECONDS,
    })
    return f"otpauth://totp/{label}?{query}"


# ------------------------------------------------ códigos de recuperación ---
_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # sin letras ni números que se confunden (i, l, o, 0, 1)


def new_recovery_codes(count=RECOVERY_CODE_COUNT):
    codes = []
    for _ in range(count):
        raw = "".join(secrets.choice(_ALPHABET) for _ in range(10))
        codes.append(f"{raw[:5]}-{raw[5:]}")
    return codes


def normalize_recovery_code(code):
    raw = "".join(ch for ch in str(code or "").lower() if ch.isalnum())
    return f"{raw[:5]}-{raw[5:]}" if len(raw) == 10 else None


def hash_recovery_code(code):
    """Hash con clave: aunque se filtre la tabla, sin PMH_2FA_KEY no se pueden probar códigos offline."""
    return hmac.new(_derived(b"recovery"), code.encode("ascii"), hashlib.sha256).hexdigest()


def looks_like_totp(code):
    digits = "".join(ch for ch in str(code or "") if ch.isdigit())
    return len(digits) == DIGITS and all(ch.isdigit() or ch.isspace() for ch in str(code))
