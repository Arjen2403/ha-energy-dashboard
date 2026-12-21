"""Add-on instellingen uit /data/options.json (Home Assistant add-on configuratie).

Buiten de add-on (dev op de PC) bestaat dat bestand niet; dan gelden de defaults.
Pad overschrijfbaar met env ADDON_OPTIONS (gebruikt in tests).
"""
from __future__ import annotations

import json
import os
from pathlib import Path

DEFAULTS = {
    # Drive-export (backend/export_daily.py)
    "drive_export_enabled": False,
    "rclone_token": "",
    "drive_folder": "HA-Energy-Export",
    "export_interval_hours": 6,
    # Zonnevoorspelling (Forecast.Solar) voor de wasmachineplanner
    "pv_latitude": 53.276,
    "pv_longitude": 6.693,
    "pv_declination": 35,      # dakhelling in graden (0 = plat, 90 = verticaal)
    "pv_azimuth": 0,           # Forecast.Solar: 0 = zuid, -90 = oost, 90 = west
    "pv_kwp": 0.0,             # 0 = nog niet ingesteld -> planner uit
    # Warm water nu laden
    "dhw_boost_enabled": False,
    "dhw_boost_max_c": 60,
}


def load() -> dict:
    path = Path(os.environ.get("ADDON_OPTIONS", "/data/options.json"))
    try:
        opts = json.loads(path.read_text())
    except (OSError, ValueError):
        opts = {}
    return {**DEFAULTS, **{k: v for k, v in opts.items() if v is not None}}
