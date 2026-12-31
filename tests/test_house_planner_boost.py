"""Tests voor huisschema-historie, planner en 'warm water nu laden'."""
import json
import sqlite3
import threading
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from backend.pricing import NL_TZ
from backend.routers import dhw_boost, house, planner


# ---------------------------------------------------------------- house helpers

def test_fill_forward_carries_and_expires():
    b = [0, 300, 600, 600 + 3600 + 300]
    out = house.fill_forward(b, {300: 10.0}, first=5.0, max_gap=3600)
    assert out == [5.0, 10.0, 10.0, None]


def test_hp_power_series_from_kwh_steps():
    # 1 kWh in 30 min = 2000 W; daarna 3 uur geen stap = stilstand
    steps = [(0, 100.0), (1800, 101.0)]
    buckets = [0, 900, 1800 + 8000]
    out = house.hp_power_series(steps, buckets)
    assert out[0] == 2000 and out[1] == 2000 and out[2] == 0.0


def test_binary_series():
    rows = [{"state": "off", "ts": -10}, {"state": "on", "ts": 400}, {"state": "off", "ts": 900}]
    assert house.binary_series(rows, [0, 300, 600, 900]) == [0, 1, 1, 0]


def test_day_totals_essent_2027():
    ts = datetime(2027, 3, 1, 12, tzinfo=NL_TZ).timestamp()  # maandag 12:00 = normaal
    rows = [{"hour_ts": ts, "spot_price": 0.1, "import_kwh": 1.0, "export_kwh": 2.0,
             "pv_kwh": 4.0, "heatpump_kwh": 1.0, "quooker_kwh": 0.0, "afwasmachine_kwh": 0.5}]
    t = house.day_totals(rows)
    assert t["kwh"]["self_use"] == 2.0 and t["kwh"]["house"] == 3.0 and t["kwh"]["other"] == 1.5
    p = 0.20295 + 0.10650
    assert t["eur"]["import_cost"] == round(p, 2)
    assert t["eur"]["export_value"] == round(2 * (0.08387 - 0.04606), 2)
    assert t["eur"]["self_use_value"] == round(2 * p, 2)


def _mini_db(path, day):
    con = sqlite3.connect(path)
    con.executescript("""
      CREATE TABLE states_meta(metadata_id INTEGER PRIMARY KEY, entity_id TEXT);
      CREATE TABLE states(state_id INTEGER PRIMARY KEY, metadata_id INT, state TEXT, last_updated_ts REAL);
      CREATE TABLE statistics_meta(id INTEGER PRIMARY KEY, statistic_id TEXT);
      CREATE TABLE statistics(id INTEGER PRIMARY KEY, metadata_id INT, start_ts REAL, state REAL, sum REAL, mean REAL, min REAL, max REAL);
    """)
    ents = ["sensor.p1_meter_power", "sensor.trannergy_actual_power", "sensor.socket_quooker_power",
            "sensor.socket_afwasmachine_power", "sensor.boiler_dhw_current_intern_temperature",
            "sensor.boiler_total_energy_consumption", "binary_sensor.boiler_dhw_charging",
            "binary_sensor.boiler_heating_active",
            "sensor.thermostat_hc1_current_room_temperature",
            "sensor.boiler_dhw_current_extern_temperature"]
    for i, e in enumerate(ents, 1):
        con.execute("INSERT INTO states_meta VALUES (?,?)", (i, e))
    start, _ = house.day_bounds(day)
    vals = {1: "800", 2: "1500", 3: "0", 4: "0", 5: "44.5", 7: "on", 8: "off", 9: "20.5", 10: "31.2"}
    for mid, v in vals.items():
        con.execute("INSERT INTO states(metadata_id,state,last_updated_ts) VALUES (?,?,?)", (mid, v, start + 120))
    for k, kwh in enumerate([100, 101, 102]):
        con.execute("INSERT INTO states(metadata_id,state,last_updated_ts) VALUES (6,?,?)", (str(kwh), start + k * 1800))
    con.commit()
    con.close()


def test_house_day_endpoint_sql(tmp_path, monkeypatch):
    day = date(2026, 12, 20)
    db = tmp_path / "ha.db"
    _mini_db(db, day)
    monkeypatch.setattr("backend.db.settings.ha_db_path", str(db))
    house._cache.clear()
    res = house.get_house_day(date_str=day.isoformat())
    assert len(res["t"]) == 288 and res["t"][0] == "00:00"
    s = res["series"]
    assert s["grid_w"][0] == 800 and s["pv_w"][0] == 1500 and s["house_w"][0] == 2300
    assert s["room_c"][0] == 20.5
    assert s["tank_low_c"][0] == 31.2
    assert s["tank_c"][0] == 44.5 and s["dhw"][1] == 1 and s["heat"][1] == 0
    assert s["hp_w"][1] == 2000   # 1 kWh per 30 min
    assert "kwh" in res["totals"] and "eur" in res["totals"]


# ---------------------------------------------------------------- planner

