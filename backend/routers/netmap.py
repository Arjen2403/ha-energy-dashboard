"""Netwerkkaart en snelheidsmetingen.

GET  /api/network/map         live boom: welk apparaat hangt waaraan, en hoe
GET  /api/network/speedtest   laatste internetmeting + historie (zie backend/speedtest.py)
POST /api/network/speedtest   start een internetmeting
GET  /api/network/blob        testdata voor de meting telefoon/laptop <-> huis (download)
POST /api/network/blob        idem (upload; data wordt meteen weggegooid)

De kaart komt live uit de FRITZ!Box-integratie van Home Assistant en wordt bewust
NERGENS opgeslagen: er staan ook telefoons van gezinsleden op.
"""
from __future__ import annotations

import os
import re
import threading
import time
from datetime import datetime
from typing import Optional

from cachetools import TTLCache
from fastapi import APIRouter, HTTPException, Request, Response

from .. import speedtest
from ..db import ha_db
from ..pricing import NL_TZ
from .dhw_boost import HAError, _ha, _token
from .network import DEVICES, MESH, NO_DATA, _iso, _latest, _num

router = APIRouter()

# ------------------------------------------------------------------ kaart
ROOT = "fritz.box"
# Vaste bekabeling volgens het mesh-overzicht van de FRITZ!Box (27-12-2026); de
# integratie geeft de verbindingen tussen de Powerline-adapters zelf niet door.
HUBS = {
    "meterkastrepeater": {"name": "Repeater meterkast", "parent": ROOT, "link": "lan"},
    "powerlineschuur": {"name": "Powerline schuur", "parent": "meterkastrepeater", "link": "powerline"},
    "powerlinewoonkamer": {"name": "Powerline woonkamer", "parent": "meterkastrepeater", "link": "powerline"},
    "powerlinestudeerkamer": {"name": "Powerline studeerkamer", "parent": "meterkastrepeater", "link": "powerline"},
}
# Apparaten achter een adapter die niet in het mesh zit: de router weet de weg niet.
FIXED_ROUTE = {"mediabox-2": ("powerlinewoonkamer", "lan"), "zonnepanelen": (ROOT, "lan")}
ENERGY = {
    "hw-p1meter-349852": ("P1-meter", "P1-meter"),
    "nefit-enviline": ("Warmtepomp (EMS-ESP)", "Warmtepomp (EMS-ESP)"),
    "nefit-envilineems": ("Warmtepomp (EMS-ESP)", "Warmtepomp (EMS-ESP)"),      # naam van de kabelverbinding
    "energysocketquooker": ("Stekker Quooker", "Stekker Quooker"),
    "energysocketafwasmachine": ("Stekker afwasmachine", "Stekker afwasmachine"),
    "nikocontroller": ("Niko-controller", "Niko-controller"),
    "duco": ("Duco-ventilatie", "Duco-ventilatie"),
    "zonnepanelen": ("Zonnepanelen", None),
    "tk-850-jh3e-net": ("Nefit-internetmodule", None),      # MAC van Bosch; gateway voor de app
    "homeassistant": ("Home Assistant (Pi)", None),
}
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-", re.I)

_map_cache: TTLCache = TTLCache(maxsize=1, ttl=25)
_map_lock = threading.Lock()


def _link(connection_type: str) -> str:
    return {"LAN": "lan", "WLAN": "wifi", "PLC": "powerline"}.get((connection_type or "").upper(), "unknown")


