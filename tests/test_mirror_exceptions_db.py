"""Espejo de excepciones piloto ← origen contra una BD real (se salta sin DB_DSN).

Siembra con SQL directo dentro de una transacción y hace ROLLBACK al final.
"""
import os

import psycopg2
import pytest

from engine import repository

DSN = os.environ.get("DB_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="DB_DSN no definido")


@pytest.fixture
def conn():
    c = psycopg2.connect(DSN)
    try:
        yield c
    finally:
        c.rollback()
        c.close()


def _device(cur, company_id, key):
    cur.execute(
        "INSERT INTO devices (company_id, device_key, display_name, timezone, is_active) "
        "VALUES (%s, %s, %s, 'America/Santiago', true) RETURNING id",
        (company_id, key, key),
    )
    return cur.fetchone()[0]


def test_mirror_exceptions_db(conn):
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO companies (name, slug) VALUES ('mirror-exc-test', 'mirror-exc-test') "
            "RETURNING id")
        company_id = cur.fetchone()[0]
        src = _device(cur, company_id, "mirror-exc-src")
        pilot = _device(cur, company_id, "mirror-exc-pilot")
        cur.execute(
            "INSERT INTO device_schedule_exceptions "
            "(device_id, shift_type, date, kind, reason, operation_id, source) "
            "VALUES (%s, 'day', '2026-10-05', 'no_work', 'feriado', gen_random_uuid(), 'ui') "
            "RETURNING operation_id",
            (src,),
        )
        op_id = cur.fetchone()[0]

    assert repository.mirror_schedules(conn, src, pilot) is True

    with conn.cursor() as cur:
        cur.execute(
            "SELECT shift_type, date::text, kind, reason, source, operation_id, created_by "
            "FROM device_schedule_exceptions WHERE device_id = %s",
            (pilot,),
        )
        rows = cur.fetchall()
    assert rows == [("day", "2026-10-05", "no_work", "feriado", "pilot_mirror", op_id, None)]

    assert repository.mirror_schedules(conn, src, pilot) is False
