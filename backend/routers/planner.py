"""Wasmachine-/vaatwasserplanner: zonnevoorspelling min normaal huisverbruik.

GET /api/planner
  -> per uur (rest van vandaag + morgen): verwachte zonnestroom, normaal
     verbruik op dat uur en het verwachte overschot. De frontend kiest daaruit
     het beste startmoment voor een apparaat.

Zonnevoorspelling: Forecast.Solar (gratis, max ~12 verzoeken per uur), daarom
een uur gecached. Instellingen in de add-on configuratie: pv_latitude,
pv_longitude, pv_declination, pv_azimuth, pv_kwp.
"""
from __future__ import annotations

import json
import statistics
import time
import urllib.request
from datetime import datetime, timedelta

from cachetools import TTLCache
from fastapi import APIRouter

from .. import addon_options
from ..db import ha_db
from ..pricing import NL_TZ, ESSENT_TERUGLEVERING_NETTO, contract_for, import_price_at
from ..views import query_hourly_flows

router = APIRouter()
_forecast_cache: TTLCache = TTLCache(maxsize=4, ttl=3600)
_forecast_stale: dict = {}
FORECAST_URL = "https://api.forecast.solar/estimate/watthours/period/{lat}/{lon}/{dec}/{az}/{kwp}"


def fetch_forecast(opts: dict) -> dict[str, float]:
    """{"JJJJ-MM-DD HH": Wh in dat uur} in NL-tijd."""
    url = FORECAST_URL.format(lat=opts["pv_latitude"], lon=opts["pv_longitude"],
                              dec=opts["pv_declination"], az=opts["pv_azimuth"], kwp=opts["pv_kwp"])
    if url in _forecast_cache:
        return _forecast_cache[url]
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        hourly = periods_to_hours(data.get("result") or {})
        _forecast_cache[url] = hourly
        _forecast_stale[url] = hourly
        return hourly
    except Exception:
        if url in _forecast_stale:
            return _forecast_stale[url]
        raise


def periods_to_hours(result: dict[str, float]) -> dict[str, float]:
    """Forecast.Solar 'watthours/period': Wh per periode, sleutel = EINDtijd van
    de periode (lokale tijd, 'JJJJ-MM-DD HH:MM:SS'). Verdeel naar klokuren."""
    hours: dict[str, float] = {}
    for stamp, wh in result.items():
        end = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
        start = end - timedelta(seconds=1)  # periode eindigend op HH:00 hoort bij uur HH-1
        key = start.strftime("%Y-%m-%d %H")
        hours[key] = hours.get(key, 0.0) + float(wh)
    return hours


def base_load_by_hour(rows: list[dict]) -> dict[int, float]:
    """Mediaan van het huisverbruik (W) per uur-van-de-dag, zonder Quooker/vaatwasser."""
    per_hour: dict[int, list[float]] = {h: [] for h in range(24)}
    for r in rows:
        imp, exp, pv = r.get("import_kwh"), r.get("export_kwh"), r.get("pv_kwh") or 0.0
        if imp is None or exp is None:
            continue
        house = pv + imp - exp - (r.get("afwasmachine_kwh") or 0.0)
        h = datetime.fromtimestamp(r["hour_ts"], NL_TZ).hour
        per_hour[h].append(max(0.0, house) * 1000)
    return {h: (statistics.median(v) if v else 500.0) for h, v in per_hour.items()}


@router.get("/planner")
def get_planner():
    opts = addon_options.load()
    if not opts.get("pv_kwp"):
        return {"configured": False,
                "message": "Vul in de add-on configuratie pv_kwp, pv_declination en pv_azimuth in."}

    now = datetime.now(NL_TZ)
    now_ts = int(now.timestamp())
    with ha_db() as conn:
        frm = ((now_ts - 14 * 86400) // 3600) * 3600
        rows = query_hourly_flows(conn, frm, (now_ts // 3600) * 3600)
    base = base_load_by_hour(rows)

    try:
        forecast = fetch_forecast(opts)
        error = None
    except Exception as exc:  # noqa: BLE001
        forecast, error = {}, f"Zonnevoorspelling niet bereikbaar: {exc}"

    hours = []
    start = now.replace(minute=0, second=0, microsecond=0)
    end = (start + timedelta(days=2)).replace(hour=0)
    t = start
    while t < end:
        pv_w = forecast.get(t.strftime("%Y-%m-%d %H"), 0.0)  # Wh in 1 uur = gemiddeld W
        b = base[t.hour]
        hours.append({
            "start": t.isoformat(timespec="minutes"),
            "label": t.strftime("%H:%M"),
            "day": "vandaag" if t.date() == now.date() else "morgen",
            "pv_w": round(pv_w),
            "base_w": round(b),
            "surplus_w": round(max(0.0, pv_w - b)),
        })
        t += timedelta(hours=1)

    p_imp = import_price_at(now_ts, None) if contract_for(now.date()) == "essent" else None
    return {
        "configured": True,
        "generated_at": now.isoformat(timespec="seconds"),
        "error": error,
        "hours": hours,
        # waarde van 1 kWh eigen zonnestroom i.p.v. terugleveren
        "value_per_kwh_eur": round(p_imp - ESSENT_TERUGLEVERING_NETTO, 3) if p_imp else 0.27,
        "forecast_source": "Forecast.Solar",
        "forecast_updated_ts": int(time.time()),
    }
