"""Recálculo de días pasados cuando cambia un horario o una excepción.

El motor procesa solo HOY; schedule_change_log (llenado por triggers) dice qué
máquina cambió y desde qué fecha. Cada iteración corre lo normal y después
re-corre, con una ventana más ancha, solo las máquinas afectadas.
"""
import os
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import psycopg2
import pytest

import main as main_mod
from engine import repository
from engine.config import Settings
from engine.discovery import DiscoveredAlgorithm
from engine.runner import RunResult

NOW = datetime(2026, 10, 22, 15, tzinfo=timezone.utc)  # 12:00 en Santiago
TODAY = date(2026, 10, 22)


def _algo(device_key, source_device_key=None):
    return SimpleNamespace(company="Co", device_key=device_key, name="threshold",
                           source_device_key=source_device_key, gap_seconds=None)


def _setup(monkeypatch, discovered, changes, *, max_id=10, results=None):
    """Repo y runner falsos. `changes` es lo que devuelve fetch_schedule_changes."""
    repo = MagicMock()
    repo.try_advisory_lock.return_value = True
    repo.device_timezone.return_value = "America/Santiago"
    repo.max_schedule_change_id.return_value = max_id
    repo.fetch_schedule_changes.return_value = changes
    monkeypatch.setattr(main_mod, "discover", lambda *a, **k: discovered)
    calls = []

    def fake_run_all(repo_, conn, discovered_list, now, window_days, default_tz, **kw):
        calls.append((list(discovered_list), window_days, now))
        return results or [RunResult(d.device_id, "threshold", 1, 1, "ok")
                           for d in discovered_list]

    monkeypatch.setattr(main_mod, "run_all", fake_run_all)
    settings = Settings(db_dsn="postgresql://x", algorithms_dir="/nope")
    return repo, calls, settings


def test_change_for_past_date_triggers_windowed_rerun(monkeypatch):
    a = DiscoveredAlgorithm(_algo("A"), 1)
    b = DiscoveredAlgorithm(_algo("B"), 2)
    repo, calls, settings = _setup(monkeypatch, [a, b], (15, {1: date(2026, 10, 19)}))
    cursor = main_mod.ScheduleChangeCursor(last_id=10)

    main_mod.run_iteration(settings, repo=repo, now=NOW, changes=cursor)

    assert len(calls) == 2
    assert calls[0] == ([a, b], 0, NOW)          # lo normal: hoy
    assert calls[1] == ([a], 3, NOW)             # solo la máquina afectada
    repo.fetch_schedule_changes.assert_called_once()
    args = repo.fetch_schedule_changes.call_args.args
    assert args[1] == 10 and sorted(args[2]) == [1, 2]
    assert cursor.last_id == 15


def test_change_for_today_needs_no_extra_run(monkeypatch):
    a = DiscoveredAlgorithm(_algo("A"), 1)
    repo, calls, settings = _setup(monkeypatch, [a], (11, {1: TODAY}))
    cursor = main_mod.ScheduleChangeCursor(last_id=10)

    main_mod.run_iteration(settings, repo=repo, now=NOW, changes=cursor)

    assert [c[1] for c in calls] == [0]
    assert cursor.last_id == 11


def test_window_capped_at_35_days(monkeypatch, capsys):
    a = DiscoveredAlgorithm(_algo("A"), 1)
    repo, calls, settings = _setup(monkeypatch, [a], (11, {1: date(2026, 1, 1)}))
    cursor = main_mod.ScheduleChangeCursor(last_id=10)

    main_mod.run_iteration(settings, repo=repo, now=NOW, changes=cursor)

    assert calls[1] == ([a], 35, NOW)
    assert "ADVERTENCIA" in capsys.readouterr().err


def test_change_on_source_reruns_pilot(monkeypatch):
    # El piloto (write 79) lee del origen 5; el origen también tiene su propio algoritmo.
    src = DiscoveredAlgorithm(_algo("SRC"), 5)
    pilot = DiscoveredAlgorithm(_algo("PIL", source_device_key="SRC"), 79, source_device_id=5)
    other = DiscoveredAlgorithm(_algo("OTHER"), 6)
    repo, calls, settings = _setup(monkeypatch, [src, pilot, other], (12, {5: date(2026, 10, 20)}))
    cursor = main_mod.ScheduleChangeCursor(last_id=10)

    main_mod.run_iteration(settings, repo=repo, now=NOW, changes=cursor)

    # Se filtra por read_id: 79 no se consulta, el origen 5 sí.
    assert sorted(repo.fetch_schedule_changes.call_args.args[2]) == [5, 6]
    assert calls[1] == ([src, pilot], 2, NOW)


