from unittest.mock import MagicMock, patch

import pandas as pd
from engine import repository


def _conn_with_cursor():
    cur = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    return conn, cur


def test_resolve_device_id_returns_value():
    conn, cur = _conn_with_cursor()
    cur.fetchone.return_value = (52,)
    assert repository.resolve_device_id(conn, "F1") == 52
    sql, params = cur.execute.call_args.args
    assert "device_key = %s" in sql
    assert "c.name" not in sql  # company is not part of resolution
    assert params == ("F1",)


def test_resolve_device_id_none_when_missing():
    conn, cur = _conn_with_cursor()
    cur.fetchone.return_value = None
    assert repository.resolve_device_id(conn, "ghost") is None


def test_fetch_window_builds_whitelisted_query():
    conn, cur = _conn_with_cursor()
    cur.fetchall.return_value = [
        (pd.Timestamp("2026-06-20T12:00Z"), 1500.0),
    ]
    cur.description = [("time",), ("phase_a_active_power",)]
    df = repository.fetch_window(conn, 52, "phase_a_active_power",
                                 pd.Timestamp("2026-06-20T00:00:00Z"), pd.Timestamp("2026-06-21T00:00:00Z"))
    assert list(df.columns) == ["time", "phase_a_active_power"]
    assert len(df) == 1
    sql = cur.execute.call_args.args[0]
    assert "phase_a_active_power" in sql and "device_id = %s" in sql


def test_fetch_window_rejects_non_whitelisted_column():
    conn, _ = _conn_with_cursor()
    import pytest
    with pytest.raises(ValueError):
        repository.fetch_window(conn, 52, "drop_table", None, None)


def test_upsert_measurement_status_uses_execute_values():
    conn, cur = _conn_with_cursor()
    with patch("engine.repository.execute_values") as ev:
        n = repository.upsert_measurement_status(
            conn, 52, [pd.Timestamp("2026-06-20T12:00Z")], ["LOAD"], "threshold")
    assert n == 1
    template_sql = ev.call_args.args[1]
    assert "measurement_status" in template_sql
    assert "ON CONFLICT (device_id, time) DO UPDATE" in template_sql
    rows = ev.call_args.args[2]
    assert rows == [(52, pd.Timestamp("2026-06-20T12:00Z"), "LOAD", "threshold")]


def test_upsert_device_algo_status_upserts_pk():
    conn, cur = _conn_with_cursor()
    repository.upsert_device_algo_status(
        conn, 52, "LOAD", "threshold", pd.Timestamp("2026-06-20T12:00Z"), 100)
    sql, params = cur.execute.call_args.args
    assert "device_algo_status" in sql
    assert "ON CONFLICT (device_id) DO UPDATE" in sql
    assert params[0] == 52 and params[1] == "LOAD"


def test_insert_run_log_writes_all_fields():
    conn, cur = _conn_with_cursor()
    repository.insert_run_log(conn, company="C", device_key="D", device_id=52,
                              algorithm="threshold", processed_count=10, updated_count=10,
                              result="ok", error_detail=None, duration_ms=5)
    sql, params = cur.execute.call_args.args
    assert "status_run_log" in sql
    assert params == ("C", "D", 52, "threshold", 10, 10, "ok", None, 5)


def test_try_advisory_lock_returns_bool():
    conn, cur = _conn_with_cursor()
    cur.fetchone.return_value = (True,)
    assert repository.try_advisory_lock(conn, 9_400_000_000) is True
    sql, params = cur.execute.call_args.args
    assert "pg_try_advisory_lock" in sql and params == (9_400_000_000,)


