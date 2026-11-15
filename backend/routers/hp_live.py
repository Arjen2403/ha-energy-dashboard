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


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _midnight_ts() -> float:
    now = datetime.now(_TZ)
    return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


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
        }
        _cache["live"] = result
        _stale["live"] = result
        return result
    except (sqlite3.OperationalError, FileNotFoundError):
        if "live" in _stale:
            return {**_stale["live"], "stale": True}
        raise
