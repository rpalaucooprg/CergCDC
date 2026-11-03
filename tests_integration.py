"""
Prueba de integración sin PostgreSQL.

Reemplaza la capa app.db por un doble respaldado en SQLite (misma interfaz
pública) y levanta un SCADA falso en localhost. Ejercita:
  fetch -> build_snapshot -> write_samples/sync_alarms/write_snapshot
        -> read_snapshot (/api/state) -> read_trend (/api/trend)

Y, sobre respuestas guardadas de la API de la usina:
  procesar (normalización + techo) -> _turb_fila (aplanado a columnas)

La lógica SQL específica de Postgres (LISTEN/NOTIFY, to_timestamp) se valida
aparte; acá se valida el FLUJO y la forma de los datos.
"""
import json
import sqlite3
import sys
import time
from datetime import datetime, timezone, timedelta

sys.path.insert(0, ".")
from app.normalize import build_snapshot, relay_datetime  # noqa: E402

# --- Datos de prueba (subconjunto real) ---
RAW_FEEDERS = [
    {"mode":1,"id":"A0","ir":59,"is":60,"it":61,"vrs":13.459,"vst":13.458,"vtr":13.545,"p":1.376,"q":0.255,"fr":50.039,"fPmed":0.983,"seca_cerrado":True,"secb_cerrado":False,"int52_cerrado":True,"int52_extraido":False,"pat_cerrado":False,"connection_State":0,"alarmList":[]},
    {"mode":1,"id":"A9","ir":208,"is":212,"it":211,"vrs":13.449,"vst":13.478,"vtr":13.488,"p":4.862,"q":0.986,"fr":50.039,"fPmed":0.98,"seca_cerrado":False,"secb_cerrado":True,"int52_cerrado":True,"int52_extraido":False,"pat_cerrado":False,"connection_State":0,"alarmList":[]},
    {"mode":1,"id":"A16","ir":1,"is":1,"it":0,"vrs":0,"vst":0,"vtr":0,"p":0,"q":0,"fr":0,"fPmed":1,"seca_cerrado":False,"secb_cerrado":False,"int52_cerrado":False,"int52_extraido":True,"pat_cerrado":True,"connection_State":0,"alarmList":[{"eventBitNumber":128,"alarm_active":True,"alarm_ack":False,"datetime":836386280430}]},
    {"mode":2,"id":"SA2","ir":4,"is":4,"it":4,"vrs":13.468,"vst":13.449,"vtr":13.536,"p":0.052,"q":0.086,"fr":50.048,"fPmed":0.511,"seca_cerrado":True,"secb_cerrado":False,"int52_cerrado":True,"int52_extraido":False,"pat_cerrado":False,"connection_State":0,"alarmList":[]},
    {"mode":1,"id":"AC","ir":0,"is":0,"it":0,"vrs":13.478,"vst":13.497,"vtr":13.536,"p":0,"q":0,"fr":50.042,"fPmed":0.455,"seca_cerrado":True,"secb_cerrado":True,"int52_cerrado":True,"int52_extraido":False,"pat_cerrado":False,"connection_State":0,"alarmList":[]},
]
RAW_GENS = [
    {"id":"TG1","irl":0,"isl":0.4,"itl":0,"irn":0.4,"isn":0.4,"itn":0.4,"vr":7788,"vs":7788,"vt":7788,"p":0,"q":0,"s":0,"fPmed":0,"fr":50.03,"ctRf":200,"ctRn":100,"seca_cerrado":False,"secb_cerrado":True,"int52_cerrado":True,"int52_extraido":False,"intPie_cerrado":False,"intCe_cerrado":False,"estProt_1":0,"estProt_2":0,"estProt_3":2048,"estProt_4":0,"connection_State":0},
    {"id":"TG3","irl":771,"isl":777,"itl":779.4,"irn":769.5,"isn":776.4,"itn":778.8,"vr":7776,"vs":7776,"vt":7776,"p":17204966,"q":5659825,"s":18039284,"fPmed":0.95,"fr":50.03,"ctRf":300,"ctRn":1,"seca_cerrado":False,"secb_cerrado":True,"int52_cerrado":True,"int52_extraido":False,"intPie_cerrado":True,"intCe_cerrado":False,"estProt_1":0,"estProt_2":0,"estProt_3":0,"estProt_4":0,"connection_State":0},
    {"id":"TG4","irl":0,"isl":0,"itl":0.8,"irn":1206.4,"isn":1217.2,"itn":1216,"vr":7788,"vs":7800,"vt":7788,"p":27802052,"q":6089973,"s":28344222,"fPmed":0.98,"fr":50.05,"ctRf":400,"ctRn":10,"seca_cerrado":True,"secb_cerrado":False,"int52_cerrado":True,"int52_extraido":False,"intPie_cerrado":True,"intCe_cerrado":False,"estProt_1":0,"estProt_2":0,"estProt_3":0,"estProt_4":0,"connection_State":0},
]


