"""Huisschema: dag-historie per 5 minuten (terugspoelen) + kWh/€ per stroom.

GET /api/house/day?date=JJJJ-MM-DD   (standaard: vandaag, NL-tijd)
"""
from __future__ import annotations

from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Optional

from cachetools import TTLCache
from fastapi import APIRouter, HTTPException, Query

from ..db import ha_db
from ..pricing import NL_TZ, contract_for, export_price_at, import_price_at
from .overview import HP_NIKO, HP_SPEED, pick_heatpump_w
from ..views import query_binary_state_history, query_hourly_flows

router = APIRouter()
_cache: TTLCache = TTLCache(maxsize=16, ttl=120)

BUCKET = 300  # 5 minuten
POWER = {
    "grid_w": "sensor.p1_meter_power",
    "pv_w": "sensor.trannergy_actual_power",
    "quooker_w": "sensor.socket_quooker_power",
    "dish_w": "sensor.socket_afwasmachine_power",
}
TANK = "sensor.boiler_dhw_current_intern_temperature"
TANK_LOW = "sensor.boiler_dhw_current_extern_temperature"   # opgeslagen sinds 29-12-2026
ROOM = "sensor.thermostat_hc1_current_room_temperature"
HP_COUNTER = "sensor.boiler_total_energy_consumption"
DHW = "binary_sensor.boiler_dhw_charging"
HEAT = "binary_sensor.boiler_heating_active"


def day_bounds(d: date) -> tuple[int, int]:
    start = datetime.combine(d, dtime(0, 0), NL_TZ)
    end = start + timedelta(days=1)  # correct bij zomer-/wintertijd via tz
    return int(start.timestamp()), int(end.timestamp())


def _bucketed_mean(conn, entity_id: str, start: int, end: int) -> dict[int, float]:
    rows = conn.execute(
        """
        SELECT CAST(s.last_updated_ts / :b AS INTEGER) * :b AS bucket,
               AVG(CAST(s.state AS REAL)) AS v
        FROM states s
        JOIN states_meta sm ON sm.metadata_id = s.metadata_id
        WHERE sm.entity_id = :eid
          AND s.last_updated_ts >= :start AND s.last_updated_ts < :end
          AND s.state GLOB '[-0-9]*'
        GROUP BY bucket
        """,
        {"b": BUCKET, "eid": entity_id, "start": start, "end": end},
    ).fetchall()
    return {int(r["bucket"]): float(r["v"]) for r in rows}


def _last_before(conn, entity_id: str, ts: int) -> Optional[float]:
    row = conn.execute(
        """
        SELECT s.state FROM states s
        JOIN states_meta sm ON sm.metadata_id = s.metadata_id
        WHERE sm.entity_id = ? AND s.last_updated_ts < ? AND s.state GLOB '[-0-9]*'
        ORDER BY s.last_updated_ts DESC LIMIT 1
        """,
        (entity_id, ts),
    ).fetchone()
    return float(row["state"]) if row else None


def fill_forward(buckets: list[int], values: dict[int, float], first: Optional[float],
                 max_gap: int = 3600) -> list[Optional[float]]:
    """Zet bucket-gemiddelden om naar een volledige reeks; lege buckets nemen de
    vorige waarde over (HA logt alleen wijzigingen), maximaal `max_gap` seconden."""
    out: list[Optional[float]] = []
    last, last_ts = first, (buckets[0] - BUCKET if buckets else 0)
    for b in buckets:
        if b in values:
            last, last_ts = values[b], b
        elif last is not None and b - last_ts > max_gap:
            last = None
        out.append(None if last is None else round(last, 1))
    return out


