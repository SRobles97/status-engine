from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from engine.schedule import on_schedule_mask, union_ranges

SCL = ZoneInfo("America/Santiago")  # junio = UTC-4


def _utc(day, h, m=0):
    return datetime(2026, 6, day, h, m, tzinfo=timezone.utc)


def test_on_schedule_mask_with_ranges():
    # Rangos tal como los entrega fetch_schedule_ranges: aware, en cualquier
    # zona. 08:00–17:00 local del lunes 22 = 12:00–21:00 UTC; [start, end).
    ranges = [(datetime(2026, 6, 22, 8, 0, tzinfo=SCL),
               datetime(2026, 6, 22, 17, 0, tzinfo=SCL))]
    times = [
        _utc(22, 11, 30),  # 07:30 local → fuera
        _utc(22, 12, 0),   # 08:00 local → dentro (inicio inclusivo)
        _utc(22, 12, 30),  # 08:30 local → dentro
        _utc(22, 21, 0),   # 17:00 local → fuera (fin exclusivo)
        _utc(22, 21, 30),  # 17:30 local → fuera
    ]
    assert on_schedule_mask(times, ranges) == [False, True, True, False, False]


def test_on_schedule_mask_overnight_and_extra_ranges():
    # Turno noche 22:00→06:00 (un solo rango que cruza la medianoche) más un
    # bloque extra pegado al final; ninguno se parte por día.
    night = (_utc(22, 22), _utc(23, 6))
    extra = (_utc(23, 6), _utc(23, 7))
    times = [_utc(22, 21), _utc(22, 23), _utc(23, 2), _utc(23, 6, 30), _utc(23, 7)]
    assert on_schedule_mask(times, [night, extra]) == [False, True, True, True, False]


def test_on_schedule_mask_without_ranges_is_all_false():
    # Con horario pero sin horas en la ventana (p. ej. un domingo): nada cae en turno.
    assert on_schedule_mask([_utc(21, 12), _utc(21, 13)], []) == [False, False]


def test_union_ranges_merges_overlapping_and_touching():
    a = (_utc(22, 8), _utc(22, 16))
    b = (_utc(22, 10), _utc(22, 18))   # se superpone (otro shift_type)
    c = (_utc(22, 18), _utc(22, 19))   # toca el final
    d = (_utc(22, 20), _utc(22, 21))   # separado
    assert union_ranges([d, b, a, c]) == [(_utc(22, 8), _utc(22, 19)), d]


def test_union_ranges_normalises_to_utc():
    a = (datetime(2026, 6, 22, 8, tzinfo=SCL), datetime(2026, 6, 22, 9, tzinfo=SCL))
    (start, end), = union_ranges([a])
    assert start == _utc(22, 12) and start.tzinfo == timezone.utc
    assert end - start == timedelta(hours=1)
