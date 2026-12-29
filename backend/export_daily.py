"""Dagelijkse export van een compacte energiesamenvatting naar Google Drive.

Draait als achtergrondproces in de add-on (zie dashboard/run.sh):

    python3 -m backend.export_daily --loop

Elke `export_interval_hours` (standaard 6 uur), en altijd om 08:30 NL-tijd zodat
de volledige nacht 's ochtends beschikbaar is:
  1. haalt de laatste 35 dagen op via de eigen API (http://127.0.0.1:8000),
  2. maakt per NL-kalenderdag één compact record (warm water, verwarming,
     uurprofielen, kosten),
  3. schrijft /data/export/latest_summary.json, /data/export/days/<datum>.json
     en /data/export/README.md, plus phases_5min.json met het vermogen per fase
     (L1/L2/L3) per 5 minuten,
  4. kopieert /data/export met rclone naar Google Drive (map HA-Energy-Export
     in de root van "Mijn Drive").

Instellingen komen uit /data/options.json (add-on configuratie):
  drive_export_enabled    bool   export aan/uit
  rclone_token            str    JSON-token uit `rclone authorize "drive" ...`
  drive_folder            str    mapnaam in de Drive-root (standaard HA-Energy-Export)
  export_interval_hours   int    interval in uren (standaard 6)

De rclone-remote gebruikt scope `drive.file`: rclone ziet en schrijft alleen de
bestanden die het zelf heeft aangemaakt, niet de rest van je Drive.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

NL_TZ = ZoneInfo("Europe/Amsterdam")
API_BASE = os.environ.get("EXPORT_API_BASE", "http://127.0.0.1:8000")
OPTIONS_PATH = Path(os.environ.get("ADDON_OPTIONS", "/data/options.json"))
EXPORT_DIR = Path(os.environ.get("EXPORT_DIR", "/data/export"))
RCLONE_CONF = Path(os.environ.get("RCLONE_CONF", "/data/rclone.conf"))
DAYS_BACK = 35
KEEP_LOCAL_DAYS = 400
SCHEMA_VERSION = 1
PHASE_DAYS = 3                 # dagen in phases_5min.json (vandaag + 2 ervoor)
MORNING_EXPORT = (8, 30)       # extra vaste export, NL-tijd


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def log(msg: str) -> None:
    stamp = datetime.now(NL_TZ).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[export {stamp}] {msg}", flush=True)


def _r(x, nd=2):
    return None if x is None else round(float(x), nd)


def _nl(ts) -> datetime:
    """ISO-string of unix-timestamp -> NL-lokale datetime."""
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(ts, NL_TZ)
    return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(NL_TZ)


def _get(path: str, timeout: int = 120):
    with urllib.request.urlopen(API_BASE + path, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def load_options() -> dict:
    defaults = {
        "drive_export_enabled": False,
        "rclone_token": "",
        "drive_folder": "HA-Energy-Export",
        "export_interval_hours": 6,
    }
    try:
        opts = json.loads(OPTIONS_PATH.read_text())
    except (OSError, ValueError):
        opts = {}
    return {**defaults, **{k: v for k, v in opts.items() if v is not None}}


# ---------------------------------------------------------------------------
# Transformatie (pure functie, getest in tests/test_export_daily.py)
# ---------------------------------------------------------------------------

def build_days(status: dict, heatpump: dict, flows: dict, costs: dict) -> list[dict]:
    """Combineer de API-antwoorden tot één compact record per NL-kalenderdag."""
    days: dict[str, dict] = {}

    def day(key: str) -> dict:
        if key not in days:
            days[key] = {
                "date": key,
                "outside_temp_avg_c": None,
                "dhw": {
                    "charges": [],             # [starttijd NL, minuten]
                    "on_min": None,
                    "cycles": None,
                    "tank_min_c": None,
                    "tank_max_c": None,
                    "tank_hourly_c": [None] * 24,
                    "electricity_kwh": None,
                    "heat_kwh": None,
                    "cop": None,
                },
                "heating": {
                    "on_min": None,
                    "cycles": None,
                    "electricity_kwh": None,
                    "heat_kwh": None,
                    "cop": None,
                },
                "hourly_kwh": {
                    "import": [0.0] * 24,
                    "export": [0.0] * 24,
                    "pv": [0.0] * 24,
                    "heatpump": [0.0] * 24,
                },
                "hourly_spot_eur_per_kwh": [None] * 24,
                "costs": None,
            }
        return days[key]

    # --- warm water: laadbeurten ---
    for seg in (status.get("segments") or {}).get("dhw", []):
        start = _nl(seg["start"])
        end = _nl(seg["end"])
        day(start.date().isoformat())["dhw"]["charges"].append(
            [start.strftime("%H:%M"), round((end - start).total_seconds() / 60)]
        )

    # --- on-minuten / cycli per dag ---
    for row in status.get("daily", []):
        d = day(row["date"])
        d["dhw"]["on_min"] = _r(row.get("dhw_on_min"), 0)
        d["dhw"]["cycles"] = row.get("dhw_cycles")
        d["heating"]["on_min"] = _r(row.get("heating_on_min"), 0)
        d["heating"]["cycles"] = row.get("heating_cycles")

    # --- boilertemperatuur (uurwaarden) ---
    for p in status.get("dhw_temp", []):
        if p.get("value") is None:
            continue
        t = _nl(p["ts"])
        dhw = day(t.date().isoformat())["dhw"]
        v = float(p["value"])
        dhw["tank_hourly_c"][t.hour] = round(v, 1)
        dhw["tank_min_c"] = v if dhw["tank_min_c"] is None else min(dhw["tank_min_c"], v)
        dhw["tank_max_c"] = v if dhw["tank_max_c"] is None else max(dhw["tank_max_c"], v)

    # --- buitentemperatuur (daggemiddelde) ---
    temps: dict[str, list[float]] = {}
    for p in status.get("outside_temp", []):
        if p.get("value") is not None:
            temps.setdefault(_nl(p["ts"]).date().isoformat(), []).append(float(p["value"]))
    for key, vals in temps.items():
        day(key)["outside_temp_avg_c"] = round(sum(vals) / len(vals), 1)

    # --- warmtepomp kWh per dag ---
    for row in heatpump.get("days", []):
        d = day(row["date"])
        e_dhw, h_dhw = row.get("consumption_dhw_kwh"), row.get("supplied_dhw_kwh")
        e_ht, h_ht = row.get("consumption_heating_kwh"), row.get("supplied_heating_kwh")
        d["dhw"]["electricity_kwh"], d["dhw"]["heat_kwh"] = e_dhw, h_dhw
        d["dhw"]["cop"] = _r(row.get("cop_dhw"))
        d["heating"]["electricity_kwh"], d["heating"]["heat_kwh"] = e_ht, h_ht
        d["heating"]["cop"] = _r(row.get("cop_heating"))

    # --- uurprofielen ---
    for row in flows.get("rows", []):
        t = _nl(row["hour"])
        d = day(t.date().isoformat())
        h = t.hour
        for src, dst in (("import_kwh", "import"), ("export_kwh", "export"),
                         ("pv_kwh", "pv"), ("heatpump_kwh", "heatpump")):
            d["hourly_kwh"][dst][h] = round(d["hourly_kwh"][dst][h] + (row.get(src) or 0.0), 3)
        if row.get("spot_price") is not None:
            d["hourly_spot_eur_per_kwh"][h] = round(row["spot_price"], 5)

    # --- kosten ---
    for row in costs.get("days", []):
        day(row["date"])["costs"] = {
            k: row.get(k) for k in (
                "contract", "import_kwh", "export_kwh", "variable_import_eur",
                "variable_export_eur", "fixed_eur", "net_eur",
            )
        }

    for d in days.values():
        for key in ("tank_min_c", "tank_max_c"):
            d["dhw"][key] = _r(d["dhw"][key], 1)
        d["totals_kwh"] = {k: round(sum(v), 2) for k, v in d["hourly_kwh"].items()}

    return [days[k] for k in sorted(days)]


# ---------------------------------------------------------------------------
# Vermogen per fase, per 5 minuten
# ---------------------------------------------------------------------------

def build_phases(rows, today_nl: date, n_days: int = PHASE_DAYS) -> dict:
    """Zet rijen (fase, start_ts, mean, min) om naar 288 vakken per NL-dag.

    Vak i begint om i*5 minuten na middernacht NL-tijd. Geen meting = None.
    """
    keys = [(today_nl - timedelta(days=i)).isoformat() for i in range(n_days - 1, -1, -1)]
    out = {k: {f"{p}_{f}_w": [None] * 288 for p in ("L1", "L2", "L3") for f in ("mean", "min")}
           for k in keys}
    for phase, ts, mean, low in rows:
        t = _nl(ts)
        rec = out.get(t.date().isoformat())
        if rec is None:
            continue
        slot = t.hour * 12 + t.minute // 5
        rec[f"{phase}_mean_w"][slot] = None if mean is None else round(mean)
        rec[f"{phase}_min_w"][slot] = None if low is None else round(low)
    return out


def read_phase_rows(conn, from_ts: float) -> list[tuple]:
    """Lees de 5-minutenstatistieken van de drie P1-fasevermogens."""
    rows: list[tuple] = []
    for n in (1, 2, 3):
        rows += [
            (f"L{n}", r[0], r[1], r[2])
            for r in conn.execute(
                """
                SELECT s.start_ts, s.mean, s.min
                FROM statistics_short_term s
                JOIN statistics_meta sm ON sm.id = s.metadata_id
                WHERE sm.statistic_id = ? AND s.start_ts >= ?
                ORDER BY s.start_ts
                """,
                (f"sensor.p1_meter_power_phase_{n}", from_ts),
            )
        ]
    return rows


def export_phases(today_nl: date, generated: str) -> None:
    from .db import ha_db

    first = today_nl - timedelta(days=PHASE_DAYS - 1)
    from_ts = datetime(first.year, first.month, first.day, tzinfo=NL_TZ).timestamp()
    with ha_db() as conn:
        rows = read_phase_rows(conn, from_ts)
    _write_json(EXPORT_DIR / "phases_5min.json", {
        "generated_at": generated,
        "timezone": "Europe/Amsterdam",
        "slot_minutes": 5,
        "days": build_phases(rows, today_nl),
    })


README = """# HA-Energy-Export

