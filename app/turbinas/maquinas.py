"""
Mapeo de tags de la API de la usina a un juego de campos común, en SI.

Es un archivo de DATOS, igual que `celdas.json`: agregar o corregir un tag es
tocar una entrada, no escribir lógica.

## Por qué hace falta normalizar

Los dos endpoints hablan idiomas distintos:

- **TG3** (LM2500, control Woodward viejo) reporta en **métrico**: `TE1815` en
  °C, `T54` en °C, `GMWT` en MW.
- **TG4** (LM2500+ de 29 MW, control nuevo) reporta en **imperial**: `T2SEL` en
  °F (45,3 °F = 7,4 °C), `T48SEL` en °F (1338 °F = 726 °C), `PS3SEL` en psia.
  Servir esos números sin convertir es una trampa: 45 parece una temperatura de
  admisión plausible en °C y no lo es.

Además los nombres no se parecen en nada (`GMWT` vs `MW`, `SE1801` vs `NGGSEL`),
así que sin este mapeo cada consumidor tendría que conocer las dos convenciones.

## Qué se expone

- `operacion` — juego COMÚN a las dos máquinas, en SI. Claves uniformes, `null`
  donde la máquina no lo mide. Es lo que se guarda en el histórico.
- `extra` — normalizado pero específico de cada máquina.
- `crudo` — la respuesta de aguas arriba TAL CUAL, sin renombrar ni reescalar.
  Cuando algo no cierre vas a querer ver el crudo y el derivado lado a lado.

Los tags que NO están acá siguen llegando en `crudo`; no se pierde nada.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional


# --- conversiones de unidad ---
def f_a_c(v: float) -> float:
    return (v - 32.0) * 5.0 / 9.0


def psia_a_hpa(v: float) -> float:
    return v * 68.94757


def psia_a_bar(v: float) -> float:
    return v * 0.0689476


def v_a_kv(v: float) -> float:
    return v / 1000.0


def kvar_a_mvar(v: float) -> float:
    return v / 1000.0


@dataclass(frozen=True)
class Campo:
    """Un campo canónico y de qué tag(s) de aguas arriba sale.

    `tags` va en orden de preferencia: se toma el primero que exista y sea
    numérico. `conv` es None cuando la unidad de origen ya es la que queremos.
    """
    tags: tuple[str, ...]
    conv: Optional[Callable[[float], float]] = None
    nd: int = 2


@dataclass(frozen=True)
class Maquina:
    id: str
    descripcion: str
    ruta: str
    operacion: dict[str, Campo]
    extra: dict[str, Campo] = field(default_factory=dict)
    # Tags que DEBEN tener ruido en el último dígito. Varias lecturas idénticas
    # seguidas delatan un tag pegado aguas arriba (ver ingesta._congelado).
    vivos: tuple[str, ...] = ()


def valor(crudo: dict[str, Any], campo: Campo) -> Optional[float]:
    """Resuelve un Campo contra la respuesta cruda. None si no hay dato usable."""
    for t in campo.tags:
        v = crudo.get(t)
        if v is None:
            continue
        try:
            n = float(v)
        except (TypeError, ValueError):
            continue
        return round(campo.conv(n) if campo.conv else n, campo.nd)
    return None


def normalizar(crudo: dict[str, Any], campos: dict[str, Campo]) -> dict[str, Optional[float]]:
    return {nombre: valor(crudo, c) for nombre, c in campos.items()}


# Juego común de `operacion`. Se fija acá para que la forma del JSON sea la
# misma en las dos máquinas: lo que una no mide viaja en null, no ausente. Un
# consumidor que itere las claves no tiene que preguntar de qué máquina habla.
CAMPOS_OPERACION = (
    "mw", "mvar", "mva", "fp", "hz",
    "t_admision_c", "t_escape_c",
    "ngg_rpm", "npt_rpm", "kv", "amp",
)


# --------------------------------------------------------------------------
# Registro de máquinas.
# --------------------------------------------------------------------------

# Corriente y tensión se toman de la fase A en las dos máquinas: TG4 solo
# instrumenta esa (IB e IC llegan en 0), así que promediar daría un número
# distinto por máquina y no comparable.

TG3 = Maquina(
    id="TG3",
    descripcion="LM2500 - 20 MW",
    ruta="/api/tg3",
    operacion={
        "mw":            Campo(("GMWT",), nd=3),
        "mvar":          Campo(("GMVAR",), nd=3),
        "mva":           Campo(("GMVA",), nd=3),
        "fp":            Campo(("GFP",), nd=3),
        "hz":            Campo(("GFREC",), nd=2),
        "t_admision_c":  Campo(("TE1815",), nd=1),
        "t_escape_c":    Campo(("T54",), nd=1),
        "ngg_rpm":       Campo(("SE1801",), nd=0),
        "npt_rpm":       Campo(("SE1802",), nd=0),
        "kv":            Campo(("GENV_AB",), nd=2),
        "amp":           Campo(("GENA_A",), nd=0),
    },
    extra={
        # PT1804 es PS3 (descarga del compresor). La unidad de este tag no esta
        # confirmada contra documentacion, asi que se pasa sin convertir y sin
        # afirmar unidad. No entra al modelo termico (ver nota en ingesta).
        "ps3_crudo":     Campo(("PT1804",), nd=3),
        "humedad_pct":   Campo(("HUM",), nd=1),
        "t_cojinetes_c": Campo(("TE1123",), nd=1),
    },
    vivos=("GMWT", "T54"),
)

TG4 = Maquina(
    id="TG4",
    descripcion="LM2500+ - 29 MW",
    ruta="/api/tg4",
    operacion={
        "mw":            Campo(("MW", "MWFB"), nd=3),
        # Q llega en kVAr: 3401 con MW=19,43 cierra contra S=sqrt(3)*VAB*IA.
        "mvar":          Campo(("Q",), conv=kvar_a_mvar, nd=3),
        # No hay tag de MVA ni de fp: los deriva la ingesta a partir de mw/mvar.
        "hz":            Campo(("F",), nd=2),
        "t_admision_c":  Campo(("T2SEL", "T2A"), conv=f_a_c, nd=1),
        "t_escape_c":    Campo(("T48SEL",), conv=f_a_c, nd=1),
        "ngg_rpm":       Campo(("NGGSEL", "NGGA"), nd=0),
        "npt_rpm":       Campo(("NPTSEL", "NPTA"), nd=0),
        "kv":            Campo(("VAB",), conv=v_a_kv, nd=2),
        "amp":           Campo(("IA",), nd=0),
    },
    extra={
        "t_descarga_comp_c": Campo(("T3SEL", "T3A"), conv=f_a_c, nd=1),
        # PS3 en bar: en hPa da 18117 y no se lee. La relacion contra
        # p_admision_hpa es la relacion de compresion.
        "ps3_bar":           Campo(("PS3SEL", "PS3A"), conv=psia_a_bar, nd=2),
        # P2SEL es la presion en la admision, aguas abajo de los filtros: no es
        # la presion de estacion. Sirve justamente para ver la caida contra el
        # METAR (filtros sucios). No la uses como P del modelo.
        "p_admision_hpa":    Campo(("P2SEL", "P2"), conv=psia_a_hpa, nd=1),
        "vsv_grados":        Campo(("VSVSEL", "VSVA"), nd=1),
        "p_gas_psi":         Campo(("PGASSEL", "PGAS"), nd=1),
        "caudal_gas_lbh":    Campo(("WFGASDMD",), nd=0),
    },
    vivos=("MW", "T48SEL"),
)

MAQUINAS: dict[str, Maquina] = {TG3.id: TG3, TG4.id: TG4}


def maquina_de(nombre: str) -> Optional[Maquina]:
    return MAQUINAS.get(nombre.upper())
