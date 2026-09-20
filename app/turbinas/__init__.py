"""
Turbinas — datos de funcionamiento de TG3/TG4 y techo de potencia.

CergCDC es un cliente más de la API de la usina (/api/tg3, /api/tg4): la lee
sin modificarla, la normaliza, la enriquece con presión barométrica y el techo
de potencia, persiste y la sirve en un espacio de nombres propio y versionado
(/api/v1/turbinas/). Los sistemas legacy que consumen la API de la usina no se
enteran de nada.
"""
