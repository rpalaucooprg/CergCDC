"""
Configuración central, leída de variables de entorno.

Todas las opciones se pasan por entorno (systemd EnvironmentFile o .env),
nunca hardcodeadas. Ver deploy/cerg-cdc.env.example.
"""
from __future__ import annotations

import os


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "si", "sí", "on")


# --- SCADA ---
# ScadaVision en la red local: no depende de internet. Es el mismo servidor que
# publica https://scadavision.cooprg.net (verificado: respuestas idénticas), y
# el mismo que sirve /api/centrosdespacho.
SCADA_BASE = os.environ.get("CDC_SCADA_BASE", "http://192.168.0.31:5001").rstrip("/")
# Las fuentes locales responden en ~15 ms: 2 s de timeout es un margen de 100x
# y evita que una fuente colgada estire el ciclo muy por encima de 2,5 s.
SCADA_TIMEOUT = _float("CDC_SCADA_TIMEOUT", 2.0)
# Segundos entre ciclos. 2,5 s: medido en 12/2026, las celdas cambian cada
# ~0,5-1 s, los generadores cada ~2 s y Barrancas cada ~1,6 s, así que cada
# lectura trae datos nuevos. Ojo: el histórico crece al doble que a 5 s.
POLL_INTERVAL = _float("CDC_POLL_INTERVAL", 2.5)
POLL_MAX_BACKOFF = _float("CDC_POLL_MAX_BACKOFF", 60.0)   # backoff máximo ante fallos

# --- PostgreSQL ---
# Se acepta una URL completa o piezas sueltas.
DATABASE_URL = os.environ.get("CDC_DATABASE_URL")
if not DATABASE_URL:
    _user = os.environ.get("CDC_DB_USER", "cerg")
    _pass = os.environ.get("CDC_DB_PASSWORD", "")
    _host = os.environ.get("CDC_DB_HOST", "localhost")
    _port = os.environ.get("CDC_DB_PORT", "5432")
    _name = os.environ.get("CDC_DB_NAME", "cerg_cdc")
    # URL-encode: la clave puede tener /, +, @, : u otros caracteres reservados
    # de URL. Sin esto, la concatenación produce una URL malformada y libpq
    # interpreta mal el host (síntoma: "failed to resolve host 'cerg'").
    from urllib.parse import quote
    _u = quote(_user, safe="")
    if _pass:
        _auth = f"{_u}:{quote(_pass, safe='')}"
    else:
        _auth = _u
    DATABASE_URL = f"postgresql://{_auth}@{_host}:{_port}/{_name}"

# Canal LISTEN/NOTIFY para el fan-out de SSE.
NOTIFY_CHANNEL = os.environ.get("CDC_NOTIFY_CHANNEL", "cdc_snapshot")

# --- Retención del histórico ---
# CergCDC es un sistema de monitoreo, no un archivo: guarda los últimos N días
# y borra lo anterior a medida que avanza (ventana rodante). 0 = no borrar.
# Aplica a feeder_sample, gen_sample, alarm_event, turbinas.lectura y
# turbinas.presion; el estado vigente (snapshot, alarm_state, centro_estado,
# turbinas.estado) no se toca. Ver db.purgar_historico.
RETENCION_DIAS = _int("CDC_RETENCION_DIAS", 90)
# Cada cuántos minutos corre la purga (en un hilo aparte del poller).
RETENCION_CADA_MIN = max(1, _int("CDC_RETENCION_CADA_MIN", 60))

# --- Web ---
# Ventana por defecto del trend al cargar la página (segundos).
TREND_DEFAULT_RANGE = _int("CDC_TREND_DEFAULT_RANGE", 8 * 3600)
TREND_MAX_RANGE = _int("CDC_TREND_MAX_RANGE", 7 * 24 * 3600)
# Máximo de puntos que devuelve /api/trend (downsampling en consulta).
TREND_MAX_POINTS = _int("CDC_TREND_MAX_POINTS", 600)
# Cada cuánto el SSE manda un keepalive si no hubo snapshot (segundos).
SSE_KEEPALIVE = _float("CDC_SSE_KEEPALIVE", 20.0)

# --- Centros de distribución fuera del CDC (Barrancas, …) ---
# Servidor interno que publica las celdas de los centros con la MISMA
# estructura que /api/protection. A qué centro pertenece cada celda lo dice
# celdas.json (campo "centro"): la fuente no trae ese dato.
CENTROS_ENABLED = _bool("CDC_CENTROS_ENABLED", True)
CENTROS_BASE = os.environ.get("CDC_CENTROS_BASE", "http://192.168.0.31:5001").rstrip("/")
CENTROS_TIMEOUT = _float("CDC_CENTROS_TIMEOUT", 2.0)
# Sin una lectura buena en este tiempo, el centro se informa degradado. Vale
# también para el CDC en /api/v1/centros (snapshot que no avanza).
CENTROS_VIGENCIA_S = _int("CDC_CENTROS_VIGENCIA_S", 60)

# --- Turbinas (API de la usina: /api/tg3, /api/tg4) ---
# Servidor propio de la usina, distinto de ScadaVision. Su contrato NO se toca:
# lo consumen sistemas legacy. CergCDC es un cliente más.
TURB_ENABLED = _bool("CDC_TURB_ENABLED", True)
TURB_BASE = os.environ.get("CDC_TURB_BASE", "http://179.62.127.28:5000").rstrip("/")
TURB_TIMEOUT = _float("CDC_TURB_TIMEOUT", 2.0)
# Cada cuántos ciclos del poller se leen las turbinas. Medido en 12/2026, la
# API de la usina cambia cada ~1 s: con POLL_INTERVAL=2.5 conviene leer en
# todos los ciclos (1). Subirlo solo si aguas arriba se vuelve más lento.
TURB_EVERY = max(1, _int("CDC_TURB_EVERY", 1))
# Objetivo de T54 para el techo de TG3. Es POLÍTICA del CDC (cuidar vida de
# partes calientes), no consigna del control: el limitador real está más arriba.
# Por eso es configurable y no una constante.
TURB_OBJETIVO_T54 = _float("CDC_TURB_OBJETIVO_T54", 815.0)
# Ventana máxima que acepta el histórico de turbinas (segundos).
TURB_MAX_RANGE = _int("CDC_TURB_MAX_RANGE", 7 * 24 * 3600)

# --- Presión barométrica (insumo del modelo de techo) ---
PRESION_ICAO = os.environ.get("CDC_PRESION_ICAO", "SAWE")
PRESION_REFRESCO_MIN = _int("CDC_PRESION_REFRESCO_MIN", 20)
# Más vieja que esto y el techo no se calcula: se informa degradado.
PRESION_VIGENCIA_H = _int("CDC_PRESION_VIGENCIA_H", 3)

# --- Monitor de conexiones ---
# Contraseña para ver el monitor de conexiones (GET /api/connections). Si queda
# vacía, el endpoint responde 503: el monitor está DESACTIVADO por defecto (no
# expone datos sin contraseña).
MONITOR_PASSWORD = os.environ.get("CDC_MONITOR_PASSWORD", "")
# Una conexión SSE se considera "viva" si su last_seen es más reciente que esto.
# Se refresca en cada keepalive; con 3x el keepalive se toleran cortes breves.
SSE_STALE_SECONDS = _int("CDC_SSE_STALE_SECONDS", int(SSE_KEEPALIVE * 3))
