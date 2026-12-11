# CLAUDE.md — Contexto del proyecto CERG · CDC

> Este archivo lo lee Claude Code al abrir el repo. Resume qué es el proyecto,
> cómo está construido, las decisiones tomadas y las trampas que ya costó
> descubrir. Leelo entero antes de tocar código.

## Qué es

Servicio de monitoreo en tiempo real para el **Centro de Despacho de Cargas
(CDC)** de la **Cooperativa Eléctrica Río Grande (CERG)**, Tierra del Fuego,
Argentina. Muestra en un tablero web la generación (4 turbogeneradores TG1–TG4)
y la distribución (celdas de media tensión 13,2 kV) de la planta, leyendo de un
SCADA existente (ScadaVision).

El proyecto nació como un prototipo HTML autónomo y se portó a una arquitectura
cliente-servidor. La razón del port: en el prototipo, cada pestaña de navegador
consultaba el SCADA por su cuenta cada 5 s (N operadores = N×2 requests cada 5 s
a los relés, y el histórico del gráfico se perdía al cerrar la pestaña).

## Idioma

Todo el proyecto está en **español (es-AR)**: comentarios, mensajes de log,
textos de UI, mensajes de commit. Mantené ese idioma. El usuario (Rodolfo) se
comunica en español.

## Arquitectura

```
              1 conexión                              N navegadores
ScadaVision ◄── poller (systemd) ──► PostgreSQL ◄── web (gunicorn/gevent) ══SSE══► clientes
  /api/*      proceso independiente     histórico     lee, NO consulta SCADA
              normaliza + persiste     + snapshot
                     │                      ▲
                     └── NOTIFY (pg_notify) ─┘  LISTEN/NOTIFY = fan-out SSE, SIN Redis
```

**Dos procesos systemd separados a propósito.** Si el poller viviera dentro del
web, cada worker de Gunicorn tendría su propio poller y volveríamos al problema
de las consultas paralelas al SCADA. El poller es **único**; el web solo lee de
la base.

- **`cerg-poller.service`** — único proceso que habla con el SCADA. Bucle cada
  **2,5 s** (`CDC_POLL_INTERVAL`; antes 5 s): consulta `/api/protection` y `/api/genprotection`, normaliza, persiste
  (snapshot + muestras crudas + eventos de alarma) y hace `pg_notify`. En la
  misma vuelta lee la **API de la usina** (`/api/tg3`, `/api/tg4`), que es un
  servidor distinto, y persiste los datos de funcionamiento de las turbinas y
  el techo de potencia de TG3 (ver *Turbinas*). Ese bloque tiene su propio
  manejo de error: si la usina no responde, no frena la adquisición del SCADA
  ni dispara su backoff.
- **ScadaVision se lee por la red local** (`CDC_SCADA_BASE=http://192.168.0.31:5001`),
  no por internet: es el mismo servidor que `https://scadavision.cooprg.net`
  (verificado: respuestas idénticas) y el que sirve `/api/centrosdespacho`.
  La URL pública queda como respaldo si la red interna no llega.
- **Ritmo (medido en 12/2026):** celdas cambian cada ~0,5–1 s, generadores cada
  ~2 s, Barrancas ~1,6 s y la usina ~1 s; responden en ~15 ms. A 2,5 s cada
  lectura trae datos nuevos. Timeouts de 2 s (SCADA, usina, centros): una
  fuente colgada no estira el ciclo más allá de eso. El ciclo es UNO para todas
  las fuentes: si el SCADA falla, el backoff (×1,5 hasta 60 s) también espacia
  la usina y Barrancas.
- **`cerg-web.service`** — Gunicorn con worker **gevent**, sirve el HTML y
  mantiene las conexiones SSE. Nunca toca el SCADA.

## Stack

- **Ubuntu 25.04** en un **LXC de Proxmox** (unprivileged, nesting=1). Es una
  release no-LTS; planificar upgrade a futuro.
- **PostgreSQL** (versión por defecto del release; sirve 16+). Comunicación
  poller↔web vía **LISTEN/NOTIFY** — decisión explícita de NO usar Redis.
- **Python 3.12**, Flask, gunicorn+gevent, psycopg 3 (con pool), httpx.
- **Front**: un único `index.html` autocontenido (HTML+CSS+JS, sin build).
  Consume el backend por SSE; tiene modo demo de fallback.

## Estructura del repo