def test_fetch_schedule_ranges_unions_blocks_in_utc():
    from datetime import date, datetime, timedelta, timezone
    scl = timezone(timedelta(hours=-3))
    conn, cur = _conn_with_cursor()
    # (block_start, block_end) de device_schedule_blocks: dos shift_type que se
    # superponen y un bloque extra pegado → un solo rango.
    cur.fetchall.return_value = [
        (datetime(2026, 10, 5, 8, tzinfo=scl), datetime(2026, 10, 5, 16, tzinfo=scl)),
        (datetime(2026, 10, 5, 10, tzinfo=scl), datetime(2026, 10, 5, 18, tzinfo=scl)),
        (datetime(2026, 10, 5, 18, tzinfo=scl), datetime(2026, 10, 5, 19, tzinfo=scl)),
    ]
    ranges = repository.fetch_schedule_ranges(conn, 42, date(2026, 10, 4), date(2026, 10, 6))
    assert ranges == [(datetime(2026, 10, 5, 11, tzinfo=timezone.utc),
                       datetime(2026, 10, 5, 22, tzinfo=timezone.utc))]
    assert ranges[0][0].tzinfo == timezone.utc
    sql, params = cur.execute.call_args.args
    assert "device_schedule_blocks(%s::bigint[], %s, %s)" in sql
    assert params == ([42], date(2026, 10, 4), date(2026, 10, 6))


def test_fetch_no_work_days_applies_the_rule():
    from datetime import date
    conn, cur = _conn_with_cursor()
    d1, d2, d3, d4 = (date(2026, 10, d) for d in (4, 5, 6, 7))
    cur.fetchall.side_effect = [
        # shift_date con al menos un bloque
        [(d3,)],
        # (shift_date, source) de device_schedule_days, todos los shift_type
        [(d1, "none"),                                # domingo común → no se blanquea
         (d2, "exc_no_work"), (d2, "none"),           # feriado por excepción
         (d3, "exc_no_work"),                         # night sin trabajo, pero day tiene bloques
         (d4, "jsonb_recurring")],                    # feriado recurrente heredado
    ]
    assert repository.fetch_no_work_days(conn, 42, d1, d4) == {d2, d4}
    blocks_sql, blocks_params = cur.execute.call_args_list[0].args
    days_sql, days_params = cur.execute.call_args_list[1].args
    assert "device_schedule_blocks(%s::bigint[], %s, %s)" in blocks_sql
    assert "device_schedule_days(%s::bigint[], %s, %s)" in days_sql
    assert blocks_params == days_params == ([42], d1, d4)


def test_fetch_no_work_days_ignores_days_outside_the_range():
    from datetime import date
    conn, cur = _conn_with_cursor()
    cur.fetchall.side_effect = [[], [(date(2026, 10, 3), "exc_no_work")]]
    assert repository.fetch_no_work_days(
        conn, 42, date(2026, 10, 4), date(2026, 10, 5)) == set()


def test_has_schedule_checks_schedules_and_exceptions():
    conn, cur = _conn_with_cursor()
    cur.fetchone.return_value = (True,)
    assert repository.has_schedule(conn, 42) is True
    sql, params = cur.execute.call_args.args
    assert "device_schedules" in sql and "device_schedule_exceptions" in sql
    assert params == (42, 42)
    cur.fetchone.return_value = (False,)
    assert repository.has_schedule(conn, 42) is False


def test_fetch_window_includes_extra_columns():
    conn, cur = _conn_with_cursor()
    cur.fetchall.return_value = [(pd.Timestamp("2026-06-20T12:00:00Z"), 1500.0, 12.0)]
    df = repository.fetch_window(conn, 42, "phase_a_active_power",
                                pd.Timestamp("2026-06-20T00:00:00Z"),
                                pd.Timestamp("2026-06-21T00:00:00Z"),
                                extra_columns=["total_current"])
    assert list(df.columns) == ["time", "phase_a_active_power", "total_current"]
    assert "total_current" in cur.execute.call_args.args[0]


def test_fetch_window_rejects_non_whitelisted_extra():
    import pytest
    conn, _ = _conn_with_cursor()
    with pytest.raises(ValueError):
        repository.fetch_window(conn, 42, "phase_a_active_power", None, None,
                                extra_columns=["evil"])


