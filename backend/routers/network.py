"""/api/network — FRITZ!Box-router, mesh en bereikbaarheid van de energie-apparaten.

GET /api/network?range=24h|7d|30d

Leest alleen uit de HA-database (alles wat hier staat moet in de recorder-lijst
staan). Ontbrekende entiteiten geven None, zodat de pagina ook werkt als een
sensor in HA (nog) niet is ingeschakeld. Het externe IP-adres wordt bewust niet
gelezen of getoond.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal, Optional

from cachetools import TTLCache
from fastapi import APIRouter, Query

from ..db import ha_db
from ..pricing import NL_TZ

router = APIRouter()
_cache: TTLCache = TTLCache(maxsize=4, ttl=60)
_stale: dict = {}

BOX = "hal_fritz_box_4060"
CONNECTION = f"binary_sensor.{BOX}_connection"
DOWN = f"sensor.{BOX}_download_throughput"      # kB/s
UP = f"sensor.{BOX}_upload_throughput"          # kB/s
GB_DOWN = f"sensor.{BOX}_gb_received"
GB_UP = f"sensor.{BOX}_gb_sent"
CPU = f"sensor.{BOX}_cpu_temperature"

RANGES = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
NO_DATA = (None, "", "unknown", "unavailable")

# data = sensor waaraan je ziet of het apparaat nog meet; signal = FRITZ!Box.
# tracker = kopie van de device_tracker (home/not_home) uit packages/netwerk.yaml in HA;
# via = wifi-punt waarmee het apparaat verbonden is.
DEVICES = [
    {"name": "P1-meter", "data": "sensor.p1_meter_power",
     "tracker": "sensor.netwerk_p1_meter", "signal": "sensor.hw_p1meter_349852_signal_strength"},
    {"name": "Warmtepomp (EMS-ESP)", "data": "sensor.boiler_outside_temperature",
     "tracker": "sensor.netwerk_warmtepomp", "signal": "sensor.nefit_enviline_signal_strength",
     "via": "sensor.netwerk_warmtepomp_via"},
    {"name": "Zonnepanelen (omvormer)", "data": "sensor.trannergy_actual_power", "tracker": None, "signal": None},
    {"name": "Stekker Quooker", "data": "sensor.socket_quooker_power",
     "tracker": "sensor.netwerk_stekker_quooker", "signal": "sensor.energysocketquooker_signal_strength"},
    {"name": "Stekker afwasmachine", "data": "sensor.socket_afwasmachine_power",
     "tracker": "sensor.netwerk_stekker_afwasmachine",
     "signal": "sensor.energysocketafwasmachine_signal_strength"},
    {"name": "Niko-controller", "data": "sensor.driefasige_elektriciteitsmeting_electrical_power",
     "tracker": "sensor.netwerk_niko_controller", "signal": None},
    {"name": "Duco-ventilatie", "data": "sensor.duco_box_stand",
     "tracker": "sensor.netwerk_duco", "signal": None},
]

MESH = [
    {"name": "FRITZ!Box 4060 (hal)", "cpu": CPU, "uptime": f"sensor.{BOX}_uptime",
     "update": f"update.{BOX}_fritz_os", "tracker": None},
    {"name": "Powerline studeerkamer", "cpu": "sensor.studeerkamer_powerline_studeerkamer_cpu_temperature",
     "uptime": "sensor.studeerkamer_powerline_studeerkamer_uptime",
     "update": "update.studeerkamer_powerline_studeerkamer_fritz_os", "tracker": None},
    {"name": "Powerline schuur", "cpu": "sensor.schuur_powerline_schuur_cpu_temperature",
     "uptime": "sensor.schuur_powerline_schuur_uptime",
     "update": "update.schuur_powerline_schuur_fritz_os", "tracker": None},
    {"name": "Powerline woonkamer", "cpu": None, "uptime": None, "update": None,
     "tracker": "sensor.netwerk_powerline_woonkamer"},
    {"name": "Repeater meterkast", "cpu": None, "uptime": None, "update": None,
     "tracker": "sensor.netwerk_repeater_meterkast"},
]


# ------------------------------------------------------------------ helpers

def _num(s) -> Optional[float]:
    try:
        return None if s in NO_DATA else float(s)
    except (TypeError, ValueError):
        return None


def _iso(ts: Optional[float]) -> Optional[str]:
    return None if ts is None else datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _latest(conn, entity_id: Optional[str]) -> Optional[tuple[str, float]]:
    """Laatste (state, sinds-tijdstip) van een entiteit; None = niet in de database."""
    if not entity_id:
        return None
    row = conn.execute(
        """
        SELECT s.state, COALESCE(s.last_changed_ts, s.last_updated_ts) AS ts FROM states s
        WHERE s.metadata_id = (SELECT metadata_id FROM states_meta WHERE entity_id = ?)
        ORDER BY s.last_updated_ts DESC LIMIT 1
        """, (entity_id,)).fetchone()
    return (row["state"], row["ts"]) if row else None


def segments(rows: list[tuple[str, float]], start: float, end: float) -> list[dict]:
    """Zet state-wijzigingen om naar aaneengesloten blokken binnen [start, end].

    rows is oplopend op tijd en mag één rij van vóór `start` bevatten.
    """
    out: list[dict] = []
    for i, (state, ts) in enumerate(rows):
        a = max(ts, start)
        b = min(rows[i + 1][1] if i + 1 < len(rows) else end, end)
        if b <= a:
            continue
        kind = state if state in ("on", "off") else "unknown"
        if out and out[-1]["state"] == kind:
            out[-1]["end"] = b
        else:
            out.append({"state": kind, "start": a, "end": b})
    return out


def availability(segs: list[dict]) -> Optional[float]:
    """% online over de gemeten tijd. Tijd zonder data (HA uit) telt niet mee."""
    on = sum(s["end"] - s["start"] for s in segs if s["state"] == "on")
    off = sum(s["end"] - s["start"] for s in segs if s["state"] == "off")
    return None if on + off == 0 else round(100 * on / (on + off), 3)


def device_status(data: Optional[str], tracker: Optional[str]) -> str:
    """ok | no_data (wel op netwerk) | offline (niet op netwerk) | silent (oorzaak onbekend)."""
    if data not in NO_DATA:
        return "ok"
    if tracker == "home":
        return "no_data"
    if tracker == "not_home":
        return "offline"
    return "silent"


def _connection(conn, start: float, end: float) -> dict:
    meta = conn.execute("SELECT metadata_id FROM states_meta WHERE entity_id = ?", (CONNECTION,)).fetchone()
    if not meta:
        return {"online": None, "availability_pct": None, "outages": [], "measured_since": None}
    mid = meta["metadata_id"]
    before = conn.execute(
        "SELECT state, last_updated_ts AS ts FROM states WHERE metadata_id = ? AND last_updated_ts < ? "
        "ORDER BY last_updated_ts DESC LIMIT 1", (mid, start)).fetchall()
    inside = conn.execute(
        "SELECT state, last_updated_ts AS ts FROM states WHERE metadata_id = ? "
        "AND last_updated_ts >= ? AND last_updated_ts < ? ORDER BY last_updated_ts", (mid, start, end)).fetchall()
    rows = [(r["state"], r["ts"]) for r in [*before, *inside]]
    segs = segments(rows, start, end)
    last = rows[-1][0] if rows else None
    return {
        "online": {"on": True, "off": False}.get(last),
        "availability_pct": availability(segs),
        "measured_since": _iso(segs[0]["start"]) if segs else None,
        "outages": [{"start": _iso(s["start"]), "minutes": round((s["end"] - s["start"]) / 60, 1),
                     "ongoing": s["end"] >= end}
                    for s in reversed(segs) if s["state"] == "off"],
    }


def _speed(conn, start: float, end: float, raw: bool) -> list[dict]:
    """Snelheid in Mbit/s: 5-min gemiddelden (24h) of uurgemiddelden met piek (langer)."""
    out: dict[int, dict] = {}
    step = 300 if raw else 3600
    for key, eid in (("down", DOWN), ("up", UP)):
        if raw:
            rows = conn.execute(
                """
                SELECT CAST(last_updated_ts / 300 AS INTEGER) * 300 AS b,
                       AVG(CAST(state AS REAL)) AS mean, MAX(CAST(state AS REAL)) AS max
                FROM states
                WHERE metadata_id = (SELECT metadata_id FROM states_meta WHERE entity_id = ?)
                  AND last_updated_ts >= ? AND last_updated_ts < ? AND state GLOB '[0-9]*'
                GROUP BY b
                """, (eid, start, end)).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT CAST(start_ts AS INTEGER) AS b, mean, max FROM statistics
                WHERE metadata_id = (SELECT id FROM statistics_meta WHERE statistic_id = ?)
                  AND start_ts >= ? AND start_ts < ?
                """, (eid, start, end)).fetchall()
        for r in rows:
            d = out.setdefault(int(r["b"]), {})
            d[key] = None if r["mean"] is None else round(r["mean"] * 8 / 1000, 2)
            d[key + "_max"] = None if r["max"] is None else round(r["max"] * 8 / 1000, 2)
    res, prev = [], None
    for b in sorted(out):
        if prev is not None and b - prev > 3 * step:       # gat: lijn onderbreken
            res.append({"ts": _iso(prev + step), "down": None, "up": None, "down_max": None, "up_max": None})
        res.append({"ts": _iso(b), **{k: out[b].get(k) for k in ("down", "up", "down_max", "up_max")}})
        prev = b
    return res