```
app/
  normalize.py   # interpretación del SCADA (FUENTE DE VERDAD de los campos crudos)
  config.py      # configuración por variables de entorno
  db.py          # acceso a PostgreSQL (pool, escrituras, lecturas)
  celdas.py      # carga celdas.json (nombres de línea, dato de referencia)
  celdas.json    # AUXILIAR editable: Id -> {tipo, nombre de línea, centro, rol}
  poller.py      # servicio: SCADA -> normaliza -> persiste -> pg_notify
  centros.py     # centros fuera del CDC (Barrancas): lee, normaliza, agrupa, totales
  centros_api.py # blueprint Flask /api/v1/centros y /api/v1/alimentadores
  web.py         # Flask: /, /api/state, /api/celdas, /api/trend, /api/alarms, /api/stream, /api/connections, /healthz
  turbinas/      # TG3/TG4: datos de funcionamiento y techo de potencia
    modelo.py    # modelos de techo (coeficientes + matematica). PURO, sin I/O
    maquinas.py  # mapeo de tags de la usina -> campos en SI (DATOS, como celdas.json)
    presion.py   # METAR de SAWE -> Open-Meteo -> base. Reloj propio (~20 min)
    ingesta.py   # lee la usina, detecta congelado, normaliza, calcula techo
    api_v1.py    # blueprint Flask /api/v1/turbinas/
  templates/index.html  # dashboard: 7 pestañas, modo pantalla y modo TV (SSE + modo demo)
sql/schema.sql   # esquema PostgreSQL (histórico crudo)
deploy/          # systemd units, env example, install.sh, lxc-bootstrap.sh, nginx (referencia)
tests_integration.py  # prueba de flujo con SQLite (sin Postgres real)
tests_ui/medir_ui.js  # medición de la interfaz en el navegador (criterio de docs/PLAN_INTERFAZ.md)
requirements.txt
README.md
```

## Endpoints del web

| Ruta | Descripción |
|------|-------------|
| `GET /` | Dashboard (sirve `templates/index.html` estático) |
| `GET /api/celdas` | Mapeo `Id -> {tipo, nombre}` (dato de referencia de `celdas.json`) |
| `GET /api/state` | Último snapshot normalizado (lee caché en DB) |
| `GET /api/trend?range=SEG` | Trend de generación por TG, con downsampling |
| `GET /api/trend/feeder?id=CELDA&range=SEG` | Trend histórico de UNA celda (P, Q, I máx, U, fp); mismo downsampling que el de generación |
| `GET /api/alarms?limit=N&centro=` | Últimos eventos de alarma (solo del CDC salvo `?centro=Barrancas` o `todos`) |
| `GET /api/stream` | SSE: empuja cada snapshot nuevo (LISTEN/NOTIFY) |
| `GET /api/connections` | Monitor de conexiones SSE en tiempo real (protegido por contraseña) |
| `GET /healthz` | Chequeo de salud |

### API v1 de centros y alimentadores (`app/centros_api.py`)

Todos los centros de distribución con la misma forma, **el CDC incluido** (sale
del snapshot), para que una app no tenga que saber de qué fuente sale cada uno.

| Ruta | Descripción |
|------|-------------|
| `GET /api/v1/centros` | Centros con totales y vigencia (`edad_s`, `degradado`) |
| `GET /api/v1/centros/<centro>` | Un centro con todas sus celdas |
| `GET /api/v1/centros/<centro>/alarmas` | Eventos de alarma del centro |
| `GET /api/v1/alimentadores?centro=` | Todas las celdas de todos los centros |
| `GET /api/v1/alimentadores/<id>` | Una celda con su centro |
| `GET /api/v1/alimentadores/<id>/historico?range=` | Histórico de una celda |

### API v1 de turbinas (`app/turbinas/api_v1.py`)

Espacio de nombres **versionado desde el día uno**: ahora que CergCDC le sirve a
otras aplicaciones, su contrato también hay que cuidarlo.

| Ruta | Descripción |
|------|-------------|
| `GET /api/v1/turbinas/` | Máquinas conocidas y cuáles tienen modelo de techo |
| `GET /api/v1/turbinas/presion` | Presión de estación vigente (fuente, edad, vigencia) |
| `GET /api/v1/turbinas/<maq>/actual` | Última lectura: operación en SI + techo + diagnóstico |
| `GET /api/v1/turbinas/<maq>/crudo` | Tags de la usina TAL CUAL (TG4 en imperial) |
| `GET /api/v1/turbinas/<maq>/techo` | Solo el techo, para apps que no quieren el resto |
| `GET /api/v1/turbinas/<maq>/historico?range=SEG` | Histórico curado, con downsampling |
| `GET /api/v1/turbinas/<maq>/simular?t2=&p=` | Techo para condiciones arbitrarias (planeamiento) |

**Ningún endpoint consulta ScadaVision ni la API de la usina.** Todo sale de
PostgreSQL.

