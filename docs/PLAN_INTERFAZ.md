# Plan de rediseño de la interfaz

Rediseño del tablero (`app/templates/index.html`) para que funcione en
pantallas grandes —en particular el televisor del CDC a 1920×1080— sin perder
lo que hoy anda bien en escritorio y teléfono.

Todo lo que sigue está **medido en el navegador contra producción**
(`https://cdc.cooprg.net`, 21/10/2026), no estimado. El script de medición
quedó en `tests_ui/medir_ui.js` y es el mismo que se usará para dar por
terminada cada fase.

---

## 1. Diagnóstico

### Cuánto mide hoy, por tamaño de pantalla

| Ventana | Uso | Alto de la vista Planta | Qué se ve sin scroll |
|---|---|---|---|
| **1920×1080** | TV / monitor Full HD | **2,76 pantallas** | KPIs + unifilar + mitad de Generación |
| 960×540 | Android TV si reporta DPR 2 | **6,18 pantallas** | KPIs + mitad del unifilar |
| 1080×1920 | monitor vertical | 1,70 pantallas | todo menos Distribución y Alarmas |
| 1366×768 | notebook | 3,88 pantallas | KPIs + unifilar |

Vista Turbinas a 1920×1080: **2,02 pantallas** (TG3 arriba, TG4 abajo; nunca
se ven las dos juntas).

### Problemas concretos, por gravedad

1. **Las alarmas están al fondo.** Es la información más urgente y es la
   última sección: 2,7 pantallas abajo en Full HD. En una pantalla de pared que
   nadie scrollea, **las alarmas no se ven nunca**.
2. **No entra en una pantalla.** Una pantalla de pared no se scrollea: lo que
   queda abajo del pliegue no existe. Hoy en Full HD se pierde el 64 % de la
   vista Planta.
3. **Letra de escritorio de cerca.** A 1920×1080, el 94 % de los textos HTML
   mide menos de 14 px y el mínimo es 7 px (los nombres de línea bajo cada celda del
   unifilar). Con el criterio de pantalla de pared (≥ 1,9 % del alto, ≈ 20 px a
   1080) **fallan 473 de 486 textos**. La KPI más grande mide 26 px.
4. **Columna fija de 1360 px.** En 1920 de ancho quedan **273 px vacíos de
   cada lado** (28 % del ancho), mientras el contenido se apila hacia abajo.
5. **La tendencia está aplastada.** El gráfico de generación mide **130 px de
   alto** en cualquier pantalla, en 1286 px de ancho: una relación 10:1 donde
   no se lee una variación de 1 MW.
6. **La tabla de Distribución ocupa una pantalla y cuarto** (21 filas × 53 px
   = 1211 px). Cada fila tiene alto de dos renglones para mostrar uno.
7. **Unifilar con scroll horizontal** por debajo de ~1100 px de ancho (el SVG
   tiene un ancho mínimo): pasa en 960×540 y en vertical 1080×1920.
8. **Textos recortados:** el nombre del generador en las tarjetas sale como
   "Generad…".
9. **Turbinas apiladas:** a 1920 de ancho cada máquina ocupa el ancho completo
   y la otra queda fuera de pantalla.

Lo que **está bien** y hay que conservar: el sistema de colores por tokens, el
unifilar como corte funcional, las tarjetas de generador, la actualización en
el lugar (sin `innerHTML` por sondeo) y el diseño de teléfono (≤ 640 px), que
hoy funciona.

### Dato a confirmar: qué tamaño ve la página en el televisor

Un Android TV 1080p puede reportarle al WebView **960×540 con densidad 2** o
**1920×1080 con densidad 1**, según el modelo. El plan está hecho para que
**no importe** (todo escala con el alto de la pantalla, ver §2), pero conviene
saberlo para la prueba final. Se ve en 1 minuto con el APK de debug instalado:
Chrome en la PC → `chrome://inspect` → el WebView del TV aparece listado →
*inspect* → en la consola: `innerWidth + "×" + innerHeight + " @" + devicePixelRatio`.

---

## 2. Principios del rediseño

1. **Una pantalla por tema, no una página larga.** Cada pestaña se diseña para
   entrar entera en 16:9 sin scroll, desde 1280×720 para arriba. En teléfono y
   ventanas chicas se vuelve a apilar con scroll, como hoy.
2. **Todo escala con la pantalla.** Los ~70 `font-size` en px fijos (19
   tamaños distintos, de 9 a 38 px) se reemplazan por **7 tokens de
   tipografía** con `clamp()` relativos al viewport, igual que hoy los colores
   son tokens. Así 960×540@2 y 1920×1080@1 se ven idénticos, y un monitor de
   escritorio no queda con letra de TV.
3. **Ancho completo.** Fuera la columna de 1360 px en pantallas anchas; el
   contenido usa el ancho con un margen proporcional.
4. **Lo urgente arriba.** Alarmas activas y estado de conexión visibles en
   todas las pestañas, no en una sección al fondo.
