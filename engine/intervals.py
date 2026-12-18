from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from typing import List, Optional, Sequence
from zoneinfo import ZoneInfo

import pandas as pd

from engine.schedule import union_ranges


def remap_idle_to_load(statuses: pd.Series) -> pd.Series:
    """IDLE collapses to LOAD; device_state_intervals only knows LOAD/OFF."""
    return statuses.replace("IDLE", "LOAD")


@dataclass
class Run:
    state: str
    start: datetime          # UTC tz-aware, inclusive
    end: Optional[datetime]  # UTC tz-aware, exclusive; None => open (LOAD/IDLE only)


def collapse_runs(
    times: Sequence[datetime], statuses: Sequence[str], gap_seconds: float
) -> List[Run]:
    """Collapse per-sample LOAD/OFF labels into contiguous runs.

    A run spans [first sample, next run's first sample). A gap larger than
    gap_seconds closes the current run at the last sample before the gap and
    starts a fresh run. The trailing run stays open (end=None) when LOAD or
    IDLE; it always closes when OFF.
    """
    n = len(times)
    if n == 0:
        return []
    runs: List[Run] = []
    run_state = statuses[0]
    run_start = times[0]
    for i in range(1, n):
        gap = (times[i] - times[i - 1]).total_seconds() > gap_seconds
        if gap:
            runs.append(Run(run_state, run_start, times[i - 1]))
            run_state = statuses[i]
            run_start = times[i]
        elif statuses[i] != run_state:
            runs.append(Run(run_state, run_start, times[i]))
            run_state = statuses[i]
            run_start = times[i]
    # trailing run: LOAD/IDLE stay open (la máquina sigue energizada); OFF cierra
    last_end = None if run_state in ("LOAD", "IDLE") else times[n - 1]
    runs.append(Run(run_state, run_start, last_end))
    return runs


def fill_no_data_as_off(runs: List[Run], times: Sequence[datetime],
                        window_start: Optional[datetime], window_end: Optional[datetime],
                        gap_seconds: float) -> List[Run]:
    """Turn the time without samples into OFF runs (opt-in: `no_data_as_off`).

    Three kinds of silence, all measured against `gap_seconds` (the same cut
    collapse_runs uses, so a normal sampling cadence never counts as silence):

    - leading: from `window_start` to the first sample;
    - inner: the holes collapse_runs leaves when it breaks a run at a gap;
    - trailing: from the last sample to `window_end` (now). A trailing LOAD/IDLE
      left open is closed at the last sample first — the device stopped
      reporting, so it stops accruing worked time there.

    Adjacent OFF runs are merged, so a measured stop that runs into a silence is
    ONE stop for whoever classifies it. With no samples at all the whole window
    is OFF. Schedule clipping is not done here: build_intervals slices every OFF
    to the work blocks afterwards, so silence outside the schedule vanishes.
    """
    if not times:
        if window_start is not None and window_end is not None and window_end > window_start:
            return [Run("OFF", window_start, window_end)]
        return []
    out: List[Run] = []
    if window_start is not None and (times[0] - window_start).total_seconds() > gap_seconds:
        out.append(Run("OFF", window_start, times[0]))
    for r in runs:
        if out and out[-1].end is not None and out[-1].end < r.start:
            out.append(Run("OFF", out[-1].end, r.start))
        out.append(replace(r))
    last = times[-1]
    if window_end is not None and (window_end - last).total_seconds() > gap_seconds:
        if out[-1].end is None:
            out[-1].end = last
        out.append(Run("OFF", last, window_end))
    merged: List[Run] = []
    for r in out:
        # Una muestra suelta entre dos silencios deja una corrida de largo cero
        # (empieza y termina en esa muestra): no aporta tiempo y partiría en dos
        # lo que es un solo paro.
        if r.end is not None and r.end <= r.start:
            continue
        if (merged and r.state == "OFF" and merged[-1].state == "OFF"
                and merged[-1].end == r.start):
            merged[-1].end = r.end
        else:
            merged.append(r)
    return merged


