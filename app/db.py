"""
Capa de acceso a PostgreSQL.

Usa psycopg (v3) con un pool de conexiones. Concentra todas las escrituras
(poller) y lecturas (web) para que el SQL viva en un solo lugar.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import config

_pool: ConnectionPool | None = None


def get_pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        # client_encoding=UTF8 en kwargs fuerza la codificacion al abrir cada
        # conexion, sin depender del locale del sistema ni ejecutar un SET
        # posterior (que podria dejar la conexion en transaccion).
        _pool = ConnectionPool(
            conninfo=config.DATABASE_URL,
            min_size=1,
            max_size=8,
            kwargs={"row_factory": dict_row, "client_encoding": "UTF8"},
            open=True,
        )
    return _pool


def init_schema(schema_sql_path: str) -> None:
    """Aplica sql/schema.sql (idempotente: usa CREATE TABLE IF NOT EXISTS)."""
    with open(schema_sql_path, "r", encoding="utf-8") as fh:
        ddl = fh.read()
    with get_pool().connection() as conn:
        conn.execute(ddl)
        conn.commit()


# ------------------------------------------------------------------
# Escrituras (poller)
# ------------------------------------------------------------------
def write_snapshot(snapshot: dict[str, Any]) -> None:
    """Reescribe la fila única de current_snapshot y dispara NOTIFY."""
    ts = snapshot["ts"]
    payload = json.dumps(snapshot)
    with get_pool().connection() as conn:
        conn.execute(
            """
            INSERT INTO current_snapshot (id, ts, payload, updated_at)
            VALUES (1, %s, %s, now())
            ON CONFLICT (id) DO UPDATE
              SET ts = EXCLUDED.ts,
                  payload = EXCLUDED.payload,
                  updated_at = now()
            """,
            (ts, payload),
        )
        # pg_notify(canal, payload): la funcion SI acepta parametros enlazados.
        # El comando NOTIFY (sintaxis SQL) no admite $1, de ahi el error previo.
        conn.execute("SELECT pg_notify(%s, %s)", (config.NOTIFY_CHANNEL, ts))
        conn.commit()


def write_samples(snapshot: dict[str, Any]) -> None:
    """Inserta muestras crudas de generación y celdas para este ciclo."""
    ts = snapshot["ts"]
    gen_rows = [
        (ts, g["id"], g["pMW"], g["qMVAr"], g["sMVA"], g["fp"],
         g["iL"], g["iN"], g["running"])
        for g in snapshot["gens"]
    ]
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO gen_sample
                  (ts, tg_id, p_mw, q_mvar, s_mva, fp, i_linea, i_neutro, running)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (ts, tg_id) DO NOTHING
                """,
                gen_rows,
            )
        conn.commit()
    write_feeder_samples(ts, snapshot["feeders"])


