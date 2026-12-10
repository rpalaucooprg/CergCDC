"""
Ingesta enriquecida de TG3/TG4.

CergCDC es un cliente más de la API de la usina: la lee sin modificarla, la
normaliza a SI, le agrega presión y techo, y persiste. Los sistemas legacy que
consumen /api/tg3 y /api/tg4 no se enteran de nada — por eso NO se toca el
contrato de esos endpoints, aunque agregarles campos parezca inocuo.

Dos cosas que este módulo asume y conviene tener presentes:

1. La API de la usina NO devuelve timestamp. Si ScadaVision se cuelga, el `.whg`
   deja de actualizarse y la API sigue respondiendo 200 con el último valor
   bueno. Sin detección, CergCDC calcularía un techo impecable sobre datos
   muertos. De ahí `_congelado()`: los tags de `Maquina.vivos` tienen ruido
   natural en el último dígito, así que varias lecturas idénticas seguidas son
   señal de tag pegado.

2. Los campos de aguas arriba se pasan TAL CUAL en `crudo`, sin renombrar ni
   reescalar. Lo normalizado y lo calculado van aparte. Cuando algo no cierre
   vas a querer ver el crudo y el derivado lado a lado.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

from .. import config
from .maquinas import CAMPOS_OPERACION, MAQUINAS, Maquina, normalizar
from .modelo import modelo_de
from .presion import Presion, ServicioPresion

log = logging.getLogger("cerg.turbinas")

# Lecturas idénticas seguidas que hacen sospechar de un tag pegado aguas arriba.
# A 2,5 s por ciclo, 6 son ~15 s sin que se mueva ni el último dígito (la
# usina cambia cada ~1 s, así que en marcha normal nunca se repite tanto).
CONGELADO_UMBRAL = 6

# Por encima de esta velocidad del generador de gas la máquina está en marcha.
# Muy por debajo del ralentí (~4900 rpm) para no depender del punto exacto.
NGG_EN_MARCHA_RPM = 1000.0


class Ingesta:
    """Lee todas las máquinas configuradas. Mantiene el estado de congelado."""

    def __init__(self, presion: ServicioPresion):
        self.presion = presion
        self._firma: dict[str, tuple] = {}
        self._repeticiones: dict[str, int] = {}
        self._cliente = httpx.Client(
            base_url=config.TURB_BASE,
            timeout=httpx.Timeout(config.TURB_TIMEOUT, connect=2.0),
            headers={"User-Agent": "CergCDC/1.0", "Cache-Control": "no-store"},
        )

    def cerrar(self) -> None:
        self._cliente.close()

    def _congelado(self, maq: Maquina, crudo: dict) -> bool:
        firma = tuple(crudo.get(t) for t in maq.vivos)
        if firma == self._firma.get(maq.id):
            self._repeticiones[maq.id] = self._repeticiones.get(maq.id, 0) + 1
        else:
            self._firma[maq.id] = firma
            self._repeticiones[maq.id] = 0
        return self._repeticiones[maq.id] >= CONGELADO_UMBRAL

    def leer(self, maq: Maquina) -> Optional[dict[str, Any]]:
        """Una lectura completa de una máquina. None si aguas arriba no sirve."""
        try:
            r = self._cliente.get(maq.ruta)
            r.raise_for_status()
            crudo: dict[str, Any] = r.json()
        except Exception as e:  # noqa: BLE001
            log.warning("%s: aguas arriba no respondió (%s)", maq.id, e)
            return None
        if not isinstance(crudo, dict) or not crudo:
            log.warning("%s: respuesta inesperada de aguas arriba", maq.id)
            return None
        return procesar(maq, crudo, self.presion.obtener(), self._congelado(maq, crudo))

    def leer_todas(self) -> list[dict[str, Any]]:
        self.presion.refrescar_si_corresponde()
        salida = []
        for maq in MAQUINAS.values():
            reg = self.leer(maq)
            if reg:
                salida.append(reg)
        return salida


def procesar(maq: Maquina, crudo: dict[str, Any], p: Optional[Presion],
             congelado: bool = False) -> dict[str, Any]:
    """Arma el registro enriquecido a partir de una respuesta cruda.

    Sin I/O: recibe todo por parámetro para poder ejercitarlo con respuestas
    guardadas, que es la única forma de validar las conversiones de unidad de
    TG4 sin depender de que la usina esté arriba.
    """
    bruto = normalizar(crudo, maq.operacion)
    _derivar_potencia_aparente(bruto)
    # Orden y claves canónicos: las dos máquinas devuelven la misma forma, con
    # null donde una no mide. `update` final para no perder en silencio un
    # campo que el mapeo declare y CAMPOS_OPERACION no liste.
    op = {k: bruto.pop(k, None) for k in CAMPOS_OPERACION}
    op.update(bruto)
    op["corriendo"] = _corriendo(op)

    reg: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "maquina": maq.id,
        "descripcion": maq.descripcion,
        "operacion": op,
        "extra": normalizar(crudo, maq.extra),
        "crudo": crudo,
        "congelado": congelado,
        "degradado": congelado,
        "motivo": "tags congelados aguas arriba" if congelado else None,
        "tiene_modelo": modelo_de(maq.id) is not None,
        "presion": p.como_dict() if p is not None else None,
        "techo": None,
        "diagnostico": None,
    }
    _calcular_techo(reg, op, p)
    return reg


def _derivar_potencia_aparente(op: dict[str, Optional[float]]) -> None:
    """Completa MVA y fp donde la máquina no los publica (TG4)."""
    mw, mvar = op.get("mw"), op.get("mvar")
    if mw is None or mvar is None:
        return
    s = math.hypot(mw, mvar)
    if op.get("mva") is None:
        op["mva"] = round(s, 3)
    if op.get("fp") is None:
        op["fp"] = round(abs(mw) / s, 3) if s > 0 else None


def _corriendo(op: dict[str, Optional[float]]) -> bool:
    ngg = op.get("ngg_rpm")
    if ngg is not None:
        return ngg > NGG_EN_MARCHA_RPM
    return (op.get("mw") or 0.0) > 0.05


def _calcular_techo(reg: dict[str, Any], op: dict[str, Optional[float]],
                    p: Optional[Presion]) -> None:
    """Agrega techo y diagnóstico al registro, si la máquina tiene modelo.

    Sin modelo (TG4 hoy) o sin presión vigente NO se estima: es preferible no
    dar un número a dar uno inventado. Se dice por qué en `motivo`.
    """
    m = modelo_de(reg["maquina"])
    if m is None:
        return

    t2 = op.get("t_admision_c")
    if t2 is None:
        reg["degradado"] = True
        reg["motivo"] = reg["motivo"] or "sin temperatura de admisión"
        return

    objetivo = config.TURB_OBJETIVO_T54
    reg["diagnostico"] = {
        "objetivo_t54_c": objetivo,
        "ngg_max_rpm": round(m.ngg_max_rpm(t2), 1),
        "ngg_corregida_rpm": (None if op.get("ngg_rpm") is None
                              else round(m.ngg_corregida_rpm(op["ngg_rpm"], t2), 1)),
    }

    if p is None or not p.vigente():
        reg["degradado"] = True
        reg["motivo"] = reg["motivo"] or "sin presión vigente"
        return

    techo = m.techo(t2, p.hpa, objetivo)
    reg["techo"] = techo.como_dict()

    mw = op.get("mw")
    t54 = op.get("t_escape_c")
    eq = None if mw is None else round(m.t54_equilibrio(mw, t2, p.hpa), 2)
    reg["diagnostico"].update({
        "t_escape_equilibrio_c": eq,
        "desvio_c": None if (eq is None or t54 is None) else round(t54 - eq, 2),
        "sensibilidad_c_mw": None if mw is None else round(m.sensibilidad_c_por_mw(mw), 2),
        "margen_mw": None if mw is None else round(techo.mw - mw, 3),
        "t2_cruce_c": _redondear(m.t2_de_cruce(p.hpa, objetivo), 2),
    })


def _redondear(v: Optional[float], nd: int) -> Optional[float]:
    return None if v is None else round(v, nd)


def crear_servicio_presion() -> ServicioPresion:
    """ServicioPresion cableado a PostgreSQL (arranque en frío y persistencia)."""
    from .. import db
    return ServicioPresion(db.turb_presion_ultima, db.turb_presion_guardar)
