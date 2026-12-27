"""Tests voor de keuze tussen Niko-meting en schatting."""
import time

import pytest

from backend.routers import overview as o
from tests.test_network import add, make_db


@pytest.mark.parametrize("niko,speed,est,room,want", [
    (12, 0, 1590, 314, 12),          # schermafbeelding 27-12: pomp stil, schatting loopt na
    (None, 0, 1590, 314, 0),
    (180, 40, 900, 1500, 900),       # klem nog niet verplaatst: schatting
    (180, 40, 1590, 1100, 1100),     # nooit meer dan het huis gebruikt
    (950, 40, 700, 1500, 950),       # klem om groep 11: echte meting
    (3000, 0, 0, 3500, 3000),        # elektrisch element
    (None, None, 800, None, 800),    # EMS-ESP weg, geen P1
    (None, None, None, 500, None),
])
def test_pick(niko, speed, est, room, want):
    assert o.pick_heatpump_w(niko, speed, est, room) == want


def test_live_from_db(tmp_path):
    now = time.time()
    con = make_db(tmp_path / "x.db")
    add(con, "sensor.p1_meter_power", [("319", now - 5)])
    add(con, "sensor.trannergy_actual_power", [("0", now - 5)])
    add(con, "sensor.boiler_total_energy_consumption", [("100", now - 4000), ("101", now - 1800)])
    add(con, o.HP_SPEED, [("40", now - 4000), ("0", now - 900)])
    add(con, o.HP_NIKO, [("11", now - 60)])
    assert o._query_heatpump_elec_w(con) > 1500
    assert o.live_heatpump_w(con) == 11
