"""GET /api/export/status: resultaat van de laatste Drive-export (zonder geheimen)."""
from __future__ import annotations

import json
import os
from pathlib import Path

from fastapi import APIRouter

from .. import addon_options

router = APIRouter()
EXPORT_DIR = Path(os.environ.get("EXPORT_DIR", "/data/export"))

HINTS = {
    "ok": "Upload gelukt.",
    "skipped": "Upload staat uit: zet drive_export_enabled aan.",
    "no_token": "Er staat geen rclone_token in de add-on configuratie.",
    "bad_token": "De rclone_token is onvolledig of iets anders dan de token.",
    "error": "rclone gaf een fout; zie detail.",
}


def _token_ok(tok: str) -> bool:
    from ..export_daily import normalize_token
    try:
        normalize_token(tok)
        return True
    except Exception:  # noqa: BLE001
        return False


@router.get("/export/status")
def export_status():
    opts = addon_options.load()
    tok = (opts.get("rclone_token") or "").strip()
    out = {
        "drive_export_enabled": bool(opts.get("drive_export_enabled")),
        "drive_folder": opts.get("drive_folder") or "HA-Energy-Export",
        "token_present": bool(tok),
        "token_length": len(tok),
        "token_looks_complete": _token_ok(tok),
        "last_run": None,
    }
    f = EXPORT_DIR / "status.json"
    if f.exists():
        try:
            last = json.loads(f.read_text())
            last["hint"] = HINTS.get(last.get("upload"), "")
            out["last_run"] = last
        except ValueError:
            pass
    if out["last_run"] is None:
        out["note"] = "Nog geen export gedraaid; de eerste loopt ~90 s na het starten van de add-on."
    return out
