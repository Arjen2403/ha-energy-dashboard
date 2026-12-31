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


def test_heatpump_on_cable():
    # de oude wifi-vermelding staat nog in de router en mag niet als tweede warmtepomp verschijnen
    r = m.build_map([c("Nefit-Enviline", on=False), c("nefit-envilineems", "fritz.box", "LAN")], {}, {})
    hp = [n for n in r["nodes"] if n["name"] == "Warmtepomp (EMS-ESP)"]
    assert [(n["parent"], n["link"], n["signal_dbm"]) for n in hp] == [("fritz.box", "lan", None)]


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
    add(con, "sensor.internet_download", [("480.5", NOW - 5000), ("unavailable", NOW - 3000), ("490", NOW - 1000)])
    add(con, "sensor.internet_upload", [("48", NOW - 5000 + .01), ("49", NOW - 1000)])
    add(con, "sensor.internet_ping", [("11", NOW - 5000 + .02), ("12", NOW - 1000), ("12", NOW - 400)])
    h = m.speed_history(con, NOW)
    assert [(r["down"], r["up"], r["ping"]) for r in h] == [(480.5, 48.0, 11.0), (490.0, 49.0, 12.0)]


def test_speedtest_rate_limit(monkeypatch):
    monkeypatch.setattr(m, "_measure", lambda: m._run.update(running=False))
    m._run.update(running=False, started=0.0, error=None)
    assert m.start_speedtest() == {"running": True}
    with pytest.raises(HTTPException) as e:
        m.start_speedtest()
    assert e.value.status_code == 429
    m._run.update(running=False, started=0.0)


def test_publish_and_status(tmp_path, monkeypatch):
    db = tmp_path / "x.db"
    make_db(db).commit()
    monkeypatch.setattr("backend.db.settings.ha_db_path", str(db))
    sent = {}
    monkeypatch.setattr(m, "_ha", lambda me, path, body=None, **k: sent.update({path: body}))
    monkeypatch.setattr(m.speedtest, "measure", lambda: {"down": 487.2, "up": 48.1, "ping": 9.5, "colo": "AMS"})
    m._run.update(running=True, started=0.0, error=None, last=None)
    m._measure()
    assert sent["/states/sensor.internet_download"]["state"] == "487.2" and len(sent) == 3
    r = m.get_speedtest()
    assert r["last"]["server"] == "Amsterdam" and r["not_recorded"] and not r["running"] and r["error"] is None

    def boom():
        raise m.speedtest.SpeedError("stuk")
    monkeypatch.setattr(m.speedtest, "measure", boom)
    m._measure()
    assert "stuk" in m.get_speedtest()["error"]
    m._run.update(running=False, started=0.0, error=None, last=None)


def test_due():
    from datetime import datetime
    t = datetime(2026, 12, 28, 6, 10, 5)
    assert m.due(t, None) == "2026-12-28 06:10" and m.due(t, "2026-12-28 06:10") is None
    assert m.due(t.replace(minute=11), None) is None


def test_measure_against_local_server(monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a): pass

        def do_GET(self):
            n = int(self.path.split("=")[1])
            self.send_response(200)
            self.send_header("Content-Length", str(n))
            self.send_header("colo", "AMS")
            self.end_headers()
            try:
                while n > 0:
                    n -= self.wfile.write(b"x" * min(n, 65536))
            except OSError:
                pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(m.speedtest, "HOST", f"127.0.0.1:{srv.server_port}")
    monkeypatch.setattr(m.speedtest, "PLAIN", True)
    r = m.speedtest.measure(seconds=1.0, warmup=0.3)
    assert r["colo"] == "AMS" and r["down"] > 100 and r["up"] > 10 and r["ping"] < 100
    srv.shutdown()


def test_blob():
    cl = TestClient(app)
    assert len(cl.get("/api/network/blob?size=10").content) == 10
    assert len(cl.get("/api/network/blob?size=999999999").content) == len(m.BLOB)
    assert cl.post("/api/network/blob", content=b"x" * 1000).json() == {"bytes": 1000}
    assert cl.post("/api/network/blob", content=b"x" * (m.MAX_UPLOAD + 1)).status_code == 413

