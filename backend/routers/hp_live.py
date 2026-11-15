"""Live snapshot voor de warmtepomp-schema pagina (frontend/hpschema.html).

GET /api/heatpump/schema/live

Geeft de laatste state van alle sensor.boiler_* / binary_sensor.boiler_* /
sensor.thermostat_* entiteiten terug, plus:
- derived.heatpump_elec_w : elektrisch vermogen afgeleid uit de kWh-teller
  (zelfde functie als /api/overview gebruikt)
- today: kWh verbruik / levering sinds lokale middernacht + COP vandaag

De rol-mapping (welke entiteit = aanvoer, debiet, ...) zit in de frontend,
zodat je entiteitsnamen kunt aanpassen zonder backend-wijziging.
"""
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from cachetools import TTLCache
from fastapi import APIRouter

from ..db import ha_db
from .overview import _query_heatpump_elec_w

try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo("Europe/Amsterdam")
except Exception:  # alpine zonder tzdata: val terug op CET
    _TZ = timezone(timedelta(hours=1))

router = APIRouter(tags=["heatpump-schema"])

_cache: TTLCache = TTLCache(maxsize=1, ttl=15)
_stale: dict = {}

CONSUMED = "sensor.boiler_total_energy_consumption"
SUPPLIED = "sensor.boiler_total_energy_supplied"
SUP_HEAT = "sensor.boiler_total_energy_supplied_heating"
CON_HEAT = "sensor.boiler_energy_consumption_compressor_heating"


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _midnight_ts() -> float:
    now = datetime.now(_TZ)
    return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


WINDOW_H = 3


def _counter_rate_w(conn, entity_id: str, since_ts: float):
    """Gemiddeld vermogen (W) uit een kWh-teller met hele-kWh stappen.

    Meet tussen de eerste en laatste *stap* binnen het venster, niet tussen de
    venstergrenzen — zo valt de kwantisatiefout van ±1 kWh weg. Geeft
    (watt, aantal_stappen) of (None, n) als er minder dan 2 stappen zijn.
    """
    rows = conn.execute(
        """
        SELECT s.state, s.last_updated_ts AS ts FROM states s
        JOIN states_meta sm ON sm.metadata_id = s.metadata_id
        WHERE sm.entity_id = ? AND s.last_updated_ts >= ?
          AND s.state NOT IN ('unknown', 'unavailable', '')
        ORDER BY s.last_updated_ts ASC
        """,
        (entity_id, since_ts),
    ).fetchall()
    steps = []
    for r in rows:
        v = _num(r["state"])
        if v is None:
            continue
        if not steps or v != steps[-1][1]:
            steps.append((r["ts"], v))
    if len(steps) < 2:
        return None, len(steps)
    (t0, v0), (t1, v1) = steps[0], steps[-1]
    if t1 <= t0 or v1 < v0:
        return None, len(steps)
    return (v1 - v0) / ((t1 - t0) / 3600.0) * 1000, len(steps)


ACTIVITY = "sensor.boiler_compressor_activity"
SHORT_RUN_MIN = 10


def _cycling(conn, now_ts: float) -> dict:
    """Compressor-starts en looptijden uit sensor.boiler_compressor_activity.

    Een start = overgang van 'off' (of iets anders dan heating/hot water)
    naar 'heating' of 'hot water'. Wissel heating ↔ hot water telt niet als start.
    """
    since = now_ts - 25 * 3600
    prev = conn.execute(
        """
        SELECT s.state FROM states s JOIN states_meta sm ON sm.metadata_id = s.metadata_id
        WHERE sm.entity_id = ? AND s.last_updated_ts < ?
        ORDER BY s.last_updated_ts DESC LIMIT 1
        """,
        (ACTIVITY, since),
    ).fetchone()
    rows = conn.execute(
        """
        SELECT s.state, s.last_updated_ts AS ts FROM states s
        JOIN states_meta sm ON sm.metadata_id = s.metadata_id
        WHERE sm.entity_id = ? AND s.last_updated_ts >= ?
        ORDER BY s.last_updated_ts
        """,
        (ACTIVITY, since),
    ).fetchall()

    def running(state):
        return str(state).lower() in ("heating", "hot water", "hot_water", "dhw")

    was = running(prev["state"]) if prev else False
    runs, start = [], (since if was else None)
    for r in rows:
        now_run = running(r["state"])
        if r["state"] in ("unknown", "unavailable"):
            continue
        if now_run and not was:
            start = r["ts"]
        elif was and not now_run and start is not None:
            runs.append((start, r["ts"]))
            start = None
        was = now_run
    ongoing = start is not None
    if ongoing:
        runs.append((start, now_ts))

    def stats(hours):
        lo = now_ts - hours * 3600
        starts = [a for a, _ in runs if a >= lo and a != since]
        done = [(a, b) for a, b in runs if a >= lo and a != since and not (ongoing and b == now_ts)]
        durs = [(b - a) / 60 for a, b in done]
        return {
            "starts": len(starts),
            "starts_per_h": len(starts) / hours,
            "avg_run_min": (sum(durs) / len(durs)) if durs else None,
            "short_runs": sum(1 for d in durs if d < SHORT_RUN_MIN),
        }

    return {
        "1h": stats(1), "3h": stats(3), "24h": stats(24),
        "running_since_ts": start if ongoing else None,
        "short_run_min": SHORT_RUN_MIN,
    }