El **mapa completo de la API** —forma exacta de cada respuesta, parámetros,
límites, errores y trampas— está en `docs/API.md`. Es la referencia para quien
escriba aplicaciones que la consuman; si cambiás un endpoint, actualizalo ahí.
Dato que suele hacer falta: **el servidor no envía cabeceras CORS**, así que una
app web de otro origen no puede consumir esta API desde el navegador.

### Monitor de conexiones

`GET /api/connections` lista los clientes SSE conectados en tiempo real (IP,
antigüedad, user-agent). Se accede desde el botón de configuración (engranaje) →
"Monitor de conexiones", protegido por la contraseña `CDC_MONITOR_PASSWORD`
(viaja en la cabecera `X-Monitor-Password`, nunca en la URL). Si la variable no
está seteada, el endpoint responde 503 y el monitor queda **desactivado**.

Las conexiones se registran en la tabla `sse_connection` (no en memoria) porque
hay **2 workers de gunicorn** y cada uno vería solo las suyas: `/api/stream` da
de alta al abrir, refresca `last_seen` en cada keepalive y da de baja al cerrar;
las filas huérfanas se purgan por `last_seen` (`CDC_SSE_STALE_SECONDS`). La IP
real llega en `X-Forwarded-For` (el reverse proxy corre en IPFire).

## Dominio: cómo interpretar el SCADA (crítico)

Toda la lógica vive en `app/normalize.py`. Es el puerto fiel de la lógica que
estaba en el front. Puntos clave:

- **Unidades distintas por endpoint:**
  - `/api/protection` (celdas MT): `p`, `q` YA vienen en MW / MVAr.
  - `/api/genprotection` (generadores): `p`, `q`, `s` vienen en **W / VA crudos**
    → se dividen por `1e6`.
- **Celdas (feeders):** 22 celdas de 13,2 kV. `A0`–`A17` alimentadores, `SA1`/`SA2`
  auxiliares (`mode==2`), `AC` acople de barras. Doble juego de barras (A/B):
  `seca_cerrado`/`secb_cerrado` indican a qué barra está conectada cada celda.
- **Nombres de línea (dato de referencia, NO del SCADA):** los operadores conocen
  las celdas por el nombre de la línea (Mosconi, Irigoyen, Rio Chico 1…), no por el
  Id. El mapeo `Id -> {tipo, nombre}` vive en el archivo auxiliar `app/celdas.json`
  (editable a mano). `app/celdas.py` lo carga y `build_snapshot` inyecta `name` en
  cada celda y generador (prioridad: `celdas.json` > `nombre_Alimentador` del SCADA).
  El front lo muestra en unifilar, tabla, tarjetas de generador y modal de detalle;
  como respaldo (modo demo) también lo pide por `GET /api/celdas`. Si se edita el
  JSON, reiniciar `cerg-poller` y `cerg-web` para recargarlo (se lee al importar).
- **Generadores:** TG1–TG4. Doble juego de TI: línea (`irl/isl/itl`) y neutro
  (`irn/isn/itn`), esquema 87G. `intPie_cerrado` = pie de máquina (acople físico).
- **Pie de máquina = potencia real:** si `intPie_cerrado` es **false**, la máquina
  está desacoplada y su P/Q/S se fuerzan a **0** (el SCADA a veces reporta valores
  espurios de potencia con la máquina parada). Esta regla está en `norm_gen`.
- **Alarmas:** `alarmList` con `eventBitNumber`, `alarm_active`, `alarm_ack`, y
  `datetime` en **ms desde la época del relé (01/01/2000 UTC)** — no la época Unix.
  Ver `relay_datetime()`.
- **Anomalía conocida — TG4:** los TI de lado línea leen ~0 mientras el neutro
  lee ~1200 A con la máquina generando. Es un problema de cableado/config del TI
  de línea, no una falla real. `norm_gen` detecta esta discrepancia
  (`tiMismatch`) y el front la marca con un badge de advertencia.

## Dominio: centros de distribución fuera del CDC

Fuente **distinta** del SCADA del CDC: `CDC_CENTROS_BASE` +
`/api/centrosdespacho` (servidor interno, `192.168.0.31:5001`). Devuelve las
celdas de los centros con la **misma estructura que `/api/protection`**, así que
se normalizan con `norm_feeder`. Hoy: **Barrancas**, con `D7` y `A20`–`A23`.

- **La fuente no dice a qué centro pertenece cada celda.** Va en `celdas.json`
  (campo `centro`); sin ese campo, la celda es del CDC. Una celda que
  `celdas.json` no conoce queda en `sin_asignar` con aviso en el log, y una con
  un Id que `celdas.json` da como del CDC se descarta (los Id son únicos en toda
  la red y el histórico se guarda por Id).
