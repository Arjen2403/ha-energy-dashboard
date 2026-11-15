"""Houtkachel-detectie zonder extra sensor (optie 3).

Er is geen sensor op de kachel. We leiden af dat de kachel brandt uit:
  - kamertemperatuur t.o.v. een basislijn (≈ thermostaat-setpoint),
  - stijging van de kamertemperatuur terwijl de warmtepomp weinig levert,
  - buitentemperatuur (alleen in het stookseizoen),
  - PV-vermogen (zon door de ramen geeft ook een stijging → onderdrukken).

Werkt op 15-minuten buckets uit de ruwe `states` tabel (HA logt alleen
wijzigingen → forward-fill per bucket). Alle drempels staan in PARAMS zodat
ze na kalibratie op echte kacheldagen aangepast kunnen worden.
"""
from __future__ import annotations

import statistics
from datetime import datetime
from typing import Optional

BUCKET_S = 900

ROOM = "sensor.thermostat_hc1_current_room_temperature"
OUTSIDE = "sensor.boiler_outside_temperature"
HP_THERMAL = "sensor.boiler_compressor_power_output"   # kW thermisch, hele kW
HP_SPEED = "sensor.boiler_compressor_speed"            # %
HP_HEATING = "binary_sensor.boiler_heating_active"
PV = "sensor.trannergy_actual_power"                   # W

ENTITIES = [ROOM, OUTSIDE, HP_THERMAL, HP_SPEED, HP_HEATING, PV]

PARAMS = {
    "max_outside_c": 12.0,      # boven deze buitentemp geen kacheldetectie
    "baseline_pct": 20,         # percentiel kamertemp vorige dagen ≈ setpoint
    "baseline_days": 7,
    "on_rise_c_per_h": 0.30,    # stijging die de WP bij lage output niet verklaart
    "on_above_baseline_c": 0.8, # zo ver boven setpoint = extra warmtebron
    "stay_above_baseline_c": 0.4,
    "off_fall_c_per_h": -0.30,
    "hp_low_thermal_kw": 2.0,
    "hp_low_speed_pct": 30.0,
    "pv_sun_w": 1500.0,         # boven dit PV-vermogen geen trigger op stijging
    "slope_buckets": 3,         # 45 min helling
    "min_session_min": 45,
    "merge_gap_min": 30,
}


def _num(v) -> Optional[float]:
    if v in (None, "", "unknown", "unavailable"):
        return None
    if v == "on":
        return 1.0
    if v == "off":
        return 0.0
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def load_series(conn, from_ts: float, to_ts: float) -> dict[str, list[tuple[float, float]]]:
    """Ruwe (ts, value) per entiteit, incl. de laatste waarde vóór from_ts."""
    out: dict[str, list[tuple[float, float]]] = {e: [] for e in ENTITIES}
    for eid in ENTITIES:
        prev = conn.execute(
            """
            SELECT s.state, s.last_updated_ts AS ts FROM states s
            JOIN states_meta sm ON sm.metadata_id = s.metadata_id
            WHERE sm.entity_id = ? AND s.last_updated_ts < ?
              AND s.state NOT IN ('unknown','unavailable','')
            ORDER BY s.last_updated_ts DESC LIMIT 1
            """,
            (eid, from_ts),
        ).fetchone()
        if prev is not None and _num(prev["state"]) is not None:
            out[eid].append((from_ts, _num(prev["state"])))
        for r in conn.execute(
            """
            SELECT s.state, s.last_updated_ts AS ts FROM states s
            JOIN states_meta sm ON sm.metadata_id = s.metadata_id
            WHERE sm.entity_id = ? AND s.last_updated_ts >= ? AND s.last_updated_ts <= ?
              AND s.state NOT IN ('unknown','unavailable','')
            ORDER BY s.last_updated_ts
            """,
            (eid, from_ts, to_ts),
        ):
            v = _num(r["state"])
            if v is not None:
                out[eid].append((r["ts"], v))
    return out


