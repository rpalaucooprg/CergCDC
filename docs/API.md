# API de CERG · CDC — mapa completo

Referencia de todo lo que el servicio expone. Pensada para quien escriba una
aplicación que consuma estos datos.

> **Fuente de verdad:** este archivo vive en el repo junto al código. Si algo
> acá no coincide con lo que devuelve el servidor, el código manda y este
> archivo hay que corregirlo.

- **Base:** `https://cdc.cooprg.net`
- **Verificado contra producción:** 20/09/2026 (centros y alimentadores: contra la
  fuente real el 03/11/2026, todavía no desplegados)

---

## 1. Generalidades

| Punto | Detalle |
|---|---|
| Protocolo | **Solo HTTPS.** `http://` devuelve 522 (no llega al origen). |
| Formato | JSON en todas las respuestas, incluidos los errores. |
| Métodos | `GET` (y `OPTIONS`/`HEAD`). No hay escritura: la API es de **solo lectura**. |
| Autenticación | Ninguna, salvo `/api/connections`. |
| **CORS** | **No hay cabeceras CORS.** Ver el aviso de abajo. |
| Delante | Cloudflare. |
| Fechas | ISO 8601 **en UTC** (`2026-09-20T23:37:32.102289+00:00`). Río Grande es UTC−3. |
| Decimales | Punto, no coma. El formato con coma es cosa del tablero, no de la API. |

### Aviso sobre CORS

El servidor **no envía `Access-Control-Allow-Origin`**. Una aplicación web
servida desde otro origen **no va a poder consumir esta API desde el navegador**:
el fetch se bloquea del lado del cliente.

Hay tres salidas, en orden de preferencia:

1. **Servir la app desde el mismo origen** (`cdc.cooprg.net`), como hace el
   tablero actual. No requiere ningún cambio.
2. **Consumirla desde el servidor** de la otra aplicación (backend a backend).
   CORS no aplica fuera del navegador.
3. **Habilitar CORS en el backend**, decidiendo qué orígenes se permiten. Es un
   cambio chico pero es una decisión de seguridad: hoy la API no tiene
   autenticación, así que abrirla a cualquier origen la deja consumible por
   cualquier página web.

### Ningún endpoint consulta aguas arriba

Todo sale de PostgreSQL, que llena un único poller. Consultar la API mil veces
no agrega ni una sola consulta a ScadaVision ni al servidor de la usina. Es
seguro sondear.

### Frescura del dato

El poller corre cada ~2,5 s. Los endpoints de turbinas y de centros traen
`edad_s` (segundos desde la lectura) justamente para que el consumidor pueda
decidir si el dato le sirve sin tener que parsear fechas. En los de planta,
mirá `ts`.

---

## 2. Endpoints de planta

Datos de ScadaVision: generación y distribución de 13,2 kV.

### `GET /healthz`

Chequeo de salud; verifica la base.

```json
{ "status": "ok" }
```

`503` con `{"status":"error","detail":"…"}` si la base no responde.

---

### `GET /api/celdas`

Mapeo `Id → {tipo, nombre}`. Dato de **referencia estático**, no del SCADA: los
operadores conocen las celdas por el nombre de la línea, no por el Id. Se edita
a mano en `app/celdas.json`.

```json
{ "A0": { "nombre": "Chacra 11", "tipo": "Alimentador" },
  "D7": { "nombre": "Troncal 33 kV CGT", "tipo": "Alimentador 33 kV", "centro": "Barrancas", "rol": "entrada" },
  "A22": { "nombre": "Kovacik", "tipo": "Alimentador", "centro": "Barrancas", "comisionada": false } }
```

Las celdas de otros centros traen además `centro` (sin ese campo, la celda es
del CDC) y, si hace falta, `rol` (ver §4). `comisionada: false` marca una celda
operable cuya línea todavía no está en servicio.

Los snapshots en vivo ya traen `name` inyectado, así que este endpoint es sobre
todo para consumo externo y respaldo.

---

### `GET /api/state`

Último snapshot normalizado. Es el objeto más grande de la API y el que también
viaja por SSE.

```
{ ts, totals: {…}, buses: {A,B}, gens: [ … ], feeders: [ … ] }
```

**`totals`**