def _usage(conn, start: float, end: float, hourly: bool) -> list[dict]:
    """GB per uur (24h) of per NL-dag, uit de long-term statistics (reset-bestendig)."""
    out: dict[datetime, dict] = {}
    for key, eid in (("down", GB_DOWN), ("up", GB_UP)):
        rows = conn.execute(
            """
            SELECT start_ts, sum FROM statistics
            WHERE metadata_id = (SELECT id FROM statistics_meta WHERE statistic_id = ?)
              AND start_ts >= ? AND start_ts < ? AND sum IS NOT NULL ORDER BY start_ts
            """, (eid, start - 3600, end)).fetchall()
        for a, b in zip(rows, rows[1:]):
            t = datetime.fromtimestamp(b["start_ts"], NL_TZ).replace(minute=0, second=0, microsecond=0)
            slot = out.setdefault(t if hourly else t.replace(hour=0), {"down": 0.0, "up": 0.0})
            slot[key] += max(0.0, b["sum"] - a["sum"])
    fmt = "%d-%m %H:00" if hourly else "%d-%m"
    return [{"label": t.strftime(fmt), "down": round(v["down"], 3), "up": round(v["up"], 3)}
            for t, v in sorted(out.items())]


def build(conn, range_: str, now: float) -> dict:
    start = now - RANGES[range_]
    day = range_ == "24h"

    devices = []
    for d in DEVICES:
        data, trk, sig = (_latest(conn, d[k]) for k in ("data", "tracker", "signal"))
        via = _latest(conn, d.get("via"))
        status = device_status(data[0] if data else None, trk[0] if trk else None)
        devices.append({
            "name": d["name"], "status": status,
            "since": _iso(data[1]) if data and status != "ok" else None,
            "network": {"home": True, "not_home": False}.get(trk[0]) if trk else None,
            "tracked": d["tracker"] is not None,
            "signal_dbm": _num(sig[0]) if sig else None,
            "wifi": d["signal"] is not None,
            "via": via[0] if via and via[0] not in (*NO_DATA, "niet verbonden") else None,
            "via_since": _iso(via[1]) if via else None,
        })

    mesh = []
    for m in MESH:
        cpu, upt, upd, trk = (_latest(conn, m[k]) for k in ("cpu", "uptime", "update", "tracker"))
        ref = upt or trk
        if ref is None or ref[0] in ("unknown", ""):
            online = None
        elif upt:
            online = upt[0] != "unavailable"
        else:
            online = {"home": True, "not_home": False}.get(trk[0])
        mesh.append({
            "name": m["name"], "online": online, "cpu_c": _num(cpu[0]) if cpu else None,
            "boot": upt[0] if upt and upt[0] not in NO_DATA else None,
            "update_available": {"on": True, "off": False}.get(upd[0]) if upd else None,
        })

    connected_since = _latest(conn, f"sensor.{BOX}_connection_uptime")
    down, up = _latest(conn, DOWN), _latest(conn, UP)
    conn_info = _connection(conn, start, now)
    return {
        "range": range_,
        "has_data": down is not None or conn_info["online"] is not None or conn_info["measured_since"] is not None,
        "connection": {**conn_info,
                       "since": connected_since[0] if connected_since and connected_since[0] not in NO_DATA else None},
        "now": {
            "down_mbit": None if not down or _num(down[0]) is None else round(_num(down[0]) * 8 / 1000, 2),
            "up_mbit": None if not up or _num(up[0]) is None else round(_num(up[0]) * 8 / 1000, 2),
        },
        "speed": _speed(conn, start, now, raw=day),
        "usage": _usage(conn, start, now, hourly=day),
        "devices": devices,
        "mesh": mesh,
    }


# ------------------------------------------------------------------ endpoint

@router.get("/network")
def get_network(range_: Literal["24h", "7d", "30d"] = Query("24h", alias="range")):
    cached = _cache.get(range_)
    if cached is not None:
        return cached
    try:
        with ha_db() as conn:
            result = build(conn, range_, datetime.now(timezone.utc).timestamp())
        _cache[range_] = _stale[range_] = result
        return result
    except Exception:
        if range_ in _stale:
            return _stale[range_]
        raise