def _first_value_since(conn, entity_id: str, since_ts: float):
    row = conn.execute(
        """
        SELECT s.state FROM states s
        JOIN states_meta sm ON sm.metadata_id = s.metadata_id
        WHERE sm.entity_id = ? AND s.last_updated_ts >= ?
          AND s.state NOT IN ('unknown', 'unavailable', '')
        ORDER BY s.last_updated_ts ASC LIMIT 1
        """,
        (entity_id, since_ts),
    ).fetchone()
    return _num(row["state"]) if row else None


@router.get("/heatpump/schema/live")
def get_schema_live():
    if "live" in _cache:
        return _cache["live"]
    try:
        with ha_db() as conn:
            rows = conn.execute(
                r"""
                SELECT sm.entity_id, s.state, s.last_updated_ts AS ts
                FROM states_meta sm
                JOIN states s ON s.state_id = (
                    SELECT MAX(state_id) FROM states WHERE metadata_id = sm.metadata_id
                )
                WHERE sm.entity_id LIKE 'sensor.boiler\_%' ESCAPE '\'
                   OR sm.entity_id LIKE 'binary_sensor.boiler\_%' ESCAPE '\'
                   OR sm.entity_id LIKE 'sensor.thermostat\_%' ESCAPE '\'
                """
            ).fetchall()
            mid = _midnight_ts()
            cons_mid = _first_value_since(conn, CONSUMED, mid)
            sup_mid = _first_value_since(conn, SUPPLIED, mid)
            elec_w = _query_heatpump_elec_w(conn)
            since = time.time() - WINDOW_H * 3600
            win_elec, n_e = _counter_rate_w(conn, CONSUMED, since)
            win_th, n_t = _counter_rate_w(conn, SUPPLIED, since)
            h_th, _ = _counter_rate_w(conn, SUP_HEAT, since)
            h_el, _ = _counter_rate_w(conn, CON_HEAT, since)
            cycling = _cycling(conn, time.time())

        entities = {
            r["entity_id"]: {"state": r["state"], "value": _num(r["state"]), "ts": r["ts"]}
            for r in rows
        }
        now = time.time()
        entities["derived.heatpump_elec_w"] = {
            "state": "" if elec_w is None else str(round(elec_w)),
            "value": elec_w,
            "ts": now,
        }

        cons_now = entities.get(CONSUMED, {}).get("value")
        sup_now = entities.get(SUPPLIED, {}).get("value")
        cons_today = cons_now - cons_mid if cons_now is not None and cons_mid is not None else None
        sup_today = sup_now - sup_mid if sup_now is not None and sup_mid is not None else None
        cop_today = (
            sup_today / cons_today
            if cons_today and sup_today is not None and cons_today > 0
            else None
        )

        result = {
            "generated_ts": now,
            "entities": entities,
            "today": {"consumed_kwh": cons_today, "supplied_kwh": sup_today, "cop": cop_today},
            "cycling": cycling,
            "window": {
                "hours": WINDOW_H,
                "elec_w": win_elec,
                "therm_w": win_th,
                "cop": (win_th / win_elec) if win_th and win_elec else None,
                "steps_elec": n_e,
                "steps_therm": n_t,
                "cop_heating": (h_th / h_el) if h_th and h_el else None,
            },
        }
        _cache["live"] = result
        _stale["live"] = result
        return result
    except (sqlite3.OperationalError, FileNotFoundError):
        if "live" in _stale:
            return {**_stale["live"], "stale": True}
        raise