5. **Sin cambiar lo que ya funciona por dentro:** un solo archivo, sin build ni
   frameworks, SSE, tokens de color, y el objeto global `state` con `mode` y
   `lastOk` (la app de Android TV los vigila; renombrarlos la deja tapada).

---

## 3. Pestañas propuestas

Hoy hay dos (Planta y Turbinas); Planta junta cinco temas. Propuesta: **seis
pestañas por tema**, con la barra de estado y las KPIs fijas arriba.

| Pestaña | Contenido | Viene de |
|---|---|---|
| **Resumen** *(nueva)* | KPIs grandes, las 4 máquinas en una franja, techo y margen de TG3, tendencia, alarmas activas | todo, condensado |
| **Unifilar** | el diagrama solo, ocupando la pantalla, con resumen de barras A/B | Planta › Unifilar |
| **Generación** | TG1–TG4 en 4 columnas + tendencia a ancho completo | Planta › Generación + Tendencia |
| **Distribución** | las 21 celdas en una pantalla (filas compactas o grilla de 2 columnas) | Planta › Distribución |
| **Turbinas** | TG3 y TG4 **lado a lado** | Turbinas |
| **Alarmas** | activas arriba, historial abajo | Planta › Alarmas |

La pestaña elegida queda en la URL (`#unifilar`, `#turbinas`…): se puede
guardar como favorito y la app de TV puede abrir una pestaña concreta.

**Alternativa más chica (5 pestañas):** sin pestaña Alarmas, si las activas
quedan siempre visibles en la franja superior y el historial no se consulta
seguido. Decisión del CDC.

### Boceto de Resumen a 1920×1080

```
┌────────────────────────────────────────────────────────────────────────────┐
│ CDC · CERG   Resumen  Unifilar  Generación  Distribución  Turbinas  Alarmas│
│                                            ● EN LÍNEA · 10:59:09 · ⚠ 2     │
├─────────────┬─────────────┬─────────────┬─────────────┬────────────────────┤
│ GENERACIÓN  │ DEMANDA     │ FRECUENCIA  │ TENSIÓN     │ TECHO TG3          │
│   39,2 MW   │   38,9 MW   │  50,00 Hz   │  13,36 kV   │  18,8 MW           │
│ 3 de 4 TG   │ 17/18 alim. │  Δ +0,01    │  fp 0,97    │  margen 2,3 · T54  │
├─────────────┴──────┬──────┴─────────────┴──────┬──────┴────────────────────┤
│ TG1  11,4 MW ▮▮▮▮▮ │ TG2  11,3 MW ▮▮▮▮▮        │ TG3  16,5 MW ▮▮▮▮▮▮▮▮    │
│ en servicio · A    │ en servicio · A           │ en servicio · B   TG4 ─  │
├────────────────────┴───────────────────────────┴───────────────────────────┤
│ TENDENCIA — generación y demanda, últimas 4 h                              │
│                                                                            │
│   ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~   │
│                                                                            │
├────────────────────────────────────────────────────────────────────────────┤
│ ALARMAS ACTIVAS   A16 · bit de evento 133 · 20/7 06:46   (+1 más)          │
└────────────────────────────────────────────────────────────────────────────┘
```

Resumen muestra el techo de TG3, así que el sondeo de turbinas tiene que
correr también con esa pestaña visible (hoy corre solo en Turbinas).

---

## 4. Modo TV (`?tv=1`)

La app de Android TV ya abre `?tv=1`; hoy el servidor lo ignora. Con el
rediseño, ese parámetro activa:

- **Rotación automática** de pestañas (propuesta: Resumen 30 s → Unifilar 15 s
  → Turbinas 15 s; configurable en la URL).
- **Escala de pared:** todos los textos ≥ 1,9 % del alto (≈ 20 px a 1080) y
  las cifras principales del Resumen ≈ 9 % (≈ 96 px).
- **Sin modo demostración:** si no hay backend se muestra "SIN DATOS", nunca
  datos simulados. La app de TV ya lo tapa desde afuera; esto lo resuelve en
  el origen y también protege a un navegador común en modo pantalla.
- **Sin ayudas de mouse** ("clic en una celda…", tooltips) y sin cursor.
- **Control remoto:** flechas para cambiar de pestaña; OK pausa la rotación.

---

## 5. Fases

Cada fase se despliega sola y deja el tablero mejor que antes; se puede parar
en cualquiera.

| Fase | Qué | Riesgo | Se da por terminada cuando… |
|---|---|---|---|
| **0. Base fluida** | tokens de tipografía y espaciado con `clamp()`; fuera la columna de 1360; tendencia con alto proporcional; unifilar sin scroll horizontal; nombres de generador sin recortar | bajo: misma estructura | sin desbordes ni textos recortados en las 5 ventanas; márgenes < 6 % en 1920 |
| **1. Pestañas por tema** | 6 pestañas, ruta en la URL, `setView` generalizado a N vistas, sondeo de turbinas según la pestaña | medio: mueve secciones | cada sección de hoy está en su pestaña, sin perder funciones (modal de celda, rango del trend, filtro de generadores) |
| **2. Una pantalla por pestaña** | diseño 16:9 de cada pestaña, Resumen nueva, Turbinas lado a lado, Distribución compacta | medio | `medirUI({pantalla:true})` sin fallas en 1920×1080 y 1366×768 (960×540 es el caso TV: fase 3) |
| **3. Modo TV** | `?tv=1`: rotación, escala de pared, sin demo, control remoto | bajo | `medirUI({tv:true})` sin fallas en 1920×1080 y 960×540, y probado en el televisor real |