| Campo | Tipo | Significado |
|---|---|---|
| `genMW` | float | Generación total |
| `distMW` | float | Distribución (solo alimentadores) |
| `auxMW` | float | Servicios auxiliares |
| `diff` | float | `genMW − distMW − auxMW`: el balance |
| `gensRunning` | int | Generadores en servicio |
| `feedersOn` / `feedersTotal` | int | Alimentadores cerrados / totales |
| `freq` | float | Frecuencia media de las celdas vivas (Hz) |
| `vll` | float | Tensión compuesta media (kV) |
| `fpMed` | float | Factor de potencia medio |
| `alarmsActive` / `alarmsUnacked` | int | Alarmas activas / sin reconocer |

**`buses`** — `A` y `B`, cada uno con `p` (MW), `q` (MVAr), `v` (kV), `fp`.

**`gens[]`** — un elemento por turbogenerador (TG1–TG4).

| Campo | Tipo | Notas |
|---|---|---|
| `id`, `name` | string | `TG1`…`TG4`; `name` de `celdas.json` |
| `bus` | `"A"` \| `"B"` \| `null` | Barra a la que está conectado |
| `running` | bool | Pie cerrado **y** 52 cerrado **y** con corriente o potencia |
| `closed`, `out` | bool | Interruptor 52 cerrado / extraído |
| `pMW`, `qMVAr`, `sMVA` | float | **Ya en MW/MVAr/MVA** (aguas arriba vienen en W/VA) |
| `fp`, `fr` | float | Factor de potencia, frecuencia |
| `iL`, `iN`, `iRef` | float | Corriente lado línea, lado neutro, y la mayor |
| `tiMismatch` | bool | Discrepancia entre juegos de TI (ver §6) |
| `vphase` | float | Tensión de fase en kV |
| `intPie`, `intCe` | bool | Pie de máquina, interruptor de campo |
| `ct`, `vt` | object | Relaciones de transformador: `{f, n}` |
| `protBits` | array[string] | Bits de protección activos, `"P1·b3"` = palabra 1, bit 3 |
| `connected` | bool | Comunicación con el relé |

> **`pMW` es 0 si `intPie` es false**, aunque el SCADA reporte otra cosa. Con la
> máquina desacoplada los TI reportan valores espurios y se fuerzan a cero en
> origen. No lo "corrijas" del lado del consumidor.

**`feeders[]`** — 22 celdas de 13,2 kV.

| Campo | Tipo | Notas |
|---|---|---|
| `id`, `name` | string | `A0`–`A17`, `SA1`, `SA2`, `AC` |
| `kind` | `"alim"` \| `"aux"` \| `"acople"` | Alimentador, servicios auxiliares, acople de barras |
| `bus` | `"A"` \| `"B"` \| `"AB"` \| `null` | `AB` = ambos seccionadores cerrados |
| `state` | `"en_servicio"` \| `"abierta"` \| `"indefinida"` | |
| `closed`, `out`, `grounded` | bool | Cerrada, extraída, puesta a tierra |
| `p`, `q` | float | **Ya en MW / MVAr** |
| `i` | array[int] | Corrientes R, S, T |
| `imax` | int | La mayor de las tres |
| `vll`, `fp`, `fr` | float | Tensión compuesta (kV), factor de potencia, frecuencia |
| `secA`, `secB` | bool | Seccionadores de barra A / B |
| `alarms` | array[object] | `alarmList` **cruda** del relé (ver §6) |
| `alarmsActiveCount`, `alarmsUnacked` | int | |
| `connected` | bool | |

`503` con `{"error":"sin datos todavía"}` si el poller no cargó nada aún.

---

### `GET /api/trend`

Trend histórico de generación por TG, con downsampling.

| Parámetro | Default | Límites |
|---|---|---|
| `range` | `28800` (8 h) | de 60 s a 604800 s (7 días) |

```json
{
  "ts": ["2026-09-20T23:27:34+00:00", "…"],
  "series": { "TG1": [0.0, …], "TG3": [16.3143, …] },
  "bucket_seconds": 1
}
```

`ts` y cada serie tienen el mismo largo y se leen por índice. Los valores son
**MW promedio** del bucket; `null` donde no hubo muestra. `bucket_seconds` lo
elige el servidor para no pasar de ~600 puntos.

