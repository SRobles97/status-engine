"""Huecos sin datos dentro del horario → OFF (opt-in por algoritmo: no_data_as_off).

Sin la opción, un hueco > gap_seconds corta la corrida y deja el tiempo SIN
intervalo, que los reportes muestran como "sin datos". Con la opción, ese tiempo
pasa a OFF (recortado al horario, como cualquier OFF): el medidor de la máquina
se apaga con ella, así que "no reporta" es "está apagada".
"""
from datetime import date, datetime, timezone
from unittest.mock import MagicMock, patch

import pandas as pd

from engine import intervals, runner
from engine.algorithms import ThresholdAlgorithm
from engine.discovery import DiscoveredAlgorithm


def _u(h, m=0, day=22):
    return datetime(2026, 6, day, h, m, tzinfo=timezone.utc)  # lunes


SCHED = [(_u(8), _u(16))]
MIDNIGHT = _u(0)


def _build(times, labels, *, end, ranges=SCHED, flag=True, allowed=15):
    return intervals.build_intervals(
        device_id=1, times=times, statuses=labels, ranges=ranges,
        allowed_minutes=allowed, gap_seconds=300, source="algo",
        rule="majority", tz_name="UTC",
        no_data_as_off=flag, window_start=MIDNIGHT, window_end=end)


def _spans(rows, state):
    return [(r.start_time, r.end_time) for r in rows if r.state == state]


def test_gap_inside_schedule_becomes_off():
    # LOAD 09:00-10:00, apagado sin datos 10:00-11:00, LOAD otra vez
    times = [_u(9, 54), _u(9, 57), _u(10), _u(11), _u(11, 3), _u(11, 6)]
    labels = ["LOAD"] * 6
    rows = _build(times, labels, end=_u(12))
    offs = _spans(rows, "OFF")
    assert (_u(10), _u(11)) in offs
    gap_row = next(r for r in rows if r.state == "OFF" and r.start_time == _u(10))
    assert gap_row.on_schedule and gap_row.on_schedule_seconds == 3600


def test_without_flag_gap_stays_empty():
    times = [_u(9), _u(9, 3), _u(10), _u(10, 3)]
    rows = _build(times, ["LOAD"] * 4, end=_u(10, 3), flag=False)
    assert _spans(rows, "OFF") == []


def test_leading_gap_from_shift_start():
    # turno 08:00, primera muestra 08:30 → OFF 08:00-08:30
    times = [_u(8, 30), _u(8, 31)]
    rows = _build(times, ["LOAD", "LOAD"], end=_u(8, 31))
    assert _spans(rows, "OFF") == [(_u(8), _u(8, 30))]


def test_trailing_silence_closes_load_and_runs_off_until_now():
    # última muestra 10:00 (LOAD), ahora 11:00 → LOAD cerrado y OFF hasta ahora
    times = [_u(9), _u(9, 3), _u(9, 6)]
    rows = _build(times, ["LOAD"] * 3, end=_u(11))
    assert _spans(rows, "LOAD") == [(_u(9), _u(9, 6))]
    assert _spans(rows, "OFF") == [(_u(8), _u(9)), (_u(9, 6), _u(11))]


def test_lone_sample_between_silences_does_not_split_the_stop():
    # 09:03 → silencio → una muestra suelta a las 10:00 → silencio hasta las 11
    times = [_u(9), _u(9, 3), _u(10)]
    rows = _build(times, ["LOAD"] * 3, end=_u(11))
    assert _spans(rows, "OFF") == [(_u(8), _u(9)), (_u(9, 3), _u(11))]


def test_trailing_silence_capped_at_shift_end():
    times = [_u(14, 57), _u(15)]
    rows = _build(times, ["LOAD", "LOAD"], end=_u(20))
    assert _spans(rows, "OFF")[-1] == (_u(15), _u(16))


def test_recent_sample_keeps_trailing_load_open():
    times = [_u(8), _u(8, 3)]
    rows = _build(times, ["LOAD", "LOAD"], end=_u(8, 5))
    assert _spans(rows, "LOAD") == [(_u(8), None)]
    assert _spans(rows, "OFF") == []


def test_gap_merges_with_adjacent_off():
    # OFF medido 09:00-09:30, luego silencio hasta 10:30 → un solo paro
    times = [_u(8), _u(8, 3), _u(8, 30), _u(9, 30), _u(9, 33)]
    labels = ["LOAD", "OFF", "OFF", "OFF", "LOAD"]
    rows = _build(times, labels, end=_u(9, 33))
    assert _spans(rows, "OFF") == [(_u(8, 3), _u(9, 33))]


def test_no_samples_at_all_is_off_for_whole_elapsed_shift():
    rows = _build([], [], end=_u(12))
    assert _spans(rows, "OFF") == [(_u(8), _u(12))]
    assert rows[0].measurement_count == 0


