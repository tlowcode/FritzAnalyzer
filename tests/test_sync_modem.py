"""DSL-Sync-Bewertung, Entprellung von DSL-Ausfällen und Modembetrieb (Mock, ohne Netzwerk).

    python -m pytest tests/test_sync_modem.py     oder     python tests/test_sync_modem.py
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import tempfile
import time

import httpx

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "unit.db"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import Settings  # noqa: E402
from app.db import DB  # noqa: E402
from app.fritz import FritzClient, derive_sync, normalize  # noqa: E402
from app.mock_fritzbox import LineSim, create_app  # noqa: E402
from app.monitor import Monitor  # noqa: E402


class Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def make_client(sim: LineSim, modem_only: str = "auto") -> FritzClient:
    s = Settings(fritz_host="fritz.test", fritz_user="mock", fritz_password="mock", modem_only=modem_only)
    c = FritzClient(s)
    c.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(sim, "mock", "mock", deny="")))
    return c


def test_derive_sync() -> None:
    assert derive_sync("Up", 116000, "Up", "Up", None, None)[0] == "up"
    assert derive_sync("Initializing", 116000, "Up", "Up", 3600, 116000)[0] == "up"
    assert derive_sync("Initializing", 116000, None, None, None, None)[0] == "up"
    assert derive_sync("Initializing", 0, "Down", "Down", 0, 0)[0] == "down"
    assert derive_sync("NoSignal", 0, None, None, None, None)[0] == "down"
    assert derive_sync("Up", 0, "Up", "Up", None, None)[0] == "unknown"
    assert derive_sync("NoSignal", 116000, "Up", None, None, None)[0] == "unknown"


def test_modem_mode_initializing_quirk() -> None:
    sim = LineSim(time.time(), 0, seed=2)
    sim.status_quirk, sim.modem_only = "Initializing", True
    c = make_client(sim)
    cap = Capture()
    logging.getLogger("fritz").addHandler(cap)
    old = logging.getLogger("fritz").level
    logging.getLogger("fritz").setLevel(logging.DEBUG)
    try:
        async def run() -> list[dict]:
            out = [await c.snapshot(), await c.snapshot()]
            await c.close()
            return out
        s1, s2 = asyncio.run(run())
    finally:
        logging.getLogger("fritz").removeHandler(cap)
        logging.getLogger("fritz").setLevel(old)
    assert c.modem_only is True
    for s in (s1, s2):
        assert s["dsl_sync"] == "up" and s["dsl_status"] == "Up" and s["dsl_status_box"] == "Initializing", s
        assert "tr064_errors" not in s["raw"] and "ppp" not in s["raw"], s["raw"].keys()
    assert not [r for r in cap.records if r.levelno >= logging.WARNING], [r.getMessage() for r in cap.records]
    msgs = [r.getMessage() for r in cap.records]
    assert any("Modembetrieb erkannt" in m for m in msgs)
    assert any("WANDSLInterfaceConfig#GetInfo → HTTP 200" in m for m in msgs), "Rohantworten fehlen im DEBUG-Log"
    assert any(m.startswith("data.lua dslStat:") for m in msgs)
    assert any("DSL-Sync-Bewertung: up" in m for m in msgs)
    assert sum("WANPPPConnection#GetInfo → HTTP" in m for m in msgs) == 1, "PPP nach Erkennung weiter abgefragt"


def test_router_mode_detected() -> None:
    sim = LineSim(time.time(), 0, seed=3)
    c = make_client(sim)

    async def run() -> dict:
        s = await c.snapshot()
        await c.close()
        return s
    s = asyncio.run(run())
    assert c.modem_only is False and s["conn_status"] == "Connected"


def _monitor(modem_only: bool | None = None, confirm: int = 2) -> Monitor:
    s = Settings(db_path=os.path.join(tempfile.mkdtemp(), "m.db"), dsl_down_confirm=confirm)
    m = Monitor(s, DB(s.db_path))
    m.client.modem_only = modem_only
    return m


def _snap(sim: LineSim, ts: float) -> dict:
    sim.advance_to(ts)
    raw = sim.raw_snapshot()
    snap = normalize(raw)
    snap["ts"], snap["raw"] = ts, raw
    return snap


def _events(m: Monitor, type: str) -> list[dict]:
    return [e for e in m.db.events(limit=100) if e["type"] == type]


def test_initializing_quirk_no_dsl_down() -> None:
    t = time.time()
    sim = LineSim(t, 0, seed=4)
    sim.status_quirk, sim.modem_only = "Initializing", True
    m = _monitor(modem_only=True)
    for i in range(10):
        m.process(_snap(sim, t + i * 30))
    assert not _events(m, "dsl_down") and not _events(m, "ppp_down")


def test_single_down_poll_not_confirmed() -> None:
    t = time.time()
    sim = LineSim(t, 0, seed=5)
    m = _monitor()
    m.process(_snap(sim, t))
    s = _snap(sim, t + 30)
    s["dsl_sync"], s["ds_rate"] = "down", 0
    m.process(s)
    m.process(_snap(sim, t + 60))
    assert not _events(m, "dsl_down")


def test_confirmed_dsl_down() -> None:
    t = time.time()
    sim = LineSim(t, 0, seed=6)
    m = _monitor()
    m.process(_snap(sim, t))
    sim._drop(200)
    m.process(_snap(sim, t + 30))
    assert not _events(m, "dsl_down")
    m.process(_snap(sim, t + 60))
    ev = _events(m, "dsl_down")
    assert len(ev) == 1 and abs(ev[0]["ts_start"] - (t + 30)) < 1, ev


def test_modem_mode_no_ppp_events() -> None:
    t = time.time()
    sim = LineSim(t, 0, seed=7)
    m = _monitor(modem_only=True)
    m.process(_snap(sim, t))
    s = _snap(sim, t + 30)
    s["conn_status"] = "Disconnected"
    m.process(s)
    assert not _events(m, "ppp_down")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"✓ {name}")
    print("Alle Sync-/Modem-Tests bestanden.")