- **Topología (confirmada por el CDC):** A17 (13,2 kV) → 2 elevadores
  13,2/33 kV en paralelo → **D7, en la usina**, que protege el cable de 33 kV
  → 2 reductores 33/13,2 kV en Barrancas → A20–A23 (alimentadores de 13,2 kV).
  Medido: A17 ≈ D7, y D7 − (A20…A23) ≈ 0,05 MW (cable + reductores).
- **D7 es la entrada de Barrancas en el modelo**, aunque su interruptor esté
  en la usina: va con `"centro": "Barrancas", "rol": "entrada"` en
  `celdas.json` y los totales no la suman a `distMW` (sería contar dos veces la
  misma energía); `diff` = D7 − alimentadores.
- **No va en el snapshot del CDC, a propósito.** La energía de Barrancas ya
  sale por A17: sumarla a la distribución del CDC la duplicaría. Además, que
  esta fuente falle no frena el SCADA. Tiene su propia tabla de estado
  (`centro_estado`) y su propio bloque en el poller.
- **Nombres:** D7 Troncal 33 kV CGT, A20 Cabo Domingo, A21 CGT, A22 Kovacik,
  A23 Santa Rosa. **A22 y A23 no están comisionadas** (celdas operables, líneas
  todavía sin servicio): `"comisionada": false` en `celdas.json`. No cuentan en
  `feedersOn`/`feedersTotal`; sus alarmas sí. El tablero las muestra apagadas
  como "no comisionada". Al comisionarlas, borrar ese campo.
- **Muestras y alarmas, en las tablas comunes.** `feeder_sample` y
  `alarm_event` (que ahora tiene columna `centro`). `/api/alarms` sigue
  devolviendo solo las del CDC por defecto: el tablero lo usa así.
- **Pestaña Barrancas en el tablero:** unifilar de la cadena completa (A17 →
  elevadores → D7 → cable → reductores → barra 13,2 kV → A20–A23) y balance.
  Sondea `/api/v1/centros/barrancas` cada `CFG.interval` solo con la pestaña a
  la vista; A17 sale del snapshot del CDC (SSE). "Elevadores (A17 − D7)" se
  calcula en el front con lecturas de fuentes y momentos distintos: es
  orientativo y puede dar levemente negativo. Con datos degradados el dibujo
  queda apagado y un aviso dice por qué. El modal de celda sirve para D7 y
  A20–A23 (`buscarCelda()`).

## Dominio: turbinas TG3/TG4 y techo de potencia (crítico)

Fuente **distinta** del SCADA: el servidor de la usina (`CDC_TURB_BASE`,
`/api/tg3` y `/api/tg4`). Solo existen esos dos endpoints — TG1 y TG2 son Fiat,
otra arquitectura, y dan 404.

- **NO tocar `/api/tg3` ni `/api/tg4`.** Hay sistemas legacy que los consumen.
  Agregarles campos parece inocuo hasta que aparece el parser estricto. CergCDC
  es un cliente más: lee, enriquece, persiste y sirve un espacio propio.
- **Las dos máquinas hablan idiomas distintos.** TG3 (LM2500) reporta en
  **métrico** (`GMWT` MW, `T54` °C, `TE1815` °C). TG4 (LM2500+ de 29 MW)
  reporta en **imperial** (`T2SEL` 45,3 °F = 7,4 °C; `T48SEL` 1338 °F = 726 °C;
  `PS3SEL` psia; `Q` en kVAr; `VAB` en volts). Servir esos números sin convertir
  es una trampa: 45 parece una admisión plausible en °C y no lo es. El mapeo
  está en `maquinas.py` y es **dato editable**, no lógica.
- **Forma uniforme:** `operacion` trae el mismo juego de claves en SI para las
  dos máquinas (null donde una no mide), `extra` lo específico de cada una, y
  `crudo` la respuesta de aguas arriba sin tocar. TG4 no publica MVA ni fp: se
  derivan de MW/MVAr.

### Techo de potencia de TG3

Qué potencia activa puede entregar TG3 antes de entrar en control. Dos límites,
y cuál manda depende del clima:

- **T54 = 815 °C** — NO es consigna del control, es **política del CDC** para
  cuidar vida de partes calientes (el limitador real está más arriba: se
  observaron 827 °C sostenidos). Por eso vive en `CDC_TURB_OBJETIVO_T54` y
  **no se hardcodea**.
- **NGG máximo** — este sí es límite duro del Woodward:
  `10050 · min(1, √θ)`. No es una tabla empírica sino esa fórmula, que reproduce
  los 26 puntos de `T_NGGMAX` con menos de 0,01 rpm.

Con aire frío manda NGG; con aire cálido, T54. El cruce cae entre 7 y 9 °C de T2
según la presión, y como la media de T2 en Río Grande rondó 7,2 °C, **NGG manda
más de la mitad del tiempo**.

