"""Tests voor backend.export_daily.build_days (pure transformatie)."""
import json

from backend.export_daily import build_days, write_rclone_conf
import backend.export_daily as ed

STATUS = {
    "segments": {
        "dhw": [
            {"start": "2026-12-20T08:24:00+00:00", "end": "2026-12-20T09:44:00+00:00"},
            {"start": "2026-12-20T22:48:00+00:00", "end": "2026-12-21T01:34:00+00:00"},
        ],
        "heating": [],
    },
    "daily": [{"date": "2026-12-20", "heating_on_min": 900.4, "dhw_on_min": 246.0,
               "heating_cycles": 3, "dhw_cycles": 2}],
    "outside_temp": [{"ts": "2026-12-20T00:00:00+00:00", "value": 5.0},
                     {"ts": "2026-12-20T12:00:00+00:00", "value": 7.0}],
    "dhw_temp": [{"ts": "2026-12-20T07:00:00+00:00", "value": 40.12},
                 {"ts": "2026-12-20T10:00:00+00:00", "value": 46.3},
                 {"ts": "2026-12-20T11:00:00+00:00", "value": None}],
}
HEATPUMP = {"days": [{"date": "2026-12-20", "consumption_dhw_kwh": 1, "supplied_dhw_kwh": 6,
                      "consumption_heating_kwh": 20, "supplied_heating_kwh": 70,
                      "cop_dhw": 6.0, "cop_heating": 3.5}]}
FLOWS = {"rows": [{"hour": "2026-12-20T11:00:00Z", "import_kwh": 0.4, "export_kwh": 0.1,
                   "pv_kwh": 1.2, "heatpump_kwh": 1, "spot_price": 0.15}]}
COSTS = {"days": [{"date": "2026-12-20", "contract": "vandebron", "import_kwh": 30,
                   "export_kwh": 2, "variable_import_eur": 12.0, "variable_export_eur": -0.5,
                   "fixed_eur": -0.19, "net_eur": 11.31}]}


def test_build_days_basic():
    days = build_days(STATUS, HEATPUMP, FLOWS, COSTS)
    assert [d["date"] for d in days] == ["2026-12-20"]
    d = days[0]
    # laadbeurten in NL-tijd; de tweede start op 20-12 23:48 NL
    assert d["dhw"]["charges"] == [["09:24", 80], ["23:48", 166]]
    assert d["dhw"]["tank_min_c"] == 40.1 and d["dhw"]["tank_max_c"] == 46.3
    assert d["dhw"]["tank_hourly_c"][8] == 40.1 and d["dhw"]["tank_hourly_c"][12] is None
    assert d["outside_temp_avg_c"] == 6.0
    assert d["dhw"]["electricity_kwh"] == 1 and d["heating"]["heat_kwh"] == 70
    assert d["hourly_kwh"]["pv"][12] == 1.2      # 11:00Z = 12:00 NL
    assert d["hourly_spot_eur_per_kwh"][12] == 0.15
    assert d["totals_kwh"]["import"] == 0.4
    assert d["costs"]["contract"] == "vandebron"
    json.dumps(days)  # serialiseerbaar


def test_write_rclone_conf(tmp_path, monkeypatch):
    monkeypatch.setattr(ed, "RCLONE_CONF", tmp_path / "rclone.conf")
    tok = '{"access_token":"a","refresh_token":"r","expiry":"2026-12-21T00:00:00Z"}'
    write_rclone_conf(tok)
    txt = (tmp_path / "rclone.conf").read_text()
    assert "scope = drive.file" in txt and '"refresh_token":"r"' in txt
    # zelfde token -> niet herschrijven (ververste token blijft bewaard)
    (tmp_path / "rclone.conf").write_text(txt + "# refreshed\n")
    write_rclone_conf(tok)
    assert "# refreshed" in (tmp_path / "rclone.conf").read_text()


def test_normalize_token_tolerates_wrapping_and_markers():
    from backend.export_daily import normalize_token
    import json
    raw = ('Paste the following into your remote machine --->\r\n'
           '{"access_token":"ya29.ab\r\ncd","token_type":"Bearer","refresh_token":"1//x\n y",'
           '"expiry":"2026-12-22T15:01:23.1+01:00"}\r\n<---End paste')
    d = json.loads(normalize_token(raw))
    assert d["access_token"] == "ya29.abcd" and d["refresh_token"] == "1//xy"