def to_buckets(series: dict, from_ts: float, to_ts: float) -> list[dict]:
    """Per 15 min: gemiddelde (tijdgewogen benadering) met forward-fill."""
    start = int(from_ts // BUCKET_S) * BUCKET_S
    n = int((to_ts - start) // BUCKET_S) + 1
    buckets = [{"ts": start + i * BUCKET_S} for i in range(n)]
    for eid, pts in series.items():
        key = {ROOM: "room", OUTSIDE: "outside", HP_THERMAL: "hp_kw",
               HP_SPEED: "speed", HP_HEATING: "heating", PV: "pv_w"}[eid]
        j, last = 0, None
        for b in buckets:
            end = b["ts"] + BUCKET_S
            vals = [last] if last is not None else []
            while j < len(pts) and pts[j][0] < end:
                last = pts[j][1]
                vals.append(last)
                j += 1
            b[key] = (sum(vals) / len(vals)) if vals else None
    return buckets


def _baselines(buckets: list[dict], tz) -> dict[tuple[str, int], float]:
    """Basislijn per (lokale dag, uur) = percentiel van de kamertemp op hetzelfde
    uur over de vorige N dagen. Volgt zo het thermostaatprogramma (nachtverlaging,
    ochtendopwarming) in plaats van één vaste waarde per dag."""
    by: dict[tuple[str, int], list[float]] = {}
    for b in buckets:
        if b.get("room") is None:
            continue
        dt = datetime.fromtimestamp(b["ts"], tz)
        by.setdefault((dt.strftime("%Y-%m-%d"), dt.hour), []).append(b["room"])
    days = sorted({d for d, _ in by})
    out = {}
    for i, d in enumerate(days):
        prev_days = days[max(0, i - PARAMS["baseline_days"]):i]
        for h in range(24):
            pool = [v for dd in prev_days for v in by.get((dd, h), [])]
            if len(pool) < 8:   # te weinig historie: alle dagen op dit uur
                pool = [v for dd in days for v in by.get((dd, h), [])]
            if len(pool) >= 4:
                q = statistics.quantiles(pool, n=100, method="inclusive")
                out[(d, h)] = q[PARAMS["baseline_pct"] - 1]
    return out


def detect(buckets: list[dict], tz) -> list[dict]:
    """Zet per bucket 'stove' (bool), 'baseline', 'rate' en 'reason'."""
    P = PARAMS
    base = _baselines(buckets, tz)
    on = False
    k = P["slope_buckets"]
    for i, b in enumerate(buckets):
        dt = datetime.fromtimestamp(b["ts"], tz)
        bl = base.get((dt.strftime("%Y-%m-%d"), dt.hour))
        b["baseline"] = bl
        room = b.get("room")
        prev = buckets[i - k].get("room") if i >= k else None
        rate = (room - prev) / (k * BUCKET_S / 3600) if room is not None and prev is not None else None
        b["rate"] = rate
        b["reason"] = None
        cold = b.get("outside") is not None and b["outside"] < P["max_outside_c"]
        if room is None or bl is None or not cold:
            on = False
            b["stove"] = False
            continue
        hp_low = (
            (b.get("hp_kw") is None or b["hp_kw"] <= P["hp_low_thermal_kw"])
            or (b.get("speed") is not None and b["speed"] <= P["hp_low_speed_pct"])
            or (b.get("heating") is not None and b["heating"] < 0.5)
        )
        sunny = (b.get("pv_w") or 0) >= P["pv_sun_w"]
        above = room - bl
        if not on:
            if hp_low and rate is not None and rate >= P["on_rise_c_per_h"] and not sunny:
                on, b["reason"] = True, f"kamer stijgt {rate:+.1f} °C/u bij lage WP-output"
            elif hp_low and above >= P["on_above_baseline_c"] and not sunny:
                on, b["reason"] = True, f"kamer {above:+.1f} °C boven basislijn bij lage WP-output"
        else:
            if above < P["stay_above_baseline_c"] or (rate is not None and rate <= P["off_fall_c_per_h"]):
                on = False
            else:
                b["reason"] = f"kamer {above:+.1f} °C boven basislijn"
        b["stove"] = on
    _clean_sessions(buckets)
    return buckets


def _clean_sessions(buckets: list[dict]) -> None:
    """Korte gaten dichten en te korte sessies verwijderen."""
    gap = PARAMS["merge_gap_min"] * 60 // BUCKET_S
    mn = PARAMS["min_session_min"] * 60 // BUCKET_S
    flags = [b["stove"] for b in buckets]
    # gaten dichten
    i = 0
    while i < len(flags):
        if not flags[i] and i > 0 and flags[i - 1]:
            j = i
            while j < len(flags) and not flags[j]:
                j += 1
            if j < len(flags) and j - i <= gap:
                for t in range(i, j):
                    flags[t] = True
            i = j
        else:
            i += 1
    # korte sessies weg (behalve de lopende sessie aan het eind)
    i = 0
    while i < len(flags):
        if flags[i]:
            j = i
            while j < len(flags) and flags[j]:
                j += 1
            if j - i < mn and j < len(flags):
                for t in range(i, j):
                    flags[t] = False
            i = j
        else:
            i += 1
    for b, f in zip(buckets, flags):
        b["stove"] = f


def sessions(buckets: list[dict]) -> list[dict]:
    out, cur = [], None
    for b in buckets:
        if b["stove"] and cur is None:
            cur = {"start_ts": b["ts"], "end_ts": b["ts"] + BUCKET_S, "max_room": b.get("room")}
        elif b["stove"]:
            cur["end_ts"] = b["ts"] + BUCKET_S
            if b.get("room") is not None:
                cur["max_room"] = max(cur["max_room"] or b["room"], b["room"])
        elif cur is not None:
            out.append(cur)
            cur = None
    if cur is not None:
        cur["ongoing"] = True
        out.append(cur)
    for s in out:
        s["hours"] = round((s["end_ts"] - s["start_ts"]) / 3600, 2)
        s.setdefault("ongoing", False)
    return out


def fit_heat_model(days: list[dict]) -> Optional[dict]:
    """Warmtevraag model op kachelvrije dagen: kWh_verwarming = a·HDD + b.

    HDD = max(0, 18 − gem. buitentemp). Valt terug op een lijn door de
    oorsprong als er te weinig spreiding is.
    """
    pts = [(d["hdd"], d["heat_kwh"]) for d in days
           if not d["stove_day"] and not d.get("partial") and d["hdd"] > 0 and d["heat_kwh"] is not None]
    if len(pts) < 3:
        return None
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    a = b = None
    if len(pts) >= 6 and statistics.pstdev(xs) >= 1.5:
        mx, my = statistics.fmean(xs), statistics.fmean(ys)
        sxx = sum((x - mx) ** 2 for x in xs)
        a = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
        b = my - a * mx
        if a <= 0:
            a = b = None
    if a is None:
        a = sum(x * y for x, y in zip(xs, ys)) / sum(x * x for x in xs)
        b = 0.0
    pred = [a * x + b for x in xs]
    ss_res = sum((y - p) ** 2 for y, p in zip(ys, pred))
    ss_tot = sum((y - statistics.fmean(ys)) ** 2 for y in ys) or 1.0
    return {"kwh_per_hdd": a, "intercept_kwh": b, "n_days": len(pts), "r2": 1 - ss_res / ss_tot}