Insumos: solo **T2** (`TE1815`) y **presión de estación** (QNH de SAWE − 2,4).
MW/T54/NGG son solo diagnóstico — la potencia no entra al cálculo del techo.

Puntos que costaron descubrir y no hay que deshacer:

- **El término cuadrático en MW es imprescindible.** Un modelo lineal subestima
  ~9,7 °C a 18,75 MW. Era la causa de que el predictivo anterior "se quedara
  corto". La corrección de +11,5 °C por rampa del modelo viejo estaba tapando
  esta curvatura faltante: con el cuadrático, el efecto de rampa desaparece.
- **La humedad NO va en el modelo.** Con presión adentro su aporte desaparece;
  estaba actuando de proxy de la presión (los sistemas de baja traen aire húmedo).
- **No meter PS3 como variable del modelo térmico.** Rompe la inversión: PS3
  depende de la potencia, y para predecir la potencia máxima haría falta saber
  PS3 a esa potencia futura.
- **La banda del modelo (±0,15 MW) NO es la reserva operativa.** En modo
  isócrono la máquina fluctúa 0,70 MW pico a pico en la mediana y hasta 1,40 MW
  en el percentil 95. La reserva la manda el swing, no el ajuste.
- **`VREFT` devuelve 10050 constante** y no refleja la consigna programada (que
  está entre 9750 y 9960 rpm en el rango de Río Grande). No usar ese tag:
  recalcular con el schedule.
- **`TE1815` lee ~3,6 °C por encima** del ambiente de planta y ~4,5 °C por
  encima del aeropuerto. Como es un offset constante lo absorbe `c0`; si alguna
  vez se corrige el sensor, hay que reajustar `c0`.
- **`QNH_A_ESTACION_HPA = 2.4`** es la convención con la que se calibraron los
  coeficientes. Cambiarla desplaza el modelo por una constante y obliga a
  reajustar `c0`. Por eso NO es configurable por entorno.
- **Rangos de validez:** MW 12,9–19,3 · T2 −2 a 16 °C · P 988–1027 hPa. Fuera de
  ahí extrapola y con el cuadrático el error crece rápido; se informa en
  `fuera_de_rango`.

### TG4 no tiene techo, a propósito

TG4 es una LM2500+ de 29 MW: **misma estructura, ningún coeficiente en común** —
ni siquiera el 10050 del schedule. `/api/v1/turbinas/TG4/techo` devuelve **404**
con la explicación. Es preferible no dar un número a dar uno inventado. Se
guarda igual su histórico curado, pero solo los últimos 90 días (retención):
para ajustar su modelo, exportar `turbinas.lectura` antes de que rote.

### Calidad del dato

- **Tags congelados:** la API de la usina no devuelve timestamp. Si ScadaVision
  se cuelga, el `.whg` deja de actualizarse y la API sigue respondiendo 200 con
  el último valor bueno. `ingesta._congelado()` mira los tags de `Maquina.vivos`
  (que tienen ruido natural en el último dígito): 7 lecturas idénticas seguidas
  = tag pegado → `degradado`.
- **Sin presión vigente** (más de `CDC_PRESION_VIGENCIA_H` horas) el techo **no
  se calcula**: se devuelve `techo: null` con `motivo`. No se inventa.

### El tablero: pestañas, modo pantalla y modo TV

Rediseñado en octubre 2026 para pantallas grandes y el televisor del CDC; el
plan, las mediciones y los desvíos están en `docs/PLAN_INTERFAZ.md`.

- **Siete pestañas por tema:** Resumen (por defecto), Unifilar, Generación,
  Distribución, Barrancas, Turbinas y Alarmas. La elegida va en la URL
  (`#unifilar`) y queda recordada; `setView()` es el único punto que cambia de
  vista y arranca/frena los sondeos (turbinas con Resumen o Turbinas a la
  vista; historial de alarmas y Barrancas, solo en su pestaña). Barrancas no
  está en la rotación del modo TV.
- **Tipografía por tokens** (`--fs-xs` … `--fs-3xl`, en rem). El rem crece con
  la pantalla. **No volver a poner font-size en px** en el CSS de la página;
  la excepción son los textos de SVG (unifilar, esquema de turbina), que van
  en unidades del dibujo porque el SVG ya escala solo.
- **Modo pantalla** (`html.pantalla`, desde 1100×600 horizontal o en TV): la
  página ocupa exactamente la ventana y cada pestaña reparte su alto. Lo pone
  un script del `<head>` antes del primer dibujo.
- **Modo TV** (`?tv=1`, lo usa la app Android CergCdcTv): 1 rem = 1,75 vh,
  ancho de diseño fijo de 1920 por `<meta viewport>` (un TV que reporta
  960×540 se ve igual), rotación Resumen 30 s → Unifilar 15 s → Turbinas 15 s
  (se apaga con `?rotar=0`, el botón ⟳ o Configuración), y **nunca modo
  demostración**: sin servidor, una capa "SIN DATOS" tapa todo.