def write_feeder_samples(ts: str, feeders: list[dict[str, Any]]) -> None:
    """Muestras crudas de celdas, del CDC o de otro centro: los Id son únicos
    en toda la red, así que comparten feeder_sample."""
    feeder_rows = [
        (ts, f["id"], f["p"], f["q"], f["imax"], f["vll"], f["fp"], f["fr"],
         f["closed"], f["bus"], f["state"])
        for f in feeders
    ]
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO feeder_sample
                  (ts, feeder_id, p_mw, q_mvar, i_max, v_ll, fp, fr, closed, bus, state)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (ts, feeder_id) DO NOTHING
                """,
                feeder_rows,
            )
        conn.commit()


def sync_alarms(snapshot: dict[str, Any]) -> int:
    """Alarmas de las celdas del CDC. Ver sync_alarms_celdas."""
    return sync_alarms_celdas(snapshot["feeders"], "CDC")


def sync_alarms_celdas(feeders: list[dict[str, Any]], centro: str) -> int:
    """Detecta cambios de alarma comparando contra alarm_state y registra un
    alarm_event solo cuando cambia (active/ack). Devuelve cuántos eventos
    nuevos se registraron. `centro` queda en cada evento para poder filtrar."""
    from .normalize import relay_datetime

    changes = 0
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            for f in feeders:
                cell = f["id"]
                for a in f.get("alarms", []):
                    bit = a.get("eventBitNumber")
                    if bit is None:
                        continue
                    active = bool(a.get("alarm_active"))
                    ack = bool(a.get("alarm_ack"))
                    ts_relay = None
                    if a.get("datetime"):
                        ts_relay = relay_datetime(a["datetime"])

                    cur.execute(
                        "SELECT active, ack FROM alarm_state WHERE cell_id=%s AND event_bit=%s",
                        (cell, bit),
                    )
                    prev = cur.fetchone()
                    if prev is None or prev["active"] != active or prev["ack"] != ack:
                        cur.execute(
                            """
                            INSERT INTO alarm_event (ts_relay, cell_id, event_bit, active, ack, centro)
                            VALUES (%s,%s,%s,%s,%s,%s)
                            """,
                            (ts_relay, cell, bit, active, ack, centro),
                        )
                        cur.execute(
                            """
                            INSERT INTO alarm_state (cell_id, event_bit, active, ack, ts_relay, updated_at)
                            VALUES (%s,%s,%s,%s,%s, now())
                            ON CONFLICT (cell_id, event_bit) DO UPDATE
                              SET active=EXCLUDED.active, ack=EXCLUDED.ack,
                                  ts_relay=EXCLUDED.ts_relay, updated_at=now()
                            """,
                            (cell, bit, active, ack, ts_relay),
                        )
                        changes += 1
        conn.commit()
    return changes


def centro_write(centro: str, datos: dict[str, Any]) -> None:
    """Estado vigente de un centro (una fila por centro, reescrita cada ciclo).
    `datos` es lo que arma centros.procesar: ts, celdas y totales."""
    with get_pool().connection() as conn:
        conn.execute(
            """
            INSERT INTO centro_estado (centro, ts, payload, ok, motivo, updated_at)
            VALUES (%s, %s, %s, true, NULL, now())
            ON CONFLICT (centro) DO UPDATE
              SET ts = EXCLUDED.ts, payload = EXCLUDED.payload,
                  ok = true, motivo = NULL, updated_at = now()
            """,
            (centro, datos["ts"], json.dumps(datos)),
        )
        conn.commit()


def centros_marcar_falla(motivo: str) -> None:
    """La fuente de los centros no respondió: se marcan todos como no ok. Los
    datos de la última lectura buena quedan, con su ts, para que se vea de
    cuándo son; no se borran ni se pisan."""
    with get_pool().connection() as conn:
        conn.execute(
            "UPDATE centro_estado SET ok = false, motivo = %s, updated_at = now()",
            (motivo[:500],),
        )
        conn.commit()


# ------------------------------------------------------------------
# Retención: ventana rodante de N días
# ------------------------------------------------------------------
# (tabla, columna de tiempo). Todas tienen índice por esa columna, así que
# encontrar lo viejo es barato. El estado vigente (current_snapshot,
# alarm_state, centro_estado, turbinas.estado) NO está acá a propósito.
_RETENCION = (
    ("feeder_sample", "ts"),
    ("gen_sample", "ts"),
    ("alarm_event", "ts_ingest"),
    ("turbinas.lectura", "ts"),
    ("turbinas.presion", "observada"),
)
_PURGA_LOTE = 20000


def purgar_historico(dias: int, seguir=lambda: True) -> dict[str, int]:
    """Borra las filas más viejas que `dias` de las tablas históricas.

    En lotes de _PURGA_LOTE filas, cada uno en su propia transacción: así no
    hay una transacción gigante que bloquee ni infle el WAL el día que haya
    mucho para borrar (por ejemplo, la primera vez). `seguir()` se consulta
    entre lotes para cortar limpio al apagar el servicio.

    El DELETE no achica los archivos: autovacuum marca el espacio como libre y
    las filas nuevas lo reusan, así que con la ventana estable el tamaño en
    disco deja de crecer. No hace falta VACUUM FULL.

    Devuelve {tabla: filas borradas}."""
    borradas: dict[str, int] = {}
    with get_pool().connection() as conn:
        for tabla, col in _RETENCION:
            total = 0
            while seguir():
                cur = conn.execute(
                    f"""
                    DELETE FROM {tabla} WHERE ctid IN (
                        SELECT ctid FROM {tabla}
                        WHERE {col} < now() - make_interval(days => %s)
                        LIMIT %s)
                    """,
                    (dias, _PURGA_LOTE),
                )
                n = cur.rowcount
                conn.commit()
                total += n
                if n < _PURGA_LOTE:
                    break
            if total:
                borradas[tabla] = total
    return borradas


# ------------------------------------------------------------------
# Lecturas (web)
# ------------------------------------------------------------------
def read_snapshot() -> dict[str, Any] | None:
    with get_pool().connection() as conn:
        row = conn.execute(
            "SELECT payload FROM current_snapshot WHERE id=1"
        ).fetchone()
    if not row:
        return None
    payload = row["payload"]
    # psycopg devuelve JSONB ya deserializado (dict); por robustez toleramos str.
    return payload if isinstance(payload, dict) else json.loads(payload)


def read_trend(range_seconds: int, max_points: int) -> dict[str, Any]:
    """Devuelve el trend de generación agrupado por TG en la ventana dada.

    Downsampling en la consulta: se agrega por buckets de tiempo con
    time_bucket casero (date_trunc no da granularidad fina, así que se usa
    aritmética sobre epoch) para no devolver más de ~max_points por serie.
    """
    since = datetime.now(timezone.utc).timestamp() - range_seconds
    # Ancho de bucket para no exceder max_points en la ventana.
    bucket = max(1, int(range_seconds / max_points))

    sql = """
        SELECT
          to_timestamp(floor(extract(epoch FROM ts) / %(bucket)s) * %(bucket)s) AS bucket_ts,
          tg_id,
          avg(p_mw)   AS p_mw,
          bool_or(running) AS running
        FROM gen_sample
        WHERE ts >= to_timestamp(%(since)s)
        GROUP BY bucket_ts, tg_id
        ORDER BY bucket_ts ASC
    """
    with get_pool().connection() as conn:
        rows = conn.execute(sql, {"bucket": bucket, "since": since}).fetchall()

    # Reorganiza a { ts: [...], series: { TGx: [p,...] } } para el front.
    ts_index: dict[str, int] = {}
    times: list[str] = []
    series: dict[str, list] = {}
    for r in rows:
        key = r["bucket_ts"].isoformat()
        if key not in ts_index:
            ts_index[key] = len(times)
            times.append(key)
        series.setdefault(r["tg_id"], [None] * 0)

    # Asegura longitud alineada por serie.
    for tg in series:
        series[tg] = [None] * len(times)
    for r in rows:
        i = ts_index[r["bucket_ts"].isoformat()]
        series[r["tg_id"]][i] = round(r["p_mw"], 4) if r["p_mw"] is not None else None

    return {"ts": times, "series": series, "bucket_seconds": bucket}


def read_feeder_trend(feeder_id: str, range_seconds: int, max_points: int) -> dict[str, Any]:
    """Devuelve el trend histórico de UNA celda en la ventana dada.

    Mismo downsampling casero que read_trend (bucket por aritmética sobre
    epoch). Devuelve varias series (P, Q, I máx, U, fp) en un solo viaje para
    que el front pueda alternar la magnitud sin re-consultar. I máx se agrega
    con max() (nos interesa el pico del bucket, no el promedio); el resto con
    avg().
    """
    since = datetime.now(timezone.utc).timestamp() - range_seconds
    bucket = max(1, int(range_seconds / max_points))

    sql = """
        SELECT
          to_timestamp(floor(extract(epoch FROM ts) / %(bucket)s) * %(bucket)s) AS bucket_ts,
          avg(p_mw)   AS p_mw,
          avg(q_mvar) AS q_mvar,
          max(i_max)  AS i_max,
          avg(v_ll)   AS v_ll,
          avg(fp)     AS fp
        FROM feeder_sample
        WHERE feeder_id = %(fid)s AND ts >= to_timestamp(%(since)s)
        GROUP BY bucket_ts
        ORDER BY bucket_ts ASC
    """
    with get_pool().connection() as conn:
        rows = conn.execute(
            sql, {"bucket": bucket, "since": since, "fid": feeder_id}
        ).fetchall()

    times: list[str] = []
    series: dict[str, list] = {"p": [], "q": [], "imax": [], "vll": [], "fp": []}

    def _r(v, nd):
        return round(v, nd) if v is not None else None

    for r in rows:
        times.append(r["bucket_ts"].isoformat())
        series["p"].append(_r(r["p_mw"], 4))
        series["q"].append(_r(r["q_mvar"], 4))
        series["imax"].append(_r(r["i_max"], 1))
        series["vll"].append(_r(r["v_ll"], 4))
        series["fp"].append(_r(r["fp"], 4))

    return {"id": feeder_id, "ts": times, "series": series, "bucket_seconds": bucket}


# ------------------------------------------------------------------
# Conexiones SSE (monitor en tiempo real)
# ------------------------------------------------------------------
def sse_register(session_id: str, ip: str | None, user_agent: str | None) -> None:
    """Registra (o refresca) una conexión SSE activa."""
    with get_pool().connection() as conn:
        conn.execute(
            """
            INSERT INTO sse_connection (session_id, ip, user_agent, connected_at, last_seen)
            VALUES (%s, %s, %s, now(), now())
            ON CONFLICT (session_id) DO UPDATE
              SET last_seen = now()
            """,
            (session_id, ip, user_agent),
        )
        conn.commit()


def sse_touch(session_id: str) -> None:
    """Marca que la conexión sigue viva (se llama en cada keepalive)."""
    with get_pool().connection() as conn:
        conn.execute(
            "UPDATE sse_connection SET last_seen = now() WHERE session_id = %s",
            (session_id,),
        )
        conn.commit()


def sse_unregister(session_id: str) -> None:
    """Elimina una conexión SSE al cerrarse limpiamente."""
    with get_pool().connection() as conn:
        conn.execute("DELETE FROM sse_connection WHERE session_id = %s", (session_id,))
        conn.commit()


def read_connections(stale_seconds: int) -> list[dict[str, Any]]:
    """Lista de conexiones SSE vivas. Purga primero las huérfanas (clientes que
    se cayeron sin cierre limpio) usando last_seen."""
    with get_pool().connection() as conn:
        conn.execute(
            "DELETE FROM sse_connection WHERE last_seen < now() - make_interval(secs => %s)",
            (stale_seconds,),
        )
        conn.commit()
        rows = conn.execute(
            """
            SELECT session_id, ip, user_agent, connected_at, last_seen
            FROM sse_connection
            ORDER BY connected_at ASC
            """
        ).fetchall()
    out = []
    for r in rows:
        out.append({
            "id": (r["session_id"] or "")[:8],
            "ip": r["ip"],
            "userAgent": r["user_agent"],
            "connectedAt": r["connected_at"].isoformat() if r["connected_at"] else None,
            "lastSeen": r["last_seen"].isoformat() if r["last_seen"] else None,
        })
    return out


# ------------------------------------------------------------------
# Turbinas (TG3/TG4): presión, estado actual e histórico curado
# ------------------------------------------------------------------
_TURB_COLS = (
    "ts", "maquina", "mw", "mvar", "mva", "fp", "hz", "t_admision_c",
    "t_escape_c", "ngg_rpm", "npt_rpm", "kv", "amp", "corriendo",
    "p_estacion_hpa", "p_fuente", "p_observada", "t_escape_eq_c", "desvio_c",
    "mw_t54", "mw_ngg", "techo_mw", "limita", "empate", "margen_mw",
    "ngg_max_rpm", "fuera_de_rango", "degradado", "motivo", "modelo",
)


def _turb_fila(reg: dict[str, Any]) -> dict[str, Any]:
    """Aplana el registro enriquecido a las columnas de turbinas.lectura."""
    op = reg.get("operacion") or {}
    pr = reg.get("presion") or {}
    te = reg.get("techo") or {}
    dg = reg.get("diagnostico") or {}
    fila = {
        "ts": reg["ts"],
        "maquina": reg["maquina"],
        "p_estacion_hpa": pr.get("p_estacion_hpa"),
        "p_fuente": pr.get("p_fuente"),
        "p_observada": pr.get("p_observada"),
        "t_escape_eq_c": dg.get("t_escape_equilibrio_c"),
        "desvio_c": dg.get("desvio_c"),
        "margen_mw": dg.get("margen_mw"),
        "ngg_max_rpm": dg.get("ngg_max_rpm"),
        "mw_t54": te.get("mw_t54"),
        "mw_ngg": te.get("mw_ngg"),
        "techo_mw": te.get("techo_mw"),
        "limita": te.get("limita"),
        "empate": te.get("empate"),
        "fuera_de_rango": ",".join(te.get("fuera_de_rango") or []) or None,
        "degradado": bool(reg.get("degradado")),
        "motivo": reg.get("motivo"),
        "modelo": te.get("modelo"),
    }
    for k in ("mw", "mvar", "mva", "fp", "hz", "t_admision_c", "t_escape_c",
              "ngg_rpm", "npt_rpm", "kv", "amp", "corriendo"):
        fila[k] = op.get(k)
    return fila


def turb_write(reg: dict[str, Any]) -> None:
    """Reescribe el estado actual de la máquina e inserta la muestra curada.

    El crudo de aguas arriba va solo en `estado` (una fila por máquina que se
    pisa); en el histórico van las columnas, que es lo que sirve para recalibrar.
    """
    cols = ", ".join(_TURB_COLS)
    marcas = ", ".join(f"%({c})s" for c in _TURB_COLS)
    with get_pool().connection() as conn:
        conn.execute(
            """
            INSERT INTO turbinas.estado (maquina, ts, payload, updated_at)
            VALUES (%s, %s, %s, now())
            ON CONFLICT (maquina) DO UPDATE
              SET ts = EXCLUDED.ts,
                  payload = EXCLUDED.payload,
                  updated_at = now()
            """,
            (reg["maquina"], reg["ts"], json.dumps(reg)),
        )
        conn.execute(
            f"INSERT INTO turbinas.lectura ({cols}) VALUES ({marcas}) "
            "ON CONFLICT (ts, maquina) DO NOTHING",
            _turb_fila(reg),
        )
        conn.commit()


def turb_read_estado(maquina: str) -> dict[str, Any] | None:
    with get_pool().connection() as conn:
        row = conn.execute(
            "SELECT payload FROM turbinas.estado WHERE maquina = %s", (maquina,)
        ).fetchone()
    if not row:
        return None
    payload = row["payload"]
    return payload if isinstance(payload, dict) else json.loads(payload)


def turb_read_historico(maquina: str, range_seconds: int,
                        max_points: int) -> dict[str, Any]:
    """Histórico curado de una máquina, con el mismo downsampling que el trend.

    El techo se agrega con min() además de avg(): para decidir cuánto cargar,
    el número útil de un bucket es el más bajo, no el promedio.
    """
    since = datetime.now(timezone.utc).timestamp() - range_seconds
    bucket = max(1, int(range_seconds / max_points))

    sql = """
        SELECT
          to_timestamp(floor(extract(epoch FROM ts) / %(bucket)s) * %(bucket)s) AS bucket_ts,
          avg(mw)             AS mw,
          avg(mvar)           AS mvar,
          avg(t_admision_c)   AS t_admision_c,
          avg(t_escape_c)     AS t_escape_c,
          avg(ngg_rpm)        AS ngg_rpm,
          avg(p_estacion_hpa) AS p_estacion_hpa,
          avg(techo_mw)       AS techo_mw,
          min(techo_mw)       AS techo_min_mw,
          avg(margen_mw)      AS margen_mw,
          bool_or(degradado)  AS degradado,
          mode() WITHIN GROUP (ORDER BY limita) AS limita
        FROM turbinas.lectura
        WHERE maquina = %(maq)s AND ts >= to_timestamp(%(since)s)
        GROUP BY bucket_ts
        ORDER BY bucket_ts ASC
    """
    with get_pool().connection() as conn:
        rows = conn.execute(
            sql, {"bucket": bucket, "since": since, "maq": maquina}
        ).fetchall()

    times: list[str] = []
    claves = ("mw", "mvar", "t_admision_c", "t_escape_c", "ngg_rpm",
              "p_estacion_hpa", "techo_mw", "techo_min_mw", "margen_mw",
              "degradado", "limita")
    series: dict[str, list] = {k: [] for k in claves}
    for r in rows:
        times.append(r["bucket_ts"].isoformat())
        for k in claves:
            v = r[k]
            series[k].append(round(v, 3) if isinstance(v, float) else v)

    return {"maquina": maquina, "ts": times, "series": series,
            "bucket_seconds": bucket, "n": len(times)}


def _turb_presion_row() -> dict[str, Any] | None:
    """Última presión ADOPTADA por el servicio.

    Se ordena por `insertada` (cuándo se guardó), no por `observada`: esa
    columna mezcla dos relojes distintos. En un METAR es la hora real de la
    observación —horaria, puede tener casi una hora— y en Open-Meteo es la hora
    del fetch, siempre "ahora". Ordenando por `observada`, una fila vieja de
    Open-Meteo se cuela por encima de un METAR que el poller sí está usando, y
    el endpoint informa una fuente distinta de la que alimentó el modelo.
    Se guarda una fila solo cuando cambia el valor adoptado, así que la última
    insertada es exactamente la que el servicio tiene en memoria.
    """
    with get_pool().connection() as conn:
        return conn.execute(
            """
            SELECT p_estacion_hpa, observada, fuente, crudo
            FROM turbinas.presion ORDER BY insertada DESC LIMIT 1
            """
        ).fetchone()


def turb_presion_ultima():
    """Última presión persistida, para el arranque en frío del ServicioPresion.

    La fuente se marca "base" a propósito: al arrancar todavía no se fue a la
    red, y quien mire el dato tiene que poder distinguir eso de una observación
    recién traída. `turb_presion_actual()` sí informa la fuente original.
    """
    from .turbinas.presion import Presion

    row = _turb_presion_row()
    if not row:
        return None
    return Presion(float(row["p_estacion_hpa"]), row["observada"], "base", row["crudo"])


def turb_presion_guardar(p) -> None:
    with get_pool().connection() as conn:
        conn.execute(
            """
            INSERT INTO turbinas.presion (observada, p_estacion_hpa, fuente, crudo)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (observada, fuente) DO NOTHING
            """,
            (p.observada, p.hpa, p.fuente, p.crudo),
        )
        conn.commit()


def turb_presion_actual() -> dict[str, Any] | None:
    """Presión vigente para exponer por API: lectura de base, sin red."""
    from .turbinas.presion import Presion

    row = _turb_presion_row()
    if not row:
        return None
    p = Presion(float(row["p_estacion_hpa"]), row["observada"],
                row["fuente"], row["crudo"])
    return {**p.como_dict(), "p_crudo": p.crudo}


def centro_read_todos() -> list[dict[str, Any]]:
    """Estado vigente de todos los centros fuera del CDC."""
    with get_pool().connection() as conn:
        rows = conn.execute(
            "SELECT centro, ts, payload, ok, motivo FROM centro_estado ORDER BY centro"
        ).fetchall()
    salida = []
    for r in rows:
        payload = r["payload"] if isinstance(r["payload"], dict) else json.loads(r["payload"])
        salida.append({"centro": r["centro"], "ts": r["ts"], "datos": payload,
                       "ok": r["ok"], "motivo": r["motivo"]})
    return salida


def read_recent_alarms(limit: int = 50, centro: str | None = "CDC") -> list[dict[str, Any]]:
    """Últimos eventos de alarma. Por defecto solo los del CDC (lo que esta
    consulta devolvía antes de que hubiera otros centros); centro=None trae
    todos. La comparación de centro no distingue mayúsculas."""
    filtro, params = "", [limit]
    if centro is not None:
        filtro, params = "WHERE lower(centro) = lower(%s)", [centro, limit]
    with get_pool().connection() as conn:
        rows = conn.execute(
            f"""
            SELECT ts_ingest, ts_relay, cell_id, event_bit, active, ack, centro
            FROM alarm_event
            {filtro}
            ORDER BY ts_ingest DESC
            LIMIT %s
            """,
            params,
        ).fetchall()
    out = []
    for r in rows:
        out.append({
            "tsIngest": r["ts_ingest"].isoformat() if r["ts_ingest"] else None,
            "tsRelay": r["ts_relay"].isoformat() if r["ts_relay"] else None,
            "cell": r["cell_id"],
            "eventBit": r["event_bit"],
            "active": r["active"],
            "ack": r["ack"],
            "centro": r["centro"],
        })
    return out