def hp_power_series(steps: list[tuple[float, float]], buckets: list[int],
                    idle_after: int = 7200) -> list[Optional[float]]:
    """Elektrisch vermogen warmtepomp uit de kWh-teller (hele kWh-stappen).

    Tussen twee stappen t0 -> t1 is het gemiddelde vermogen (kWh-sprong) / (t1 - t0).
    Langer dan `idle_after` zonder stap = pomp stond stil (0 W).
    """
    if len(steps) < 2:
        return [None] * len(buckets)
    seg = []  # (t0, t1, watt)
    for (t0, v0), (t1, v1) in zip(steps, steps[1:]):
        dt = t1 - t0
        if dt <= 0 or v1 < v0:
            continue
        w = 0.0 if dt > idle_after else (v1 - v0) * 3_600_000 / dt
        seg.append((t0, t1, w))
    out: list[Optional[float]] = []
    i = 0
    for b in buckets:
        mid = b + BUCKET / 2
        while i < len(seg) and seg[i][1] < mid:
            i += 1
        if i < len(seg) and seg[i][0] <= mid <= seg[i][1]:
            out.append(round(seg[i][2]))
        elif seg and mid > seg[-1][1]:
            out.append(0.0 if mid - seg[-1][1] > idle_after else None)
        else:
            out.append(None)
    return out


def binary_series(rows: list[dict], buckets: list[int]) -> list[int]:
    out, state, i = [], None, 0
    rows = sorted(rows, key=lambda r: r["ts"])
    for b in buckets:
        mid = b + BUCKET / 2
        while i < len(rows) and rows[i]["ts"] <= mid:
            state = rows[i]["state"]
            i += 1
        out.append(1 if state == "on" else 0)
    return out


def day_totals(flow_rows: list[dict]) -> dict:
    """kWh en € per stroom voor de dag, met de contractprijs per uur."""
    k = {"pv": 0.0, "import": 0.0, "export": 0.0, "heatpump": 0.0, "quooker": 0.0, "dish": 0.0}
    e = {"import_cost": 0.0, "export_value": 0.0, "self_use_value": 0.0,
         "heatpump_cost": 0.0, "quooker_cost": 0.0, "dish_cost": 0.0, "other_cost": 0.0}
    for r in flow_rows:
        ts, spot = r["hour_ts"], r.get("spot_price")
        imp, exp, pv = r.get("import_kwh") or 0.0, r.get("export_kwh") or 0.0, r.get("pv_kwh") or 0.0
        hp, q, d = r.get("heatpump_kwh") or 0.0, r.get("quooker_kwh") or 0.0, r.get("afwasmachine_kwh") or 0.0
        k["pv"] += pv; k["import"] += imp; k["export"] += exp
        k["heatpump"] += hp; k["quooker"] += q; k["dish"] += d
        p_imp, p_exp = import_price_at(ts, spot), export_price_at(ts, spot)
        if p_imp is None or p_exp is None:
            continue
        house = max(0.0, pv + imp - exp)
        e["import_cost"] += imp * p_imp
        e["export_value"] += exp * p_exp
        e["self_use_value"] += max(0.0, pv - exp) * p_imp
        # verbruik per apparaat gewaardeerd tegen de stroomprijs van dat uur
        e["heatpump_cost"] += hp * p_imp
        e["quooker_cost"] += q * p_imp
        e["dish_cost"] += d * p_imp
        e["other_cost"] += max(0.0, house - hp - q - d) * p_imp
    k["self_use"] = max(0.0, k["pv"] - k["export"])
    k["house"] = max(0.0, k["pv"] + k["import"] - k["export"])
    k["other"] = max(0.0, k["house"] - k["heatpump"] - k["quooker"] - k["dish"])
    e["net_cost"] = e["import_cost"] - e["export_value"]
    return {"kwh": {x: round(v, 2) for x, v in k.items()},
            "eur": {x: round(v, 2) for x, v in e.items()}}