- **La app de TV lee `state.mode` y `state.lastOk`** del objeto global `state`
  para su vigilancia. Renombrarlos deja el televisor tapado con "No se pudo
  leer el estado del tablero".
- Antes de dar por bueno un cambio de layout, medir con `tests_ui/medir_ui.js`
  en 1920×1080, 1366×768 y `?tv=1`.
- **Tendencia en vivo: un punto por intervalo del gráfico** (ventana/600, el
  mismo bucket que `/api/trend`), no uno por snapshot. El eje X se dibuja por
  índice: puntos cada 2,5 s junto a históricos cada 144 s deformaban la
  ventana de 24 h, y el tope de 5000 puntos la recortaba a las ~3,5 h.

### Vista de turbinas en el tablero

Puntos del front que conviene no deshacer:

- **Sondeo, no SSE.** La vista consulta `/api/v1/turbinas/<maq>/actual` cada
  `CFG.interval` y **solo con Turbinas o Resumen a la vista** (el Resumen
  muestra el techo de TG3; además se corta si
  la pestaña del navegador pasa a segundo plano). No tiene sentido consultar
  cada 5 s algo que nadie mira.
- **Las tarjetas se actualizan en el lugar, no se reconstruyen.** `turbShell()`
  arma el esqueleto una vez y `actualizarCard()` refresca los valores. Si se
  volviera a `innerHTML` en cada sondeo, al operador se le perdería el scroll de
  la tabla de tags y cualquier texto seleccionado, cada 5 segundos.
- **El esquema de la máquina es un corte funcional**, no decoración: cada valor
  se dibuja donde realmente se mide (T2 en la admisión, NGG en el compresor,
  T54/T48 entre la turbina GG y la de potencia, NPT en la turbina libre). El
  degradado frío→caliente usa `gradientUnits="userSpaceOnUse"` a lo largo de
  toda la máquina; con el default se reinicia en cada polígono y se ve rayado.
- **Sin techo se dice, no se dibuja.** Si falta un insumo, el bloque muestra el
  `motivo` en vez de un número. TG4 muestra por qué no tiene modelo.
- **Los tags crudos van en su propio desplegable**, avisando que están sin
  normalizar y que TG4 usa unidades imperiales. Se piden solo si está abierto.

## Base de datos

- `current_snapshot` — fila única (JSONB) con el último snapshot. El poller la
  reescribe y dispara `pg_notify`.
- `gen_sample` — una fila por TG por ciclo (trend de generación).
- `feeder_sample` — una fila por celda por ciclo.
- `alarm_event` / `alarm_state` — eventos de alarma; se registra SOLO cuando
  cambia el estado (activa/reconocida), no una fila por ciclo. `alarm_event`
  lleva `centro` (`CDC` por defecto).
- `centro_estado` — una fila por centro fuera del CDC, reescrita cada ciclo:
  última lectura buena (JSONB), y `ok`/`motivo` si la fuente falló.

Esquema `turbinas` (fuente distinta, por eso no se mezcla con `gen_sample`):

- `turbinas.presion` — histórico de presión de estación (METAR/Open-Meteo).
- `turbinas.estado` — una fila por máquina, reescrita cada ciclo, con el
  registro enriquecido completo **incluido el crudo**. De ahí salen `/actual` y
  `/crudo` sin re-derivar nada.
- `turbinas.lectura` — histórico curado, una fila por máquina por ciclo (~70k
  filas/día entre las dos a 2,5 s). **El crudo NO va acá**: son ~3 kB por
  lectura, que a 2,5 s serían ~3 GB/mes. Lo que sirve para recalibrar son los insumos, y esos
  van como columnas — incluida `p_estacion_hpa`, que es justamente lo que le
  falta al histórico de `scada.tg3` (MySQL) para ser reajustable por sí solo.
  Nombres genéricos a propósito: `t_escape_c` es T54 en TG3 y T48 en TG4.
- `turbinas.tope_ngg` — vista de las muestras pegadas a la consigna de NGG. La
  media de `mw_corregida` es la constante `k_ngg` (19,414 en TG3); si se corre
  más de 1 %, hay ensuciamiento de compresor o VSV mal calados. Es una consulta
  SQL, no un proyecto.

