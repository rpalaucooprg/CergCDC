"""
Servicio de presión barométrica.

La presión explica casi toda la deriva diaria del modelo térmico: sin ella el
residuo medio por día iba de −4,11 a +5,12 °C; con ella, de −0,87 a +0,95, y el
RMSE cayó de 4,49 a 2,23 °C. No es un adorno: sin presión vigente el techo no se
calcula.

Tres niveles, en orden:
  1. METAR de SAWE (aviationweather.gov) — observación real, horaria
  2. Open-Meteo surface_pressure — modelo; contra 229 h de METAR dio 0,43 hPa de
     desvío estándar, o sea 0,15 °C en T54
  3. Último valor persistido en base — para arrancar sin red

El reloj de este servicio es INDEPENDIENTE del poller del SCADA: la presión se
refresca cada ~20 min y el SCADA cada 5 s. Un fallo del METAR no debe frenar la
adquisición ni al revés.
"""
from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

import httpx

from .. import config
from .modelo import presion_estacion_desde_qnh

log = logging.getLogger("cerg.turbinas.presion")

URL_METAR = "https://aviationweather.gov/api/data/metar"
URL_OPENMETEO = "https://api.open-meteo.com/v1/forecast"
LAT, LON = -53.7777, -67.7494

REFRESCO = timedelta(minutes=config.PRESION_REFRESCO_MIN)
VIGENCIA = timedelta(hours=config.PRESION_VIGENCIA_H)  # más viejo: modelo degradado
TIMEOUT = httpx.Timeout(10.0, connect=5.0)


@dataclass(frozen=True)
class Presion:
    hpa: float                      # presión de ESTACIÓN, ya descontado el QNH
    observada: datetime             # hora de la OBSERVACIÓN, no del fetch
    fuente: str                     # "metar" | "open-meteo" | "base"
    crudo: Optional[str] = None     # rawOb del METAR, para auditar

    def edad(self, ahora: Optional[datetime] = None) -> timedelta:
        return (ahora or datetime.now(timezone.utc)) - self.observada

    def vigente(self, ahora: Optional[datetime] = None) -> bool:
        return self.edad(ahora) <= VIGENCIA

    def como_dict(self) -> dict:
        return {
            "p_estacion_hpa": round(self.hpa, 2),
            "p_fuente": self.fuente,
            "p_observada": self.observada.isoformat(),
            "p_edad_s": int(self.edad().total_seconds()),
            "p_vigente": self.vigente(),
        }


def _desde_metar(cliente: httpx.Client) -> Optional[Presion]:
    r = cliente.get(URL_METAR, params={"ids": config.PRESION_ICAO, "format": "json"})
    r.raise_for_status()
    datos = r.json()
    if not datos:
        return None
    obs = datos[0]

    qnh = obs.get("altim")
    crudo = obs.get("rawOb")
    if qnh is None and crudo:                       # respaldo: parsear Qxxxx
        m = re.search(r"\bQ(\d{4})\b", crudo)
        if m:
            qnh = float(m.group(1))
    if qnh is None:
        return None

    ts = obs.get("obsTime")
    observada = (datetime.fromtimestamp(ts, timezone.utc) if ts
                 else datetime.now(timezone.utc))
    return Presion(presion_estacion_desde_qnh(float(qnh)), observada, "metar", crudo)


def _desde_openmeteo(cliente: httpx.Client) -> Optional[Presion]:
    r = cliente.get(URL_OPENMETEO, params={
        "latitude": LAT, "longitude": LON,
        "current": "surface_pressure", "timezone": "UTC",
    })
    r.raise_for_status()
    actual = (r.json() or {}).get("current") or {}
    v = actual.get("surface_pressure")
    if v is None:
        return None
    # Open-Meteo ya entrega presión de superficie: no se le resta el QNH.
    return Presion(float(v), datetime.now(timezone.utc), "open-meteo")


class ServicioPresion:
    """Cachea la última presión conocida y la refresca cada REFRESCO.

    `obtener()` nunca hace red: devuelve lo cacheado. El refresco lo dispara
    `refrescar_si_corresponde()`, que el poller llama en cada vuelta y que sale
    enseguida si todavía no toca.
    """

    def __init__(self,
                 cargar_ultima: Optional[Callable[[], Optional[Presion]]] = None,
                 guardar: Optional[Callable[[Presion], None]] = None):
        self._presion: Optional[Presion] = None
        self._proximo = datetime.min.replace(tzinfo=timezone.utc)
        self._lock = threading.Lock()
        self._cargar_ultima = cargar_ultima
        self._guardar = guardar
        if cargar_ultima:
            try:
                self._presion = cargar_ultima()
            except Exception:  # noqa: BLE001
                log.exception("no se pudo cargar la última presión de base")

    def obtener(self) -> Optional[Presion]:
        with self._lock:
            return self._presion

    def refrescar_si_corresponde(self, forzar: bool = False) -> Optional[Presion]:
        ahora = datetime.now(timezone.utc)
        with self._lock:
            if not forzar and ahora < self._proximo:
                return self._presion
            self._proximo = ahora + REFRESCO

        nueva = None
        with httpx.Client(timeout=TIMEOUT, headers={"User-Agent": "CergCDC/1.0"}) as c:
            for nombre, fn in (("metar", _desde_metar), ("open-meteo", _desde_openmeteo)):
                try:
                    nueva = fn(c)
                    if nueva:
                        break
                except Exception as e:  # noqa: BLE001
                    log.warning("presión: falló %s (%s)", nombre, e)

        if nueva is None:
            log.warning("presión: ninguna fuente respondió; se mantiene la cacheada")
            return self.obtener()

        with self._lock:
            anterior = self._presion
            self._presion = nueva
        if self._guardar and (anterior is None or anterior.observada != nueva.observada):
            try:
                self._guardar(nueva)
            except Exception:  # noqa: BLE001
                log.exception("no se pudo persistir la presión")
        log.info("presión: %.2f hPa (%s, obs %s)",
                 nueva.hpa, nueva.fuente, nueva.observada.isoformat())
        return nueva