def _local_midnights_between(start: datetime, end: datetime, tz) -> List[datetime]:
    """UTC instants of local midnights strictly inside (start, end)."""
    start_local = start.astimezone(tz)
    first_midnight_local = datetime.combine(
        start_local.date() + timedelta(days=1), time(0, 0), tzinfo=tz
    )
    out: List[datetime] = []
    m = first_midnight_local
    while True:
        m_utc = m.astimezone(start.tzinfo)
        if m_utc >= end:
            break
        out.append(m_utc)
        m = m + timedelta(days=1)
    return out


def split_runs_at_midnight(runs: List[Run], tz_name: str) -> List[Run]:
    """Split each closed run at local-midnight boundaries so every run belongs
    to a single local day. Open runs (end=None) are returned unchanged.

    Known go-forward limitation: an open (trailing) LOAD/IDLE run is passed through
    unchanged, so with STATUS_WINDOW_DAYS=0 a prior day's trailing-open LOAD/IDLE is
    not revisited after midnight rollover. Deployments wanting the prior day's open
    interval closed should set STATUS_WINDOW_DAYS=1.
    """
    tz = ZoneInfo(tz_name)
    out: List[Run] = []
    for r in runs:
        if r.end is None:
            out.append(r)
            continue
        cuts = _local_midnights_between(r.start, r.end, tz)
        if not cuts:
            out.append(r)
            continue
        prev = r.start
        for c in cuts:
            out.append(Run(r.state, prev, c))
            prev = c
        out.append(Run(r.state, prev, r.end))
    return out


def schedule_blocks_utc(start, end, ranges):
    """Merged non-overlapping union of the schedule ranges (UTC) overlapping [start, end).

    `ranges` come from repository.fetch_schedule_ranges. Regular blocks of
    different shift_types may overlap, so they are unioned again here: without
    it compute_on_schedule would double-count and slice_off_to_schedule would
    emit overlapping OFF pieces. Ranges are not clipped; callers clip.
    """
    return [(bs, be) for bs, be in union_ranges(ranges) if be > start and bs < end]


def _overlap_seconds(a_start, a_end, b_start, b_end) -> float:
    lo = max(a_start, b_start)
    hi = min(a_end, b_end)
    return max(0.0, (hi - lo).total_seconds())


def compute_on_schedule(start, end, ranges, rule):
    """Return (on_seconds:int, ratio:float, on_schedule:bool) for [start, end)."""
    total = (end - start).total_seconds()
    blocks = schedule_blocks_utc(start, end, ranges)
    on = sum(_overlap_seconds(start, end, bs, be) for bs, be in blocks)
    on_i = int(round(on))
    ratio = (on / total) if total > 0 else 0.0
    if rule == "strict":
        ok = total > 0 and on_i >= int(round(total))
    elif rule == "any":
        ok = on_i > 0
    else:  # majority
        ok = on_i * 2 >= int(round(total)) and on_i > 0
    return on_i, ratio, ok


def slice_off_to_schedule(start, end, ranges):
    """Clip an OFF interval to the parts inside work blocks. Empty if no schedule."""
    blocks = schedule_blocks_utc(start, end, ranges)
    pieces = []
    for bs, be in blocks:
        lo = max(start, bs)
        hi = min(end, be)
        if hi > lo:
            pieces.append((lo, hi))
    return pieces


@dataclass
class IntervalRow:
    device_id: int
    source: str
    state: str
    start_time: datetime
    end_time: Optional[datetime]
    measurement_count: int
    is_allowed: bool
    on_schedule_seconds: int
    on_schedule_ratio: float
    on_schedule: bool
    on_schedule_rule: str
    # Lo resuelve el runner tras reconstruir el día (ver runner.apply_classifications):
    # build_intervals sólo deriva geometría, no sabe de clasificaciones.
    classification_id: Optional[int] = None


