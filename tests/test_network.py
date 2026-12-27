"""Tests voor /api/network."""
import sqlite3

import pytest

from backend.routers import network as n


def make_db(path):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript("""
      CREATE TABLE states_meta(metadata_id INTEGER PRIMARY KEY, entity_id TEXT);
      CREATE TABLE states(state_id INTEGER PRIMARY KEY, metadata_id INT, state TEXT, last_updated_ts REAL, last_changed_ts REAL);
      CREATE TABLE statistics_meta(id INTEGER PRIMARY KEY, statistic_id TEXT);
      CREATE TABLE statistics(id INTEGER PRIMARY KEY, metadata_id INT, start_ts REAL, state REAL, sum REAL, mean REAL, min REAL, max REAL);
    """)
    return con


def add(con, eid, rows):
    mid = con.execute("INSERT INTO states_meta(entity_id) VALUES (?)", (eid,)).lastrowid
    con.executemany("INSERT INTO states(metadata_id,state,last_updated_ts) VALUES (?,?,?)", [(mid, s, t) for s, t in rows])


def add_stats(con, eid, rows):
    mid = con.execute("INSERT INTO statistics_meta(statistic_id) VALUES (?)", (eid,)).lastrowid
    con.executemany("INSERT INTO statistics(metadata_id,start_ts,sum,mean,max) VALUES (?,?,?,?,?)", [(mid, *r) for r in rows])


NOW = 1798387200.0   # heel uur


def test_segments_and_availability():
    segs = n.segments([("on", 0), ("off", 150), ("on", 160), ("unavailable", 180)], 100, 200)
    assert [(s["state"], s["start"], s["end"]) for s in segs] == [
        ("on", 100, 150), ("off", 150, 160), ("on", 160, 180), ("unknown", 180, 200)]
    assert n.availability(segs) == 87.5            # 70 van 80 s; 'unknown' telt niet mee
    assert n.availability([]) is None


@pytest.mark.parametrize("data,trk,want", [
    ("12", None, "ok"), ("0", "not_home", "ok"), ("unavailable", "home", "no_data"),
    ("unavailable", "not_home", "offline"), ("unavailable", None, "silent"), (None, None, "silent")])
def test_device_status(data, trk, want):
    assert n.device_status(data, trk) == want


@pytest.mark.parametrize("rng", ["24h", "7d", "30d"])
def test_empty_db(tmp_path, rng):
    r = n.build(make_db(tmp_path / "x.db"), rng, NOW)
    assert r["has_data"] is False and r["speed"] == [] and r["usage"] == []
    assert r["connection"]["online"] is None and r["connection"]["availability_pct"] is None


def test_build(tmp_path):
    con = make_db(tmp_path / "x.db")
    add(con, n.CONNECTION, [("on", NOW - 200000), ("off", NOW - 7200), ("on", NOW - 6600)])
    add(con, n.DOWN, [("1000", NOW - 600), ("3000", NOW - 570), ("unavailable", NOW - 500), ("1250", NOW - 30)])
    add_stats(con, n.GB_DOWN, [(NOW - 3 * 3600, 5, None, None), (NOW - 2 * 3600, 6.5, None, None), (NOW - 3600, 7, None, None)])
    add_stats(con, n.DOWN, [(NOW - 3600, None, 2000, 4000)])
    add(con, "sensor.p1_meter_power", [("unavailable", NOW - 60)])
    add(con, "sensor.netwerk_p1_meter", [("home", NOW - 9000)])
    add(con, "sensor.netwerk_warmtepomp_via", [("powerlinestudeerkamer", NOW - 900), ("fritz.box", NOW - 300)])
    r = n.build(con, "24h", NOW)
    assert r["has_data"] and r["connection"]["online"] is True
    assert r["connection"]["outages"] == [{"start": n._iso(NOW - 7200), "minutes": 10.0, "ongoing": False}]
    assert r["connection"]["availability_pct"] == round(100 * (86400 - 600) / 86400, 3)
    assert r["now"]["down_mbit"] == 10.0
    assert r["speed"][0]["down"] == 16.0 and r["speed"][0]["down_max"] == 24.0
    assert [u["down"] for u in r["usage"]] == [1.5, 0.5]
    assert r["devices"][0]["status"] == "no_data"
    assert r["devices"][1]["via"] == "fritz.box" and r["devices"][1]["via_since"] == n._iso(NOW - 300)
    assert n.build(con, "7d", NOW)["speed"][0]["down"] == 16.0


def test_no_external_ip():
    assert "external_ip" not in open(n.__file__).read()
