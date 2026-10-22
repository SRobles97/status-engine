from __future__ import annotations

import os
import sys
import time
import traceback
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, Optional, Tuple
from zoneinfo import ZoneInfo

from engine import repository as default_repo
from engine.config import Settings
from engine.discovery import DiscoveredAlgorithm, discover
from engine.runner import read_device_id, run_all

# Tope del recálculo por cambio de horario: un cambio más viejo recalcula solo
# los últimos 35 días (y lo avisa).
MAX_RECOMPUTE_DAYS = 35
# Intentos fallidos de recálculo de una máquina antes de abandonarlo.
MAX_RECOMPUTE_ATTEMPTS = 3
# Savepoint por máquina del recálculo (distinto del algo_sp de run_all).
RECOMPUTE_SAVEPOINT = "recompute_sp"


@dataclass
class ScheduleChangeCursor:
    """Hasta qué id de schedule_change_log ya se recalculó.

    Vive en el proceso (main). `None` = sin inicializar: la primera iteración
    lo fija en MAX(id) sin recalcular historia, igual que un arranque hoy.
    `retry` guarda las máquinas cuyo recálculo falló: read_id → (from_date
    mínimo, intentos fallidos). Una máquina rota no frena el cursor.
    """
    last_id: Optional[int] = None
    retry: Dict[int, Tuple[date, int]] = field(default_factory=dict)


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
    El cursor avanza siempre tras el intento; las máquinas cuyo recálculo
    falló pasan a `changes.retry` y se reintentan en las próximas iteraciones
    (fusionadas con cambios nuevos, quedándose con la fecha más temprana)
    hasta MAX_RECOMPUTE_ATTEMPTS fallos.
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

    # Pendientes = reintentos + cambios nuevos, con la fecha más temprana.
    pending: dict[int, tuple[date, int]] = {}
    for rid, (from_date, attempts) in changes.retry.items():
        if rid in by_read:  # una máquina que ya no está descubierta se olvida
            pending[rid] = (from_date, attempts)
    for rid, from_date in from_dates.items():
        prev = pending.get(rid)
        pending[rid] = (min(from_date, prev[0]), prev[1]) if prev else (from_date, 0)

    results, attempted, failed = [], [], set()

    def _recompute(rid, from_date):
        tz_name = repo.device_timezone(conn, rid) or settings.default_tz
        today: date = now.astimezone(ZoneInfo(tz_name)).date()
        days = (today - from_date).days
        if days <= 0:  # hoy ya lo rehízo la corrida normal
            return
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
        attempted.append(rid)
        res = run_all(repo, conn, by_read[rid], now, days, settings.default_tz,
                      **run_kwargs)
        if any(r.result == "error" for r in res):
            failed.add(rid)
        results.extend(res)

    def _settle(failed_ids):
        # Tras el intento, éxito o no: el cursor avanza y solo lo fallido queda.
        changes.last_id = new_max
        retry = {}
        for rid in failed_ids:
            from_date, attempts = pending[rid]
            attempts += 1
            if attempts >= MAX_RECOMPUTE_ATTEMPTS:
                print(f"[status-engine] ERROR: se abandona el recálculo del dispositivo "
                      f"{rid} desde {from_date} tras {attempts} intentos fallidos",
                      file=sys.stderr, flush=True)
            else:
                retry[rid] = (from_date, attempts)
        changes.retry = retry

    committed = False
    noop = set()  # sin nada que recalcular (días <= 0): no hay trabajo que perder
    try:
        for rid, (from_date, _) in sorted(pending.items()):
            # Cualquier error fuera de run_all (device_timezone, una zona
            # inválida, insert_run_log) cuenta como fallo de esa máquina; su
            # savepoint impide que un error de BD envenene a las siguientes.
            repo.savepoint(conn, RECOMPUTE_SAVEPOINT)
            try:
                _recompute(rid, from_date)
                repo.release_savepoint(conn, RECOMPUTE_SAVEPOINT)
                if rid not in attempted:
                    noop.add(rid)
            except Exception:
                repo.rollback_to_savepoint(conn, RECOMPUTE_SAVEPOINT)
                print(f"[status-engine] ERROR: falló el recálculo del dispositivo {rid}:\n"
                      f"{traceback.format_exc()}", file=sys.stderr, flush=True)
                if rid not in attempted:
                    attempted.append(rid)
                failed.add(rid)
        conn.commit()
        committed = True
    finally:
        # Siempre se llega aquí: el cursor avanza. Sin commit nada de lo
        # recalculado quedó, así que se reintenta todo lo pendiente salvo lo que
        # no tenía nada que hacer — incluidas la máquina en curso y las aún no
        # procesadas si una excepción (conexión caída) abortó el bucle.
        _settle(failed if committed else [r for r in sorted(pending) if r not in noop])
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