def build_map(clients: list[dict], hub_online: dict[str, Optional[bool]], signals: dict[str, Optional[float]],
              inverter_online: Optional[bool] = None) -> dict:
    """Maak van de clientlijst van de router een platte lijst knopen met een ouder.

    De omvormer (192.168.178.113) staat niet in het mesh-overzicht van de router. Zolang
    dat zo is, komt hij er los bij met de status uit de zonnepaneeldata.
    """
    online = dict(hub_online)
    for c in clients:
        key = (c.get("hostname") or "").lower()
        if key in ("meterkastrepeater", "powerlinewoonkamer"):
            online[key] = bool(c.get("is_connected"))

    nodes = [{"id": ROOT, "name": "FRITZ!Box 4060", "kind": "router", "parent": None, "link": None, "online": True}]
    for key, h in HUBS.items():
        nodes.append({"id": key, "name": h["name"], "kind": "hub", "parent": h["parent"], "link": h["link"],
                      "online": online.get(key)})
    known = {n["id"] for n in nodes}

    offline = 0
    for i, c in enumerate(clients):
        host = c.get("hostname") or "onbekend"
        key = host.lower()
        if key in HUBS:
            continue
        if not c.get("is_connected"):
            offline += 1
            continue
        parent, link, assumed = (c.get("connected_to") or "").lower(), _link(c.get("connection_type")), False
        if not parent and key in FIXED_ROUTE:
            (parent, link), assumed = FIXED_ROUTE[key], True
        if parent and parent not in known:        # nieuw wifi-punt dat we nog niet kennen
            nodes.append({"id": parent, "name": c["connected_to"], "kind": "hub", "parent": ROOT,
                          "link": "unknown", "online": True})
            known.add(parent)
        name, sig_key = ENERGY.get(key, (host, None))
        if UUID.match(name):
            name = f"Naamloos apparaat ({name[:4]})"
        nodes.append({"id": f"c{i}", "host": host, "name": name, "kind": "device", "parent": parent or None,
                      "link": link, "assumed": assumed, "energy": key in ENERGY, "online": True,
                      "signal_dbm": signals.get(sig_key) if link == "wifi" else None})
    if not any(n.get("host", "").lower() == "zonnepanelen" for n in nodes):
        nodes.append({"id": "inverter", "host": "Zonnepanelen", "name": ENERGY["zonnepanelen"][0], "kind": "device",
                      "parent": ROOT, "link": "lan", "assumed": True, "energy": True,
                      "online": inverter_online, "signal_dbm": None})
    return {"nodes": nodes, "offline": offline}


def _router_clients() -> list[dict]:
    entries = _ha("GET", "/config/config_entries/entry?domain=fritz") or []
    entries = [e for e in entries if e.get("state") == "loaded"]
    entries.sort(key=lambda e: "box" not in (e.get("title") or "").lower())     # FRITZ!Box eerst
    for e in entries:
        info = ((_ha("GET", f"/diagnostics/config_entry/{e['entry_id']}", timeout=30) or {})
                .get("data") or {}).get("device_info") or {}
        if info.get("is_router"):
            return info.get("client_devices") or []
    raise HAError("De FRITZ!Box-integratie is niet geladen in Home Assistant.")


@router.get("/network/map")
def get_map():
    with _map_lock:                                 # nooit twee routerbevragingen tegelijk
        if "map" in _map_cache:
            return _map_cache["map"]
        try:
            clients = _router_clients()
        except HAError as exc:
            raise HTTPException(502, str(exc))
        hub_online, signals = {}, {}
        with ha_db() as conn:
            for key in ("powerlineschuur", "powerlinestudeerkamer"):
                m = next(m for m in MESH if m["name"] == HUBS[key]["name"])
                up = _latest(conn, m["uptime"])
                hub_online[key] = None if up is None or up[0] == "unknown" else up[0] != "unavailable"
            for d in DEVICES:
                s = _latest(conn, d["signal"])
                signals[d["name"]] = _num(s[0]) if s else None
            pv = _latest(conn, "sensor.trannergy_actual_power")
        inverter = None if pv is None else pv[0] not in NO_DATA
        result = {**build_map(clients, hub_online, signals, inverter), "ts": time.time()}
        _map_cache["map"] = result
        return result


# ------------------------------------------------------------------ internetmeting
# Het dashboard meet zelf en zet de uitslag als sensor in HA, zodat de recorder hem bewaart.
SPEED = {"down": "sensor.internet_download", "up": "sensor.internet_upload", "ping": "sensor.internet_ping"}
SCHEDULE = ("06:10", "20:40")       # Nederlandse tijd
MIN_INTERVAL_S = 300        # een meting gebruikt de hele lijn en honderden MB's
_run = {"running": False, "started": 0.0, "error": None, "last": None}
_run_lock = threading.Lock()


