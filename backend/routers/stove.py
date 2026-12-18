"""/api/stove — houtkachel-detectie + geschatte bijdrage van de kachel.

GET /api/stove/live           huidige status (aan/uit, sinds, reden)
GET /api/stove?range=30d      sessies, dagtabel, warmtevraag-model, besparing
    &debug=true               + 15-min buckets (voor kalibratie van PARAMS)
"""
import statistics
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Literal, Optional
from zoneinfo import ZoneInfo

from cachetools import TTLCache
from fastapi import APIRouter, Query

from .. import stove as S
from ..db import ha_db
from ..pricing import import_price_at
from ..views import query_hourly_heatpump, query_hourly_price

router = APIRouter()
NL_TZ = ZoneInfo("Europe/Amsterdam")

_cache: TTLCache = TTLCache(maxsize=16, ttl=300)
_live_cache: TTLCache = TTLCache(maxsize=1, ttl=120)
_stale: dict = {}

RANGE_DAYS = {"7d": 7, "30d": 30, "90d": 90}
HDD_BASE_C = 18.0
FALLBACK_COP = 3.5
FALLBACK_PRICE = 0.30


def _detect(conn, from_ts: float, to_ts: float):
    # 8 dagen extra historie voor de basislijn
    hist_from = from_ts - (S.PARAMS["baseline_days"] + 1) * 86400
    series = S.load_series(conn, hist_from, to_ts)
    buckets = S.detect(S.to_buckets(series, hist_from, to_ts), NL_TZ)
    return [b for b in buckets if b["ts"] >= from_ts]


@router.get("/stove/live")
def get_stove_live():
    if "live" in _live_cache:
        return _live_cache["live"]
    now = time.time()
    with ha_db() as conn:
        buckets = _detect(conn, now - 86400, now)
    last = buckets[-1] if buckets else {}
    sess = S.sessions(buckets)
    cur = sess[-1] if sess and sess[-1]["ongoing"] else None
    result = {
        "stove_on": bool(last.get("stove")),
        "since_ts": cur["start_ts"] if cur else None,
        "room_c": last.get("room"),
        "baseline_c": last.get("baseline"),
        "rate_c_per_h": last.get("rate"),
        "reason": next((b["reason"] for b in reversed(buckets) if b.get("reason")), None) if cur else None,
        "sessions_24h": sess,
    }
    _live_cache["live"] = result
    return result


@router.get("/stove")
def get_stove(
    range_: Literal["7d", "30d", "90d"] = Query("30d", alias="range"),
    debug: bool = Query(False),
):
    key = (range_, debug)
    if key in _cache:
        return _cache[key]
    try:
        now = time.time()
        nl_now = datetime.now(NL_TZ)
        midnight = nl_now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        from_ts = midnight - RANGE_DAYS[range_] * 86400
        with ha_db() as conn:
            buckets = _detect(conn, from_ts, now)
            hp_rows = query_hourly_heatpump(conn, int(from_ts // 3600 * 3600), int(now // 3600 * 3600))
            price_rows = query_hourly_price(conn, int(from_ts), int(now))

        def day_of(ts):
            return datetime.fromtimestamp(ts, NL_TZ).strftime("%Y-%m-%d")

        stove_h = defaultdict(float)
        for b in buckets:
            if b["stove"]:
                stove_h[day_of(b["ts"])] += S.BUCKET_S / 3600

        agg = defaultdict(lambda: {"heat": 0.0, "elec": 0.0, "out": []})
        for r in hp_rows:
            d = agg[day_of(r["hour_ts"])]
            d["heat"] += r["supplied_heating_kwh"] or 0
            d["elec"] += r["consumption_heating_kwh"] or 0
            if r["outside_temp_c"] is not None:
                d["out"].append(r["outside_temp_c"])
        prices = defaultdict(list)
        for r in price_rows:
            p = import_price_at(r["hour_ts"], r["spot_price"])
            if p is not None:
                prices[day_of(r["hour_ts"])].append(p)

        today = nl_now.strftime("%Y-%m-%d")
        days = []
        for date in sorted(agg):
            a = agg[date]
            out_c = statistics.fmean(a["out"]) if a["out"] else None
            days.append({
                "date": date,
                "partial": date == today,
                "stove_hours": round(stove_h.get(date, 0.0), 2),
                "stove_day": stove_h.get(date, 0.0) >= 1.0,
                "outside_c": out_c,
                "hdd": max(0.0, HDD_BASE_C - out_c) if out_c is not None else 0.0,
                "heat_kwh": a["heat"],
                "elec_heat_kwh": a["elec"],
                "cop_heating": (a["heat"] / a["elec"]) if a["elec"] > 0 else None,
                "price_eur_kwh": statistics.fmean(prices[date]) if prices.get(date) else None,
            })

        model = S.fit_heat_model(days)
        free_cops = [d["cop_heating"] for d in days if not d["stove_day"] and not d["partial"] and d["cop_heating"]]
        stove_cops = [d["cop_heating"] for d in days if d["stove_day"] and not d["partial"] and d["cop_heating"]]
        cop_ref = statistics.median(free_cops) if free_cops else FALLBACK_COP

        tot = {"stove_kwh": 0.0, "elec_saved_kwh": 0.0, "eur_saved": 0.0}
        for d in days:
            d["predicted_kwh"] = d["stove_kwh"] = d["elec_saved_kwh"] = d["eur_saved"] = None
            if model and d["hdd"] > 0:
                d["predicted_kwh"] = max(0.0, model["kwh_per_hdd"] * d["hdd"] + model["intercept_kwh"])
                if d["stove_day"] and not d["partial"]:
                    sk = max(0.0, d["predicted_kwh"] - d["heat_kwh"])
                    el = sk / cop_ref
                    eur = el * (d["price_eur_kwh"] or FALLBACK_PRICE)
                    d.update(stove_kwh=sk, elec_saved_kwh=el, eur_saved=eur)
                    tot["stove_kwh"] += sk
                    tot["elec_saved_kwh"] += el
                    tot["eur_saved"] += eur

        sess = S.sessions(buckets)
        result = {
            "range": range_,
            "params": S.PARAMS,
            "model": model,
            "cop_ref": cop_ref,
            "cop_compare": {
                "stove_days": statistics.median(stove_cops) if stove_cops else None,
                "free_days": statistics.median(free_cops) if free_cops else None,
                "n_stove_days": len(stove_cops),
                "n_free_days": len(free_cops),
            },
            "totals": {
                **tot,
                "sessions": len(sess),
                "hours": round(sum(s["hours"] for s in sess), 1),
                "stove_days": sum(1 for d in days if d["stove_day"]),
            },
            "sessions": sess,
            "days": days,
        }
        if debug:
            result["buckets"] = buckets
        _cache[key] = result
        _stale[key] = result
        return result
    except Exception:
        if key in _stale:
            return {**_stale[key], "stale": True}
        raise
