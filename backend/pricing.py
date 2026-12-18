"""Tarief-formules (Vandebron t/m 28-12-2026, Essent vanaf 29-12-2026). Pure functies, geen DB-toegang.

Bron: Bijlage A versie 6 jan 2026 (zie project memory).
Vaste maandkosten geverifieerd: factuur mei 2026 (nota 25704879005).
Tarieven worden 1 jan en 1 juli aangepast; dan deze constanten updaten.
"""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

# --- Constanten (incl/excl BTW zoals in Bijlage A) ---

# EUR/kWh, import en export within saldering
INKOOPVERGOEDING_EXCL_BTW = 0.02125
# EUR/kWh, tier 1 (0-10.000 kWh)
ENERGIEBELASTING_TIER1_INCL_BTW = 0.11085
# EUR/kWh, alleen voor overschot na saldering
VERKOOPVERGOEDING_EXCL_BTW = 0.01125
BTW = 1.21

# Vaste kosten per maand (incl. BTW)
# Vandebron rekent maandtarieven, geen dagtarieven.
# Bron: factuur mei 2026. Aanpassen bij nieuwe Bijlage A.
VASTE_LEVERINGSKOSTEN_PER_MAAND = 7.01      # EUR/mnd incl. BTW
NETBEHEERKOSTEN_PER_MAAND = 39.68           # EUR/mnd incl. BTW (Enexis Noord)
VERMINDERING_ENERGIEBELASTING_PER_MAAND = -52.42  # EUR/mnd incl. BTW

# Per-dag afgeleid via gemiddelde maandlengte (365.25 / 12).
# Voor exacte maandtotalen: gebruik de *_PER_MAAND constanten.
_DAYS_PER_MONTH_AVG = 365.25 / 12
VASTE_LEVERINGSKOSTEN_PER_DAG = (
    VASTE_LEVERINGSKOSTEN_PER_MAAND / _DAYS_PER_MONTH_AVG
)
NETBEHEERKOSTEN_PER_DAG = (
    NETBEHEERKOSTEN_PER_MAAND / _DAYS_PER_MONTH_AVG
)
VERMINDERING_ENERGIEBELASTING_PER_DAG = (
    VERMINDERING_ENERGIEBELASTING_PER_MAAND / _DAYS_PER_MONTH_AVG
)

# Netto vaste kosten ca. -0.18835 EUR/dag (Vandebron betaalt netto)
VASTE_KOSTEN_PER_DAG_NETTO = (
    VASTE_LEVERINGSKOSTEN_PER_DAG
    + NETBEHEERKOSTEN_PER_DAG
    + VERMINDERING_ENERGIEBELASTING_PER_DAG
)

# Saldering eindigt op 1 januari 2027 (Wet Saldering afbouw).
# Na deze datum geldt export_price_overschot voor alle export.
SALDERING_END_DATE: date = date(2027, 1, 1)


def saldering_active(dt: datetime) -> bool:
    """True als 1:1 saldering nog van kracht is op dit uur."""
    return dt.date() < SALDERING_END_DATE


def import_price(spot_eur_per_kwh: float) -> float:
    """Import-prijs per kWh op basis van EPEX spot. Tier 1 EB."""
    return (
        (spot_eur_per_kwh + INKOOPVERGOEDING_EXCL_BTW) * BTW
        + ENERGIEBELASTING_TIER1_INCL_BTW
    )


def export_price_within_saldo(spot_eur_per_kwh: float) -> float:
    """Export-prijs binnen jaarsaldering -- gelijk aan import (1:1)."""
    return import_price(spot_eur_per_kwh)


def export_price_overschot(spot_eur_per_kwh: float) -> float:
    """Export-prijs overschot na saldering. Verplicht v.a. 1-1-2027."""
    return (spot_eur_per_kwh - VERKOOPVERGOEDING_EXCL_BTW) * BTW


def effective_export_price(
    spot_eur_per_kwh: float,
    hour_dt: datetime,
) -> float:
    """Correcte exportprijs op basis van datum.

    Voor uren voor 1-1-2027: saldering (= import_price).
    Vanaf 1-1-2027: overschot-tarief (spot - verkoopvergoeding).
    """
    if saldering_active(hour_dt):
        return export_price_within_saldo(spot_eur_per_kwh)
    return export_price_overschot(spot_eur_per_kwh)


def hourly_variable_cost(
    import_kwh: float,
    export_kwh: float,
    spot: float,
    hour_dt: datetime | None = None,
) -> float:
    """Netto variabele kosten voor een uur.

    hour_dt: tijdstip van het uur (timezone-aware). Bepaalt of
    saldering of overschot-tarief geldt voor export. Als None,
    wordt saldering aangenomen (backwards-compat).
    Negatief = credit (export > import bij zelfde prijspeil).
    """
    p_import = import_price(spot)
    if hour_dt is not None:
        p_export = effective_export_price(spot, hour_dt)
    else:
        # = p_import in saldering (legacy pad)
        p_export = export_price_within_saldo(spot)
    return import_kwh * p_import - export_kwh * p_export


