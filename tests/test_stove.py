"""Tests voor de houtkachel-detectie (backend/stove.py) op synthetische data."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from backend import stove as S

TZ = ZoneInfo("Europe/Amsterdam")


def _series(days=10, stove_days=(8,), sunny_rise_day=None):
    """Kamer 21 °C overdag / 19 °C 's nachts, kachel 17:00–22:00 op stove_days."""
    t0 = datetime(2026, 11, 1, tzinfo=TZ)
    room, pts = 20.5, {e: [] for e in S.ENTITIES}
    t = t0
    while t < t0 + timedelta(days=days):
        d, h = (t - t0).days, t.hour + t.minute / 60
        stove = d in stove_days and 17 <= h < 22
        sun = sunny_rise_day == d and 11 <= h < 14
        sp = 21.0 if 7 <= t.hour < 23 else 19.0
        room = min(23.0, room + 0.2) if stove else (room + 0.15 if sun else room + (sp - room) * 0.1)
        hp = 0 if stove or sun else 3
        ts = t.timestamp()
        for e, v in [(S.ROOM, room), (S.OUTSIDE, 4.0), (S.HP_THERMAL, hp), (S.HP_SPEED, 25 if hp == 0 else 50),
                     (S.HP_HEATING, 0.0 if hp == 0 else 1.0), (S.PV, 3000 if sun else 0)]:
            pts[e].append((ts, v))
        t += timedelta(minutes=15)
    return pts, t0


def _run(pts, t0, days):
    b = S.to_buckets(pts, t0.timestamp(), (t0 + timedelta(days=days)).timestamp())
    return S.detect(b, TZ)


def test_stove_evening_detected():
    pts, t0 = _series()
    sess = S.sessions(_run(pts, t0, 10))
    starts = [datetime.fromtimestamp(s["start_ts"], TZ) for s in sess]
    assert any(s.day == 9 and 17 <= s.hour <= 18 for s in starts)


def test_morning_warmup_not_flagged():
    pts, t0 = _series(stove_days=())
    assert S.sessions(_run(pts, t0, 10)) == []


def test_sun_rise_not_flagged():
    pts, t0 = _series(stove_days=(), sunny_rise_day=8)
    assert S.sessions(_run(pts, t0, 10)) == []


def test_heat_model_fit():
    days = [{"hdd": h, "heat_kwh": 5 * h + 2, "stove_day": False} for h in (6, 8, 10, 12, 14, 16)]
    m = S.fit_heat_model(days)
    assert abs(m["kwh_per_hdd"] - 5) < 1e-6 and m["r2"] > 0.99