# --- Doble de app.db respaldado en SQLite ---
class SqliteDB:
    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE current_snapshot (id INTEGER PRIMARY KEY, ts TEXT, payload TEXT);
            CREATE TABLE gen_sample (ts TEXT, tg_id TEXT, p_mw REAL, q_mvar REAL, s_mva REAL, fp REAL, i_linea REAL, i_neutro REAL, running INTEGER, PRIMARY KEY(ts,tg_id));
            CREATE TABLE feeder_sample (ts TEXT, feeder_id TEXT, p_mw REAL, q_mvar REAL, i_max REAL, v_ll REAL, fp REAL, fr REAL, closed INTEGER, bus TEXT, state TEXT, PRIMARY KEY(ts,feeder_id));
            CREATE TABLE alarm_event (id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ingest TEXT DEFAULT (datetime('now')), ts_relay TEXT, cell_id TEXT, event_bit INTEGER, active INTEGER, ack INTEGER);
            CREATE TABLE alarm_state (cell_id TEXT, event_bit INTEGER, active INTEGER, ack INTEGER, ts_relay TEXT, PRIMARY KEY(cell_id,event_bit));
        """)
        self.notifies = 0

    def write_snapshot(self, snapshot):
        self.conn.execute("INSERT OR REPLACE INTO current_snapshot (id, ts, payload) VALUES (1, ?, ?)",
                          (snapshot["ts"], json.dumps(snapshot)))
        self.conn.commit()
        self.notifies += 1  # equivalente a NOTIFY

    def write_samples(self, snapshot):
        ts = snapshot["ts"]
        for g in snapshot["gens"]:
            self.conn.execute("INSERT OR IGNORE INTO gen_sample VALUES (?,?,?,?,?,?,?,?,?)",
                (ts, g["id"], g["pMW"], g["qMVAr"], g["sMVA"], g["fp"], g["iL"], g["iN"], int(g["running"])))
        for f in snapshot["feeders"]:
            self.conn.execute("INSERT OR IGNORE INTO feeder_sample VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (ts, f["id"], f["p"], f["q"], f["imax"], f["vll"], f["fp"], f["fr"], int(f["closed"]), f["bus"], f["state"]))
        self.conn.commit()

    def sync_alarms(self, snapshot):
        changes = 0
        for f in snapshot["feeders"]:
            for a in f.get("alarms", []):
                bit = a.get("eventBitNumber")
                if bit is None:
                    continue
                active = int(bool(a.get("alarm_active")))
                ack = int(bool(a.get("alarm_ack")))
                ts_relay = relay_datetime(a["datetime"]).isoformat() if a.get("datetime") else None
                row = self.conn.execute("SELECT active, ack FROM alarm_state WHERE cell_id=? AND event_bit=?",
                                        (f["id"], bit)).fetchone()
                if row is None or row["active"] != active or row["ack"] != ack:
                    self.conn.execute("INSERT INTO alarm_event (ts_relay,cell_id,event_bit,active,ack) VALUES (?,?,?,?,?)",
                                      (ts_relay, f["id"], bit, active, ack))
                    self.conn.execute("INSERT OR REPLACE INTO alarm_state VALUES (?,?,?,?,?)",
                                      (f["id"], bit, active, ack, ts_relay))
                    changes += 1
        self.conn.commit()
        return changes

    def read_snapshot(self):
        row = self.conn.execute("SELECT payload FROM current_snapshot WHERE id=1").fetchone()
        return json.loads(row["payload"]) if row else None

    def read_trend(self, range_seconds, max_points):
        rows = self.conn.execute("SELECT ts, tg_id, p_mw, running FROM gen_sample ORDER BY ts ASC").fetchall()
        times, ts_index, series = [], {}, {}
        for r in rows:
            if r["ts"] not in ts_index:
                ts_index[r["ts"]] = len(times); times.append(r["ts"])
            series.setdefault(r["tg_id"], {})
        for tg in series:
            series[tg] = [None]*len(times)
        for r in rows:
            series[r["tg_id"]][ts_index[r["ts"]]] = round(r["p_mw"], 4)
        return {"ts": times, "series": series, "bucket_seconds": 1}

    def read_feeder_trend(self, feeder_id, range_seconds, max_points):
        rows = self.conn.execute(
            "SELECT ts, p_mw, q_mvar, i_max, v_ll, fp FROM feeder_sample WHERE feeder_id=? ORDER BY ts ASC",
            (feeder_id,)).fetchall()
        times, series = [], {"p": [], "q": [], "imax": [], "vll": [], "fp": []}
        rnd = lambda v, nd: (round(v, nd) if v is not None else None)
        for r in rows:
            times.append(r["ts"])
            series["p"].append(rnd(r["p_mw"], 4))
            series["q"].append(rnd(r["q_mvar"], 4))
            series["imax"].append(rnd(r["i_max"], 1))
            series["vll"].append(rnd(r["v_ll"], 4))
            series["fp"].append(rnd(r["fp"], 4))
        return {"id": feeder_id, "ts": times, "series": series, "bucket_seconds": 1}

    def read_recent_alarms(self, limit=50):
        rows = self.conn.execute("SELECT * FROM alarm_event ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{"cell": r["cell_id"], "eventBit": r["event_bit"], "active": bool(r["active"]), "ack": bool(r["ack"]), "tsRelay": r["ts_relay"]} for r in rows]


def run():
    dbx = SqliteDB()
    print("=== Simulando 5 ciclos de poll ===")
    for cycle in range(5):
        ts = datetime.now(timezone.utc) + timedelta(seconds=cycle*5)
        # jitter en la potencia para simular variación
        gens = [dict(g) for g in RAW_GENS]
        gens[1]["p"] = int(17204966 * (1 + 0.01*cycle))  # TG3 sube de a poco
        snap = build_snapshot(RAW_FEEDERS, gens, ts=ts)
        dbx.write_samples(snap)
        ch = dbx.sync_alarms(snap)
        dbx.write_snapshot(snap)
        print(f"  ciclo {cycle}: gen {snap['totals']['genMW']:.2f} MW, {ch} cambios alarma, {dbx.notifies} notifies acum.")

    print("\n=== /api/state (último snapshot) ===")
    s = dbx.read_snapshot()
    assert s is not None, "read_snapshot devolvió None"
    assert len(s["gens"]) == 3 and len(s["feeders"]) == 5
    assert s["totals"]["gensRunning"] == 2
    print(f"  OK: {len(s['gens'])} gens, {len(s['feeders'])} feeders, {s['totals']['gensRunning']} en servicio")

    # Nombres de línea inyectados desde celdas.json (dato de referencia)
    by_id = {f["id"]: f for f in s["feeders"]}
    assert by_id["A0"]["name"] == "Chacra 11", by_id["A0"]["name"]
    assert by_id["A9"]["name"] == "Irigoyen", by_id["A9"]["name"]
    assert by_id["AC"]["name"] == "Acoplamiento", by_id["AC"]["name"]
    gen_by_id = {g["id"]: g for g in s["gens"]}
    assert gen_by_id["TG3"]["name"] == "Generador 3", gen_by_id["TG3"]["name"]
    print(f"  OK nombres: A0={by_id['A0']['name']!r}, A9={by_id['A9']['name']!r}, TG3={gen_by_id['TG3']['name']!r}")
    print(f"  buses A: p={s['buses']['A']['p']:.3f} MW  B: p={s['buses']['B']['p']:.3f} MW")

    print("\n=== /api/trend ===")
    tr = dbx.read_trend(3600, 600)
    assert len(tr["ts"]) == 5, f"esperaba 5 timestamps, hay {len(tr['ts'])}"
    assert set(tr["series"].keys()) == {"TG1","TG3","TG4"}
    tg3 = tr["series"]["TG3"]
    assert tg3[0] < tg3[-1], "TG3 debía crecer entre ciclos"
    print(f"  OK: {len(tr['ts'])} puntos, series {list(tr['series'].keys())}")
    print(f"  TG3 evolución: {[round(v,2) for v in tg3]}")
    print(f"  TG1 (detenido): {[round(v,2) for v in tr['series']['TG1']]}")

    print("\n=== /api/trend/feeder ===")
    ft = dbx.read_feeder_trend("A0", 3600, 600)
    assert len(ft["ts"]) == 5, f"esperaba 5 puntos para A0, hay {len(ft['ts'])}"
    assert set(ft["series"].keys()) == {"p", "q", "imax", "vll", "fp"}
    assert all(v is not None for v in ft["series"]["p"]), "A0 (en servicio) no debería tener P nula"
    assert ft["series"]["imax"][0] == 61, f"I máx de A0 debía ser 61 A, es {ft['series']['imax'][0]}"
    print(f"  OK: {len(ft['ts'])} puntos para A0 · P={[round(v,2) for v in ft['series']['p']]}")
    print(f"  I máx={ft['series']['imax']}  U={[round(v,2) for v in ft['series']['vll']]}")

    print("\n=== /api/alarms ===")
    al = dbx.read_recent_alarms()
    assert len(al) == 1, f"esperaba 1 evento (A16 bit128 sin ack), hay {len(al)}"
    assert al[0]["cell"] == "A16" and al[0]["eventBit"] == 128 and al[0]["active"] and not al[0]["ack"]
    print(f"  OK: {len(al)} evento — {al[0]['cell']} bit {al[0]['eventBit']} activa/sin-ack")
    print(f"  ts_relay decodificado: {al[0]['tsRelay']}")

    print("\n=== Alarma NO se duplica si no cambia ===")
    before = len(dbx.read_recent_alarms())
    snap = build_snapshot(RAW_FEEDERS, RAW_GENS, ts=datetime.now(timezone.utc)+timedelta(seconds=100))
    dbx.sync_alarms(snap)
    after = len(dbx.read_recent_alarms())
    assert before == after, f"la alarma se duplicó ({before} -> {after})"
    print(f"  OK: sigue habiendo {after} evento (no se duplicó)")

    print("\n=== Alarma SÍ registra un evento nuevo al reconocerse ===")
    acked = [dict(f) for f in RAW_FEEDERS]
    for f in acked:
        if f["id"] == "A16":
            f["alarmList"] = [dict(f["alarmList"][0], alarm_ack=True)]
    snap = build_snapshot(acked, RAW_GENS, ts=datetime.now(timezone.utc)+timedelta(seconds=105))
    ch = dbx.sync_alarms(snap)
    after2 = len(dbx.read_recent_alarms())
    assert ch == 1 and after2 == after + 1, f"esperaba 1 evento nuevo por ack (ch={ch})"
    print(f"  OK: {ch} evento nuevo por reconocimiento, total {after2}")

    print("\n*** TODAS LAS ASERCIONES PASARON ***")


# ======================================================================
# Turbinas: normalización, techo y aplanado a columnas.
#
# Respuestas guardadas de la API de la usina (subconjunto real: los tags
# mapeados). TG3 viene en métrico y TG4 en IMPERIAL — esa diferencia es
# justamente lo que estas aserciones cuidan.
# ======================================================================
RAW_TG3 = {
    "GMWT": 15.1, "GMVAR": 7.1, "GMVA": 16.71, "GFP": 0.905, "GFREC": 50.02,
    "TE1815": 6, "T54": 722, "SE1801": 9107, "SE1802": 3003,
    "GENV_AB": 13.41, "GENA_A": 714, "PT1804": 14.614, "HUM": 45.7,
    "TE1123": 75, "VREFT": 10050,
}
RAW_TG4 = {
    "MW": 19.43084, "Q": 3401, "F": 50.0405, "T2SEL": 45.28725,
    "T48SEL": 1338.846, "NGGSEL": 9346.279, "NPTSEL": 3003.706,
    "VAB": 13450.37, "IA": 844, "T3SEL": 788.2249, "PS3SEL": 263.4788,
    "P2SEL": 14.50957, "VSVSEL": 0, "PGASSEL": 556.0082, "WFGASDMD": 7731.42,
}


def run_turbinas():
    from app.db import _turb_fila
    from app.turbinas.ingesta import Ingesta, procesar
    from app.turbinas.maquinas import CAMPOS_OPERACION, TG3, TG4
    from app.turbinas.modelo import TG3 as MODELO_TG3
    from app.turbinas.presion import Presion

    ahora = datetime.now(timezone.utc)
    p_ok = Presion(1010.6, ahora - timedelta(minutes=20), "metar", "METAR SAWE Q1013")
    p_vieja = Presion(1010.6, ahora - timedelta(hours=5), "metar")

    print("\n=== Modelo de techo: valores de referencia del ajuste ===")
    t = MODELO_TG3.techo(7.0, 998.4)
    assert round(t.mw, 3) == 18.862, t.mw
    assert t.limita == "NGG" and t.empate, (t.limita, t.empate)
    assert round(MODELO_TG3.t2_de_cruce(998.4), 2) == 8.26
    print(f"  OK: techo {t.mw:.3f} MW, limita {t.limita}, empate {t.empate}, cruce 8,26 C")

    print("\n=== TG3: normalizacion y techo ===")
    r3 = procesar(TG3, RAW_TG3, p_ok)
    op3 = r3["operacion"]
    assert op3["mw"] == 15.1 and op3["t_admision_c"] == 6.0 and op3["t_escape_c"] == 722.0
    assert op3["corriendo"] is True
    assert r3["tiene_modelo"] is True and not r3["degradado"]
    assert r3["techo"]["techo_mw"] == 19.058, r3["techo"]
    assert r3["techo"]["limita"] == "NGG"
    # T2=6 C esta por debajo del cruce, asi que manda NGG: si esto se invierte,
    # o cambio un coeficiente o se rompio la seleccion de limitador.
    assert r3["diagnostico"]["t2_cruce_c"] > op3["t_admision_c"]
    print(f"  OK: {op3['mw']} MW, techo {r3['techo']['techo_mw']} MW "
          f"({r3['techo']['limita']}), margen {r3['diagnostico']['margen_mw']} MW")

    print("\n=== TG4: conversion de unidades imperiales ===")
    r4 = procesar(TG4, RAW_TG4, p_ok)
    op4 = r4["operacion"]
    # 45,29 F = 7,4 C. Sin convertir, 45 parece una admision plausible en C y
    # no lo es: este assert es el que evita servir ese numero.
    assert op4["t_admision_c"] == 7.4, op4["t_admision_c"]
    assert op4["t_escape_c"] == 726.0, op4["t_escape_c"]
    assert op4["mvar"] == 3.401, op4["mvar"]          # Q llega en kVAr
    assert op4["kv"] == 13.45, op4["kv"]              # VAB llega en volts
    # MVA y fp no existen como tag en TG4: se derivan de mw/mvar.
    assert op4["mva"] == 19.726 and op4["fp"] == 0.985, (op4["mva"], op4["fp"])
    assert r4["extra"]["t_descarga_comp_c"] == 420.1
    assert r4["extra"]["ps3_bar"] == 18.17
    # P2 es la presion DESPUES de los filtros: debe leer por debajo de la de
    # estacion. Esa diferencia es el indicador de filtros sucios.
    assert r4["extra"]["p_admision_hpa"] < p_ok.hpa
    print(f"  OK: T2 {op4['t_admision_c']} C (45,29 F), T48 {op4['t_escape_c']} C "
          f"(1338,8 F), caida en admision "
          f"{p_ok.hpa - r4['extra']['p_admision_hpa']:.1f} hPa")

    print("\n=== TG4 no inventa techo ===")
    assert r4["tiene_modelo"] is False
    assert r4["techo"] is None and r4["diagnostico"] is None
    print("  OK: sin modelo calibrado -> techo null (no se copian coeficientes de TG3)")

    print("\n=== Forma uniforme entre maquinas ===")
    for k in CAMPOS_OPERACION:
        assert k in op3 and k in op4, k
    assert list(op3)[:len(CAMPOS_OPERACION)] == list(CAMPOS_OPERACION)
    assert list(op4)[:len(CAMPOS_OPERACION)] == list(CAMPOS_OPERACION)
    print(f"  OK: {len(CAMPOS_OPERACION)} campos comunes, mismo orden en TG3 y TG4")

    print("\n=== Degradado sin presion vigente ===")
    r_vieja = procesar(TG3, RAW_TG3, p_vieja)
    assert r_vieja["degradado"] and r_vieja["techo"] is None
    assert r_vieja["motivo"] == "sin presión vigente", r_vieja["motivo"]
    r_sin = procesar(TG3, RAW_TG3, None)
    assert r_sin["degradado"] and r_sin["techo"] is None and r_sin["presion"] is None
    # NGG maximo solo depende de T2: se informa aunque no haya presion.
    assert r_sin["diagnostico"]["ngg_max_rpm"] > 0
    print(f"  OK: presion de 5 h -> degradado, techo null ({r_vieja['motivo']})")

    print("\n=== Deteccion de tags congelados ===")
    ing = Ingesta.__new__(Ingesta)      # sin abrir cliente HTTP
    ing._firma, ing._repeticiones = {}, {}
    vistos = [ing._congelado(TG3, RAW_TG3) for _ in range(8)]
    assert vistos[:6] == [False] * 6, vistos
    assert vistos[6] and vistos[7], vistos
    assert ing._congelado(TG3, dict(RAW_TG3, GMWT=15.2)) is False
    print(f"  OK: congelado tras 7 lecturas identicas, se limpia al cambiar GMWT")

    print("\n=== Aplanado a columnas de turbinas.lectura ===")
    # El INSERT se arma a partir de _TURB_COLS y se alimenta de _turb_fila: si
    # los dos juegos se desalinean, psycopg falla recien en produccion con un
    # parametro faltante. Que se note aca.
    from app.db import _TURB_COLS
    assert set(_turb_fila(procesar(TG3, RAW_TG3, p_ok))) == set(_TURB_COLS), (
        set(_TURB_COLS) ^ set(_turb_fila(procesar(TG3, RAW_TG3, p_ok))))
    fila = _turb_fila(r3)
    assert fila["maquina"] == "TG3" and fila["mw"] == 15.1
    assert fila["techo_mw"] == 19.058 and fila["limita"] == "NGG"
    assert fila["p_estacion_hpa"] == 1010.6 and fila["p_fuente"] == "metar"
    assert fila["modelo"] == MODELO_TG3.version
    assert fila["fuera_de_rango"] is None and fila["degradado"] is False
    fila4 = _turb_fila(r4)
    assert fila4["techo_mw"] is None and fila4["modelo"] is None
    assert fila4["t_escape_c"] == 726.0
    print(f"  OK: TG3 -> techo {fila['techo_mw']} modelo {fila['modelo']}; "
          f"TG4 -> techo None, t_escape {fila4['t_escape_c']} C")

    print("\n*** TURBINAS: TODAS LAS ASERCIONES PASARON ***")


# ======================================================================
# Centros de distribución fuera del CDC (Barrancas): normalización,
# totales y API v1. Respuesta real de /api/centrosdespacho (03/11/2026).
# ======================================================================
RAW_CENTROS = [
    {"mode":1,"id":"D7","ir":53,"is":52,"it":52,"vrs":33.863,"vst":33.84,"vtr":34.007,"p":3.005,"q":0.68,"fr":50.016,"fPmed":0.975,"seca_cerrado":True,"secb_cerrado":False,"int52_cerrado":True,"int52_indefinido":False,"int52_extraido":False,"pat_cerrado":False,"connection_State":0,"alarmList":[{"eventBitNumber":133,"alarm_active":True,"alarm_ack":True,"datetime":844527613552}]},
    {"mode":1,"id":"A21","ir":47,"is":45,"it":46,"vrs":13.401,"vst":13.392,"vtr":13.44,"p":0.968,"q":0.463,"fr":50.016,"fPmed":0.902,"seca_cerrado":True,"secb_cerrado":False,"int52_cerrado":True,"int52_indefinido":False,"int52_extraido":False,"pat_cerrado":False,"connection_State":0,"alarmList":[{"eventBitNumber":133,"alarm_active":True,"alarm_ack":True,"datetime":842460535781}]},
    {"mode":1,"id":"A22","ir":0,"is":0,"it":0,"vrs":13.42,"vst":13.44,"vtr":13.363,"p":0,"q":0,"fr":50.013,"fPmed":1,"seca_cerrado":False,"secb_cerrado":False,"int52_cerrado":False,"int52_indefinido":False,"int52_extraido":False,"pat_cerrado":False,"connection_State":0,"alarmList":[{"eventBitNumber":128,"alarm_active":True,"alarm_ack":True,"datetime":713455597398}]},
    {"mode":1,"id":"A23","ir":0,"is":0,"it":0,"vrs":13.401,"vst":13.382,"vtr":13.458,"p":0,"q":0,"fr":50.015,"fPmed":1,"seca_cerrado":False,"secb_cerrado":False,"int52_cerrado":False,"int52_indefinido":False,"int52_extraido":False,"pat_cerrado":False,"connection_State":0,"alarmList":[{"eventBitNumber":128,"alarm_active":True,"alarm_ack":False,"datetime":713451925061},{"eventBitNumber":130,"alarm_active":False,"alarm_ack":False,"datetime":713451925061},{"eventBitNumber":134,"alarm_active":False,"alarm_ack":False,"datetime":713451925061}]},
    {"mode":1,"id":"A20","ir":88,"is":90,"it":89,"vrs":13.411,"vst":13.363,"vtr":13.449,"p":1.991,"q":0.452,"fr":50.016,"fPmed":0.975,"seca_cerrado":True,"secb_cerrado":False,"int52_cerrado":True,"int52_indefinido":False,"int52_extraido":False,"pat_cerrado":False,"connection_State":0,"alarmList":[{"eventBitNumber":133,"alarm_active":True,"alarm_ack":True,"datetime":839679214873}]},
]


def run_centros():
    from app import centros, db
    from app.web import app as flask_app

    ahora = datetime.now(timezone.utc)
    ts = ahora.isoformat()

    print("\n=== Centros: agrupado por centro según celdas.json ===")
    grupos, avisos = centros.procesar(RAW_CENTROS, ts)
    assert list(grupos) == ["Barrancas"] and not avisos, (list(grupos), avisos)
    b = grupos["Barrancas"]
    ids = [f["id"] for f in b["celdas"]]
    # La entrada primero y después en orden natural (A20 antes que A21).
    assert ids == ["D7", "A20", "A21", "A22", "A23"], ids
    kinds = {f["id"]: f["kind"] for f in b["celdas"]}
    assert kinds["D7"] == "entrada" and kinds["A20"] == "alim", kinds
    assert all(f["centro"] == "Barrancas" for f in b["celdas"])
    nombres = {f["id"]: f["name"] for f in b["celdas"]}
    assert nombres["D7"] == "Troncal 33 kV CGT" and nombres["A20"] == "Cabo Domingo", nombres
    print(f"  OK: Barrancas con {ids}; D7 (33 kV, sale de la usina) es la entrada")

    print("\n=== Centros: totales sin contar dos veces la energía ===")
    t = b["totales"]
    assert t["entradaMW"] == 3.005, t["entradaMW"]
    assert round(t["distMW"], 3) == 2.959, t["distMW"]    # A20 + A21; A22/A23 abiertas
    # Lo que entra por D7 menos lo que sale por los alimentadores: pérdidas del
    # cable de 33 kV y de los reductores, más medición. Si alguien suma la
    # entrada a la distribución, esto se dispara.
    assert 0 < t["diff"] < 0.1, t["diff"]
    # A22 (Kovacik) y A23 (Santa Rosa) no están comisionadas: no cuentan como
    # alimentadores apagados.
    assert t["feedersOn"] == 2 and t["feedersTotal"] == 2, t
    noc = {f["id"] for f in b["celdas"] if not f["comisionada"]}
    assert noc == {"A22", "A23"}, noc
    assert t["alarmsUnacked"] == 1   # la de A23 sigue contando: la celda es operable
    # La tensión es la de 13,2 kV: D7 está en 33 kV y no se promedia con ellas.
    assert 13 < t["vll"] < 14, t["vll"]
    print(f"  OK: entrada {t['entradaMW']} MW · distribución {t['distMW']:.3f} MW · "
          f"diferencia {t['diff']:.3f} MW · {t['vll']:.2f} kV")

    print("\n=== Centros: celdas desconocidas o con Id del CDC ===")
    raro = dict(RAW_CENTROS[1], id="X99")
    pisado = dict(RAW_CENTROS[1], id="A5")
    g2, av2 = centros.procesar(RAW_CENTROS + [raro, pisado], ts)
    assert [f["id"] for f in g2[centros.SIN_ASIGNAR]["celdas"]] == ["X99"], g2.keys()
    assert all("A5" not in [f["id"] for f in g["celdas"]] for g in g2.values())
    assert len(av2) == 2, av2
    print(f"  OK: X99 queda en {centros.SIN_ASIGNAR}, A5 se descarta (es del CDC)")

    print("\n=== API v1: /centros y /alimentadores ===")
    snap = build_snapshot(RAW_FEEDERS, RAW_GENS, ts=ahora)
    fila_b = {"centro": "Barrancas", "ts": ahora, "datos": b, "ok": True, "motivo": None}
    llamadas = []
    orig = {k: getattr(db, k) for k in ("read_snapshot", "centro_read_todos",
                                        "read_recent_alarms", "read_feeder_trend")}
    db.read_snapshot = lambda: snap
    db.centro_read_todos = lambda: [fila_b]
    db.read_recent_alarms = lambda limit=50, centro="CDC": llamadas.append(centro) or []
    db.read_feeder_trend = lambda fid, r, m: {"id": fid, "ts": [], "series": {}}
    try:
        cli = flask_app.test_client()
        lista = cli.get("/api/v1/centros").get_json()
        assert [c["centro"] for c in lista] == ["CDC", "Barrancas"], lista
        assert all("celdas" not in c for c in lista)
        assert lista[1]["n_celdas"] == 5 and not lista[1]["degradado"]

        bar = cli.get("/api/v1/centros/barrancas").get_json()   # sin mayúscula
        assert bar["centro"] == "Barrancas" and len(bar["celdas"]) == 5
        assert cli.get("/api/v1/centros/nada").status_code == 404

        todos = cli.get("/api/v1/alimentadores").get_json()
        assert len(todos["alimentadores"]) == len(RAW_FEEDERS) + 5
        assert set(todos["centros"]) == {"CDC", "Barrancas"}
        solo = cli.get("/api/v1/alimentadores?centro=Barrancas").get_json()
        assert {f["centro"] for f in solo["alimentadores"]} == {"Barrancas"}

        a20 = cli.get("/api/v1/alimentadores/a20").get_json()
        assert a20["centro"] == "Barrancas" and a20["celda"]["id"] == "A20"
        a0 = cli.get("/api/v1/alimentadores/A0").get_json()
        assert a0["centro"] == "CDC" and a0["celda"]["name"] == "Chacra 11"
        h = cli.get("/api/v1/alimentadores/A20/historico?range=3600").get_json()
        assert h["id"] == "A20" and h["centro"] == "Barrancas"
        assert cli.get("/api/v1/alimentadores/ZZ/historico").status_code == 404
        # El CDC sale del snapshot: armar su vista no debe tocarlo.
        assert all("centro" not in f for f in snap["feeders"])
        print("  OK: 2 centros · 10 celdas · búsqueda sin mayúsculas · 404 con lista de conocidos")

        print("\n=== API v1: vigencia ===")
        fila_b.update(ts=ahora - timedelta(minutes=5))
        vieja = cli.get("/api/v1/centros/Barrancas").get_json()
        assert vieja["degradado"] and "hace 300 s" in vieja["motivo"], vieja["motivo"]
        fila_b.update(ts=ahora, ok=False, motivo="sin respuesta de la fuente")
        caida = cli.get("/api/v1/centros/Barrancas").get_json()
        assert caida["degradado"] and caida["motivo"] == "sin respuesta de la fuente"
        print(f"  OK: lectura de 5 min -> degradado ({vieja['motivo']}); fuente caída -> degradado")

        print("\n=== /api/alarms sigue siendo del CDC ===")
        cli.get("/api/alarms"); cli.get("/api/alarms?centro=todos")
        cli.get("/api/v1/centros/barrancas/alarmas")
        assert llamadas == ["CDC", None, "Barrancas"], llamadas
        print("  OK: por defecto CDC, ?centro=todos sin filtro, /centros/<c>/alarmas filtra")
    finally:
        for k, v in orig.items():
            setattr(db, k, v)

    print("\n*** CENTROS: TODAS LAS ASERCIONES PASARON ***")


if __name__ == "__main__":
    run()
    run_turbinas()
    run_centros()