---

### `GET /api/trend/feeder`

Igual que el anterior pero para **una** celda, con varias magnitudes en un solo
viaje (así el cliente alterna sin re-consultar).

| Parámetro | Obligatorio | Notas |
|---|---|---|
| `id` | **sí** | Id de celda; sin él, `400` |
| `range` | no | Igual que `/api/trend` |

```json
{ "id": "A0", "ts": [...], "series": { "p":[], "q":[], "imax":[], "vll":[], "fp":[] }, "bucket_seconds": 1 }
```

`imax` se agrega con **máximo** del bucket (interesa el pico); el resto con
promedio.

---

### `GET /api/alarms`

Últimos eventos de alarma. Se registra **solo cuando cambia** el estado, no una
fila por ciclo.

| Parámetro | Default | Límites |
|---|---|---|
| `limit` | `50` | 1 a 500 |
| `centro` | `CDC` | un centro (`Barrancas`), o `todos` |

```json
[{ "cell": "A3", "eventBit": 128, "active": false, "ack": false, "centro": "CDC",
   "tsIngest": "2026-09-16T16:37:55.802413+00:00",
   "tsRelay":  "2026-09-16T13:37:52.272000+00:00" }]
```

Sin `centro` devuelve **solo los del CDC**, igual que antes de que hubiera otros
centros. Para Barrancas: `?centro=Barrancas` o `/api/v1/centros/barrancas/alarmas`.

`tsRelay` ya viene **decodificado a UTC** (ver §6 sobre la época del relé) y
puede ser `null`. Orden: más reciente primero.

---

### `GET /api/stream` — SSE

Server-Sent Events. El servidor empuja cada snapshot nuevo; no hay que sondear.

```
Content-Type: text/event-stream

event: snapshot
data: {…mismo objeto que /api/state…}

: keepalive
```

- Manda el estado actual **apenas se conecta**, después uno por ciclo (~2,5 s).
  Cada snapshot pesa ~8 KB y viaja sin comprimir: ~290 MB por día por cliente
  conectado todo el día.
- Comentarios `: keepalive` cada 20 s para que ningún proxy corte la conexión.
- Desde el navegador: `new EventSource("/api/stream")` y escuchar `snapshot`
  (es un evento con nombre, no el `message` por defecto).

**Es la forma recomendada de seguir el estado en vivo.** Sondear `/api/state`
funciona pero agrega latencia y tráfico sin ganar nada.

---

### `GET /api/connections`

Monitor de conexiones SSE activas. **Protegido.**

- Contraseña en la cabecera `X-Monitor-Password` (nunca en la URL).
- `401` si la contraseña no coincide, `503` si el monitor está desactivado.

```json
[{ "id": "a1b2c3d4", "ip": "10.0.0.5", "userAgent": "…",
   "connectedAt": "…", "lastSeen": "…" }]
```

---

## 3. Endpoints de turbinas (`/api/v1/turbinas`)

Fuente **distinta**: el servidor de la usina (`/api/tg3`, `/api/tg4`), no
ScadaVision. Espacio de nombres **versionado**: es el contrato pensado para las
aplicaciones nuevas.

Máquinas válidas: `TG3` y `TG4` (no distingue mayúsculas). TG1 y TG2 son Fiat,
otra arquitectura, y no están.

---

### `GET /api/v1/turbinas/`

Qué máquinas hay y cuáles pueden dar techo. **Empezá por acá**: no asumas que
una máquina tiene modelo.

```json
[{
  "maquina": "TG3",
  "descripcion": "LM2500 - 20 MW",
  "tiene_modelo": true,
  "modelo": {
    "version": "tg3-v5-20260919",
    "objetivo_t54_c": 815.0,
    "banda_mw": 0.15,
    "rmse_t54_c": 2.23,
    "rango_mw":    [12.9, 19.3],
    "rango_t2_c":  [-2.0, 16.0],
    "rango_p_hpa": [988.0, 1027.0],
    "notas": "…"
  }
}]
```

`modelo` solo aparece si `tiene_modelo` es `true`.

---

### `GET /api/v1/turbinas/presion`

Presión barométrica de estación vigente. Es el insumo externo del techo.