def test_today_is_local_to_device_timezone(monkeypatch):
    # 02:00 UTC del 22 = 23:00 del 21 en Santiago: "hoy" allí es el 21.
    a = DiscoveredAlgorithm(_algo("A"), 1)
    repo, calls, settings = _setup(monkeypatch, [a], (11, {1: date(2026, 10, 20)}))
    now = datetime(2026, 10, 22, 2, tzinfo=timezone.utc)

    main_mod.run_iteration(settings, repo=repo, now=now,
                           changes=main_mod.ScheduleChangeCursor(last_id=10))

    assert calls[1][1] == 1


def test_without_cursor_changes_are_ignored(monkeypatch):
    # tools/backfill y las pruebas viejas llaman sin cursor: ni se lee el log.
    a = DiscoveredAlgorithm(_algo("A"), 1)
    repo, calls, settings = _setup(monkeypatch, [a], (11, {1: date(2026, 10, 1)}))

    main_mod.run_iteration(settings, repo=repo, now=NOW)

    assert len(calls) == 1
    repo.fetch_schedule_changes.assert_not_called()
    repo.max_schedule_change_id.assert_not_called()


def test_first_iteration_initialises_cursor_without_recompute(monkeypatch):
    a = DiscoveredAlgorithm(_algo("A"), 1)
    repo, calls, settings = _setup(monkeypatch, [a], (11, {1: date(2026, 10, 1)}), max_id=42)
    cursor = main_mod.ScheduleChangeCursor()

    main_mod.run_iteration(settings, repo=repo, now=NOW, changes=cursor)

    assert len(calls) == 1
    repo.fetch_schedule_changes.assert_not_called()
    assert cursor.last_id == 42


def test_failed_rerun_keeps_cursor_for_retry(monkeypatch):
    a = DiscoveredAlgorithm(_algo("A"), 1)
    repo, calls, settings = _setup(
        monkeypatch, [a], (15, {1: date(2026, 10, 19)}),
        results=[RunResult(1, "threshold", 0, 0, "error", "boom")])
    cursor = main_mod.ScheduleChangeCursor(last_id=10)

    main_mod.run_iteration(settings, repo=repo, now=NOW, changes=cursor)

    assert len(calls) == 2
    assert cursor.last_id == 10


def test_failed_commit_keeps_cursor_for_retry(monkeypatch):
    a = DiscoveredAlgorithm(_algo("A"), 1)
    repo, calls, settings = _setup(monkeypatch, [a], (15, {1: date(2026, 10, 19)}))
    conn = repo.connect.return_value
    # El primer commit (lo normal) pasa; el del recálculo falla.
    conn.commit.side_effect = [None, RuntimeError("commit lost")]
    cursor = main_mod.ScheduleChangeCursor(last_id=10)

    with pytest.raises(RuntimeError):
        main_mod.run_iteration(settings, repo=repo, now=NOW, changes=cursor)

    assert cursor.last_id == 10


def test_lock_not_acquired_leaves_cursor(monkeypatch):
    a = DiscoveredAlgorithm(_algo("A"), 1)
    repo, calls, settings = _setup(monkeypatch, [a], (15, {1: date(2026, 10, 19)}))
    repo.try_advisory_lock.return_value = False
    cursor = main_mod.ScheduleChangeCursor()

    main_mod.run_iteration(settings, repo=repo, now=NOW, changes=cursor)

    assert calls == [] and cursor.last_id is None


# --- repositorio contra una BD real (se salta sin DB_DSN) --------------------

DSN = os.environ.get("DB_DSN")


@pytest.fixture
def conn():
    if not DSN:
        pytest.skip("DB_DSN no definido")
    c = psycopg2.connect(DSN)
    try:
        yield c
    finally:
        c.rollback()
        c.close()


def test_fetch_schedule_changes_db(conn):
    with conn.cursor() as cur:
        start = repository.max_schedule_change_id(conn)
        cur.execute(
            "INSERT INTO schedule_change_log (device_id, from_date) VALUES "
            "(900001, '2026-10-10'), (900001, '2026-10-05'), (900002, '2026-10-01'), "
            "(900003, '2026-09-01') RETURNING id")
        ids = [r[0] for r in cur.fetchall()]

    new_max, changes = repository.fetch_schedule_changes(conn, start, [900001, 900002])
    # El máximo cubre también las filas de máquinas no pedidas, para no releerlas.
    assert new_max == max(ids)
    assert changes == {900001: date(2026, 10, 5), 900002: date(2026, 10, 1)}
    assert repository.max_schedule_change_id(conn) == max(ids)

    assert repository.fetch_schedule_changes(conn, new_max, [900001]) == (new_max, {})