Automatisch geschreven door de HA Energy Dashboard add-on (Raspberry Pi), elke paar uur.
Bedoeld om de energiedata te kunnen analyseren zonder toegang tot het lokale netwerk.

Bestanden
- latest_summary.json   laatste {days} dagen, één record per NL-kalenderdag
- days/JJJJ-MM-DD.json   één dag (de laatste 3 dagen worden steeds herschreven)
- phases_5min.json       vermogen per fase per 5 minuten, laatste {phase_days} dagen
- status.json            tijdstip en resultaat van de laatste export

Velden per dag
- outside_temp_avg_c                 gemiddelde buitentemperatuur
- dhw.charges                        warmwater-laadbeurten [starttijd NL, minuten]
- dhw.on_min / cycles                 minuten aan / aantal laadbeurten
- dhw.tank_min_c / tank_max_c         boilertemperatuur (sensor) min/max
- dhw.tank_hourly_c[24]               boilertemperatuur per uur
- dhw.electricity_kwh / heat_kwh/cop  warm water: stroom, geleverde warmte, COP (hele kWh)
- heating.*                           idem voor ruimteverwarming
- hourly_kwh.import/export/pv/heatpump[24]   per uur (NL-tijd)
- hourly_spot_eur_per_kwh[24]         EPEX-spotprijs excl. btw
- costs                               dagkosten volgens het dashboard (contract: vandebron/essent)
- totals_kwh                          dagtotalen van hourly_kwh