```json
{ "p_estacion_hpa": 1012.6, "p_fuente": "metar",
  "p_observada": "2026-09-20T23:00:00+00:00",
  "p_edad_s": 2253, "p_vigente": true,
  "p_crudo": "METAR SAWE 202300Z 14006KT CAVOK 01/M06 Q1015" }
```

- `p_fuente`: `"metar"` (observación real de SAWE), `"open-meteo"` (modelo, cae
  a ~0,4 hPa del METAR) o `"base"` (último valor persistido, al arrancar).
- `p_vigente`: `false` si la observación tiene más de 3 h. Con presión no
  vigente **el techo no se calcula**.
- `p_estacion_hpa` es presión **de estación** (QNH − 2,4), no QNH.

---

### `GET /api/v1/turbinas/<maq>/actual`

La lectura completa: operación, techo y diagnóstico. **El endpoint principal.**

```
{ maquina, descripcion, ts, edad_s, tiene_modelo,
  congelado, degradado, motivo,
  operacion: {…}, extra: {…}, presion: {…},
  techo: {…} | null, diagnostico: {…} | null }
```

**`operacion`** — mismas claves para las dos máquinas, **siempre en SI**, con
`null` donde una no lo mide.

| Campo | Unidad |
|---|---|
| `mw`, `mvar`, `mva` | MW / MVAr / MVA |
| `fp` | — |
| `hz` | Hz |
| `kv`, `amp` | kV, A (fase A) |
| `t_admision_c` | °C (T2) |
| `t_escape_c` | °C (**T54 en TG3, T48 en TG4**) |
| `ngg_rpm`, `npt_rpm` | rpm (generador de gas / turbina de potencia) |
| `corriendo` | bool |

**`extra`** — normalizado pero específico de cada máquina; las claves varían.
TG4: `t_descarga_comp_c`, `ps3_bar`, `p_admision_hpa`, `vsv_grados`,
`p_gas_psi`, `caudal_gas_lbh`. TG3: `ps3_crudo` (sin unidad confirmada),
`humedad_pct`, `t_cojinetes_c`.

**`techo`** (`null` si no hay modelo o falta un insumo)

| Campo | Significado |
|---|---|
| `techo_mw` | **El número**: potencia máxima antes de entrar en control |
| `limita` | `"NGG"` o `"T54"`: cuál de los dos ata |
| `mw_t54`, `mw_ngg` | Cada límite por separado |
| `holgura_mw` | Distancia entre ambos |
| `banda_mw` | Incertidumbre del ajuste (±0,15 MW) |
| `empate` | `true` si la holgura entra en la banda: **no afirmes cuál manda** |
| `fuera_de_rango` | Lista de `"T2"`, `"P"`, `"MW"` fuera del rango de calibración |
| `modelo` | Versión de coeficientes que produjo este número |

**`diagnostico`** — `objetivo_t54_c`, `ngg_max_rpm`, `ngg_corregida_rpm`,
`t_escape_equilibrio_c`, `desvio_c`, `sensibilidad_c_mw`, `margen_mw`,
`t2_cruce_c`.

> No trae `crudo`: para eso está `/crudo`.

---

### `GET /api/v1/turbinas/<maq>/techo`

Solo el techo, para aplicaciones que no quieren el resto.

```json
{ "maquina": "TG3", "ts": "…", "edad_s": 2, "mw": 16.7,
  "techo": { … }, "margen_mw": 2.328, "presion": { … },
  "degradado": false, "motivo": null }
```

- `200` con `techo: null` y un `motivo` → la máquina **tiene** modelo pero falta
  un insumo (presión vieja, tags congelados).
- `404` → la máquina **no tiene** modelo calibrado. Es una condición distinta y
  conviene distinguirla.

---

### `GET /api/v1/turbinas/<maq>/crudo`

Los tags de aguas arriba **tal cual**, sin renombrar ni reescalar. 80 tags en
TG3, 146 en TG4.

```json
{ "maquina": "TG4", "ts": "…", "edad_s": 3, "degradado": false,
  "crudo": { "T2SEL": 45.28725, "T48SEL": 1338.846, "…": 0 } }
```