**Retención: ventana rodante de 90 días** (`CDC_RETENCION_DIAS`; 0 = no borrar).
El sistema es de monitoreo, no un archivo. El poller borra lo más viejo cada
hora (`CDC_RETENCION_CADA_MIN`) en un hilo aparte, en lotes de 20.000 filas con
una transacción cada uno (`db.purgar_historico`), de `feeder_sample`,
`gen_sample`, `alarm_event`, `turbinas.lectura` y `turbinas.presion`. El estado
vigente no se toca. El DELETE no achica los archivos: autovacuum libera el
espacio y se reusa, así que con la ventana estable el disco deja de crecer.
A 2,5 s/ciclo son ~900k filas/día en `feeder_sample` (~80 M en la ventana).
**Decidido (12/2026): todo en 90 días, turbinas incluidas.** `turbinas.lectura`
tampoco es un archivo: para recalibrar el techo de TG3 con un año de
estaciones está `scada.tg3` (MySQL, todos los tags). Para TG4 no hay ese
respaldo: si algún día se ajusta su modelo, exportar antes de que rote.

## Trampas ya descubiertas (NO repetir)

Estas costaron un ciclo de debugging cada una. Están resueltas en el código; si
algo similar reaparece, acá está el diagnóstico:

1. **Credenciales con caracteres especiales en la URL de conexión.** Si la clave
   de la base tiene `/`, `+`, `@`, etc., rompe la URL y libpq malinterpreta el
   host (`failed to resolve host 'cerg'`) o el puerto. `config.py` hace
   URL-encoding de usuario y clave. NO revertir eso.
2. **Locale ASCII del contenedor.** Un LXC recién creado suele estar en locale C.
   `schema.sql` está en ASCII puro y el pool fuerza `client_encoding=UTF8`. El
   `.env` debe tener `LANG`/`LC_ALL` en `es_AR.UTF-8`.
3. **Base creada en SQL_ASCII.** `CREATE DATABASE` sin `ENCODING` explícito hereda
   SQL_ASCII de `template1` y rechaza JSON con caracteres no-ASCII (los `·` de
   `protBits`). La base DEBE ser UTF8: `CREATE DATABASE ... ENCODING 'UTF8'
   LC_COLLATE 'C' LC_CTYPE 'C' TEMPLATE template0;`. Verificar con `psql -l`.
4. **`NOTIFY` no acepta parámetros enlazados.** Usar `SELECT pg_notify(canal,
   payload)`, no `NOTIFY canal, $1`. Ya está en `db.py`.
5. **Pool con `configure` que dejaba la conexión en transacción (INTRANS).** No
   agregar hooks `configure` que ejecuten SQL sin cerrar la transacción; el
   `client_encoding` va en los `kwargs` del pool, no en un hook.

## PENDIENTE / próximas tareas

- **[BUG de despliegue] Verificar el bind en `deploy/cerg-web.service`.** Debe
  decir `--bind 0.0.0.0:8000` (NO `127.0.0.1`). El reverse proxy corre en el
  firewall **IPFire**, no en este contenedor, así que gunicorn tiene que escuchar
  en todas las interfaces. Históricamente el `install.sh` revirtió este valor
  porque el repo tenía `127.0.0.1`: **confirmar que el repo ya tiene `0.0.0.0`**
  para que `install.sh` no lo vuelva a pisar. (Si el server sigue necesitando el
  cambio manual, es porque este archivo del repo quedó viejo.)
- **Tráfico SSE:** cada snapshot (~8 KB) viaja sin comprimir: ~290 MB/día por
  pantalla abierta 24/7 a 2,5 s, y cada cliente relee el snapshot de la base en
  cada ciclo. Con muchas pantallas, comprimir el stream o mandar diferencias.
- **Reverse proxy en IPFire:** `deploy/nginx-cerg-cdc.conf` es solo REFERENCIA
  para configurar el proxy en el IPFire. Lo crítico para el SSE:
  `proxy_buffering off` en `location /api/stream`, si no las actualizaciones en
  vivo se retrasan o no llegan.
- **Forma final del tablero:** ver "El tablero: pestañas, modo pantalla y modo
  TV" más arriba y `docs/PLAN_INTERFAZ.md` (falta probarlo en el televisor
  real). Cambios anteriores:
  selector de ventana del trend (1h/6h/12h/24h), filtro de generadores detenidos
  y **detalle histórico por celda**: al hacer clic en una fila de la tabla de
  distribución o en una celda del unifilar se abre un modal (`#feederDetail`) con
  los valores actuales y un gráfico histórico. Consume `GET /api/trend/feeder`
  (una consulta trae P/Q/Imáx/U; el selector de magnitud alterna sin re-consultar,
  el de ventana sí re-consulta). En modo demo el modal avisa que el histórico
  requiere backend. Los generadores siguen usando su tarjeta (clic en el unifilar
  lleva a la pestaña Generación y resalta la tarjeta), no el modal.
