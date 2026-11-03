"""
API v1 de centros y alimentadores — /api/v1/centros, /api/v1/alimentadores

Todos los centros de distribución con la misma forma, el CDC incluido: una
aplicación que quiere "los alimentadores" no tiene por qué saber que los del
CDC salen del snapshot del SCADA y los de Barrancas de otra fuente.

| Ruta | Qué devuelve |
|------|--------------|
| `GET /centros`                          | Centros conocidos, con totales y vigencia |
| `GET /centros/<centro>`                 | Un centro: totales y todas sus celdas |
| `GET /centros/<centro>/alarmas?limit=`  | Últimos eventos de alarma del centro |
| `GET /alimentadores?centro=`            | Todas las celdas de todos los centros |
| `GET /alimentadores/<id>`               | Una celda, con su centro |
| `GET /alimentadores/<id>/historico?range=` | Histórico de una celda (P, Q, I máx, U, fp) |

"Alimentadores" incluye todas las celdas de cada centro; el campo `kind` dice
qué es cada una: "alim", "entrada" (la línea que alimenta el centro; D7 está
en la usina, en la cabecera del cable de 33 kV a Barrancas), "aux"
(servicios auxiliares) o "acople". Los totales NO suman entrada con
alimentadores: es la misma energía, medida al entrar y al salir.

Los nombres de centro no distinguen mayúsculas (`/centros/barrancas`).
Ningún endpoint consulta las fuentes: todo sale de PostgreSQL.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from flask import Blueprint, jsonify, request

from . import celdas, config, db

bp = Blueprint("centros_v1", __name__, url_prefix="/api/v1")


def _edad_s(ts: Any) -> int | None:
    if ts is None:
        return None
    if isinstance(ts, str):
        ts = datetime.fromisoformat(ts)
    return max(0, int((datetime.now(timezone.utc) - ts).total_seconds()))


def _armar(centro: str, fuente: str, ts: Any, ok: bool, motivo: str | None,
           celdas: list[dict[str, Any]], totales: dict[str, Any]) -> dict[str, Any]:
    """Forma común de un centro. `degradado` si la última lectura falló o si
    la última buena es más vieja que CDC_CENTROS_VIGENCIA_S."""
    edad = _edad_s(ts)
    degradado = (not ok) or edad is None or edad > config.CENTROS_VIGENCIA_S
    if degradado and not motivo:
        motivo = "sin lecturas" if edad is None else f"sin lectura nueva hace {edad} s"
    return {
        "centro": centro,
        "fuente": fuente,
        "ts": ts.isoformat() if isinstance(ts, datetime) else ts,
        "edad_s": edad,
        "degradado": degradado,
        "motivo": motivo,
        "totales": totales,
        "celdas": celdas,
    }


def _todos() -> list[dict[str, Any]]:
    salida = []
    snap = db.read_snapshot()
    if snap:
        # El CDC sale del snapshot del SCADA. Se copia cada celda: el
        # snapshot no se toca, otros endpoints lo sirven tal cual.
        salida.append(_armar(
            "CDC", "ScadaVision /api/protection", snap.get("ts"), True, None,
            [dict(f, centro="CDC", comisionada=celdas.comisionada(f["id"]))
             for f in snap.get("feeders", [])],
            snap.get("totals") or {}))
    for r in db.centro_read_todos():
        d = r["datos"]
        salida.append(_armar(
            r["centro"], "/api/centrosdespacho", r["ts"], r["ok"], r["motivo"],
            d.get("celdas", []), d.get("totales") or {}))
    return salida


def _buscar(nombre: str, centros: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next((c for c in centros if c["centro"].lower() == nombre.lower()), None)


def _no_existe(nombre: str, centros: list[dict[str, Any]]):
    return jsonify(error=f"centro desconocido: {nombre}",
                   conocidos=[c["centro"] for c in centros]), 404


@bp.get("/centros")
def listar_centros():
    """Resumen de cada centro, sin el detalle de las celdas."""
    return jsonify([
        {k: v for k, v in c.items() if k != "celdas"} | {"n_celdas": len(c["celdas"])}
        for c in _todos()
    ])


@bp.get("/centros/<nombre>")
def centro(nombre: str):
    centros = _todos()
    c = _buscar(nombre, centros)
    return jsonify(c) if c else _no_existe(nombre, centros)


@bp.get("/centros/<nombre>/alarmas")
def centro_alarmas(nombre: str):
    centros = _todos()
    c = _buscar(nombre, centros)
    if not c:
        return _no_existe(nombre, centros)
    try:
        limit = int(request.args.get("limit", 50))
    except ValueError:
        limit = 50
    limit = max(1, min(limit, 500))
    return jsonify(db.read_recent_alarms(limit, centro=c["centro"]))


@bp.get("/alimentadores")
def alimentadores():
    """Todas las celdas de todos los centros, cada una con su `centro`, más la
    vigencia de cada centro (una celda de un centro degradado trae datos
    viejos aunque su fila se vea normal)."""
    centros = _todos()
    filtro = request.args.get("centro")
    if filtro:
        c = _buscar(filtro, centros)
        if not c:
            return _no_existe(filtro, centros)
        centros = [c]
    return jsonify({
        "centros": {c["centro"]: {"ts": c["ts"], "edad_s": c["edad_s"],
                                  "degradado": c["degradado"], "motivo": c["motivo"]}
                    for c in centros},
        "alimentadores": [f for c in centros for f in c["celdas"]],
    })


def _celda(cid: str) -> tuple[dict | None, dict | None, list[str]]:
    """(centro, celda, ids conocidos). Los Id no distinguen mayúsculas."""
    conocidos = []
    for c in _todos():
        for f in c["celdas"]:
            conocidos.append(f["id"])
            if str(f["id"]).lower() == cid.lower():
                return c, f, conocidos
    return None, None, conocidos


@bp.get("/alimentadores/<cid>")
def alimentador(cid: str):
    c, f, conocidos = _celda(cid)
    if f is None:
        return jsonify(error=f"celda desconocida: {cid}", conocidas=conocidos), 404
    return jsonify({"centro": c["centro"], "ts": c["ts"], "edad_s": c["edad_s"],
                    "degradado": c["degradado"], "motivo": c["motivo"], "celda": f})


@bp.get("/alimentadores/<cid>/historico")
def alimentador_historico(cid: str):
    c, f, conocidos = _celda(cid)
    if f is None:
        return jsonify(error=f"celda desconocida: {cid}", conocidas=conocidos), 404
    try:
        rng = int(request.args.get("range", config.TREND_DEFAULT_RANGE))
    except ValueError:
        rng = config.TREND_DEFAULT_RANGE
    rng = max(60, min(rng, config.TREND_MAX_RANGE))
    datos = db.read_feeder_trend(f["id"], rng, config.TREND_MAX_POINTS)
    return jsonify(dict(datos, centro=c["centro"]))
