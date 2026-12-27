"""Internetmeting vanaf de Pi via speed.cloudflare.com.

Speedtest.net kiest de server op de geschatte plek van het IP-adres en bood hier
alleen Britse servers aan. Cloudflare routeert zelf naar het dichtstbijzijnde punt;
welk dat was staat in het antwoord (header colo, bijv. AMS).
"""
from __future__ import annotations

import http.client
import os
import statistics
import threading
import time

HOST = os.environ.get("SPEEDTEST_HOST", "speed.cloudflare.com")
PLAIN = os.environ.get("SPEEDTEST_PLAIN") == "1"      # alleen voor tests
HEADERS = {"User-Agent": "ha-energy-dashboard", "Accept-Encoding": "identity"}
DOWN_CHUNK = 25_000_000
UP_BODY = os.urandom(1_000_000)
SECONDS, WARMUP = 7.0, 2.0            # de opstartfase telt niet mee


class SpeedError(RuntimeError):
    pass


def _conn():
    return (http.client.HTTPConnection if PLAIN else http.client.HTTPSConnection)(HOST, timeout=10)


def _request(c, method: str, path: str, body=None):
    c.request(method, path, body=body, headers=HEADERS)
    r = c.getresponse()
    if r.status != 200:
        r.read()
        raise SpeedError("te veel metingen kort na elkaar, probeer het later" if r.status == 429
                         else f"testserver antwoordt met code {r.status}")
    return r


def ping() -> tuple[float, str]:
    c = _conn()
    try:
        times, colo = [], ""
        for _ in range(9):
            t = time.perf_counter()
            r = _request(c, "GET", "/__down?bytes=0")
            r.read()
            times.append((time.perf_counter() - t) * 1000)
            colo = r.getheader("colo") or r.getheader("cf-meta-colo") or (r.getheader("cf-ray") or "").rpartition("-")[2] or colo
        return round(statistics.median(times[1:]), 1), colo      # de eerste bevat het opzetten
    finally:
        c.close()


def _run(worker, threads: int, seconds: float, warmup: float) -> float:
    """Mbit/s van `threads` gelijktijdige stromen, gemeten na de opstartfase."""
    start = time.perf_counter()
    end = start + seconds
    lock, samples, errors = threading.Lock(), [], []

    def add(n: int):
        with lock:
            samples.append((time.perf_counter(), n))

    def loop():
        c = _conn()
        try:
            while time.perf_counter() < end:
                worker(c, add, end)
        except (OSError, http.client.HTTPException, SpeedError) as exc:
            errors.append(exc)
        finally:
            c.close()

    ts = [threading.Thread(target=loop, daemon=True) for _ in range(threads)]
    [t.start() for t in ts]
    [t.join(seconds + 15) for t in ts]
    good = sum(n for t, n in samples if start + warmup <= t <= end)
    if not good or len(errors) > threads / 2:      # half gelukt geeft een te lage uitslag
        raise SpeedError(str(errors[0]) if errors else "geen data ontvangen")
    return round(good * 8 / 1e6 / (seconds - warmup), 1)


def _down(c, add, end):
    r = _request(c, "GET", f"/__down?bytes={DOWN_CHUNK}")
    buf = memoryview(bytearray(262_144))
    while n := r.readinto(buf):
        add(n)
        if time.perf_counter() >= end:
            c.close()                       # rest van dit blok niet meer ophalen
            return


def _up(c, add, end):
    _request(c, "POST", "/__up", UP_BODY).read()
    add(len(UP_BODY))


def measure(seconds: float = SECONDS, warmup: float = WARMUP) -> dict:
    try:
        ms, colo = ping()
        return {"ping": ms, "colo": colo,
                "down": _run(_down, 6, seconds, warmup), "up": _run(_up, 4, seconds, warmup)}
    except (OSError, http.client.HTTPException) as exc:
        raise SpeedError(f"testserver niet bereikbaar ({exc})") from exc