> **Ojo con las unidades.** TG3 reporta en métrico y **TG4 en imperial** (°F,
> psia, kVAr, volts). Si querés números comparables entre máquinas usá
> `/actual`, no esto. Este endpoint es para diagnóstico y auditoría.

---

### `GET /api/v1/turbinas/<maq>/historico`

Histórico curado, con el mismo downsampling que los trends de planta.

| Parámetro | Default | Límites |
|---|---|---|
| `range` | `28800` (8 h) | de 60 s a 604800 s (7 días) |

```json
{ "maquina": "TG3", "n": 119, "bucket_seconds": 1,
  "ts": [...],
  "series": { "mw":[], "mvar":[], "t_admision_c":[], "t_escape_c":[],
              "ngg_rpm":[], "p_estacion_hpa":[], "techo_mw":[],
              "techo_min_mw":[], "margen_mw":[], "limita":[], "degradado":[] } }
```

- En TG4 las series de techo (`techo_mw`, `techo_min_mw`, `margen_mw`,
  `limita`) vienen **todas en `null`**: no tiene modelo. Las de operación sí
  traen datos.
- `techo_mw` es el promedio del bucket y `techo_min_mw` el mínimo. **Para
  decidir cuánto cargar, el número útil es el mínimo.**
- `limita` se agrega por moda del bucket.

---

### `GET /api/v1/turbinas/<maq>/simular`

Techo para condiciones arbitrarias, sin tocar la base. Para planeamiento:
*"¿cuánto voy a tener mañana a 4 °C con 1005 hPa?"*.

| Parámetro | Obligatorio | Notas |
|---|---|---|
| `t2` | **sí** | Temperatura de admisión en °C |
| `p` | **sí** | Presión **de estación** en hPa (QNH − 2,4), no QNH |
| `objetivo` | no | Objetivo de T54 en °C; por defecto el configurado (815) |

Devuelve los campos de `techo` más `maquina`, `t2_c`, `p_estacion_hpa`,
`objetivo_t54_c`, `ngg_max_rpm` y `t2_cruce_c`.

`400` si faltan `t2` o `p`; `404` si la máquina no tiene modelo.

---

## 4. Centros y alimentadores (`/api/v1`)

Las celdas de **todos los centros de distribución**, el CDC incluido, con la
misma forma. Una aplicación que quiere "los alimentadores" no tiene que saber
que los del CDC salen de ScadaVision y los de Barrancas de otra fuente.

| Centro | Celdas | Fuente |
|---|---|---|
| `CDC` | `A0`–`A17`, `SA1`, `SA2`, `AC` | ScadaVision `/api/protection` |
| `Barrancas` | `D7` (entrada 33 kV), `A20`–`A23` | servidor interno `/api/centrosdespacho` |

Barrancas se alimenta del CDC:

```
A17 (13,2 kV, CDC) → 2 elevadores 13,2/33 kV → D7 (en la usina) → cable 33 kV
  → 2 reductores 33/13,2 kV en Barrancas → A20, A21, A22, A23
```

D7 figura en Barrancas porque es su alimentación, aunque su interruptor está en
la usina, en la cabecera del cable.

Los nombres de centro y los Id de celda **no distinguen mayúsculas**. A qué
centro pertenece cada celda lo dice `celdas.json`: la fuente de Barrancas no
trae ese dato.

### Forma de un centro

| Campo | Tipo | Qué es |
|---|---|---|
| `centro` | string | `CDC`, `Barrancas`, … |
| `fuente` | string | De dónde salen los datos |
| `ts`, `edad_s` | string, int | Última lectura **buena** y su antigüedad en segundos |
| `degradado` | bool | La última lectura falló, o la buena tiene más de 60 s |
| `motivo` | string \| `null` | Por qué está degradado |
| `totales` | object | Ver abajo |
| `celdas` | array | Celdas con la forma de `/api/state` (`feeders[]`), más `centro` |

`totales` usa las mismas claves que los del CDC donde aplican (`distMW`,
`auxMW`, `freq`, `vll`, `feedersOn`, `feedersTotal`, `alarmsActive`,
`alarmsUnacked`). Los centros fuera del CDC agregan:

| Campo | Qué es |
|---|---|
| `entradaMW` | Potencia que **entra** al centro (D7 en Barrancas); `null` si no tiene entrada medida |
| `diff` | `entradaMW − distMW − auxMW`: pérdidas entre las dos mediciones más error de medición. En Barrancas, cable de 33 kV + reductores: ~0,05 MW |

En el CDC, `totales` es el mismo objeto que `/api/state` → `totals` (con
`genMW`, y `diff` = generación − distribución).

**`kind` de cada celda:** `alim` (alimentador), `entrada` (la línea que
alimenta el centro), `aux` (servicios auxiliares) o `acople`. Las entradas no
se cuentan en `distMW` ni en `feedersOn`.

**`comisionada`** (bool, en todas las celdas de `/api/v1`): `false` en A22
(Kovacik) y A23 (Santa Rosa), cuyas líneas todavía no están en servicio
aunque la celda es operable. No cuentan en `feedersOn`/`feedersTotal`; su
potencia y sus alarmas sí se suman.

### `GET /api/v1/centros`

Resumen de cada centro: la forma de arriba **sin** `celdas`, con `n_celdas`.

```json
[{ "centro": "CDC", "edad_s": 2, "degradado": false, "n_celdas": 21, "totales": {…}, … },
 { "centro": "Barrancas", "edad_s": 3, "degradado": false, "n_celdas": 5,
   "totales": { "entradaMW": 3.111, "distMW": 3.058, "diff": 0.053, "vll": 13.41,
                "feedersOn": 2, "feedersTotal": 4, … }, … }]
```

### `GET /api/v1/centros/<centro>`

Un centro completo, con sus celdas. `404` con `conocidos` si no existe.

### `GET /api/v1/centros/<centro>/alarmas`

Últimos eventos de alarma del centro, misma forma y `limit` que `/api/alarms`.

### `GET /api/v1/alimentadores`

Todas las celdas de todos los centros. `?centro=` filtra.

```json
{ "centros": { "CDC": { "ts": "…", "edad_s": 2, "degradado": false, "motivo": null },
               "Barrancas": { … } },
  "alimentadores": [ { "id": "A0", "centro": "CDC", "kind": "alim", "p": 0.9, … },
                     { "id": "D7", "centro": "Barrancas", "kind": "entrada", "p": 3.111, … } ] }
```

La vigencia va por centro: una celda de un centro degradado trae datos viejos
aunque la fila se vea normal.

### `GET /api/v1/alimentadores/<id>`

Una celda: `{centro, ts, edad_s, degradado, motivo, celda}`. `404` con
`conocidas` si el Id no existe.

### `GET /api/v1/alimentadores/<id>/historico`

Igual que `/api/trend/feeder` (mismos parámetros y forma), más `centro`. Sirve
para cualquier centro: `/api/trend/feeder?id=A20` también funciona.

---

## 5. Códigos de error

Todos devuelven JSON con al menos `error`.

| Código | Cuándo |
|---|---|
| `400` | Falta un parámetro obligatorio o no es numérico |
| `401` | Contraseña incorrecta en `/api/connections` |
| `404` | Máquina, centro o celda desconocidos, o máquina sin modelo en `/techo` y `/simular` |
| `503` | Todavía no hay datos, o la base no responde |
| `522` | Usaste `http://` en vez de `https://` (lo devuelve Cloudflare) |

En el `404` por máquina o celda desconocida viene `conocidas` con la lista
válida; por centro desconocido, `conocidos`.

---

## 6. Cosas que conviene saber antes de consumirla

Cada una de estas costó descubrirla. Si tu aplicación las ignora, va a mostrar
números creíbles y equivocados.

1. **TG4 reporta en unidades imperiales.** `T2SEL` = 45,3 **°F** = 7,4 °C.
   Cuarenta y cinco pasa perfectamente por una temperatura de admisión en °C, y
   no lo es. `/actual` ya lo convierte; `/crudo` no.

2. **`t_escape_c` no es el mismo tag en las dos máquinas.** Es T54 en TG3
   (LM2500) y T48 en TG4 (LM2500+). Son comparables como "temperatura de gases",
   pero no son la misma medición.

3. **TG4 no tiene techo y no es un error.** Es una LM2500+ de 29 MW que no
   comparte ningún coeficiente con TG3, ni siquiera el tope de velocidad. Da
   `404` a propósito: es preferible no dar un número a dar uno inventado.