phases_5min.json: days.<datum>.L1/L2/L3_mean_w en _min_w, elk 288 vakken van 5 minuten.
Vak 0 = 00:00 NL-tijd, vak 12 = 01:00. Netto vermogen in W (negatief = teruglevering),
null = geen meting.

Let op: de energietellers van de warmtepomp tellen hele kWh; COP per dag is een benadering.
"""


# ---------------------------------------------------------------------------
# Export + upload
# ---------------------------------------------------------------------------

def export_once(opts: dict) -> dict:
    today_nl = datetime.now(NL_TZ).date()
    frm = (today_nl - timedelta(days=DAYS_BACK)).isoformat()
    to = (today_nl + timedelta(days=1)).isoformat()
    q = f"range=custom&from={frm}&to={to}"

    status = _get(f"/api/heatpump/status?{q}")
    heatpump = _get(f"/api/heatpump?{q}")
    flows = _get(f"/api/flows?{q}")
    costs = _get(f"/api/costs?{q}")

    records = build_days(status, heatpump, flows, costs)
    generated = datetime.now(NL_TZ).isoformat(timespec="seconds")

    (EXPORT_DIR / "days").mkdir(parents=True, exist_ok=True)
    summary = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated,
        "timezone": "Europe/Amsterdam",
        "days": records,
    }
    _write_json(EXPORT_DIR / "latest_summary.json", summary)
    for rec in records[-3:]:
        _write_json(EXPORT_DIR / "days" / f"{rec['date']}.json",
                    {"schema_version": SCHEMA_VERSION, "generated_at": generated, **rec})
    (EXPORT_DIR / "README.md").write_text(README.format(days=DAYS_BACK, phase_days=PHASE_DAYS))
    _prune_local(today_nl)
    try:
        export_phases(today_nl, generated)
    except Exception as exc:  # noqa: BLE001 - de rest van de export gaat door
        log(f"Fase-export mislukt: {exc!r}")

    result = {"generated_at": generated, "days": len(records), "upload": "skipped", "detail": ""}
    if opts.get("drive_export_enabled"):
        LAST_DETAIL["msg"] = ""
        result["upload"] = upload(opts)
        result["detail"] = LAST_DETAIL["msg"]
    else:
        result["detail"] = "drive_export_enabled staat uit"
    _write_json(EXPORT_DIR / "status.json", result)
    if opts.get("drive_export_enabled") and result["upload"] == "ok":
        upload(opts, only_status=True)
    return result


def _write_json(path: Path, obj) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
    tmp.replace(path)


def _prune_local(today_nl: date) -> None:
    cutoff = (today_nl - timedelta(days=KEEP_LOCAL_DAYS)).isoformat()
    for f in (EXPORT_DIR / "days").glob("*.json"):
        if f.stem < cutoff:
            f.unlink(missing_ok=True)


def _decode_rclone_blob(raw: str):
    """Nieuwere rclone-versies geven bij 'authorize' een base64-blob terug:
    {"client_id":"","client_secret":"","token":"{\"access_token\":...}"}.
    Zoek het langste base64-stuk, decodeer het en geef de token-dict terug."""
    import base64
    import re
    runs = sorted(re.findall(r"[A-Za-z0-9+/_=-]{40,}", "".join(raw.split())), key=len, reverse=True)
    for run in runs[:3]:
        txt = run.rstrip("=")
        txt += "=" * (-len(txt) % 4)
        for dec in (base64.urlsafe_b64decode, base64.b64decode):
            try:
                data = json.loads(dec(txt.replace("+", "-").replace("/", "_")
                                      if dec is base64.urlsafe_b64decode else txt))
            except Exception:  # noqa: BLE001
                continue
            if isinstance(data, dict):
                tok = data.get("token", data)
                if isinstance(tok, str):
                    tok = json.loads(tok)
                if isinstance(tok, dict):
                    return tok
    return None


def normalize_token(raw: str) -> str:
    """Maak een geplakte rclone-token robuust.

    Accepteert:
    - de klassieke regel {"access_token":...}, ook met regelovergangen of met
      de regels '--->' / '<---End paste' eromheen;
    - de base64-regel die nieuwere rclone-versies tonen (ook als de hele
      uitvoer van 'rclone authorize' geplakt is).
    """
    raw = raw or ""
    data = None
    a, b = raw.find("{"), raw.rfind("}")
    if a != -1 and b > a:
        try:
            data = json.loads("".join(raw[a:b + 1].split()))
        except ValueError:
            data = None
    if data is None:
        data = _decode_rclone_blob(raw)
    if not isinstance(data, dict):
        raise ValueError("geen token gevonden")
    if isinstance(data.get("token"), str):
        data = json.loads(data["token"])
    if "refresh_token" not in data:
        raise ValueError("refresh_token ontbreekt")
    return json.dumps(data, separators=(",", ":"))


def token_hint(raw: str) -> str:
    """Beschrijf zonder geheime inhoud wat er mis is met de token."""
    raw = raw or ""
    return (f"lengte {len(raw)} tekens, begint met '{{': {'{' in raw[:5]}, "
            f"eindigt met '}}': {raw.rstrip().endswith('}')}, "
            f"bevat 'refresh_token': {'refresh_token' in raw}")


def write_rclone_conf(token: str) -> None:
    """Schrijf /data/rclone.conf vanuit het token in de add-on opties.

    Alleen herschrijven als het token in de opties veranderd is, zodat de door
    rclone ververste access-token in het bestand bewaard blijft.
    """
    token = normalize_token(token)
    marker = RCLONE_CONF.with_suffix(".src")
    if RCLONE_CONF.exists() and marker.exists() and marker.read_text() == token:
        return
    RCLONE_CONF.write_text(
        "[gdrive]\ntype = drive\nscope = drive.file\n" f"token = {token}\n"
    )
    marker.write_text(token)
    os.chmod(RCLONE_CONF, 0o600)
    os.chmod(marker, 0o600)


LAST_DETAIL = {"msg": ""}


def upload(opts: dict, only_status: bool = False) -> str:
    token = opts.get("rclone_token") or ""
    if not token.strip():
        LAST_DETAIL["msg"] = "Geen rclone_token ingesteld"
        log("Geen rclone_token ingesteld; upload overgeslagen.")
        return "no_token"
    try:
        write_rclone_conf(token)
    except ValueError:
        LAST_DETAIL["msg"] = "rclone_token is geen geldige token (" + token_hint(token) + ")"
        log(LAST_DETAIL["msg"] + "; upload overgeslagen. "
            "Plak alleen de regel {\"access_token\":...} uit rclone authorize.")
        return "bad_token"
    folder = (opts.get("drive_folder") or "HA-Energy-Export").strip().strip("/")
    cmd = ["rclone", "--config", str(RCLONE_CONF), "copy", str(EXPORT_DIR),
           f"gdrive:{folder}", "--retries", "3"]
    cmd += ["--include", "status.json"] if only_status else ["--exclude", "*.tmp"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if proc.returncode != 0:
        LAST_DETAIL["msg"] = f"rclone fout ({proc.returncode}): {proc.stderr.strip()[-500:]}"
        log(LAST_DETAIL["msg"])
        return "error"
    return "ok"


def seconds_until_next(now: datetime, hours: int) -> float:
    """Wachttijd tot de volgende export: het interval, of eerder als 08:30 NL-tijd eerst komt."""
    now = now.astimezone(NL_TZ)
    morning = now.replace(hour=MORNING_EXPORT[0], minute=MORNING_EXPORT[1], second=0, microsecond=0)
    if morning <= now:
        morning += timedelta(days=1)
    until_morning = morning.timestamp() - now.timestamp()
    return max(60.0, min(hours * 3600, until_morning))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", action="store_true", help="blijf draaien met vast interval")
    args = ap.parse_args()

    if not args.loop:
        res = export_once(load_options())
        log(f"Klaar: {res}")
        return 0

    time.sleep(90)  # wacht tot uvicorn draait
    while True:
        opts = load_options()
        try:
            res = export_once(opts)
            log(f"Export klaar: {res['days']} dagen, upload: {res['upload']}")
        except Exception as exc:  # noqa: BLE001 - nooit de loop laten stoppen
            log(f"Export mislukt: {exc!r}")
        hours = max(1, int(opts.get("export_interval_hours") or 6))
        time.sleep(seconds_until_next(datetime.now(NL_TZ), hours))


if __name__ == "__main__":
    sys.exit(main())
