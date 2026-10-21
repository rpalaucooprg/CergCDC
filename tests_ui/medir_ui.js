/*
 * Medición de la interfaz del tablero en el navegador.
 *
 * Uso: abrir el tablero, fijar el tamaño de ventana a probar (DevTools ›
 * modo dispositivo, o el control remoto vía chrome://inspect en el TV),
 * pegar este archivo en la consola y llamar:
 *
 *     medirUI()                    // vista visible, criterios de escritorio
 *     medirUI({ pantalla: true })  // además exige que la vista entre sin scroll
 *     medirUI({ tv: true })        // criterios de pantalla de pared
 *
 * Devuelve las métricas y una lista `fallas`. Vacía = pasa.
 *
 * Letra mínima:
 *   - escritorio: 11 px fijos (se lee de cerca; el tamaño de la pantalla no
 *     cambia la distancia de lectura);
 *   - TV: 1,3 % del alto de la ventana (14 px a 1080 de alto), RELATIVO y no
 *     en px porque un televisor puede reportarle a la página 960×540 (DPR 2) o
 *     1920×1080 (DPR 1), y en los dos casos tiene que verse igual de grande.
 *     Es el piso para rótulos secundarios; las cifras principales van muy por
 *     encima.
 *
 * "Entra en pantalla" mira tanto el alto del documento como el scroll interno
 * de la vista: con el diseño a pantalla completa la página no crece, pero la
 * vista podría desbordar su caja.
 */
function medirUI({ pantalla = false, tv = false } = {}) {
  const vw = innerWidth, vh = innerHeight;
  const vista = [...document.querySelectorAll(".view")].find(v => !v.hidden) || document.body;
  const fallas = [];

  // Textos visibles: elementos con texto propio, más los <text> de los SVG
  // medidos por su caja real (un SVG escalado achica o agranda su letra).
  const html = [...vista.querySelectorAll("*")].filter(e =>
    e.offsetParent && [...e.childNodes].some(n => n.nodeType === 3 && n.textContent.trim()));
  const tamHtml = html.map(e => parseFloat(getComputedStyle(e).fontSize));
  const tamSvg = [...vista.querySelectorAll("svg text")]
    .map(t => t.getBoundingClientRect().height * 0.8)   // caja ≈ 1,25 × cuerpo
    .filter(h => h > 0);
  const tams = [...tamHtml, ...tamSvg].sort((a, b) => a - b);
  const pct = q => tams.length ? +tams[Math.floor(q * (tams.length - 1))].toFixed(1) : null;

  const docH = document.documentElement.scrollHeight;
  const docW = document.documentElement.scrollWidth;
  const main = document.querySelector("main")?.getBoundingClientRect();
  // Contenido más ancho que su caja: con overflow hidden es texto recortado
  // (p. ej. "Generad…"), con auto/scroll es una barra de scroll horizontal.
  const anchos = [...vista.querySelectorAll("*")].filter(e => e.scrollWidth > e.clientWidth + 2);
  const nombre = e => e.id || String(e.className) || e.tagName;
  const desbordesInternos = anchos.filter(e => ["auto", "scroll"].includes(getComputedStyle(e).overflowX)).map(nombre);
  const recortados = anchos.filter(e => ["hidden", "clip"].includes(getComputedStyle(e).overflowX)).map(nombre);

  const secciones = [...vista.children].map(s => {
    const r = s.getBoundingClientRect();
    const h2 = s.querySelector("h2");
    return {
      seccion: (h2 ? h2.textContent : s.className).trim().replace(/\s+/g, " ").slice(0, 32),
      alto: Math.round(r.height),
      visibleSinScrollPct: Math.max(0, Math.min(100, Math.round(100 * (vh - (r.top + scrollY)) / (r.height || 1)))),
    };
  });

  // --- Criterios ---
  // Escritorio: piso absoluto de 11 px (se lee de cerca, el tamaño de la
  // pantalla no cambia la distancia). TV: relativo al alto de la ventana.
  const minRel = tv ? 1.3 : null;
  const umbral = tv ? vh * minRel / 100 : 11;
  const chicos = tams.filter(t => t < umbral - 0.05).length;
  if (docW > vw) fallas.push(`desborde horizontal de la página: ${docW}px > ${vw}px`);
  if (desbordesInternos.length) fallas.push(`scroll horizontal interno en: ${desbordesInternos.slice(0, 5).join(", ")}`);
  if (recortados.length) fallas.push(`${recortados.length} textos recortados (${[...new Set(recortados)].slice(0, 5).join(", ")})`);
  if ((pantalla || tv) && docH > vh + 1) fallas.push(`no entra en pantalla: alto ${docH}px > ${vh}px (${(docH / vh).toFixed(2)} pantallas)`);
  if ((pantalla || tv) && vista.scrollHeight > vista.clientHeight + 1 && getComputedStyle(vista).overflowY !== "visible")
    fallas.push(`la vista desborda su caja: ${vista.scrollHeight}px de contenido en ${vista.clientHeight}px`);
  if (chicos) fallas.push(`${chicos} de ${tams.length} textos bajo ${umbral.toFixed(1)}px${tv ? ` (${minRel}% vh)` : ""}`);
  if (main && vw >= 1600 && main.left > vw * 0.06) fallas.push(`márgenes laterales desperdiciados: ${Math.round(main.left)}px por lado`);

  return {
    ventana: `${vw}×${vh} @${devicePixelRatio}`,
    pantallas: +(docH / vh).toFixed(2),
    anchoUtil: main ? Math.round(main.width) : null,
    texto: { min: pct(0), p10: pct(0.1), mediana: pct(0.5), umbral: +umbral.toFixed(1) },
    secciones,
    fallas,
  };
}
