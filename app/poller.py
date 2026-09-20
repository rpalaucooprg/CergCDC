"""
Poller — el ÚNICO proceso que habla con ScadaVision.

Bucle: consulta /api/protection y /api/genprotection cada CDC_POLL_INTERVAL
segundos, normaliza con app.normalize, persiste (snapshot + muestras crudas +
eventos de alarma) y ejecuta NOTIFY para que el web empuje por SSE.

En la misma vuelta lee la API de la usina (/api/tg3, /api/tg4), que es un
servidor distinto de ScadaVision, y persiste los datos de funcionamiento de las
turbinas junto con el techo de potencia. Va acá y no en el web por la misma
razón que el resto: un solo proceso consultando aguas arriba, sin importar
cuántos workers de Gunicorn haya.

Corre como servicio systemd independiente del web (cerg-poller.service).
Así, aunque el web tenga varios workers de Gunicorn, hay UN solo poller.
"""
from __future__ import annotations

import logging
import os
import signal
import sys
import time
from datetime import datetime, timezone

import httpx

from . import config, db
from .normalize import build_snapshot

logging.basicConfig(
    level=os.environ.get("CDC_LOG_LEVEL", "INFO"),
    format="%(asctime)s [poller] %(levelname)s %(message)s",
)
log = logging.getLogger("cerg.poller")

# httpx registra CADA request en INFO. Con 4 consultas por ciclo cada 5 s son
# ~69.000 lineas por dia que tapan las utiles (presion, degradado, alarmas) en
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


# Último estado de degradación informado por máquina. Solo para no repetir la
# misma línea cada 5 s: el detalle de cada vuelta va a DEBUG.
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
