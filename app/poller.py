"""
Poller — el ÚNICO proceso que habla con ScadaVision.

Bucle: consulta /api/protection y /api/genprotection cada CDC_POLL_INTERVAL
segundos, normaliza con app.normalize, persiste (snapshot + muestras crudas +
eventos de alarma) y ejecuta NOTIFY para que el web empuje por SSE.

En la misma vuelta lee la API de la usina (/api/tg3, /api/tg4), que es un
servidor distinto de ScadaVision, y persiste los datos de funcionamiento de las
turbinas junto con el techo de potencia. También lee las celdas de los centros
de distribución fuera del CDC (Barrancas, …; ver app/centros.py). Van acá y no
en el web por la misma razón que el resto: un solo proceso consultando aguas
arriba, sin importar cuántos workers de Gunicorn haya.

Corre como servicio systemd independiente del web (cerg-poller.service).
Así, aunque el web tenga varios workers de Gunicorn, hay UN solo poller.
"""
from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
from datetime import datetime, timezone

import httpx

from . import centros, config, db
from .normalize import build_snapshot

logging.basicConfig(
    level=os.environ.get("CDC_LOG_LEVEL", "INFO"),
    format="%(asctime)s [poller] %(levelname)s %(message)s",
)
log = logging.getLogger("cerg.poller")

# httpx registra CADA request en INFO. Con 5 consultas por ciclo cada 2,5 s son
# ~170.000 lineas por dia que tapan las utiles (presion, degradado, alarmas) en
# el journal. Se sube a WARNING: los fallos siguen quedando registrados, y el
# resultado de cada ciclo ya se loguea aca.
logging.getLogger("httpx").setLevel(logging.WARNING)

_running = True


def _stop(signum, frame):
    global _running
    log.info("señal %s recibida, deteniendo…", signum)
    _running = False


def fetch_all(client: httpx.Client) -> tuple[list, list]:
    """Consulta ambos endpoints. Lanza excepción si alguno falla."""
    r_feeders = client.get(f"{config.SCADA_BASE}/api/protection",
                           timeout=config.SCADA_TIMEOUT)
    r_feeders.raise_for_status()
    r_gens = client.get(f"{config.SCADA_BASE}/api/genprotection",
                        timeout=config.SCADA_TIMEOUT)
    r_gens.raise_for_status()
    return r_feeders.json(), r_gens.json()


def one_cycle(client: httpx.Client) -> None:
    raw_feeders, raw_gens = fetch_all(client)
    ts = datetime.now(timezone.utc)
    snapshot = build_snapshot(raw_feeders, raw_gens, ts=ts)

    db.write_samples(snapshot)      # muestras crudas (gen + celdas)
    changes = db.sync_alarms(snapshot)  # eventos de alarma (solo cambios)
    db.write_snapshot(snapshot)     # snapshot actual + NOTIFY

    t = snapshot["totals"]
    msg = (f"ok · gen {t['genMW']:.2f} MW · dist {t['distMW']:.2f} MW · "
           f"{t['gensRunning']} TG · {t['alarmsActive']} alarmas")
    if changes:
        msg += f" · {changes} cambio(s) de alarma"
    log.info(msg)


# Último resultado informado de la fuente de centros (None = todavía nada) y
# avisos ya registrados: se loguean al cambiar, no en cada vuelta.
_centros_ok: bool | None = None
_centros_avisos: set[str] = set()


def ciclo_centros(client: httpx.Client) -> None:
    """Celdas de los centros fuera del CDC: muestras, alarmas y estado."""
    global _centros_ok
    ts = datetime.now(timezone.utc).isoformat()
    try:
        crudo = centros.leer(client)
    except Exception as e:  # noqa: BLE001
        db.centros_marcar_falla(f"sin respuesta de la fuente: {e}")
        if _centros_ok is not False:
            log.warning("centros: sin respuesta de %s: %s", config.CENTROS_BASE, e)
        _centros_ok = False
        return

    grupos, avisos = centros.procesar(crudo, ts)
    for aviso in avisos:
        if aviso not in _centros_avisos:
            _centros_avisos.add(aviso)
            log.warning("centros: %s", aviso)

    cambios = 0
    for centro, datos in grupos.items():
        db.write_feeder_samples(ts, datos["celdas"])
        cambios += db.sync_alarms_celdas(datos["celdas"], centro)
        db.centro_write(centro, datos)

    resumen = " · ".join(
        f"{c} {d['totales']['distMW']:.2f} MW ({len(d['celdas'])} celdas)"
        for c, d in grupos.items())
    if _centros_ok is not True:
        log.info("centros: lectura normal · %s", resumen)
    else:
        log.debug("centros: %s", resumen)
    if cambios:
        log.info("centros: %s cambio(s) de alarma", cambios)
    _centros_ok = True


# Último estado de degradación informado por máquina. Solo para no repetir la
# misma línea en cada vuelta: el detalle va a DEBUG.
_turb_degradado: dict[str, bool] = {}


def ciclo_turbinas(ingesta) -> None:
    for reg in ingesta.leer_todas():
        db.turb_write(reg)
        _log_turbina(reg)