def _count_samples(times, start, end) -> int:
    # `times` viene ordenado (fetch_window: ORDER BY time), así que basta con
    # bisect. Recorrerlo entero por cada intervalo era O(intervalos × muestras):
    # invisible en la ventana de hoy, horas en un backfill de 70 días a 2 s.
    lo = bisect_left(times, start)
    hi = len(times) if end is None else bisect_left(times, end)
    return max(0, hi - lo)


def build_intervals(device_id, times, statuses, ranges, allowed_minutes,
                    gap_seconds, source, rule, tz_name, no_data_as_off=False,
                    window_start=None, window_end=None):
    """Turn per-sample labels into LOAD/IDLE/OFF interval rows.

    IDLE se comporta como LOAD: se guarda completo y puede quedar abierto.
    Sólo cambia que NO cuenta como tiempo trabajado, cosa que resuelve el
    consumidor al leer load_* vs idle_*, no esta función.

    An open (still running) LOAD/IDLE run has no end yet, so its schedule
    overlap is scored against the last sample instead. Without this,
    on_schedule_seconds stays 0 for as long as the machine keeps running:
    refresh_daily_facts extrapolates the interval's DURATION but reads
    on_schedule_seconds as stored, so load_minutes_on_schedule — what the
    dashboard card and the reports show for an 'algoritmo' device — would
    sit at 0 and then jump when the run finally closes. The umbral worker
    gives its open intervals the same `end or now()` treatment. The cap is
    the last sample rather than wall clock: a device that stopped reporting
    must stop accruing worked time.

    `ranges` (repository.fetch_schedule_ranges) es todo el horario; `tz_name`
    sólo sirve para cortar las corridas a la medianoche local.

    `no_data_as_off` (con `window_start`/`window_end`, la ventana de la corrida)
    convierte el tiempo sin muestras en OFF: ver fill_no_data_as_off.
    """
    times = list(times)
    runs = collapse_runs(times, list(statuses), gap_seconds)
    if no_data_as_off:
        runs = fill_no_data_as_off(runs, times, window_start, window_end, gap_seconds)
    runs = split_runs_at_midnight(runs, tz_name)
    last_sample = times[-1] if times else None
    rows: List[IntervalRow] = []
    for r in runs:
        if r.state in ("LOAD", "IDLE"):
            probe_end = r.end if r.end is not None else last_sample
            on_s, ratio, ok = (0, 0.0, False)
            if probe_end is not None and probe_end > r.start:
                on_s, ratio, ok = compute_on_schedule(
                    r.start, probe_end, ranges, rule)
            rows.append(IntervalRow(
                device_id=device_id, source=source, state=r.state,
                start_time=r.start, end_time=r.end,
                measurement_count=_count_samples(times, r.start, r.end),
                is_allowed=False, on_schedule_seconds=on_s,
                on_schedule_ratio=ratio, on_schedule=ok, on_schedule_rule=rule))
        else:  # OFF -> closed, sliced to schedule
            if r.end is None:
                continue  # defensive: collapse_runs never leaves OFF open
            for piece_start, piece_end in slice_off_to_schedule(
                    r.start, r.end, ranges):
                on_s, ratio, ok = compute_on_schedule(
                    piece_start, piece_end, ranges, rule)
                dur_min = (piece_end - piece_start).total_seconds() / 60.0
                is_allowed = (allowed_minutes is not None
                              and dur_min <= allowed_minutes)
                rows.append(IntervalRow(
                    device_id=device_id, source=source, state="OFF",
                    start_time=piece_start, end_time=piece_end,
                    measurement_count=_count_samples(times, piece_start, piece_end),
                    is_allowed=is_allowed, on_schedule_seconds=on_s,
                    on_schedule_ratio=ratio, on_schedule=ok, on_schedule_rule=rule))
    return rows
