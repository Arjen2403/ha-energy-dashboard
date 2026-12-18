"""/api/strategy — wat kost je historische verbruik in 2027?

Rekent de uren in de gekozen periode door in 4 scenario's:
  current  = referentie 2026: Vandebron dynamisch met saldering 1:1
  essent   = 2027 Essent 1 jaar vast (normaal/dal), geen saldering, 3,78 ct teruglevering
  dynamic  = 2027 dynamisch (Vandebron-formule), geen saldering
  battery  = 2027 Essent + thuisbatterij (zelfconsumptie)
Alle 2027-scenario's met EB 2027 en netbeheer Enexis 2027.
PV-curtailment is vervallen: bij Essent is teruglevering altijd +3,78 ct, dus
panelen uitzetten levert nooit iets op.
Caching: 5 min TTL fresh + serve-stale-on-error fallback.
"""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional
from zoneinfo import ZoneInfo

from cachetools import TTLCache
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from ..db import ha_db
from ..pricing import (
    ESSENT_TERUGLEVERING_NETTO,
    VASTE_KOSTEN_PER_DAG_NETTO,
    dynamic_fixed_per_day_2027,
    dynamic_import_price_2027,
    essent_fixed_per_day_2027,
    essent_import_price_2027,
    export_price_overschot,
    export_price_within_saldo,
    import_price,
)
from ..views import query_hourly_flows

router = APIRouter()

_strategy_cache: TTLCache = TTLCache(maxsize=16, ttl=300)
_strategy_stale: dict = {}

NL_TZ = ZoneInfo("Europe/Amsterdam")

DEFAULT_BATTERY_KWH = 20.0
BATTERY_ROUND_TRIP_EFF = 0.90
BATTERY_EFF_LEG = BATTERY_ROUND_TRIP_EFF ** 0.5


class ScenarioSummary(BaseModel):
    id: str
    label: str
    total_variable_eur: float
    total_fixed_eur: float
    total_eur: float
    total_import_kwh: float
    total_export_kwh: float
    battery_max_soc_kwh: Optional[float] = None
    savings_vs_essent_eur: Optional[float] = None


class DailyComparison(BaseModel):
    date: str
    current_eur: float
    essent_eur: float
    dynamic_eur: float
    battery_eur: float


class StrategyResponse(BaseModel):
    range: str
    from_ts: datetime
    to_ts: datetime
    battery_kwh: float
    day_count: int
    scenarios: list[ScenarioSummary]
    daily: list[DailyComparison]
    # Extra velden voor ROI-berekening in de frontend
    battery_savings_per_day_eur: float = 0.0
    battery_overflow_kwh: float = 0.0


