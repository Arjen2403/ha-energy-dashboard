"""Tests voor de contract-afhankelijke prijzen (Vandebron -> Essent 29-12-2026)."""
from datetime import date, datetime

import pytest

from backend.pricing import (
    NL_TZ,
    VASTE_KOSTEN_PER_DAG_NETTO,
    contract_for,
    export_price_at,
    fixed_costs_for_day,
    import_price,
    import_price_at,
    is_daltarief,
)


def ts(y, m, d, h=12):
    return datetime(y, m, d, h, tzinfo=NL_TZ).timestamp()


def test_contract_switch_date():
    assert contract_for(date(2026, 12, 28)) == "vandebron"
    assert contract_for(date(2026, 12, 29)) == "essent"


def test_vandebron_period_unchanged():
    assert import_price_at(ts(2026, 12, 1), 0.10) == pytest.approx(import_price(0.10))
    assert import_price_at(ts(2026, 12, 1), None) is None
    assert fixed_costs_for_day(date(2026, 12, 1)) == pytest.approx(VASTE_KOSTEN_PER_DAG_NETTO)


def test_essent_2027_normaal_en_dal():
    # dinsdag 5 jan 2027 12:00 = normaal; 23:30 = dal; zaterdag = dal
    assert import_price_at(ts(2027, 1, 5, 12), None) == pytest.approx(0.20295 + 0.10650)
    assert import_price_at(ts(2027, 1, 5, 23), None) == pytest.approx(0.20053 + 0.10650)
    assert import_price_at(ts(2027, 1, 9, 12), None) == pytest.approx(0.20053 + 0.10650)


def test_essent_feestdagen_dal():
    # Koningsdag 2027 (di 27 apr), Hemelvaart 2027 (do 6 mei), 2e Paasdag 2027 (ma 29 mrt)
    for d in (date(2027, 4, 27), date(2027, 5, 6), date(2027, 3, 29)):
        assert is_daltarief(datetime(d.year, d.month, d.day, 12, tzinfo=NL_TZ))
    assert not is_daltarief(datetime(2027, 3, 30, 12, tzinfo=NL_TZ))


def test_essent_export_2027_netto():
    assert export_price_at(ts(2027, 6, 1), -0.05) == pytest.approx(0.08387 - 0.04606)


def test_essent_eind_2026_nog_saldering():
    # 30 dec 2026: saldering -> export = import (Essent vast tarief + EB 2026)
    p = import_price_at(ts(2026, 12, 30, 12), None)
    assert p == pytest.approx(0.20295 + 0.11085)
    assert export_price_at(ts(2026, 12, 30, 12), None) == pytest.approx(p)


def test_essent_vaste_kosten():
    base = 0.37752 + 1.30365 - 1.72317
    assert fixed_costs_for_day(date(2027, 3, 1)) == pytest.approx(base)          # ~ -0.042
    assert fixed_costs_for_day(date(2026, 12, 30)) == pytest.approx(base + 1.73643)