def test_normalize_token_rejects_garbage():
    import pytest
    from backend.export_daily import normalize_token, token_hint
    for bad in ["", "abc", '{"access_token":"x"}', '{"access_token":"x",']:
        with pytest.raises(ValueError):
            normalize_token(bad)
    assert "ya29" not in token_hint('{"access_token":"ya29secret"')


def test_export_status_endpoint(tmp_path, monkeypatch):
    import json
    from fastapi.testclient import TestClient
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path))
    opts = tmp_path / "options.json"
    opts.write_text(json.dumps({"drive_export_enabled": True, "rclone_token": "ya29-secret-no-braces"}))
    monkeypatch.setenv("ADDON_OPTIONS", str(opts))
    import importlib, backend.routers.export_status as es
    importlib.reload(es)
    from fastapi import FastAPI
    app = FastAPI(); app.include_router(es.router, prefix="/api")
    c = TestClient(app)
    r = c.get("/api/export/status").json()
    assert r["token_present"] and not r["token_looks_complete"] and r["last_run"] is None
    assert "secret" not in json.dumps(r)
    (tmp_path / "status.json").write_text(json.dumps({"upload": "bad_token", "detail": "x"}))
    r = c.get("/api/export/status").json()
    assert r["last_run"]["upload"] == "bad_token" and r["last_run"]["hint"]


def test_normalize_token_accepts_new_rclone_base64_blob():
    import base64, json
    from backend.export_daily import normalize_token
    inner = json.dumps({"access_token": "ya29.x", "token_type": "Bearer",
                        "refresh_token": "1//r", "expiry": "2026-12-22T15:30:51+01:00", "expires_in": 3599})
    blob = base64.urlsafe_b64encode(json.dumps({"client_id": "", "client_secret": "", "token": inner}).encode()).decode()
    for b in (blob, blob.rstrip("="), base64.b64encode(json.dumps({"client_id": "", "client_secret": "", "token": inner}).encode()).decode()):
        raw = ("2026/12/22 14:30:51 NOTICE: Got code\r\nPaste the following into your remote machine --->\r\n"
               + b[:50] + "\r\n" + b[50:] + "\r\n<---End paste\r\n")
        d = json.loads(normalize_token(raw))
        assert d["refresh_token"] == "1//r" and d["access_token"] == "ya29.x"


def test_build_phases_slots_and_gaps():
    from datetime import date, datetime
    ts = datetime(2026, 12, 30, 1, 5, tzinfo=ed.NL_TZ).timestamp()
    old = datetime(2026, 12, 20, 1, 5, tzinfo=ed.NL_TZ).timestamp()
    out = ed.build_phases([("L2", ts, 1502.6, 1480.2), ("L2", old, 1.0, 1.0)], date(2026, 12, 30))
    assert list(out) == ["2026-12-28", "2026-12-29", "2026-12-30"]
    d = out["2026-12-30"]
    assert len(d["L2_mean_w"]) == 288
    assert d["L2_mean_w"][13] == 1503 and d["L2_min_w"][13] == 1480   # 01:05 = vak 13
    assert d["L2_mean_w"][14] is None and d["L1_mean_w"][13] is None


def test_read_phase_rows():
    import sqlite3
    c = sqlite3.connect(":memory:")
    c.executescript("""
        CREATE TABLE statistics_meta (id INTEGER, statistic_id TEXT);
        CREATE TABLE statistics_short_term (metadata_id INTEGER, start_ts REAL, mean REAL, min REAL, max REAL);
        INSERT INTO statistics_meta VALUES (7, 'sensor.p1_meter_power_phase_2'), (8, 'sensor.p1_meter_power');
        INSERT INTO statistics_short_term VALUES (7, 100, 5, 4, 6), (7, 400, 1500, 1490, 1510), (8, 400, 9, 9, 9);
    """)
    assert ed.read_phase_rows(c, 300) == [("L2", 400.0, 1500.0, 1490.0)]


def test_seconds_until_next_stops_at_morning_export():
    from datetime import datetime
    at = lambda h, m: datetime(2026, 12, 30, h, m, tzinfo=ed.NL_TZ)
    assert ed.seconds_until_next(at(5, 0), 6) == 3.5 * 3600    # 08:30 komt eerst
    assert ed.seconds_until_next(at(8, 30), 6) == 6 * 3600     # net geweest: gewoon interval
    assert ed.seconds_until_next(at(17, 0), 6) == 6 * 3600


def test_readme_formats():
    txt = ed.README.format(days=35, phase_days=3)
    assert "phases_5min.json" in txt and "{" not in txt