def test_gap_outside_schedule_is_ignored():
    # silencio 17:00-07:00 del día siguiente, fuera de turno
    times = [_u(17), _u(7, day=23)]
    rows = intervals.build_intervals(
        device_id=1, times=times, statuses=["OFF", "OFF"], ranges=SCHED,
        allowed_minutes=15, gap_seconds=300, source="algo", rule="majority",
        tz_name="UTC", no_data_as_off=True, window_start=_u(16),
        window_end=_u(7, day=23))
    assert _spans(rows, "OFF") == []


def test_gap_crossing_midnight_is_split_per_day():
    night = [(_u(22), _u(6, day=23))]
    times = [_u(21), _u(5, day=23)]
    rows = intervals.build_intervals(
        device_id=1, times=times, statuses=["LOAD", "LOAD"], ranges=night,
        allowed_minutes=None, gap_seconds=300, source="algo", rule="majority",
        tz_name="UTC", no_data_as_off=True, window_start=MIDNIGHT,
        window_end=_u(5, day=23))
    assert _spans(rows, "OFF") == [(_u(22), _u(0, day=23)),
                                   (_u(0, day=23), _u(5, day=23))]


def test_short_gap_below_threshold_is_paro_permitido():
    times = [_u(8), _u(8, 3), _u(8, 13), _u(8, 16)]
    rows = _build(times, ["LOAD"] * 4, end=_u(8, 16))
    off = next(r for r in rows if r.state == "OFF")
    assert (off.start_time, off.end_time) == (_u(8, 3), _u(8, 13))
    assert off.is_allowed is True


# --- runner -----------------------------------------------------------------

def _algo(flag):
    return ThresholdAlgorithm(company="C", device_key="D", power_column="total_current",
                              threshold_w=25, no_data_as_off=flag)


def _repo(df):
    repo = MagicMock()
    repo.device_timezone.return_value = "UTC"
    repo.fetch_window.return_value = df
    repo.fetch_schedule_ranges.return_value = SCHED
    repo.fetch_no_work_days.return_value = set()
    repo.has_schedule.return_value = True
    repo.fetch_threshold_minutes.return_value = 15.0
    repo.device_company_id.return_value = 3
    repo.get_or_create_unassigned_classification.return_value = 7
    repo.get_or_create_allowed_classification.return_value = 8
    repo.fetch_algo_classifications_for_day.return_value = {}
    return repo


def test_runner_empty_window_still_emits_off_when_flag_on():
    repo = _repo(pd.DataFrame(columns=["time", "total_current"]))
    disc = DiscoveredAlgorithm(algorithm=_algo(True), device_id=42)
    with patch.object(runner.reporting_mod, "refresh_daily_facts") as m_facts, \
         patch.object(runner.reporting_mod, "refresh_classification_facts"):
        res = runner.run_once(repo, MagicMock(), disc, _u(12), 0, "UTC",
                              on_schedule_only=True, emit_intervals=True,
                              gap_seconds=300)
    assert res.result == "skipped" and res.error_detail == "empty window"
    inserted = repo.insert_intervals.call_args.args[1]
    assert [(r.state, r.start_time, r.end_time) for r in inserted] == [
        ("OFF", _u(8), _u(12))]
    assert inserted[0].classification_id is None  # 4 h > 15 min: no es permitido
    assert m_facts.call_args.args[2] == date(2026, 6, 22)
    repo.upsert_device_algo_status.assert_not_called()


def test_runner_empty_window_without_flag_emits_nothing():
    repo = _repo(pd.DataFrame(columns=["time", "total_current"]))
    disc = DiscoveredAlgorithm(algorithm=_algo(False), device_id=42)
    res = runner.run_once(repo, MagicMock(), disc, _u(12), 0, "UTC",
                          on_schedule_only=True, emit_intervals=True, gap_seconds=300)
    assert res.result == "skipped"
    repo.insert_intervals.assert_not_called()


def test_runner_refreshes_silent_days_in_window():
    # ventana de 2 días; el 21 no tiene ni una muestra → igual se reconstruye
    df = pd.DataFrame({"time": [_u(9), _u(9, 3)], "total_current": [50.0, 50.0]})
    repo = _repo(df)
    repo.fetch_schedule_ranges.return_value = [(_u(8, day=21), _u(16, day=21))] + SCHED
    disc = DiscoveredAlgorithm(algorithm=_algo(True), device_id=42)
    with patch.object(runner.reporting_mod, "refresh_daily_facts") as m_facts, \
         patch.object(runner.reporting_mod, "refresh_classification_facts"):
        runner.run_once(repo, MagicMock(), disc, _u(9, 4), 1, "UTC",
                        emit_intervals=True, gap_seconds=300)
    days = [c.args[2] for c in m_facts.call_args_list]
    assert days == [date(2026, 6, 21), date(2026, 6, 22)]
    rows = [r for c in repo.insert_intervals.call_args_list for r in c.args[1]]
    offs = [(r.start_time, r.end_time) for r in rows if r.state == "OFF"]
    assert (_u(8, day=21), _u(16, day=21)) in offs
    assert (_u(8), _u(9)) in offs