def test_periods_to_hours():
    res = {"2026-12-22 09:00:00": 50, "2026-12-22 10:00:00": 400, "2026-12-22 10:30:00": 300}
    h = planner.periods_to_hours(res)
    assert h == {"2026-12-22 08": 50, "2026-12-22 09": 400, "2026-12-22 10": 300}


def test_base_load_median():
    ts = datetime(2026, 12, 20, 12, tzinfo=NL_TZ).timestamp()
    rows = [{"hour_ts": ts + d * 86400, "import_kwh": 0.5, "export_kwh": 0.0, "pv_kwh": 0.5,
             "afwasmachine_kwh": 0.0} for d in range(3)]
    assert planner.base_load_by_hour(rows)[12] == 1000.0


def test_planner_not_configured(monkeypatch, tmp_path):
    opts = tmp_path / "o.json"
    opts.write_text(json.dumps({"pv_kwp": 0}))
    monkeypatch.setenv("ADDON_OPTIONS", str(opts))
    assert planner.get_planner()["configured"] is False


# ---------------------------------------------------------------- boost (nep-HA)

class FakeHA(BaseHTTPRequestHandler):
    states = {}
    calls = []

    def log_message(self, *a):
        pass

    def _send(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        eid = self.path.split("/states/")[-1]
        st = self.states.get(eid)
        self._send(st if st else {"message": "not found"}, 200 if st else 404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
        FakeHA.calls.append((self.path, body))
        if self.path.endswith("/number/set_value"):
            self.states[body["entity_id"]] = {"state": str(body["value"])}
        if self.path.endswith("/switch/turn_on"):
            self.states[body["entity_id"]] = {"state": "on"}
        if self.path.endswith("/switch/turn_off"):
            self.states[body["entity_id"]] = {"state": "off"}
        self._send([])


@pytest.fixture
def fake_ha(monkeypatch, tmp_path):
    FakeHA.states = {
        dhw_boost.TANK: {"state": "42.0"}, dhw_boost.CHARGING: {"state": "off"},
        dhw_boost.ONE_TIME: {"state": "off"}, dhw_boost.THERMO_CHARGE: {"state": "off"},
        dhw_boost.SINGLE_TEMP: {"state": "63"},
    }
    FakeHA.calls = []
    srv = HTTPServer(("127.0.0.1", 0), FakeHA)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("HA_API_BASE", f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.setenv("SUPERVISOR_TOKEN", "test")
    opts = tmp_path / "o.json"
    opts.write_text(json.dumps({"dhw_boost_enabled": True, "dhw_boost_max_c": 58}))
    monkeypatch.setenv("ADDON_OPTIONS", str(opts))
    monkeypatch.setattr(dhw_boost, "FALLBACK_AFTER_S", 0.2)
    yield FakeHA
    srv.shutdown()


def test_boost_status(fake_ha):
    st = dhw_boost.get_boost()
    assert st["enabled"] and st["max_c"] == 58 and st["tank_c"] == 42.0 and st["tank_low_c"] is None and st["target_c"] == 63.0


def test_boost_start_sets_temp_and_switch(fake_ha):
    st = dhw_boost.start_boost(dhw_boost.BoostRequest(target_c=55))
    paths = [p for p, _ in fake_ha.calls]
    assert any(p.endswith("/number/set_value") for p in paths)
    assert any(p.endswith("/switch/turn_on") for p in paths)
    assert st["target_c"] == 55.0 and st["boost_on"] is True


def test_boost_rejects_above_max_and_when_already_hot(fake_ha):
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        dhw_boost.start_boost(dhw_boost.BoostRequest(target_c=62))
    assert e.value.status_code == 400
    fake_ha.states[dhw_boost.TANK] = {"state": "54.5"}
    with pytest.raises(HTTPException) as e:
        dhw_boost.start_boost(dhw_boost.BoostRequest(target_c=55))
    assert e.value.status_code == 409


def test_boost_allowed_when_bottom_is_cold(fake_ha):
    # 31-12-2026: bovenin warm, onderin leeg gedoucht -> laden moet kunnen
    fake_ha.states[dhw_boost.TANK] = {"state": "54.5"}
    fake_ha.states[dhw_boost.TANK_LOW] = {"state": "20.0"}
    st = dhw_boost.start_boost(dhw_boost.BoostRequest(target_c=55))
    assert st["boost_on"] is True and st["tank_low_c"] == 20.0


def test_boost_fallback_to_thermostat(fake_ha):
    import time
    dhw_boost.start_boost(dhw_boost.BoostRequest(target_c=50))
    time.sleep(0.6)  # boiler meldt geen lading -> reserve via thermostaat
    assert fake_ha.states[dhw_boost.THERMO_CHARGE]["state"] == "on"


def test_boost_disabled(monkeypatch, tmp_path):
    from fastapi import HTTPException
    opts = tmp_path / "o.json"
    opts.write_text(json.dumps({"dhw_boost_enabled": False}))
    monkeypatch.setenv("ADDON_OPTIONS", str(opts))
    assert dhw_boost.get_boost()["enabled"] is False
    with pytest.raises(HTTPException) as e:
        dhw_boost.start_boost(dhw_boost.BoostRequest(target_c=50))
    assert e.value.status_code == 403