4. **El techo puede venir en `null` con `degradado: true`.** Si la presión está
   vieja o los tags de la usina se congelaron, no se calcula. Mostrá el `motivo`,
   no un cero ni el último valor bueno sin avisar.

5. **La banda de ±0,15 MW NO es la reserva operativa.** En modo isócrono la
   máquina fluctúa 0,70 MW pico a pico en la mediana y hasta 1,40 MW en el
   percentil 95. Si tu app sugiere una consigna, la reserva la manda el swing,
   no el ajuste del modelo.

6. **El objetivo de 815 °C es política del CDC, no consigna del control.** El
   limitador real está más arriba. Es configurable: leelo de
   `diagnostico.objetivo_t54_c`, no lo hardcodees.

7. **`empate: true` significa "no afirmes cuál limita".** Los dos límites están
   más cerca que la incertidumbre del modelo.

8. **La potencia de un generador es 0 si el pie de máquina está abierto.** Ya se
   fuerza en origen. Si ves 0 MW con el interruptor cerrado, mirá `intPie`.

9. **`datetime` dentro de `feeders[].alarms` está en época del relé**
   (01/01/2000 UTC en ms), **no** época Unix. `/api/alarms` ya lo decodifica en
   `tsRelay`; si leés el crudo del snapshot, convertilo vos.

10. **TG4 tiene una anomalía conocida de TI**: el lado línea lee ~0 con la
    máquina generando mientras el neutro lee ~1200 A. Es cableado, no una falla.
    Viene marcado en `tiMismatch`.

11. **No sumes la distribución de Barrancas a la del CDC.** Barrancas se
    alimenta de A17 (vía elevadores, D7 y el cable de 33 kV): su potencia ya
    está contada en la distribución del CDC, y A17 ≈ D7 medido. Y dentro de un
    centro, la entrada y los alimentadores son la misma energía medida dos
    veces; por eso `distMW` no incluye la entrada.

12. **D7 está en 33 kV, no en 13,2.** Su `vll` ronda 33,9 kV. El `vll` de los
    totales de Barrancas promedia solo los alimentadores.

---

## 7. Ejemplos

```bash
# ¿Cuánto más puedo cargar TG3 ahora mismo?
curl -s https://cdc.cooprg.net/api/v1/turbinas/TG3/techo | jq '{mw, techo: .techo.techo_mw, limita: .techo.limita, margen_mw, degradado}'

# ¿Qué máquinas puedo consultar y cuáles dan techo?
curl -s https://cdc.cooprg.net/api/v1/turbinas/ | jq '.[] | {maquina, tiene_modelo}'

# Planeamiento: techo a 4 °C con 1005 hPa de estación
curl -s 'https://cdc.cooprg.net/api/v1/turbinas/TG3/simular?t2=4&p=1005' | jq '{techo_mw, limita, t2_cruce_c}'

# Estado de la planta
curl -s https://cdc.cooprg.net/api/state | jq '.totals'

# Todos los alimentadores en servicio de todos los centros
curl -s https://cdc.cooprg.net/api/v1/alimentadores | jq '.alimentadores[] | select(.kind=="alim" and .closed) | {centro, id, name, p}'

# Barrancas: lo que entra, lo que sale y la diferencia
curl -s https://cdc.cooprg.net/api/v1/centros/barrancas | jq '{degradado, totales: .totales | {entradaMW, distMW, diff}}'
```

```js
// Estado en vivo (desde el MISMO origen; ver el aviso de CORS)
const es = new EventSource("/api/stream");
es.addEventListener("snapshot", e => {
  const snap = JSON.parse(e.data);
  console.log(snap.totals.genMW, "MW generados");
});
```

```python
import httpx

d = httpx.get("https://cdc.cooprg.net/api/v1/turbinas/TG3/techo", timeout=10).json()
if d["degradado"] or not d["techo"]:
    print("techo no disponible:", d["motivo"])
else:
    t = d["techo"]
    quien = "empate T54/NGG" if t["empate"] else f"limita {t['limita']}"
    print(f"{d['mw']} MW de {t['techo_mw']} MW ({quien}) · margen {d['margen_mw']} MW")
```
