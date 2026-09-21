"""
Modelos de techo de potencia por máquina.

Módulo puro: sin I/O, sin Flask, sin base. Todo lo que necesita entra por
parámetro, así se puede testear y recalibrar sin levantar nada.

Los coeficientes son DATOS, no código: agregar una máquina es cargar una
entrada en MODELOS, no escribir un módulo nuevo.

Dos límites distintos pueden frenar la potencia, y cuál manda depende del clima:

- **T54 objetivo** — NO es consigna del control, es política de Generacion para cuidar
  vida de partes calientes (el limitador real de la máquina está más arriba; se
  observaron 827 °C sostenidos). Por eso es parámetro, no constante.
- **NGG máximo** — este sí es límite duro del control Woodward.

Con aire frío manda NGG; con aire cálido manda T54. En Río Grande la media de T2
rondó los 7,2 °C, así que NGG manda más de la mitad del tiempo.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional

# Presión de estación = QNH - QNH_A_ESTACION.
# 2,4 hPa corresponde a los ~20 m de SAWE y es la convención con la que se
# calibraron los coeficientes. Cambiarla desplaza el modelo por una constante y
# obliga a reajustar c0: no la toques sin recalibrar. Por eso NO es configurable
# por entorno.
QNH_A_ESTACION_HPA = 2.4

T_ISA_K = 288.15
P_ISA_HPA = 1013.25


@dataclass(frozen=True)
class Rango:
    minimo: float
    maximo: float

    def contiene(self, v: float) -> bool:
        return self.minimo <= v <= self.maximo


@dataclass(frozen=True)
class ModeloTurbina:
    """Modelo de techo de potencia de una máquina.

    Térmico:   T54 = c0 + a_mw*MW + a_mw2*MW^2 + a_t2*T2 + a_p*P
    Velocidad: NGG_MAX = ngg_ref * min(1, sqrt(theta))
               MW_NGG  = k_ngg * delta * sqrt(theta)
    """

    maquina: str
    version: str
    objetivo_t54_c: float

    # térmico
    c0: float
    a_mw: float
    a_mw2: float
    a_t2: float
    a_p: float

    # velocidad
    ngg_ref_rpm: float
    k_ngg: float

    # validez del ajuste
    rango_mw: Rango
    rango_t2: Rango
    rango_p: Rango

    banda_mw: float = 0.15
    rmse_t54_c: float = 2.2
    notas: str = ""

    # --- adimensionales ---
    def theta(self, t2_c: float) -> float:
        return (t2_c + 273.15) / T_ISA_K

    def delta(self, p_hpa: float) -> float:
        return p_hpa / P_ISA_HPA

    # --- térmico ---
    def t54_equilibrio(self, mw: float, t2_c: float, p_hpa: float) -> float:
        return (self.c0 + self.a_mw * mw + self.a_mw2 * mw * mw
                + self.a_t2 * t2_c + self.a_p * p_hpa)

    def sensibilidad_c_por_mw(self, mw: float) -> float:
        return self.a_mw + 2 * self.a_mw2 * mw

    def mw_limite_t54(self, t2_c: float, p_hpa: float,
                      objetivo_c: Optional[float] = None) -> Optional[float]:
        """Raíz positiva de la cuadrática para T54 = objetivo.

        La parábola T54(MW) tiene el vértice en ~8,5 MW, muy por debajo del rango
        de operación, así que la raíz que interesa es siempre la mayor.

        Devuelve None si el objetivo es inalcanzable a cualquier potencia
        (discriminante negativo). Con los rangos reales no pasa, pero el guard
        evita un ValueError silencioso ante condiciones absurdas.
        """
        objetivo = self.objetivo_t54_c if objetivo_c is None else objetivo_c
        a, b = self.a_mw2, self.a_mw
        c = self.c0 + self.a_t2 * t2_c + self.a_p * p_hpa - objetivo
        disc = b * b - 4 * a * c
        if disc < 0:
            return None
        return (-b + math.sqrt(disc)) / (2 * a)

    # --- velocidad ---
    def ngg_max_rpm(self, t2_c: float) -> float:
        """Schedule de Woodward: velocidad corregida con tope físico.

        El tramo inclinado protege el número de Mach relativo en las primeras
        etapas (transónicas por diseño); el tramo plano, la tensión centrífuga.
        """
        return self.ngg_ref_rpm * min(1.0, math.sqrt(self.theta(t2_c)))

    def ngg_corregida_rpm(self, ngg_rpm: float, t2_c: float) -> float:
        return ngg_rpm / math.sqrt(self.theta(t2_c))

    def mw_limite_ngg(self, t2_c: float, p_hpa: float) -> float:
        """Potencia corregida constante en el tope de velocidad."""
        return self.k_ngg * self.delta(p_hpa) * math.sqrt(self.theta(t2_c))

    # --- combinado ---
    def techo(self, t2_c: float, p_hpa: float,
              objetivo_c: Optional[float] = None) -> "Techo":
        lim_t54 = self.mw_limite_t54(t2_c, p_hpa, objetivo_c)
        lim_ngg = self.mw_limite_ngg(t2_c, p_hpa)
        if lim_t54 is None:
            valor, quien, holgura = lim_ngg, "NGG", None
        elif lim_ngg < lim_t54:
            valor, quien, holgura = lim_ngg, "NGG", lim_t54 - lim_ngg
        else:
            valor, quien, holgura = lim_t54, "T54", lim_ngg - lim_t54
        fuera = []
        if not self.rango_t2.contiene(t2_c):
            fuera.append("T2")
        if not self.rango_p.contiene(p_hpa):
            fuera.append("P")
        if not self.rango_mw.contiene(valor):
            fuera.append("MW")
        return Techo(
            mw=valor, limita=quien, mw_t54=lim_t54, mw_ngg=lim_ngg,
            holgura_mw=holgura, banda_mw=self.banda_mw,
            empate=(holgura is not None and holgura < self.banda_mw),
            fuera_de_rango=fuera, modelo=self.version,
        )

    def t2_de_cruce(self, p_hpa: float,
                    objetivo_c: Optional[float] = None) -> Optional[float]:
        """T2 donde los dos límites se igualan. Debajo manda NGG, encima T54."""
        def dif(t: float) -> Optional[float]:
            lt = self.mw_limite_t54(t, p_hpa, objetivo_c)
            return None if lt is None else self.mw_limite_ngg(t, p_hpa) - lt

        lo, hi = -25.0, 30.0
        flo, fhi = dif(lo), dif(hi)
        if flo is None or fhi is None or flo * fhi > 0:
            return None
        for _ in range(60):
            medio = (lo + hi) / 2
            fm = dif(medio)
            if fm is None:
                return None
            if flo * fm <= 0:
                hi = medio
            else:
                lo, flo = medio, fm
        return (lo + hi) / 2


@dataclass(frozen=True)
class Techo:
    mw: float
    limita: str                     # "NGG" | "T54"
    mw_t54: Optional[float]
    mw_ngg: float
    holgura_mw: Optional[float]     # distancia al otro límite
    banda_mw: float
    empate: bool                    # holgura menor que la banda: no afirmar quién manda
    fuera_de_rango: list = field(default_factory=list)
    modelo: str = ""

    def como_dict(self) -> dict:
        return {
            "techo_mw": round(self.mw, 3),
            "limita": self.limita,
            "mw_t54": None if self.mw_t54 is None else round(self.mw_t54, 3),
            "mw_ngg": round(self.mw_ngg, 3),
            "holgura_mw": None if self.holgura_mw is None else round(self.holgura_mw, 3),
            "banda_mw": self.banda_mw,
            "empate": self.empate,
            "fuera_de_rango": self.fuera_de_rango,
            "modelo": self.modelo,
        }


# --------------------------------------------------------------------------
# Registro de modelos. Una entrada por máquina.
# --------------------------------------------------------------------------

TG3 = ModeloTurbina(
    maquina="TG3",
    version="tg3-v5-20260919",
    objetivo_t54_c=815.0,
    c0=1094.56093, a_mw=-23.30489, a_mw2=1.36548, a_t2=2.02196, a_p=-0.34425,
    ngg_ref_rpm=10050.0, k_ngg=19.414,
    rango_mw=Rango(12.9, 19.3),
    rango_t2=Rango(-2.0, 16.0),
    rango_p=Rango(988.0, 1027.0),
    banda_mw=0.15,
    rmse_t54_c=2.23,
    notas=(
        "Termico: 45.232 muestras estacionarias 06-15/09/2026 con QNH horario de "
        "SAWE; validacion dejando un dia afuera en MW>17,5: sesgo -0,04 C, RMSE "
        "2,23 C. Velocidad: 670 muestras en el tope de NGG, dispersion 0,083 MW "
        "en potencia corregida. El objetivo de 815 C es margen seguro de Generación , no "
        "consigna del control. Banda +-0,15 MW (2 sigma), pero en modo isocrono "
        "la maquina fluctua 0,70 MW pico a pico en la mediana: la reserva la "
        "manda el swing, no el ajuste."
    ),
)

# TG4 es una LM2500+ de 29 MW: MISMA ESTRUCTURA, NINGUN COEFICIENTE EN COMUN.
# No la agregues copiando los de TG3 — ni siquiera el 10050 del schedule, que en
# la LM2500+ es otro. Hace falta su propio dataset y su propia tabla T_NGGMAX de
# Woodward. Mientras no exista, /api/v1/turbinas/TG4 sirve datos de operacion
# pero NO techo: es preferible no dar un numero a dar uno inventado.
# TG1 y TG2 son Fiat: otra arquitectura, ni siquiera aplica esta estructura.

MODELOS: dict[str, ModeloTurbina] = {TG3.maquina: TG3}


def modelo_de(maquina: str) -> Optional[ModeloTurbina]:
    return MODELOS.get(maquina.upper())


def presion_estacion_desde_qnh(qnh_hpa: float) -> float:
    return qnh_hpa - QNH_A_ESTACION_HPA
