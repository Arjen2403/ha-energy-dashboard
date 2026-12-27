"""FastAPI entry point voor het HA energy dashboard."""
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from .routers import (costs, dhw_boost, export_status, flows, grid, heatpump, house, hp_live, hp_status, meta, netmap, network, overview,
                      planner, solar, stove, strategy)

app = FastAPI(
    title="HA Energy Dashboard",
    description="Browser-native energie-dashboard voor full-electric woning",
    version="0.1.0",
)

app.include_router(meta.router, prefix="/api")
app.include_router(flows.router, prefix="/api")
app.include_router(overview.router, prefix="/api")
app.include_router(costs.router, prefix="/api")
app.include_router(heatpump.router, prefix="/api")
app.include_router(hp_status.router, prefix="/api")
app.include_router(solar.router, prefix="/api")
app.include_router(strategy.router, prefix="/api")
app.include_router(grid.router, prefix="/api")
app.include_router(hp_live.router, prefix="/api")
app.include_router(stove.router, prefix="/api")
app.include_router(house.router, prefix="/api")
app.include_router(planner.router, prefix="/api")
app.include_router(dhw_boost.router, prefix="/api")
app.include_router(export_status.router, prefix="/api")
app.include_router(network.router, prefix="/api")
app.include_router(netmap.router, prefix="/api")

netmap.start_schedule()

app.mount("/", StaticFiles(directory="frontend", html=True), name="frontend")
