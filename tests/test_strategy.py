"""Tests voor /api/strategy (2027-scenario's) met synthetische uurdata."""
import os
from contextlib import contextmanager
from datetime import datetime

import pytest

os.environ.setdefault("HA_DB_PATH", "/tmp/does-not-exist.db")

from backend.pricing import (  # noqa: E402
    ESSENT_TERUGLEVERING_NETTO,
    NL_TZ,
    essent_fixed_per_day_2027,
    essent_import_price_2027,
)
from backend.routers import strategy  # noqa: E402


def _hour(y, m, d, h):
    return int(datetime(y, m, d, h, tzinfo=NL_TZ).timestamp())


ROWS = [
    # dinsdag 2 juni 2026: 's nachts import, midden op de dag export
    {"hour_ts": _hour(2026, 6, 2, 3), "spot_price": 0.08, "pv_kwh": 0.0, "import_kwh": 1.0, "export_kwh": 0.0},
    {"hour_ts": _hour(2026, 6, 2, 13), "spot_price": -0.02, "pv_kwh": 5.0, "import_kwh": 0.0, "export_kwh": 4.0},
    {"hour_ts": _hour(2026, 6, 2, 20), "spot_price": 0.25, "pv_kwh": 0.0, "import_kwh": 2.0, "export_kwh": 0.0},
]


@pytest.fixture
def api(monkeypatch):
    @contextmanager
    def fake_db():
        yield None

    monkeypatch.setattr(strategy, "ha_db", fake_db)
    monkeypatch.setattr(strategy, "query_hourly_flows", lambda conn, f, t: ROWS)
    strategy._strategy_cache.clear()
    strategy._strategy_stale.clear()
    return strategy.get_strategy


def test_scenarios_en_essent_berekening(api):
    res = api(range_="custom", from_="2026-06-01T00:00:00+00:00",
              to="2026-06-03T00:00:00+00:00", battery_kwh=10)
    ids = [s.id for s in res.scenarios]
    assert ids == ["current", "essent", "dynamic", "battery"]
    ess = res.scenarios[1]

    p_night = essent_import_price_2027(datetime(2026, 6, 2, 3, tzinfo=NL_TZ))
    p_eve = essent_import_price_2027(datetime(2026, 6, 2, 20, tzinfo=NL_TZ))
    expected_var = 1.0 * p_night + 2.0 * p_eve - 4.0 * ESSENT_TERUGLEVERING_NETTO
    assert ess.total_variable_eur == pytest.approx(expected_var, abs=0.01)
    assert ess.total_fixed_eur == pytest.approx(essent_fixed_per_day_2027(), abs=0.01)
    assert ess.savings_vs_essent_eur == 0


def test_batterij_bespaart_bij_essent(api):
    res = api(range_="custom", from_="2026-06-01T00:00:00+00:00",
              to="2026-06-03T00:00:00+00:00", battery_kwh=10)
    bat = res.scenarios[3]
    # 4 kWh overschot geladen, ~3,6 kWh 's avonds terug -> goedkoper dan Essent zonder batterij
    assert bat.savings_vs_essent_eur > 0
    assert bat.total_export_kwh == 0
    assert res.battery_savings_per_day_eur > 0
    assert res.daily[0].essent_eur == pytest.approx(ess_total(res), abs=0.01)


def ess_total(res):
    return res.scenarios[1].total_eur


def test_referentie_houdt_saldering(api):
    res = api(range_="custom", from_="2026-06-01T00:00:00+00:00",
              to="2026-06-03T00:00:00+00:00", battery_kwh=0)
    cur = res.scenarios[0]
    # met saldering levert export de volle importprijs op -> goedkoper dan Essent 2027
    assert cur.total_eur < res.scenarios[1].total_eur