# ---------------------------------------------------------------------------
# Contract-afhankelijke prijzen (vanaf 29-12-2026: Essent 1 jaar vast)
# ---------------------------------------------------------------------------
# Tot en met 28-12-2026 geldt Vandebron Dynamisch (formules hierboven).
# Vanaf 29-12-2026 geldt Essent "Groene Stroom NL Zeker Voordeel", 1 jaar vast
# (contract 14-12-2026, looptijd t/m 28-12-2027). Bron: tarievenoverzicht Essent
# 14-12-2026, zie projectdoc contracts/essent-1-jaar-vast-offerte.md.
#
# Let op: na 28-12-2027 loopt het Essent-contract automatisch door als variabel.
# Dan hier een nieuwe periode toevoegen.

NL_TZ = ZoneInfo("Europe/Amsterdam")

ESSENT_START = date(2026, 12, 29)
ESSENT_END = date(2027, 12, 28)          # laatste leverdag vaste tarieven
SALDERING_END = SALDERING_END_DATE      # vanaf deze datum geen saldering meer

# Essent leveringstarieven (incl. btw, excl. energiebelasting) — vast
ESSENT_LEVERING_NORMAAL_INCL_BTW = 0.20295
ESSENT_LEVERING_DAL_INCL_BTW = 0.20053

# Teruglevering vanaf 1-1-2027: vergoeding geen btw, kosten incl. btw
ESSENT_TERUGLEVERVERGOEDING = 0.08387
ESSENT_TERUGLEVERKOSTEN_INCL_BTW = 0.04606
ESSENT_TERUGLEVERING_NETTO = ESSENT_TERUGLEVERVERGOEDING - ESSENT_TERUGLEVERKOSTEN_INCL_BTW  # 0.03781

# Essent 29-31 dec 2026: staffel terugleverkosten (schaal 4.751-5.000 kWh)
ESSENT_STAFFEL_2026_PER_DAG = 1.73643

# Vaste kosten per dag (incl. btw)
ESSENT_VASTE_LEVERINGSKOSTEN_PER_DAG = 0.37752      # €11,48/maand
ESSENT_VERMINDERING_EB_PER_DAG = -1.72317            # €628,96/jaar

# Netbeheerkosten Enexis stroom t/m 3x25A, per jaar incl. btw.
# 2026: €475,83 (Essent-tarievenoverzicht). 2027: €550,20 (ACM-tarievenbesluit
# Enexis 13-11-2026: capaciteitstarief €363,88 + aansluitvergoeding €47,58 +
# meettarief, excl. btw). Elk jaar in december het nieuwe jaar toevoegen.
NETBEHEER_PER_JAAR_INCL_BTW = {
    2026: 475.83,
    2027: 550.20,
}


def netbeheer_per_dag(d: date) -> float:
    """Netbeheerkosten per dag (incl. btw) voor het kalenderjaar van d."""
    jaar = d.year if d.year in NETBEHEER_PER_JAAR_INCL_BTW else max(NETBEHEER_PER_JAAR_INCL_BTW)
    return NETBEHEER_PER_JAAR_INCL_BTW[jaar] / 365


# Terugwaarts compatibel: 2026-waarde per dag
ESSENT_NETBEHEER_PER_DAG = netbeheer_per_dag(date(2026, 6, 1))   # 1,30364

# Energiebelasting per kalenderjaar (incl. btw, schijf 1)
ENERGIEBELASTING_PER_JAAR_INCL_BTW = {
    2026: 0.11085,
    2027: 0.10650,   # volgens Essent-offerte (overheidsheffingen 2027)
}


def _nl_dt(ts_unix: float) -> datetime:
    return datetime.fromtimestamp(ts_unix, NL_TZ)


def energiebelasting(d: date) -> float:
    """EB per kWh incl. btw voor de gegeven datum (laatste bekende jaar als fallback)."""
    if d.year in ENERGIEBELASTING_PER_JAAR_INCL_BTW:
        return ENERGIEBELASTING_PER_JAAR_INCL_BTW[d.year]
    return ENERGIEBELASTING_PER_JAAR_INCL_BTW[max(ENERGIEBELASTING_PER_JAAR_INCL_BTW)]


def contract_for(d: date) -> str:
    """'vandebron' of 'essent' voor een NL-lokale datum."""
    return "essent" if d >= ESSENT_START else "vandebron"