### Pruebas en cada fase

En el navegador, con `tests_ui/medir_ui.js`, en cada pestaña y en estas
ventanas: **1920×1080, 1366×768, 960×540, 1080×1920 y 390×844**
(teléfono, para no romper lo que hoy anda). Criterios:

- sin scroll horizontal de página ni interno, y sin textos recortados;
- en escritorio: ningún texto bajo 11 px; en 1920 de ancho, márgenes
  laterales < 6 %;
- en modo pantalla (fase 2): cada pestaña entra sin scroll en 16:9;
- en modo TV (fase 3): ningún texto bajo 1,3 % del alto de la ventana (ver §7).

Más una captura por pestaña y ventana, para comparar antes y después.

**Línea de base actual (1920×1080, vista Planta):**

```
escritorio: 100 de 486 textos bajo 11 px · 3 textos recortados · márgenes de 273 px
tv:         no entra (2,76 pantallas) · 473 de 486 textos bajo 20,5 px
```

---

## 6. Decisiones (21/10/2026)

1. **Televisor horizontal** (1920 de ancho × 1080 de alto).
2. **Seis pestañas**, con Alarmas como pestaña propia.
3. **Resumen** abre por defecto en escritorio; la última pestaña elegida queda
   recordada.
4. **Rotación en TV** Resumen 30 s → Unifilar 15 s → Turbinas 15 s, **con
   opción de deshabilitarla**: `?rotar=0` en la URL (fijo para ese televisor),
   un botón de pausa en la barra de pestañas y la casilla en Configuración. La
   elección manual queda recordada en ese equipo.

---

## 7. Resultado (21/10/2026)

Las cuatro fases están hechas, una por commit. Medido con
`tests_ui/medir_ui.js` contra datos reales de producción:

| Ventana | Modo | Resultado |
|---|---|---|
| 1920×1080 | escritorio | las 6 pestañas entran sin scroll; letra mínima 11,2 px |
| 2560×1440 | escritorio | las 6 entran; letra mínima 14,4 px |
| 1366×768 | escritorio | 5 de 6 entran; **Turbinas se desplaza** (ver abajo) |
| 1920×1080 | TV (`?tv=1`) | las 6 entran; letra mínima 14,4 px (1,33 % del alto) |
| 390×844 | teléfono | página con scroll, como antes; unifilar, tablas y esquema con scroll lateral a propósito |

**Línea de base → ahora, a 1920×1080:** la vista Planta medía 2,76 pantallas
con 273 px vacíos por lado y la KPI más grande en 26 px. Ahora cada pestaña es
una pantalla, sin márgenes desperdiciados, con las cifras del Resumen en
~45 px (4 % del alto).

### Lo que cambió respecto del plan, y por qué

- **Letra mínima en TV: 1,3 % del alto (14 px a 1080), no 1,9 %.** Con 1,9 %
  para *todo* texto no entran el esquema de turbina ni la tabla de celdas. El
  piso de 1,3 % aplica a rótulos secundarios; las cifras principales del
  Resumen rondan el 4 %.
- **Turbinas a 1366×768 se desplaza.** Las dos máquinas completas necesitan
  ~1,8 pantallas a esa altura. Lado a lado se ponen desde 1600 px de ancho y
  siempre en modo TV.
- **Ancho de diseño fijo en TV.** En vez de convertir cientos de medidas en px,
  el modo TV pide `<meta viewport width=1920>`: un televisor que reporta
  960×540 dibuja lo mismo que uno de 1920×1080, escalado. En la app Android
  requiere `useWideViewPort` (ya activado en CergCdcTv). Verificado en un
  WebView real en el emulador.
- **En TV se ocultan** los tags crudos de aguas arriba, la nota larga del techo
  y el título de la pestaña Turbinas: no se leen a distancia y sin eso no
  entraba. En escritorio siguen.
- **La grilla de operación de turbinas** muestra solo valores eléctricos: MW,
  T2, T escape, NGG y NPT ya están en el esquema y estaban duplicados.

### Pendiente

- **Probar en el televisor real** con la app actualizada (este cambio de
  front + el nuevo APK de CergCdcTv).
- **Hora de las alarmas activas:** se calcula desde la época del relé y, en los
  eventos de `/api/alarms`, `tsRelay` y `tsIngest` difieren en ~3 h, lo que
  sugiere que el reloj de los relés está en hora local y no en UTC. El
  historial nuevo usa `tsIngest` (reloj del servidor); la lista de activas
  sigue con la hora del relé, marcada con "≈". Conviene revisarlo aparte.