@router.get("/house/day")
def get_house_day(date_str: Optional[str] = Query(None, alias="date")):
    d = datetime.now(NL_TZ).date()
    if date_str:
        try:
            d = date.fromisoformat(date_str)
        except ValueError:
            raise HTTPException(400, "date moet JJJJ-MM-DD zijn")
    key = d.isoformat()
    if key in _cache:
        return _cache[key]

    start, end = day_bounds(d)
    now = int(datetime.now(timezone.utc).timestamp())
    last_bucket_end = min(end, (now // BUCKET) * BUCKET)
    buckets = list(range(start, last_bucket_end, BUCKET))
    if not buckets:
        raise HTTPException(404, "Geen data voor deze dag (nog niet begonnen?)")

    with ha_db() as conn:
        series = {}
        for name, eid in POWER.items():
            series[name] = fill_forward(buckets, _bucketed_mean(conn, eid, start, end),
                                        _last_before(conn, eid, start))
        series["tank_c"] = fill_forward(buckets, _bucketed_mean(conn, TANK, start, end),
                                        _last_before(conn, TANK, start), max_gap=6 * 3600)
        series["tank_low_c"] = fill_forward(buckets, _bucketed_mean(conn, TANK_LOW, start, end),
                                            _last_before(conn, TANK_LOW, start), max_gap=6 * 3600)
        series["room_c"] = fill_forward(buckets, _bucketed_mean(conn, ROOM, start, end),
                                        _last_before(conn, ROOM, start), max_gap=12 * 3600)
        steps_rows = conn.execute(
            """
            SELECT s.state, s.last_updated_ts AS ts FROM states s
            JOIN states_meta sm ON sm.metadata_id = s.metadata_id
            WHERE sm.entity_id = ? AND s.last_updated_ts >= ? AND s.last_updated_ts < ?
              AND s.state GLOB '[0-9]*'
            ORDER BY s.last_updated_ts
            """,
            (HP_COUNTER, start - 4 * 3600, end),
        ).fetchall()
        steps: list[tuple[float, float]] = []
        for r in steps_rows:
            v = float(r["state"])
            if not steps or v != steps[-1][1]:
                steps.append((r["ts"], v))
        series["hp_w"] = hp_power_series(steps, buckets)
        niko = fill_forward(buckets, _bucketed_mean(conn, HP_NIKO, start, end),
                            _last_before(conn, HP_NIKO, start), max_gap=6 * 3600)
        speed = fill_forward(buckets, _bucketed_mean(conn, HP_SPEED, start, end),
                             _last_before(conn, HP_SPEED, start), max_gap=24 * 3600)
        for i in range(len(buckets)):
            g, pv, q, d_w = (series[k][i] for k in ("grid_w", "pv_w", "quooker_w", "dish_w"))
            room = None if g is None else g + (pv or 0.0) - (q or 0.0) - (d_w or 0.0)
            w = pick_heatpump_w(niko[i], speed[i], series["hp_w"][i], room)
            series["hp_w"][i] = None if w is None else round(w, 1)
        series["dhw"] = binary_series(query_binary_state_history(conn, DHW, start, end), buckets)
        series["heat"] = binary_series(query_binary_state_history(conn, HEAT, start, end), buckets)
        flow_rows = query_hourly_flows(conn, (start // 3600) * 3600, ((end - 1) // 3600) * 3600)

    house, other = [], []
    for i in range(len(buckets)):
        g, pv = series["grid_w"][i], series["pv_w"][i]
        h = None if g is None else round(g + (pv or 0.0), 1)
        house.append(h)
        known = sum(x for x in (series["hp_w"][i], series["quooker_w"][i], series["dish_w"][i]) if x)
        other.append(None if h is None else round(max(0.0, h - known), 1))
    series["house_w"], series["other_w"] = house, other

    result = {
        "date": key,
        "contract": contract_for(d),
        "bucket_s": BUCKET,
        "t": [datetime.fromtimestamp(b, NL_TZ).strftime("%H:%M") for b in buckets],
        "ts": buckets,
        "series": series,
        "totals": day_totals(flow_rows),
    }
    _cache[key] = result
    return result
