"""Rangos de horario de un dispositivo.

El horario ya no se resuelve en Python: la BD lo resuelve (horario regular,
excepciones y horas extras) en device_schedule_blocks, y
repository.fetch_schedule_ranges lo entrega como rangos [start, end) aware,
unidos y ordenados. Un turno noche es un solo rango que cruza la medianoche.

Los bloques de distinto shift_type PUEDEN superponerse: todo lo que sume
segundos debe pasar antes por union_ranges.
"""
from __future__ import annotations

from bisect import bisect_right
from datetime import datetime, timezone
from typing import Iterable, List, Sequence, Tuple

Range = Tuple[datetime, datetime]


def union_ranges(ranges: Iterable[Range]) -> List[Range]:
    """Unión ordenada en UTC; fusiona rangos que se superponen o se tocan."""
    pairs = sorted((a.astimezone(timezone.utc), b.astimezone(timezone.utc))
                   for a, b in ranges)
    merged: List[Range] = []
    for a, b in pairs:
        if merged and a <= merged[-1][1]:
            if b > merged[-1][1]:
                merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    return merged


def on_schedule_mask(times: Sequence[datetime], ranges: Sequence[Range]) -> List[bool]:
    """Por cada instante (aware), True si cae en algún rango [start, end)."""
    merged = union_ranges(ranges)
    starts = [a for a, _ in merged]
    mask: List[bool] = []
    for t in times:
        i = bisect_right(starts, t) - 1
        mask.append(i >= 0 and t < merged[i][1])
    return mask
