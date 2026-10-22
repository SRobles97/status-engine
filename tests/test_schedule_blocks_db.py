"""fetch_schedule_ranges / fetch_no_work_days / has_schedule contra la BD real.

Se salta sin DB_DSN. Siembra con SQL directo en una transacción que siempre
se revierte: nada queda persistido.
"""
import json
import os
import uuid
from datetime import date, datetime, timezone

import pytest

from engine import repository

DSN = os.environ.get("DB_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="DB_DSN no definido")

# Lunes a viernes 08:00–17:00, sin colaciones.
WEEKDAYS = {d: {"workHours": {"start": "08:00", "end": "17:00"}}
            for d in ("monday", "tuesday", "wednesday", "thursday", "friday")}


@pytest.fixture
def conn():
    c = repository.connect(DSN)
    try:
        yield c
    finally:
        c.rollback()
        c.close()


def _seed_device(conn) -> int:
    tag = f"se-{uuid.uuid4().hex[:12]}"
    with conn.cursor() as cur:
        cur.execute("INSERT INTO companies (name, slug) VALUES (%s, %s) RETURNING id",
                    (tag, tag))
        company_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO devices (company_id, device_key, display_name, timezone, is_active) "
            "VALUES (%s, %s, 'status-engine test', 'America/Santiago', true) RETURNING id",
            (company_id, f"{tag}-dev"))
        return cur.fetchone()[0]


def _add_schedule(conn, device_id):
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO device_schedules (device_id, valid_from, day_schedules, shift_type) "
            "VALUES (%s, '2026-01-01', %s::jsonb, 'day')",
            (device_id, json.dumps(WEEKDAYS)))


def _add_exception(conn, device_id, day, kind, **cols):
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO device_schedule_exceptions "
            "(device_id, shift_type, date, kind, extra_minutes, extra_position, operation_id) "
            "VALUES (%s, 'day', %s, %s, %s, %s, %s)",
            (device_id, day, kind, cols.get("extra_minutes"), cols.get("extra_position"),
             str(uuid.uuid4())))


def _utc(day, h):
    return datetime(2026, 10, day, h, tzinfo=timezone.utc)


def test_fetch_schedule_ranges_includes_exception_extra(conn):
    dev = _seed_device(conn)
    _add_schedule(conn, dev)
    # Martes 2026-10-06: 2 h extra después del turno → 08:00–19:00 local (UTC-3).
    _add_exception(conn, dev, date(2026, 10, 6), "extra_hours",
                   extra_minutes=120, extra_position="after")
    ranges = repository.fetch_schedule_ranges(conn, dev, date(2026, 10, 5), date(2026, 10, 6))
    assert ranges == [(_utc(5, 11), _utc(5, 20)), (_utc(6, 11), _utc(6, 22))]
    assert all(a.tzinfo == timezone.utc for a, _ in ranges)


def test_fetch_no_work_days_exception(conn):
    dev = _seed_device(conn)
    _add_schedule(conn, dev)
    # Miércoles 2026-10-07 feriado por excepción; el domingo 04 no se blanquea.
    _add_exception(conn, dev, date(2026, 10, 7), "no_work")
    days = repository.fetch_no_work_days(conn, dev, date(2026, 10, 4), date(2026, 10, 8))
    assert days == {date(2026, 10, 7)}
    ranges = repository.fetch_schedule_ranges(conn, dev, date(2026, 10, 7), date(2026, 10, 7))
    assert ranges == []


def test_has_schedule_follows_schedules_or_exceptions(conn):
    bare = _seed_device(conn)
    assert repository.has_schedule(conn, bare) is False
    only_exc = _seed_device(conn)
    _add_exception(conn, only_exc, date(2026, 10, 7), "no_work")
    assert repository.has_schedule(conn, only_exc) is True
    sched = _seed_device(conn)
    _add_schedule(conn, sched)
    assert repository.has_schedule(conn, sched) is True