def test_fetch_threshold_minutes():
    conn, cur = _conn_with_cursor()
    cur.fetchone.return_value = (15.0,)
    assert repository.fetch_threshold_minutes(conn, 52) == 15.0
    sql, params = cur.execute.call_args.args
    assert "device_threshold_config" in sql and params == (52,)


def test_fetch_threshold_minutes_none():
    conn, cur = _conn_with_cursor()
    cur.fetchone.return_value = None
    assert repository.fetch_threshold_minutes(conn, 52) is None


def test_delete_algo_intervals_for_day_scopes_source_and_day():
    from datetime import date
    conn, cur = _conn_with_cursor()
    repository.delete_algo_intervals_for_day(conn, 52, date(2026, 6, 22), "America/Santiago")
    sql, params = cur.execute.call_args.args
    assert "DELETE FROM device_state_intervals" in sql
    assert "source = %s" in sql and "AT TIME ZONE" in sql
    assert params == (52, "algo", "America/Santiago", date(2026, 6, 22))


def test_close_open_algo_intervals_before_trims_any_overlap():
    """No sólo los abiertos: un cerrado que invade la ventana bloquea igual.

    Incidente 2026-08-07: cerrar el abierto en la fecha equivocada dejó un
    intervalo CERRADO cubriendo el día que el motor iba a reconstruir, y el
    choque con ex_device_interval_overlap continuó idéntico.
    """
    from datetime import datetime, timezone
    conn, cur = _conn_with_cursor()
    cutoff = datetime(2026, 8, 6, 4, tzinfo=timezone.utc)
    repository.close_open_algo_intervals_before(conn, 71, cutoff)
    sql, params = cur.execute.call_args.args
    assert "UPDATE device_state_intervals" in sql
    assert "start_time < %s" in sql
    assert "end_time IS NULL OR end_time > %s" in sql, (
        "debe recortar también intervalos cerrados que cruzan el corte"
    )
    assert params == (cutoff, 71, "algo", cutoff, cutoff)


def test_insert_intervals_uses_execute_values_with_source():
    from datetime import datetime, timezone
    from engine.intervals import IntervalRow
    conn, cur = _conn_with_cursor()
    rows = [IntervalRow(device_id=52, source="algo", state="LOAD",
                        start_time=datetime(2026, 6, 22, 12, tzinfo=timezone.utc),
                        end_time=None, measurement_count=3, is_allowed=False,
                        on_schedule_seconds=0, on_schedule_ratio=0.0,
                        on_schedule=False, on_schedule_rule="majority")]
    with patch("engine.repository.execute_values") as ev:
        n = repository.insert_intervals(conn, rows)
    assert n == 1
    template_sql = ev.call_args.args[1]
    assert "device_state_intervals" in template_sql and "source" in template_sql
    values = ev.call_args.args[2]
    assert values[0][0] == 52 and values[0][1] == "algo" and values[0][2] == "LOAD"


def test_get_or_create_unassigned_returns_existing():
    conn, cur = _conn_with_cursor()
    cur.fetchone.return_value = (7,)
    assert repository.get_or_create_unassigned_classification(conn, 3) == 7
    sql, params = cur.execute.call_args_list[0].args
    assert "classifications" in sql and params == (3, "Sin asignar")


def test_get_or_create_unassigned_creates_when_missing():
    conn, cur = _conn_with_cursor()
    # First fetchone (SELECT) misses; second (INSERT RETURNING) returns new id
    cur.fetchone.side_effect = [None, (11,)]
    result = repository.get_or_create_unassigned_classification(conn, 5)
    assert result == 11
    # Two execute calls: SELECT then INSERT
    assert cur.execute.call_count == 2
    insert_sql, insert_params = cur.execute.call_args_list[1].args
    assert "INSERT INTO classifications" in insert_sql
    assert insert_params[0] == 5 and insert_params[1] == "Sin asignar"