def _easter(year: int) -> date:
    """Paaszondag (anonieme Gregoriaanse berekening)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def _dal_feestdagen(year: int) -> set[date]:
    """Feestdagen die volgens Essent geheel onder het daltarief vallen."""
    easter = _easter(year)
    koningsdag = date(year, 4, 27)
    if koningsdag.weekday() == 6:      # zondag -> zaterdag 26 april
        koningsdag = date(year, 4, 26)
    return {
        date(year, 1, 1),                   # Nieuwjaarsdag
        easter + timedelta(days=1),         # tweede Paasdag
        koningsdag,
        easter + timedelta(days=39),        # Hemelvaartsdag
        easter + timedelta(days=50),        # tweede Pinksterdag
        date(year, 12, 25),
        date(year, 12, 26),
    }


def is_daltarief(dt_nl: datetime) -> bool:
    """Daltarief Essent, provincie Groningen: werkdagen 23:00-07:00,
    het hele weekend en de feestdagen hierboven."""
    if dt_nl.weekday() >= 5 or dt_nl.date() in _dal_feestdagen(dt_nl.year):
        return True
    return dt_nl.hour >= 23 or dt_nl.hour < 7


def import_price_at(ts_unix: float, spot_eur_per_kwh: float | None) -> float | None:
    """All-in importprijs per kWh (incl. btw en EB) op een tijdstip.

    Vandebron-periode: dynamisch, None als de spotprijs ontbreekt.
    Essent-periode: vast normaal/dal-tarief + EB van dat jaar.
    """
    dt = _nl_dt(ts_unix)
    if contract_for(dt.date()) == "vandebron":
        return None if spot_eur_per_kwh is None else import_price(spot_eur_per_kwh)
    levering = ESSENT_LEVERING_DAL_INCL_BTW if is_daltarief(dt) else ESSENT_LEVERING_NORMAAL_INCL_BTW
    return levering + energiebelasting(dt.date())


def export_price_at(ts_unix: float, spot_eur_per_kwh: float | None) -> float | None:
    """Waarde per teruggeleverde kWh op een tijdstip.

    Tot 1-1-2027 (saldering): gelijk aan de importprijs (1:1; optimistisch, zie caveat).
    Vanaf 1-1-2027 bij Essent: vergoeding min terugleverkosten = €0,03781/kWh.
    """
    dt = _nl_dt(ts_unix)
    if dt.date() < SALDERING_END:
        return import_price_at(ts_unix, spot_eur_per_kwh)
    if contract_for(dt.date()) == "essent":
        return ESSENT_TERUGLEVERING_NETTO
    return None if spot_eur_per_kwh is None else export_price_overschot(spot_eur_per_kwh)


def fixed_costs_for_day(d: date) -> float:
    """Netto vaste kosten per dag (leverancier + netbeheer - vermindering EB), incl. btw."""
    if contract_for(d) == "vandebron":
        return VASTE_KOSTEN_PER_DAG_NETTO
    total = (ESSENT_VASTE_LEVERINGSKOSTEN_PER_DAG
             + netbeheer_per_dag(d)
             + ESSENT_VERMINDERING_EB_PER_DAG)
    if d < SALDERING_END:
        total += ESSENT_STAFFEL_2026_PER_DAG
    return total


# ---------------------------------------------------------------------------
# Scenario-prijzen 2027 (voor /api/strategy): historische uren doorrekenen
# alsof ze in 2027 vallen, dus zonder saldering en met EB/netbeheer 2027.
# ---------------------------------------------------------------------------
SCENARIO_JAAR = 2027


def essent_import_price_2027(dt_nl: datetime) -> float:
    """Essent vast tarief (normaal/dal op het tijdstip) + EB 2027."""
    levering = ESSENT_LEVERING_DAL_INCL_BTW if is_daltarief(dt_nl) else ESSENT_LEVERING_NORMAAL_INCL_BTW
    return levering + ENERGIEBELASTING_PER_JAAR_INCL_BTW[SCENARIO_JAAR]


def dynamic_import_price_2027(spot_eur_per_kwh: float) -> float:
    """Dynamisch (Vandebron-formule) met EB 2027."""
    return ((spot_eur_per_kwh + INKOOPVERGOEDING_EXCL_BTW) * BTW
            + ENERGIEBELASTING_PER_JAAR_INCL_BTW[SCENARIO_JAAR])


def essent_fixed_per_day_2027() -> float:
    """Netto vaste kosten per dag bij Essent in 2027."""
    return (ESSENT_VASTE_LEVERINGSKOSTEN_PER_DAG
            + netbeheer_per_dag(date(SCENARIO_JAAR, 1, 1))
            + ESSENT_VERMINDERING_EB_PER_DAG)


def dynamic_fixed_per_day_2027() -> float:
    """Netto vaste kosten per dag bij Vandebron dynamisch in 2027
    (vaste leveringskosten 2026 aangehouden; netbeheer en vermindering EB 2027)."""
    return (VASTE_LEVERINGSKOSTEN_PER_DAG
            + netbeheer_per_dag(date(SCENARIO_JAAR, 1, 1))
            + ESSENT_VERMINDERING_EB_PER_DAG)
