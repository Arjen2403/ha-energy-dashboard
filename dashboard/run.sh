#!/bin/sh
# Set DB-pad expliciet hier (Dockerfile ENV wordt door s6-overlay weggestript)
export HA_DB_PATH=/config/home-assistant_v2.db
cd /app

# Achtergrond: compacte export naar /data/export + (optioneel) Google Drive.
# Instellingen via de add-on configuratie, zie backend/export_daily.py.
python3 -m backend.export_daily --loop &

exec uvicorn backend.main:app --host 0.0.0.0 --port 8000
