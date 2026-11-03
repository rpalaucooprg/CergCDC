"""
Centros de distribución fuera del CDC (Barrancas, …).

Fuente: CDC_CENTROS_BASE + /api/centrosdespacho, un servidor interno distinto
de ScadaVision que publica las celdas de los centros con la MISMA estructura
que /api/protection. Por eso se normalizan con `norm_feeder`, igual que las del
CDC: un alimentador es un alimentador, esté donde esté.

El payload NO dice a qué centro pertenece cada celda. Ese es dato de
referencia y vive en celdas.json (campo "centro"), como los nombres de línea.
Una celda que celdas.json no conoce queda en SIN_ASIGNAR y se avisa en el log:
asignarla a un centro por descarte daría totales equivocados.

Topología de Barrancas (la energía ya está contada en A17 del CDC):

    A17 (13,2 kV, CDC) → 2 elevadores 13,2/33 kV en paralelo → D7 (en la usina,
    protege el cable de 33 kV) → cable → 2 reductores 33/13,2 kV en Barrancas
    → A20, A21, A22, A23 (alimentadores de 13,2 kV)

Medido: A17 ≈ D7 (la diferencia queda en el ruido entre lecturas) y D7 supera
a la suma de A20–A23 en ~0,05 MW, las pérdidas del cable y los reductores.

Se guardan APARTE del snapshot del CDC (tabla centro_estado), a propósito:
  - los totales del CDC no cambian: sumar Barrancas a la distribución del CDC
    contaría dos veces la energía que ya sale por A17;
  - que esta fuente falle no frena la adquisición del SCADA.
Las muestras y las alarmas sí van a las mismas tablas que las del CDC
(feeder_sample, alarm_event): los Id de celda son únicos en toda la red, así
que el histórico de A20 se pide igual que el de A5.
"""
from __future__ import annotations

from typing import Any

import httpx

from . import celdas, config
from .normalize import _avg, norm_feeder

SIN_ASIGNAR = "sin_asignar"
ROLES = ("entrada", "alim", "aux", "acople")


def totales(feeders: list[dict[str, Any]]) -> dict[str, Any]:
    """Totales de un centro. Mismas claves que los del CDC donde aplican
    (distMW, auxMW, freq, vll, feedersOn…), más la entrada.

    entradaMW es lo que entra al centro y distMW lo que sale por sus
    alimentadores: la diferencia son las pérdidas entre una medición y la otra
    (en Barrancas, el cable de 33 kV y los dos reductores) más el error de
    medición. NO se suman entre sí, que sería contar dos veces la energía."""
    alim = [f for f in feeders if f["kind"] == "alim"]
    # Las no comisionadas no son "alimentadores apagados": no van en el total
    # de feedersOn/feedersTotal. Su potencia y sus alarmas sí se suman (la
    # celda es operable; si alguien la cierra, la energía es real).
    alim_com = [f for f in alim if f.get("comisionada", True)]
    aux = [f for f in feeders if f["kind"] == "aux"]
    entradas = [f for f in feeders if f["kind"] == "entrada"]
    entrada_mw = sum(f["p"] for f in entradas if f["closed"])
    dist_mw = sum(f["p"] for f in alim)
    aux_mw = sum(f["p"] for f in aux)
    live = [f for f in feeders if f["closed"] and f["vll"] > 1]
    return {
        "entradaMW": entrada_mw if entradas else None,
        "distMW": dist_mw,
        "auxMW": aux_mw,
        # Solo tiene sentido si hay entrada medida y está en servicio.
        "diff": (entrada_mw - dist_mw - aux_mw) if any(f["closed"] for f in entradas) else None,
        "freq": _avg([f["fr"] for f in live if f["fr"] > 40]),
        # Tensión de distribución: la de los alimentadores. La entrada puede
        # estar en otro nivel (D7 está en 33 kV) y promediarlas no significa nada.
        "vll": _avg([f["vll"] for f in alim if f["closed"] and f["vll"] > 1]),
        "feedersOn": len([f for f in alim_com if f["closed"]]),
        "feedersTotal": len(alim_com),
        "alarmsActive": sum(f["alarmsActiveCount"] for f in feeders),
        "alarmsUnacked": sum(f["alarmsUnacked"] for f in feeders),
    }


def procesar(crudo: list[dict[str, Any]], ts_iso: str) -> tuple[dict[str, dict], list[str]]:
    """Normaliza la respuesta de /api/centrosdespacho y la agrupa por centro.

    Devuelve ({centro: {"ts", "celdas", "totales"}}, avisos). Los avisos son
    para el log: celdas sin centro asignado, o con un Id que celdas.json da
    como del CDC (dos celdas distintas con el mismo Id romperían el histórico,
    que se guarda por Id; esas se descartan)."""
    grupos: dict[str, list[dict[str, Any]]] = {}
    avisos: list[str] = []
    for raw in crudo:
        f = norm_feeder(raw)
        cid = f["id"]
        c = celdas.centro(cid)
        if c == celdas.CDC:
            avisos.append(f"{cid}: celdas.json la da como del CDC; se descarta")
            continue
        if c is None:
            avisos.append(f"{cid}: sin centro en celdas.json; queda en {SIN_ASIGNAR}")
            c = SIN_ASIGNAR
        f["name"] = celdas.nombre(cid) or f.get("name")
        r = celdas.rol(cid)
        if r in ROLES:
            f["kind"] = r
        f["centro"] = c
        f["comisionada"] = celdas.comisionada(cid)
        grupos.setdefault(c, []).append(f)

    salida = {}
    for c, feeders in grupos.items():
        feeders.sort(key=lambda f: (f["kind"] != "entrada", _orden_id(f["id"])))
        salida[c] = {"ts": ts_iso, "celdas": feeders, "totales": totales(feeders)}
    return salida, avisos


def _orden_id(cid: str) -> tuple:
    """A2 antes que A10: orden natural por prefijo y número."""
    pre = cid.rstrip("0123456789")
    num = cid[len(pre):]
    return (pre, int(num) if num else -1)


def leer(client: httpx.Client) -> list[dict[str, Any]]:
    """Consulta la fuente. Lanza excepción si falla o si no es una lista."""
    r = client.get(f"{config.CENTROS_BASE}/api/centrosdespacho",
                   timeout=config.CENTROS_TIMEOUT)
    r.raise_for_status()
    datos = r.json()
    if not isinstance(datos, list):
        raise ValueError(f"se esperaba una lista de celdas, llegó {type(datos).__name__}")
    return datos
