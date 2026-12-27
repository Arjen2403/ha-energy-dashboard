"""Tests voor netwerkkaart en snelheidsmeting."""
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend.main import app
from backend.routers import netmap as m
from tests.test_network import NOW, add, make_db


def c(host, to="", typ="", on=True):
    return {"hostname": host, "connected_to": to, "connection_type": typ, "is_connected": on, "wan_access": True}


CLIENTS = [c("meterkastrepeater", "fritz.box", "LAN"), c("Nefit-Enviline", "powerlinestudeerkamer", "WLAN"),
           c("Mediabox-2"), c("powerlinewoonkamer"), c("iPhone", on=False), c("f2890117-8fbf-452f-ac35-92eaee7ec8cc", "fritz.box", "WLAN"),
           c("Raar", "nieuwpunt", "WLAN"), c("Kwijt")]


def test_build_map():
    r = m.build_map(CLIENTS, {"powerlineschuur": True, "powerlinestudeerkamer": False}, {"Warmtepomp (EMS-ESP)": -56.0})
    by = {n["name"]: n for n in r["nodes"]}
    assert r["offline"] == 1 and "iPhone" not in by
    hp = by["Warmtepomp (EMS-ESP)"]
    assert hp["parent"] == "powerlinestudeerkamer" and hp["link"] == "wifi" and hp["energy"] and hp["signal_dbm"] == -56.0
    assert by["Mediabox-2"]["parent"] == "powerlinewoonkamer" and by["Mediabox-2"]["assumed"]
    assert by["Powerline studeerkamer"]["online"] is False and by["Powerline woonkamer"]["online"] is True
    assert "Naamloos apparaat (f289)" in by and by["nieuwpunt"]["kind"] == "hub" and by["Kwijt"]["parent"] is None
    ids = {n["id"] for n in r["nodes"]}
    assert all(n["parent"] in ids for n in r["nodes"] if n["parent"])


def test_inverter_added_once():
    r = m.build_map([], {}, {}, True)
    assert [(n["online"], n["parent"], n["link"]) for n in r["nodes"] if n["name"].startswith("Zonnepanelen")] == [(True, "fritz.box", "lan")]
    r = m.build_map([c("Zonnepanelen", "fritz.box", "LAN")], {}, {}, False)
    assert [(n["parent"], n["link"]) for n in r["nodes"] if n["name"].startswith("Zonnepanelen")] == [("fritz.box", "lan")]


def test_router_clients_picks_router(monkeypatch):
    def ha(method, path, body=None, timeout=15):
        if "config_entries" in path:
            return [{"entry_id": "a", "title": "Powerline", "state": "loaded"}, {"entry_id": "b", "title": "FRITZ!Box 4060", "state": "loaded"}]
        assert path.endswith("/b")
        return {"data": {"device_info": {"is_router": True, "client_devices": CLIENTS}}}
    monkeypatch.setattr(m, "_ha", ha)
    assert m._router_clients() == CLIENTS


def test_speed_history_groups(tmp_path):
    con = make_db(tmp_path / "x.db")
    add(con, "sensor.speedtest_download", [("480.5", NOW - 5000), ("unavailable", NOW - 3000), ("490", NOW - 1000)])
    add(con, "sensor.speedtest_upload", [("48", NOW - 5000 + .01), ("49", NOW - 1000)])
    add(con, "sensor.speedtest_ping", [("11", NOW - 5000 + .02), ("12", NOW - 1000), ("12", NOW - 400)])
    h = m.speed_history(con, NOW)
    assert [(r["down"], r["up"], r["ping"]) for r in h] == [(480.5, 48.0, 11.0), (490.0, 49.0, 12.0)]


def test_speedtest_rate_limit(monkeypatch):
    calls = []
    monkeypatch.setattr(m, "_ha", lambda *a, **k: calls.append(a))
    m._run.update(running=False, started=0.0, error=None)
    assert m.start_speedtest() == {"running": True}
    with pytest.raises(HTTPException) as e:
        m.start_speedtest()
    assert e.value.status_code in (409, 429)
    m._run.update(running=False, started=0.0)


def test_blob():
    cl = TestClient(app)
    assert len(cl.get("/api/network/blob?size=10").content) == 10
    assert len(cl.get("/api/network/blob?size=999999999").content) == len(m.BLOB)
    assert cl.post("/api/network/blob", content=b"x" * 1000).json() == {"bytes": 1000}
    assert cl.post("/api/network/blob", content=b"x" * (m.MAX_UPLOAD + 1)).status_code == 413


def test_speedtest_live_without_history(tmp_path, monkeypatch):
    db = tmp_path / "x.db"
    make_db(db).commit()
    monkeypatch.setattr("backend.db.settings.ha_db_path", str(db))
    vals = {"sensor.speedtest_download": "38.84", "sensor.speedtest_upload": "3.22", "sensor.speedtest_ping": "48"}
    monkeypatch.setattr(m, "_ha", lambda me, path, *a, **k: {"state": vals[path.split("/")[-1]], "last_updated": "2026-12-27T18:04:04+00:00",
                                                          "attributes": {"server_name": "London", "server_country": "United Kingdom"}})
    r = m.get_speedtest()
    assert r["last"]["down"] == 38.84 and r["last"]["server"] == "London" and r["not_recorded"] and r["configured"]
    monkeypatch.setattr(m, "_ha", lambda *a, **k: {"state": "unknown"})
    assert m.get_speedtest()["last"] is None
