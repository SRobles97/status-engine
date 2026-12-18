from engine.algorithms import ThresholdAlgorithm

# Sandvik — Prensa 600 (id 82, device_key "prensa 600"), notebook
# "Producción Disp Sandvik Prensa600 261027".
# Corre sobre el dispositivo ORIGINAL, sin piloto: lee y escribe en el mismo
# device_id con source='algo', en paralelo a los intervalos 'power' del worker
# de umbrales. Lo que muestran tarjetas y reportes lo elige devices.card_source.
#
# Umbral 25 A sobre total_current, relleno de huecos cortos y piso de
# duración para LOAD (las dos pasadas del notebook, en ese orden).
# El notebook cuenta muestras (< 180 y < 60); el motor mide tiempo. Este
# dispositivo reporta cada ~5 s (mediana 2026-10-13..16), así que son
# 15 y 5 minutos.
#
# no_data_as_off (2026-12-18): el tiempo dentro del horario sin muestras
# (medidor desconectado o sin energía) cuenta como OFF, no como "sin datos".
ALGORITHM = ThresholdAlgorithm(
    company="Sandvik",
    device_key="prensa 600",
    power_column="total_current",
    threshold_w=25,
    smoothing_minutes=15,
    min_load_minutes=5,
    no_data_as_off=True,
)
