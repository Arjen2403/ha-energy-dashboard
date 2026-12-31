"""Warm water nu laden: eenmalige tapwaterlading tot een gekozen temperatuur.

GET  /api/dhw/boost          status (boiler nu, laadt?, ingestelde temperatuur, grenzen)
POST /api/dhw/boost          {"target_c": 55}  -> zet laadtemperatuur en start lading
POST /api/dhw/boost/stop     stopt een lopende eenmalige lading

Werkt via de Home Assistant API van de Supervisor (add-on optie
homeassistant_api: true -> env SUPERVISOR_TOKEN). Het dashboard mag zo alleen
deze drie entiteiten bedienen; alles hieronder is vastgelegd in de code.

- number.boiler_dhw_single_charge_temperature   temperatuur van de eenmalige lading
- switch.boiler_dhw_one_time_charging           eenmalige lading (EMS-ESP boiler)
- switch.thermostat_dhw_charge                  reserve: "extra warm water" van de thermostaat

Je vaste warmwaterschema (Comfort/Eco) verandert hier niet door.
Aan/uit en het maximum staan in de add-on configuratie: dhw_boost_enabled, dhw_boost_max_c.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import addon_options

router = APIRouter()

SINGLE_TEMP = "number.boiler_dhw_single_charge_temperature"
ONE_TIME = "switch.boiler_dhw_one_time_charging"
THERMO_CHARGE = "switch.thermostat_dhw_charge"
CHARGING = "binary_sensor.boiler_dhw_charging"
TANK = "sensor.boiler_dhw_current_intern_temperature"        # bovenin
TANK_LOW = "sensor.boiler_dhw_current_extern_temperature"    # onderin; zakt als er gedoucht wordt
MIN_C = 40
FALLBACK_AFTER_S = 180

_lock = threading.Lock()
_last: dict = {}


class HAError(RuntimeError):
    pass


def _token() -> Optional[str]:
    tok = os.environ.get("SUPERVISOR_TOKEN")
    if not tok:
        # s6-overlay bewaart de container-omgeving hier als env niet doorkomt
        try:
            with open("/run/s6/container_environment/SUPERVISOR_TOKEN") as fh:
                tok = fh.read().strip()
        except OSError:
            tok = None
    return tok


def _ha(method: str, path: str, body: Optional[dict] = None, timeout: int = 15):
    token = _token()
    base = os.environ.get("HA_API_BASE", "http://supervisor/core/api")
    if not token:
        raise HAError("Geen toegang tot Home Assistant (SUPERVISOR_TOKEN ontbreekt; "
                      "draait het dashboard wel als add-on met homeassistant_api: true?)")
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(base + path, data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else None
    except Exception as exc:  # noqa: BLE001
        raise HAError(f"Home Assistant gaf een fout op {path}: {exc}") from exc


def _state(entity_id: str) -> Optional[dict]:
    try:
        return _ha("GET", f"/states/{entity_id}")
    except HAError:
        return None


def _num(st: Optional[dict]) -> Optional[float]:
    try:
        return float(st["state"]) if st else None
    except (TypeError, ValueError, KeyError):
        return None


def status() -> dict:
    opts = addon_options.load()
    max_c = int(max(MIN_C, min(65, opts.get("dhw_boost_max_c") or 60)))
    out = {
        "enabled": bool(opts.get("dhw_boost_enabled")),
        "min_c": MIN_C, "max_c": max_c, "default_c": min(55, max_c),
        "tank_c": None, "tank_low_c": None, "charging": None, "boost_on": None, "target_c": None,
        "last_action": dict(_last) or None, "error": None,
    }
    if not out["enabled"]:
        return out
    try:
        tank, low, chg, one, thermo, tgt = (_state(e) for e in (TANK, TANK_LOW, CHARGING, ONE_TIME, THERMO_CHARGE, SINGLE_TEMP))
        out["tank_c"] = _num(tank)
        out["tank_low_c"] = _num(low)
        out["charging"] = None if chg is None else chg.get("state") == "on"
        out["boost_on"] = any(s is not None and s.get("state") == "on" for s in (one, thermo))
        out["target_c"] = _num(tgt)
    except HAError as exc:
        out["error"] = str(exc)
    return out


class BoostRequest(BaseModel):
    target_c: float


def _fallback_watch(started: float) -> None:
    """Start de lading na een paar minuten via de thermostaat als de boiler-switch
    niets deed (niet elke Nefit/EMS-ESP-combinatie reageert op beide)."""
    time.sleep(FALLBACK_AFTER_S)
    if _last.get("started_ts") != started:
        return
    chg = _state(CHARGING)
    if chg is not None and chg.get("state") == "on":
        _last["method"] = "boiler"
        return
    try:
        _ha("POST", "/services/switch/turn_on", {"entity_id": THERMO_CHARGE})
        _last["method"] = "thermostat (reserve)"
        _last["note"] = "Boiler-switch gaf geen lading; via de thermostaat opnieuw gestart."
    except HAError as exc:
        _last["note"] = f"Reserve via thermostaat mislukt: {exc}"


@router.get("/dhw/boost")
def get_boost():
    return status()


@router.post("/dhw/boost")
def start_boost(req: BoostRequest):
    st = status()
    if not st["enabled"]:
        raise HTTPException(403, "Warm water nu laden staat uit (add-on optie dhw_boost_enabled).")
    target = int(round(req.target_c))
    if not (st["min_c"] <= target <= st["max_c"]):
        raise HTTPException(400, f"Kies een temperatuur tussen {st['min_c']} en {st['max_c']} °C.")
    # De koudste sensor telt: bovenin blijft warm terwijl de boiler leeg raakt.
    temps = [t for t in (st["tank_c"], st["tank_low_c"]) if t is not None]
    if temps and min(temps) >= target - 1:
        raise HTTPException(409, f"De boiler is al {min(temps):.0f} °C; laden tot {target} °C heeft geen zin.")
    with _lock:
        try:
            if st["target_c"] is None or int(st["target_c"]) != target:
                _ha("POST", "/services/number/set_value", {"entity_id": SINGLE_TEMP, "value": target})
            _ha("POST", "/services/switch/turn_on", {"entity_id": ONE_TIME})
        except HAError as exc:
            raise HTTPException(502, str(exc))
        started = time.time()
        _last.clear()
        _last.update({"action": "start", "target_c": target, "started_ts": started,
                      "tank_c_at_start": st["tank_c"], "tank_low_c_at_start": st["tank_low_c"], "method": "boiler (wacht op bevestiging)"})
        threading.Thread(target=_fallback_watch, args=(started,), daemon=True).start()
    return status()


@router.post("/dhw/boost/stop")
def stop_boost():
    st = status()
    if not st["enabled"]:
        raise HTTPException(403, "Warm water nu laden staat uit (add-on optie dhw_boost_enabled).")
    errors = []
    for eid in (ONE_TIME, THERMO_CHARGE):
        try:
            _ha("POST", "/services/switch/turn_off", {"entity_id": eid})
        except HAError as exc:
            errors.append(str(exc))
    _last.update({"action": "stop", "stopped_ts": time.time()})
    if len(errors) == 2:
        raise HTTPException(502, errors[0])
    return status()