def _floor_to_hour(ts: int) -> int:
    return (ts // 3600) * 3600


def _resolve_range(range_name, from_iso, to_iso):
    now = datetime.now(timezone.utc)
    if range_name == "today":
        nl_now = now.astimezone(NL_TZ)
        from_dt = nl_now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        to_dt = now
    elif range_name == "7d":
        from_dt = now - timedelta(days=7)
        to_dt = now
    elif range_name == "30d":
        from_dt = now - timedelta(days=30)
        to_dt = now
    elif range_name == "ytd":
        nl_now = now.astimezone(NL_TZ)
        from_dt = nl_now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        to_dt = now
    elif range_name == "custom":
        if not (from_iso and to_iso):
            raise HTTPException(400, "Custom requires from+to")
        from_dt = datetime.fromisoformat(from_iso)
        to_dt = datetime.fromisoformat(to_iso)
        if from_dt.tzinfo is None:
            from_dt = from_dt.replace(tzinfo=timezone.utc)
        if to_dt.tzinfo is None:
            to_dt = to_dt.replace(tzinfo=timezone.utc)
    else:
        raise HTTPException(400, f"Unknown range '{range_name}'.")
    if to_dt <= from_dt:
        raise HTTPException(400, "'to' must be after 'from'")
    return _floor_to_hour(int(from_dt.timestamp())), _floor_to_hour(int(to_dt.timestamp()))


def _day_key(hour_ts: int) -> str:
    return datetime.fromtimestamp(hour_ts, tz=timezone.utc).astimezone(NL_TZ).strftime("%Y-%m-%d")


@router.get("/strategy", response_model=StrategyResponse)
def get_strategy(
    range_: Literal["today", "7d", "30d", "ytd", "custom"] = Query("7d", alias="range"),
    from_: Optional[str] = Query(None, alias="from"),
    to: Optional[str] = Query(None),
    battery_kwh: float = Query(DEFAULT_BATTERY_KWH, ge=0, le=200),
):
    """Vergelijk 4 kostenscenario's op historische data."""
    cache_key = (range_, battery_kwh, from_, to)
    cached = _strategy_cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        from_ts, to_ts = _resolve_range(range_, from_, to)

        with ha_db() as conn:
            hourly = query_hourly_flows(conn, from_ts, to_ts)

        daily_current = defaultdict(float)
        daily_essent = defaultdict(float)
        daily_dynamic = defaultdict(float)
        daily_battery = defaultdict(float)
        daily_dates = set()

        total_imp = 0.0
        total_exp = 0.0

        soc = 0.0
        max_soc = 0.0
        battery_imp = 0.0
        battery_exp = 0.0

        for r in hourly:
            spot = r.get("spot_price")
            if spot is None:
                continue
            pv = r.get("pv_kwh") or 0.0
            imp = r.get("import_kwh") or 0.0
            exp = r.get("export_kwh") or 0.0
            if pv == 0 and imp == 0 and exp == 0:
                continue
            house = pv + imp - exp
            d = _day_key(r["hour_ts"])
            daily_dates.add(d)
            dt_nl = datetime.fromtimestamp(r["hour_ts"], tz=timezone.utc).astimezone(NL_TZ)

            total_imp += imp
            total_exp += exp

            # Referentie 2026: dynamisch + saldering 1:1 (bewust datum-onafhankelijk)
            p_ref = import_price(spot)
            daily_current[d] += imp * p_ref - exp * export_price_within_saldo(spot)

            # 2027 Essent vast
            p_ess = essent_import_price_2027(dt_nl)
            daily_essent[d] += imp * p_ess - exp * ESSENT_TERUGLEVERING_NETTO

            # 2027 dynamisch
            daily_dynamic[d] += imp * dynamic_import_price_2027(spot) - exp * export_price_overschot(spot)

            # 2027 Essent + batterij (laden uit PV-overschot, ontladen bij tekort)
            net = house - pv
            if net < 0:
                surplus = -net
                room = battery_kwh - soc
                charge = min(surplus, room)
                soc += charge * BATTERY_EFF_LEG
                b_exp = surplus - charge
                b_imp = 0.0
            else:
                deficit = net
                available = soc * BATTERY_EFF_LEG
                discharge = min(deficit, available)
                soc -= discharge / BATTERY_EFF_LEG
                b_imp = deficit - discharge
                b_exp = 0.0
            max_soc = max(max_soc, soc)
            battery_imp += b_imp
            battery_exp += b_exp
            daily_battery[d] += b_imp * p_ess - b_exp * ESSENT_TERUGLEVERING_NETTO

        n_days = len(daily_dates)
        fixed_ref = VASTE_KOSTEN_PER_DAG_NETTO
        fixed_ess = essent_fixed_per_day_2027()
        fixed_dyn = dynamic_fixed_per_day_2027()

        def make_summary(id_, label, daily_var, fixed_per_day, **extra):
            var = sum(daily_var.values())
            fixed_total = n_days * fixed_per_day
            return ScenarioSummary(
                id=id_,
                label=label,
                total_variable_eur=round(var, 2),
                total_fixed_eur=round(fixed_total, 2),
                total_eur=round(var + fixed_total, 2),
                total_import_kwh=round(extra.get("imp", total_imp), 2),
                total_export_kwh=round(extra.get("exp", total_exp), 2),
                battery_max_soc_kwh=extra.get("max_soc"),
            )

        scenarios = [
            make_summary("current", "2026: dynamisch + saldering", daily_current, fixed_ref),
            make_summary("essent", "2027: Essent vast", daily_essent, fixed_ess),
            make_summary("dynamic", "2027: dynamisch", daily_dynamic, fixed_dyn),
            make_summary("battery", f"2027: Essent + {battery_kwh:.0f} kWh batterij", daily_battery,
                         fixed_ess, imp=round(battery_imp, 2), exp=round(battery_exp, 2),
                         max_soc=round(max_soc, 2)),
        ]
        essent_total = scenarios[1].total_eur
        for s in scenarios:
            s.savings_vs_essent_eur = round(essent_total - s.total_eur, 2)

        daily_list = [
            DailyComparison(
                date=d,
                current_eur=round(daily_current[d] + fixed_ref, 4),
                essent_eur=round(daily_essent[d] + fixed_ess, 4),
                dynamic_eur=round(daily_dynamic[d] + fixed_dyn, 4),
                battery_eur=round(daily_battery[d] + fixed_ess, 4),
            )
            for d in sorted(daily_dates)
        ]

        essent_var = sum(daily_essent.values())
        battery_var = sum(daily_battery.values())
        battery_savings_per_day = (essent_var - battery_var) / max(n_days, 1)

        response = StrategyResponse(
            range=range_,
            from_ts=datetime.fromtimestamp(from_ts, tz=timezone.utc),
            to_ts=datetime.fromtimestamp(to_ts, tz=timezone.utc),
            battery_kwh=battery_kwh,
            day_count=n_days,
            scenarios=scenarios,
            daily=daily_list,
            battery_savings_per_day_eur=round(battery_savings_per_day, 4),
            battery_overflow_kwh=round(battery_exp, 2),
        )
        _strategy_cache[cache_key] = response
        _strategy_stale[cache_key] = response
        return response
    except Exception:
        stale = _strategy_stale.get(cache_key)
        if stale is not None:
            return stale
        raise