def _log_turbina(reg: dict) -> None:
    maq = reg["maquina"]
    mw = (reg.get("operacion") or {}).get("mw")
    techo = reg.get("techo") or {}
    detalle = f"{maq} · {mw if mw is not None else '?'} MW"
    if techo:
        detalle += f" · techo {techo['techo_mw']} MW ({techo['limita']})"
    elif not reg.get("tiene_modelo"):
        detalle += " · sin modelo de techo"

    degradado = bool(reg.get("degradado"))
    if _turb_degradado.get(maq) != degradado:
        _turb_degradado[maq] = degradado
        if degradado:
            log.warning("%s · DEGRADADO: %s", detalle, reg.get("motivo"))
        else:
            log.info("%s · datos normales", detalle)
    else:
        log.debug(detalle)


def _purga_periodica() -> None:
    """Hilo aparte: borra el histórico más viejo que CDC_RETENCION_DIAS, al
    arrancar y después cada CDC_RETENCION_CADA_MIN. Va en su propio hilo para
    que borrar (que el primer día puede ser mucho) no demore la lectura de
    las fuentes."""
    proxima = 0.0
    while _running:
        if time.monotonic() >= proxima:
            proxima = time.monotonic() + config.RETENCION_CADA_MIN * 60
            try:
                inicio = time.monotonic()
                borradas = db.purgar_historico(config.RETENCION_DIAS, lambda: _running)
                if borradas:
                    detalle = ", ".join(f"{t} {n}" for t, n in borradas.items())
                    log.info("retención %s días: borradas %s (%.1f s)",
                             config.RETENCION_DIAS, detalle, time.monotonic() - inicio)
            except Exception:  # noqa: BLE001
                log.exception("fallo de la purga de histórico")
        time.sleep(1)


def _crear_ingesta():
    """Ingesta de turbinas, o None si está deshabilitada o no se puede armar."""
    if not config.TURB_ENABLED:
        log.info("ingesta de turbinas deshabilitada (CDC_TURB_ENABLED)")
        return None
    from .turbinas.ingesta import Ingesta, crear_servicio_presion

    ingesta = Ingesta(crear_servicio_presion())
    log.info("ingesta de turbinas activa contra %s", config.TURB_BASE)
    return ingesta


def main() -> int:
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    # Esquema idempotente al arrancar (útil en primer despliegue).
    schema_path = os.path.join(os.path.dirname(__file__), "..", "sql", "schema.sql")
    schema_path = os.path.abspath(schema_path)
    try:
        db.init_schema(schema_path)
        log.info("esquema verificado")
    except Exception as e:  # noqa: BLE001
        log.error("no se pudo inicializar el esquema: %s", e)
        return 1

    backoff = config.POLL_INTERVAL
    ingesta = _crear_ingesta()
    if config.RETENCION_DIAS > 0:
        threading.Thread(target=_purga_periodica, name="purga", daemon=True).start()
        log.info("retención activa: %s días, purga cada %s min",
                 config.RETENCION_DIAS, config.RETENCION_CADA_MIN)
    else:
        log.info("retención deshabilitada (CDC_RETENCION_DIAS=0): se guarda todo")
    if config.CENTROS_ENABLED:
        log.info("lectura de centros activa contra %s", config.CENTROS_BASE)
    else:
        log.info("lectura de centros deshabilitada (CDC_CENTROS_ENABLED)")
    vuelta = 0
    try:
        with httpx.Client(headers={"Cache-Control": "no-store"}) as client:
            while _running:
                start = time.monotonic()
                try:
                    one_cycle(client)
                    backoff = config.POLL_INTERVAL  # reset tras éxito
                except Exception as e:  # noqa: BLE001
                    log.warning("fallo de ciclo: %s", e)
                    backoff = min(backoff * 1.5, config.POLL_MAX_BACKOFF)

                # Aparte del ciclo del SCADA y con su propio manejo de error:
                # que la usina no responda no debe frenar la adquisición del
                # SCADA, ni disparar el backoff de aquel.
                if ingesta is not None and vuelta % config.TURB_EVERY == 0:
                    try:
                        ciclo_turbinas(ingesta)
                    except Exception:  # noqa: BLE001
                        log.exception("fallo de ciclo de turbinas")
                # Ídem para los centros de distribución fuera del CDC.
                if config.CENTROS_ENABLED:
                    try:
                        ciclo_centros(client)
                    except Exception:  # noqa: BLE001
                        log.exception("fallo de ciclo de centros")
                vuelta += 1

                elapsed = time.monotonic() - start
                sleep_for = max(0.0, backoff - elapsed)
                # Duerme en tramos cortos para responder rápido a SIGTERM.
                while _running and sleep_for > 0:
                    chunk = min(0.5, sleep_for)
                    time.sleep(chunk)
                    sleep_for -= chunk
    finally:
        if ingesta is not None:
            ingesta.cerrar()

    log.info("poller detenido limpiamente")
    return 0


if __name__ == "__main__":
    sys.exit(main())
