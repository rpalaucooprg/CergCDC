"""
API v1 de turbinas — /api/v1/turbinas/

Espacio de nombres NUEVO y versionado. `/api/tg3` y `/api/tg4` de la usina
siguen intactos: los consumen sistemas legacy y su contrato no se toca. Todo lo
que CergCDC agrega vive acá, y acá sí podemos versionar porque las aplicaciones
que lo consumen son nuestras.

Versionado desde el día uno a propósito: ahora que CergCDC le sirve a otras
aplicaciones, su contrato también hay que cuidarlo.

| Ruta | Qué devuelve |
|------|--------------|
| `GET /`                       | Máquinas conocidas y si tienen modelo de techo |
| `GET /presion`                | Presión de estación vigente |
| `GET /<maq>/actual`           | Última lectura: operación + techo + diagnóstico |
| `GET /<maq>/crudo`            | Tags de aguas arriba tal cual, sin normalizar |
| `GET /<maq>/techo`            | Solo el techo (para apps que solo piden eso) |
| `GET /<maq>/historico?range=` | Histórico curado, con downsampling |
| `GET /<maq>/simular?t2=&p=`   | Techo para condiciones arbitrarias |

Ningún endpoint consulta la usina: todo sale de PostgreSQL, que llena el poller.
"""
from __future__ import annotations

from datetime import datetime, timezone

from flask import Blueprint, jsonify, request

from .. import config, db
from .maquinas import MAQUINAS, maquina_de
from .modelo import modelo_de

bp = Blueprint("turbinas_v1", __name__, url_prefix="/api/v1/turbinas")


@bp.get("/")
def listar():
    """Qué máquinas hay y cuáles pueden dar techo.

    Si TG4 no tiene modelo, no lo tiene: no se devuelve un techo estimado con
    coeficientes de otra máquina. La LM2500+ no comparte ni el tope de NGG.
    """
    salida = []
    for maq in MAQUINAS.values():
        m = modelo_de(maq.id)
        item = {
            "maquina": maq.id,
            "descripcion": maq.descripcion,
            "tiene_modelo": m is not None,
        }
        if m is not None:
            item["modelo"] = {
                "version": m.version,
                "objetivo_t54_c": config.TURB_OBJETIVO_T54,
                "banda_mw": m.banda_mw,
                "rmse_t54_c": m.rmse_t54_c,
                "rango_mw": [m.rango_mw.minimo, m.rango_mw.maximo],
                "rango_t2_c": [m.rango_t2.minimo, m.rango_t2.maximo],
                "rango_p_hpa": [m.rango_p.minimo, m.rango_p.maximo],
                "notas": m.notas,
            }
        salida.append(item)
    return jsonify(salida)


@bp.get("/presion")
def presion():
    p = db.turb_presion_actual()
    if p is None:
        return jsonify(error="sin presión registrada todavía"), 503
    return jsonify(p)


@bp.get("/<maquina>/actual")
def actual(maquina: str):
    maq, err = _maquina(maquina)
    if err:
        return err
    reg = db.turb_read_estado(maq.id)
    if reg is None:
        return jsonify(error="sin lecturas todavía"), 503
    # El crudo se pide aparte: son ~3 kB de tags. Se excluye copiando, no
    # mutando lo que devolvió la capa de datos.
    salida = {k: v for k, v in reg.items() if k != "crudo"}
    salida["edad_s"] = _edad_s(salida.get("ts"))
    return jsonify(salida)


@bp.get("/<maquina>/crudo")
def crudo(maquina: str):
    """Tags de aguas arriba sin normalizar.

    OJO con las unidades: TG3 reporta en métrico y TG4 en imperial (°F, psia).
    Si querés números comparables entre máquinas, usá `/actual`.
    """
    maq, err = _maquina(maquina)
    if err:
        return err
    reg = db.turb_read_estado(maq.id)
    if reg is None:
        return jsonify(error="sin lecturas todavía"), 503
    return jsonify({
        "maquina": maq.id,
        "ts": reg.get("ts"),
        "edad_s": _edad_s(reg.get("ts")),
        "degradado": reg.get("degradado"),
        "crudo": reg.get("crudo") or {},
    })