- **Histórico viejo con spikes:** las muestras espurias guardadas antes del filtro
  del pie de máquina siguen en `gen_sample`. El front no las dibuja (corta la
  línea en <=0.05 MW), pero si se quiere limpiar de verdad, correr un UPDATE.

### Centros de distribución (Barrancas)

- **Verificar que el contenedor llegue a la fuente.** Desde el server:
  `curl -s -m 5 http://192.168.0.31:5001/api/centrosdespacho | head -c 200`. Si
  no llega, el poller lo loguea una vez y `/api/v1/centros` muestra Barrancas
  degradado (o no lo muestra, si nunca hubo una lectura buena).
- **Tags congelados:** la fuente no trae timestamp. Si se colgara devolviendo
  200 con valores viejos (como pasó con la usina), hoy no se detecta.

### Turbinas (backend y API ya hechos; falta lo de arriba)

- **Verificar salida a internet del contenedor.** El techo depende del METAR y
  el LXC está detrás de IPFire. Si no hay salida HTTPS, todo queda `degradado`
  con `motivo: "sin presión vigente"`. Probar en el server:
  `curl -s -m 15 "https://aviationweather.gov/api/data/metar?ids=SAWE&format=json"`
  y `curl -s -m 15 "$CDC_TURB_BASE/api/tg3"`.
- **Comparar contra la página standalone.** Con un día de muestras acumuladas,
  si las dos dan el mismo techo la integración está bien. Recién ahí se puede
  jubilar la standalone: sus coeficientes viven en el HTML y recalibrar implica
  editarla a mano.
- **SSE:** la vista de turbinas **sondea** (`GET /actual` cada `CFG.interval`, 5 s, solo con la
  pestaña visible), no usa SSE. Para pasarla a SSE hay que emitir `pg_notify` en
  `db.turb_write` y agregar el canal al listener. Hoy NO se emite: no hay nadie
  escuchando y sería código muerto.
- **Recalibrar con datos propios.** `scada.tg3` (MySQL) ya guarda todos los tags
  cada 5 s desde hace tiempo, y el METAR de SAWE es archivable hacia atrás.
  Cruzarlos da un dataset mucho mayor que los diez días actuales, con rango
  estacional completo. Es la mejora de mayor impacto pendiente.
- **Consigna de despacho.** Hoy se muestra el techo instantáneo. En modo
  isócrono el operador necesita qué potencia **media** tomar para que los picos
  no crucen el objetivo: `consigna = techo − (pico a pico)/2`, con la
  fluctuación realmente observada en los últimos 10–15 min, no una supuesta.
- **Pregunta abierta al CDC:** ¿el objetivo de 815 °C aplica al pico o al
  promedio? Los datos sugieren que al pico (máximo 827 °C, apenas 61 minutos por
  encima de 815 en 231 horas), pero falta confirmarlo.
- **Caída de presión en admisión:** el límite de NGG pierde 0,019 MW por hPa, o
  sea 0,19 MW cada 10 mbar de filtros sucios. En TG4 ya se ve:
  `extra.p_admision_hpa` (de `P2SEL`) contra la presión de estación del METAR dio
  ~10 hPa de caída en la primera prueba. TG3 no tiene un tag equivalente
  confirmado (`PT1804` es PS3 y su unidad no está verificada).

## Flujo de trabajo

- Repo en GitHub: `https://github.com/rpalaucooprg/CergCDC.git` (público por ahora).
- Clon de trabajo en el servidor: `/var/cerg-cdc`. La app corre desde
  `/opt/cerg-cdc` (ahí la copia `install.sh`).
- Ciclo de despliegue:
  ```bash
  cd /var/cerg-cdc && git pull
  sudo ./deploy/install.sh
  sudo systemctl restart cerg-poller cerg-web   # reiniciar solo lo que cambió
  ```
- **`install.sh` respeta el `.env` existente** (`/etc/cerg-cdc/cerg-cdc.env`),
  no lo sobrescribe. La clave de la base vive ahí, FUERA del repo (`.gitignore`).

## Cómo probar sin infraestructura

- `python tests_integration.py` — ejercita normalización → persistencia →
  endpoints con un doble SQLite en memoria (no requiere Postgres).
- Sin backend, el front entra solo en **modo demostración** con datos de ejemplo
  claramente marcados (útil para trabajar la UI sin servidor).

## Convenciones

- Mantené el estilo existente: comentarios en español, mensajes de log con
  prefijo `[poller]`, textos de UI en es-AR.
- El front NO usa build ni frameworks: es HTML+CSS+JS plano en un solo archivo.
  Los cambios de UI se hacen directo en `templates/index.html`.
- Antes de dar por bueno un cambio de lógica del SCADA, validá contra los valores
  reales conocidos (ej. balance gen≈dist, TG4 con discrepancia de TI).
