from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from engine import repository as default_repo
from engine.config import Settings
from engine.discovery import DiscoveredAlgorithm, discover
from engine.runner import read_device_id, run_all

# Tope del recálculo por cambio de horario: un cambio más viejo recalcula solo
# los últimos 35 días (y lo avisa).
MAX_RECOMPUTE_DAYS = 35


@dataclass
class ScheduleChangeCursor:
    """Hasta qué id de schedule_change_log ya se recalculó.

    Vive en el proceso (main). `None` = sin inicializar: la primera iteración
    lo fija en MAX(id) sin recalcular historia, igual que un arranque hoy.
    """
    last_id: Optional[int] = None


def _warn_gap_seconds_mismatch(discovered: list[DiscoveredAlgorithm], settings: Settings) -> None:
    """Avisa si el `gap_seconds` de un algoritmo (usado por `classify` para
    segmentar sigma/Min5/donde) difiere del `gap_seconds` global de
    `Settings` (env `GAP_SECONDS`, usado por `collapse_runs` al construir
    intervalos). Hoy ambos valen 300 por defecto y coinciden siempre, pero
    nada los ata: si algún día difieren, el clasificador segmentaría en un
    punto distinto de donde el motor cierra los intervalos, produciendo un
    mal etiquetado sutil sin error ni log. Solo advierte — una diferencia
    deliberada no debe tumbar el motor, y no se sobreescribe el valor del
    algoritmo.
    """
    for d in discovered:
        algo_gap = getattr(d.algorithm, "gap_seconds", None)
        if algo_gap is not None and algo_gap != settings.gap_seconds:
            print(
                f"[status-engine] ADVERTENCIA: {d.algorithm.device_key} usa "
                f"gap_seconds={algo_gap} para clasificar pero el motor arma "
                f"los intervalos con Settings.gap_seconds={settings.gap_seconds} "
                "(env GAP_SECONDS) — revisa si la diferencia es intencional.",
                file=sys.stderr,
            )


def _recompute_changed_days(repo, conn, discovered, now, settings, changes,
                            run_kwargs) -> list:
    """Re-corre con ventana ancha las máquinas cuyo horario cambió en el pasado.

    Filtra por read_id: un cambio en un origen re-corre también sus pilotos.
    Devuelve los resultados; avanza `changes` solo tras el commit, y no lo
    avanza si algún recálculo falló (se reintenta en la próxima iteración).
    """
    if changes.last_id is None:
        changes.last_id = repo.max_schedule_change_id(conn)
        return []
    by_read: dict[int, list[DiscoveredAlgorithm]] = {}
    for d in discovered:
        rid = read_device_id(d)
        if rid is not None and d.device_id is not None:
            by_read.setdefault(rid, []).append(d)
    new_max, from_dates = repo.fetch_schedule_changes(conn, changes.last_id, list(by_read))
    results = []
    for rid, from_date in sorted(from_dates.items()):
        tz_name = repo.device_timezone(conn, rid) or settings.default_tz
        today: date = now.astimezone(ZoneInfo(tz_name)).date()
        days = (today - from_date).days
        if days <= 0:  # hoy ya lo rehízo la corrida normal
            continue
        if days > MAX_RECOMPUTE_DAYS:
            print(
                f"[status-engine] ADVERTENCIA: el horario del dispositivo {rid} "
                f"cambió desde {from_date}; se recalculan solo los últimos "
                f"{MAX_RECOMPUTE_DAYS} días.",
                file=sys.stderr,
            )
            days = MAX_RECOMPUTE_DAYS
        print(f"[status-engine] recalculando {days} días del dispositivo {rid} "
              f"por cambio de horario", flush=True)
        results += run_all(repo, conn, by_read[rid], now, days, settings.default_tz,
                           **run_kwargs)
    conn.commit()
    if any(r.result == "error" for r in results):
        print("[status-engine] recálculo por cambio de horario con errores; "
              "se reintenta en la próxima iteración", flush=True)
    else:
        changes.last_id = new_max
    return results


def run_iteration(settings: Settings, *, repo=default_repo, now: datetime | None = None,
                  changes: ScheduleChangeCursor | None = None):
    """Una pasada del motor: HOY para todos y, con `changes`, los días pasados
    de las máquinas cuyo horario cambió. Sin `changes` (tools/backfill,
    pruebas) el log de cambios ni se lee."""
    now = now or datetime.now(timezone.utc)
    conn = repo.connect(settings.db_dsn)
    try:
        if not repo.try_advisory_lock(conn, settings.advisory_lock_key):
            return []
        discovered = discover(
            Path(settings.algorithms_dir),
            resolver=lambda c, d: repo.resolve_device_id(conn, d),
        )
        _warn_gap_seconds_mismatch(discovered, settings)
        run_kwargs = dict(on_schedule_only=settings.on_schedule_only,
                          emit_intervals=settings.emit_intervals,
                          gap_seconds=settings.gap_seconds,
                          interval_source=settings.interval_source,
                          on_schedule_rule=settings.on_schedule_rule)
        results = run_all(repo, conn, discovered,
                          now, settings.status_window_days, settings.default_tz,
                          **run_kwargs)
        # Se confirma HOY antes del recálculo: un problema con el log de
        # cambios no debe costar la corrida normal.
        conn.commit()
        if changes is not None:
            results += _recompute_changed_days(repo, conn, discovered, now, settings,
                                               changes, run_kwargs)
        return results
    finally:
        conn.close()


def main() -> None:
    settings = Settings.from_env(os.environ)
    changes = ScheduleChangeCursor()
    while True:
        try:
            results = run_iteration(settings, changes=changes)
            ok = sum(1 for r in results if r.result == "ok")
            print(f"[status-engine] iteration done: {ok}/{len(results)} ok", flush=True)
        except Exception as e:  # keep the unattended worker alive across transient failures
            print(f"[status-engine] iteration failed: {e}", flush=True)
        time.sleep(settings.run_interval_seconds)


if __name__ == "__main__":
    main()
