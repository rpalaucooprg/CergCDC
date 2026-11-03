-- =====================================================================
-- CERG - CDC - Esquema de base de datos (historico crudo)
-- PostgreSQL 12+
--
-- Se guardan muestras crudas cada ciclo de poll. Sin politica de
-- retencion por ahora (decision: "guardar todo crudo"); ver NOTA al final.
-- =====================================================================

-- ------------------------------------------------------------------
-- Snapshot actual: una sola fila que el poller reescribe cada ciclo.
-- El web lo lee para GET /api/state y para el primer render de un SSE.
-- Guardamos el JSON ya normalizado (build_snapshot) para no re-derivar.
-- ------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS current_snapshot (
    id          SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    ts          TIMESTAMPTZ NOT NULL,
    payload     JSONB       NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ------------------------------------------------------------------
-- Trend de generacion: una fila por TG por ciclo.
-- ------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS gen_sample (
    ts          TIMESTAMPTZ NOT NULL,
    tg_id       TEXT        NOT NULL,
    p_mw        REAL,
    q_mvar      REAL,
    s_mva       REAL,
    fp          REAL,
    i_linea     REAL,
    i_neutro    REAL,
    running     BOOLEAN,
    PRIMARY KEY (ts, tg_id)
);
CREATE INDEX IF NOT EXISTS idx_gen_sample_ts ON gen_sample (ts DESC);
CREATE INDEX IF NOT EXISTS idx_gen_sample_tg_ts ON gen_sample (tg_id, ts DESC);

-- ------------------------------------------------------------------
-- Muestras de celdas de MT: una fila por celda por ciclo.
-- ------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS feeder_sample (
    ts          TIMESTAMPTZ NOT NULL,
    feeder_id   TEXT        NOT NULL,
    p_mw        REAL,
    q_mvar      REAL,
    i_max       REAL,
    v_ll        REAL,
    fp          REAL,
    fr          REAL,
    closed      BOOLEAN,
    bus         TEXT,
    state       TEXT,
    PRIMARY KEY (ts, feeder_id)
);
CREATE INDEX IF NOT EXISTS idx_feeder_sample_ts ON feeder_sample (ts DESC);
CREATE INDEX IF NOT EXISTS idx_feeder_sample_fid_ts ON feeder_sample (feeder_id, ts DESC);

-- ------------------------------------------------------------------
-- Eventos de alarma: se inserta SOLO cuando cambia el estado de una
-- alarma (activa/reconocida), no una fila por ciclo. Ver upsert en el
-- poller: se compara contra el ultimo estado conocido por (cell, bit).
-- ------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS alarm_event (
    id          BIGSERIAL PRIMARY KEY,
    ts_ingest   TIMESTAMPTZ NOT NULL DEFAULT now(),
    ts_relay    TIMESTAMPTZ,              -- fecha del rele (epoca 2000), puede ser NULL
    cell_id     TEXT        NOT NULL,
    event_bit   INTEGER     NOT NULL,
    active      BOOLEAN     NOT NULL,
    ack         BOOLEAN     NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_alarm_event_ts ON alarm_event (ts_ingest DESC);
CREATE INDEX IF NOT EXISTS idx_alarm_event_cell ON alarm_event (cell_id, event_bit);

-- Estado vigente de cada alarma por (celda, bit): permite detectar cambios
-- sin recorrer toda la tabla de eventos.
CREATE TABLE IF NOT EXISTS alarm_state (
    cell_id     TEXT    NOT NULL,
    event_bit   INTEGER NOT NULL,
    active      BOOLEAN NOT NULL,
    ack         BOOLEAN NOT NULL,
    ts_relay    TIMESTAMPTZ,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (cell_id, event_bit)
);

-- ------------------------------------------------------------------
-- Centros de distribucion fuera del CDC (Barrancas, ...).
-- Estado vigente: una fila por centro, reescrita cada ciclo. Va aparte
-- del snapshot del CDC para no alterar sus totales (la entrada de un
-- centro suele salir del propio CDC) y para que una falla de esta fuente
-- no frene la del SCADA. Sus muestras van a feeder_sample y sus alarmas
-- a alarm_event: los Id de celda son unicos en toda la red.
-- ts es el de la ultima lectura BUENA; si la fuente falla, ok=false y
-- motivo explica por que, sin borrar los ultimos datos.
-- ------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS centro_estado (
    centro      TEXT        PRIMARY KEY,
    ts          TIMESTAMPTZ NOT NULL,
    payload     JSONB       NOT NULL,
    ok          BOOLEAN     NOT NULL DEFAULT true,
    motivo      TEXT,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Centro de cada evento de alarma. Los eventos previos son todos del CDC;
-- /api/alarms sigue devolviendo solo esos salvo que se pida otro centro.
ALTER TABLE alarm_event ADD COLUMN IF NOT EXISTS centro TEXT NOT NULL DEFAULT 'CDC';
CREATE INDEX IF NOT EXISTS idx_alarm_event_centro_ts ON alarm_event (centro, ts_ingest DESC);

-- ------------------------------------------------------------------
-- Conexiones SSE activas (monitor de conexiones en tiempo real).
-- El web registra una fila al abrir un stream, refresca last_seen en cada
-- keepalive y la borra al cerrar. Vive en la base (no en memoria) porque hay
-- varios workers de gunicorn y cada uno veria solo sus propias conexiones.
-- Las filas huerfanas (cliente caido sin cierre limpio) se purgan por last_seen.
-- ------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS sse_connection (
    session_id   TEXT        PRIMARY KEY,
    ip           TEXT,
    user_agent   TEXT,
    connected_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_sse_conn_seen ON sse_connection (last_seen DESC);

-- ------------------------------------------------------------------
-- Canal de notificacion para SSE (LISTEN/NOTIFY).
-- El poller ejecuta:  NOTIFY cdc_snapshot;  al terminar cada ciclo.
-- El web hace LISTEN cdc_snapshot y reenvia por SSE.
-- No requiere tabla; se documenta aca el nombre del canal.
-- ------------------------------------------------------------------

-- =====================================================================
-- TURBINAS: datos de funcionamiento de TG3/TG4 y techo de potencia.
--
-- Fuente distinta del resto del esquema: no es ScadaVision sino el
-- servidor de la usina (/api/tg3, /api/tg4). Por eso vive en su propio
-- schema y no se mezcla con gen_sample.
-- =====================================================================

CREATE SCHEMA IF NOT EXISTS turbinas;

-- ------------------------------------------------------------------
-- Presion barometrica de estacion (QNH de SAWE menos 2,4 hPa).
-- Se guarda aparte porque su reloj es independiente: la presion se
-- refresca cada ~20 min y el SCADA cada 5 s. Un fallo del METAR no
-- frena la adquisicion ni al reves.
-- ------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS turbinas.presion (
    id              BIGSERIAL PRIMARY KEY,
    observada       TIMESTAMPTZ NOT NULL,   -- hora de la OBSERVACION, no del fetch
    p_estacion_hpa  REAL        NOT NULL,
    fuente          TEXT        NOT NULL,   -- metar | open-meteo | base
    crudo           TEXT,                   -- rawOb del METAR, para auditar
    insertada       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (observada, fuente)
);
CREATE INDEX IF NOT EXISTS idx_turb_presion_obs
    ON turbinas.presion (observada DESC);

-- ------------------------------------------------------------------
-- Estado actual: una fila por maquina, reescrita cada ciclo.
-- Guarda el registro enriquecido COMPLETO (incluido el crudo de aguas
-- arriba) para que GET /actual y /crudo no tengan que re-derivar nada.
-- El crudo no va al historico: son ~3 kB por lectura y a 5 s serian
-- ~1,5 GB/mes. Lo que hace falta para recalibrar son los INSUMOS, y esos
-- si van en turbinas.lectura como columnas.
-- ------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS turbinas.estado (
    maquina     TEXT        PRIMARY KEY,
    ts          TIMESTAMPTZ NOT NULL,
    payload     JSONB       NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ------------------------------------------------------------------
-- Historico curado: una fila por maquina por ciclo.
--
-- Lo importante no son los derivados sino los INSUMOS: guardar
-- p_estacion_hpa junto a cada muestra es lo que va a permitir reajustar
-- los coeficientes con datos propios. El historico de scada.tg3 (MySQL)
-- tiene los tags pero NO la presion, asi que por si solo no alcanza para
-- recalibrar. Por eso tambien se guarda para TG4, que todavia no tiene
-- modelo: es el dataset que hara falta el dia que se ajuste.
--
-- Los derivados se guardan igual: ocupan poco y permiten auditar que
-- mostro la herramienta en un momento dado. De ahi la columna 'modelo':
-- cuando cambien los coeficientes vas a querer saber que version vio el
-- operador ese dia.
--
-- Nombres genericos a proposito: t_escape_c es T54 en TG3 (LM2500) y T48
-- en TG4 (LM2500+). Una columna llamada t54 con valores de T48 mentiria.
-- ------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS turbinas.lectura (
    ts                  TIMESTAMPTZ NOT NULL,
    maquina             TEXT        NOT NULL,

    -- operacion, normalizada a SI (TG4 reporta en imperial aguas arriba)
    mw                  REAL,
    mvar                REAL,
    mva                 REAL,
    fp                  REAL,
    hz                  REAL,
    t_admision_c        REAL,       -- T2
    t_escape_c          REAL,       -- T54 en TG3, T48 en TG4
    ngg_rpm             REAL,       -- generador de gas
    npt_rpm             REAL,       -- turbina de potencia
    kv                  REAL,
    amp                 REAL,
    corriendo           BOOLEAN,

    -- insumo externo del modelo
    p_estacion_hpa      REAL,
    p_fuente            TEXT,
    p_observada         TIMESTAMPTZ,

    -- derivados (NULL donde la maquina no tiene modelo cargado)
    t_escape_eq_c       REAL,
    desvio_c            REAL,
    mw_t54              REAL,
    mw_ngg              REAL,
    techo_mw            REAL,
    limita              TEXT,       -- NGG | T54
    empate              BOOLEAN,    -- holgura menor que la banda del modelo
    margen_mw           REAL,
    ngg_max_rpm         REAL,

    -- calidad
    fuera_de_rango      TEXT,       -- lista separada por comas, o NULL
    degradado           BOOLEAN     NOT NULL DEFAULT false,
    motivo              TEXT,
    modelo              TEXT,       -- version de coeficientes, NULL si no hay
    PRIMARY KEY (ts, maquina)
);
CREATE INDEX IF NOT EXISTS idx_turb_lectura_maq_ts
    ON turbinas.lectura (maquina, ts DESC);
CREATE INDEX IF NOT EXISTS idx_turb_lectura_ts
    ON turbinas.lectura (ts DESC);

-- ------------------------------------------------------------------
-- Muestras utilizables para recalibrar el termino de velocidad: las que
-- estan pegadas a la consigna de NGG. La media de mw_corregida sobre
-- esta vista es la constante k_ngg del modelo (19,414 para TG3). Si se
-- corre mas de 1%, hay ensuciamiento de compresor o los VSV estan mal
-- calados. Es una consulta SQL, no un proyecto.
-- ------------------------------------------------------------------
CREATE OR REPLACE VIEW turbinas.tope_ngg AS
SELECT ts, maquina, mw, t_admision_c, p_estacion_hpa, ngg_rpm, ngg_max_rpm,
       mw / ((p_estacion_hpa / 1013.25)
             * sqrt((t_admision_c + 273.15) / 288.15)) AS mw_corregida
FROM turbinas.lectura
WHERE ngg_rpm IS NOT NULL
  AND ngg_max_rpm IS NOT NULL
  AND p_estacion_hpa IS NOT NULL
  AND mw IS NOT NULL
  AND degradado = false
  AND ngg_max_rpm - ngg_rpm < 40;

-- =====================================================================
-- NOTA sobre retencion (pendiente de decidir):
-- A ~5 s por ciclo, feeder_sample crece ~450k filas/dia y gen_sample
-- ~70k/dia. Postgres lo maneja sin problema por meses, pero conviene
-- definir a futuro una de estas estrategias:
--   (a) particionado por rango de tiempo (pg_partman / PARTITION BY RANGE)
--   (b) downsampling: crudo N dias + agregados por minuto para lo viejo
--   (c) TimescaleDB (hypertables + retention policies)
-- Por ahora: TODO CRUDO. Dejar este bloque como recordatorio.
-- =====================================================================