def speed_history(conn, now: float, days: int = 30) -> list[dict]:
    """Metingen van de laatste `days` dagen; de drie sensoren van één meting horen bij elkaar."""
    out: list[dict] = []
    rows = []
    for key, eid in SPEED.items():
        rows += [(r["ts"], key, _num(r["state"])) for r in conn.execute(
            """
            SELECT state, last_updated_ts AS ts FROM states
            WHERE metadata_id = (SELECT metadata_id FROM states_meta WHERE entity_id = ?)
              AND last_updated_ts >= ? ORDER BY last_updated_ts
            """, (eid, now - days * 86400)) if r["state"] not in NO_DATA]
    for ts, key, val in sorted(rows):
        if not out or ts - out[-1]["_t"] > 30:
            out.append({"_t": ts, "ts": _iso(ts), "down": None, "up": None, "ping": None})
        out[-1][key] = val
    # na een herstart herhaalt HA soms alleen de oude waarde: zonder download geen meting
    return [{k: v for k, v in r.items() if k != "_t"} for r in out if r["down"]]


def _publish(res: dict, ts: float) -> None:
    server = "Amsterdam" if res["colo"] == "AMS" else (res["colo"] or "onbekend")
    names = {"down": ("Internet download", "Mbit/s", "data_rate"), "up": ("Internet upload", "Mbit/s", "data_rate"),
             "ping": ("Internet reactietijd", "ms", "duration")}
    _run["last"] = {"ts": _iso(ts), "down": res["down"], "up": res["up"], "ping": res["ping"], "server": server}
    for key, eid in SPEED.items():
        name, unit, cls = names[key]
        _ha("POST", f"/states/{eid}", {"state": str(res[key]), "attributes": {
            "friendly_name": name, "unit_of_measurement": unit, "device_class": cls,
            "state_class": "measurement", "server_name": server}, "force_update": True})


def _measure() -> None:
    try:
        res = speedtest.measure()
        _run["error"] = None
        _publish(res, time.time())
    except speedtest.SpeedError as exc:
        _run["error"] = f"Meting mislukt: {exc}"
    except HAError as exc:
        _run["error"] = f"Gemeten, maar niet opgeslagen: {exc}"
    finally:
        _run["running"] = False


def _begin() -> Optional[str]:
    """Start een meting; geeft een reden terug als dat nu niet kan."""
    with _run_lock:
        if _run["running"]:
            return "Er loopt al een meting."
        wait = _run["started"] + MIN_INTERVAL_S - time.time()
        if wait > 0:
            return f"Wacht nog {round(wait / 60 + 0.5)} min tot de volgende meting."
        _run.update(running=True, started=time.time(), error=None)
    threading.Thread(target=_measure, daemon=True).start()
    return None


def due(now: datetime, fired: Optional[str]) -> Optional[str]:
    """Sleutel van het meetmoment dat nu aan de beurt is, of None."""
    key = now.strftime("%Y-%m-%d %H:%M")
    return key if key[-5:] in SCHEDULE and key != fired else None


def _schedule_loop() -> None:
    fired = None
    while True:
        key = due(datetime.now(NL_TZ), fired)
        if key:
            fired = key
            _begin()
        time.sleep(20)


def start_schedule() -> None:
    if _token():                         # alleen in de add-on, niet bij ontwikkelen of testen
        threading.Thread(target=_schedule_loop, daemon=True).start()


@router.get("/network/speedtest")
def get_speedtest():
    now = time.time()
    with ha_db() as conn:
        history = speed_history(conn, now)
    last = _run["last"] or (history[-1] if history else None)
    return {"running": _run["running"], "error": _run["error"],
            "wait_s": max(0, round(_run["started"] + MIN_INTERVAL_S - now)),
            "last": last, "history": history,
            "not_recorded": bool(_run["last"]) and not _run["running"] and not history
            and now - _run["started"] > 90}


@router.post("/network/speedtest", status_code=202)
def start_speedtest():
    reason = _begin()
    if reason:
        raise HTTPException(429, reason)
    return {"running": True}


# ------------------------------------------------------------------ meting binnenshuis
BLOB = os.urandom(8 * 1024 * 1024)      # niet samen te persen, één keer in het geheugen
MAX_UPLOAD = 16 * 1024 * 1024


@router.get("/network/blob")
def get_blob(size: int = len(BLOB)):
    return Response(BLOB[:max(1, min(size, len(BLOB)))], media_type="application/octet-stream",
                    headers={"Cache-Control": "no-store"})


@router.post("/network/blob")
async def post_blob(request: Request):
    n = 0
    async for chunk in request.stream():
        n += len(chunk)
        if n > MAX_UPLOAD:
            raise HTTPException(413, "Te groot")
    return {"bytes": n}