@bp.get("/<maquina>/techo")
def techo(maquina: str):
    """Solo el techo de potencia, para apps que no quieren el resto.

    Devuelve 200 con `techo: null` y un `motivo` cuando la máquina tiene modelo
    pero falta un insumo (presión vieja, tags congelados). Devuelve 404 cuando
    directamente no hay modelo calibrado: es una condición distinta y conviene
    que el consumidor la distinga.
    """
    maq, err = _maquina(maquina)
    if err:
        return err
    if modelo_de(maq.id) is None:
        return jsonify(
            error=f"{maq.id} no tiene modelo de techo calibrado",
            detalle=("Los coeficientes de TG3 no sirven para otra maquina: "
                     "hace falta su propio ajuste."),
        ), 404
    reg = db.turb_read_estado(maq.id)
    if reg is None:
        return jsonify(error="sin lecturas todavía"), 503
    dg = reg.get("diagnostico") or {}
    return jsonify({
        "maquina": maq.id,
        "ts": reg.get("ts"),
        "edad_s": _edad_s(reg.get("ts")),
        "mw": (reg.get("operacion") or {}).get("mw"),
        "techo": reg.get("techo"),
        "margen_mw": dg.get("margen_mw"),
        "presion": reg.get("presion"),
        "degradado": reg.get("degradado"),
        "motivo": reg.get("motivo"),
    })


@bp.get("/<maquina>/historico")
def historico(maquina: str):
    """Histórico curado. Resuelve la limitación de la página standalone, donde
    la historia dejaba de existir al recargar."""
    maq, err = _maquina(maquina)
    if err:
        return err
    try:
        rng = int(request.args.get("range", config.TREND_DEFAULT_RANGE))
    except ValueError:
        rng = config.TREND_DEFAULT_RANGE
    rng = max(60, min(rng, config.TURB_MAX_RANGE))
    return jsonify(db.turb_read_historico(maq.id, rng, config.TREND_MAX_POINTS))


@bp.get("/<maquina>/simular")
def simular(maquina: str):
    """Techo para condiciones arbitrarias, sin tocar la base.

    Sirve para planeamiento: "¿cuánto voy a tener mañana a 4 °C con 1005 hPa?".
    `p` es presión de ESTACIÓN (QNH − 2,4), no QNH.
    """
    maq, err = _maquina(maquina)
    if err:
        return err
    m = modelo_de(maq.id)
    if m is None:
        return jsonify(error=f"{maq.id} no tiene modelo de techo calibrado"), 404
    try:
        t2 = float(request.args["t2"])
        p = float(request.args["p"])
    except (KeyError, ValueError):
        return jsonify(error="hacen falta t2 (°C) y p (hPa de estación)"), 400
    objetivo = request.args.get("objetivo", type=float) or config.TURB_OBJETIVO_T54

    t = m.techo(t2, p, objetivo)
    cruce = m.t2_de_cruce(p, objetivo)
    return jsonify({
        "maquina": maq.id,
        "t2_c": t2,
        "p_estacion_hpa": p,
        "objetivo_t54_c": objetivo,
        "ngg_max_rpm": round(m.ngg_max_rpm(t2), 1),
        "t2_cruce_c": None if cruce is None else round(cruce, 2),
        **t.como_dict(),
    })


def _maquina(nombre: str):
    maq = maquina_de(nombre)
    if maq is None:
        conocidas = ", ".join(MAQUINAS)
        return None, (jsonify(error=f"máquina desconocida: {nombre}",
                              conocidas=conocidas), 404)
    return maq, None


def _edad_s(ts_iso):
    """Segundos desde la lectura. Que el consumidor pueda ver si está vieja sin
    tener que parsear la fecha y saber en qué zona horaria vino."""
    if not ts_iso:
        return None
    try:
        ts = datetime.fromisoformat(ts_iso)
    except (TypeError, ValueError):
        return None
    return int((datetime.now(timezone.utc) - ts).total_seconds())
