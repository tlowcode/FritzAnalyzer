"""TR-064-Fehlerbehandlung gegen die Mock-FRITZ!Box (in-process, ohne Netzwerk).

    python -m pytest tests/test_tr064_faults.py     oder     python tests/test_tr064_faults.py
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
from app.fritz import FritzAuthError, FritzClient, FritzError, parse_soap_fault  # noqa: E402
from app.mock_fritzbox import LineSim, create_app, soap_fault  # noqa: E402


def make_client(deny: str = "", password: str = "mock") -> FritzClient:
    sim = LineSim(time.time(), 0, seed=1)
    app = create_app(sim, "mock", "mock", deny=deny)
    s = Settings(fritz_host="fritz.test", fritz_user="mock", fritz_password=password, use_datalua=False)
    c = FritzClient(s)
    c.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app))
    return c


async def _snapshot(c: FritzClient) -> dict:
    try:
        return await c.snapshot()
    finally:
        await c.close()


def test_parse_soap_fault() -> None:
    assert parse_soap_fault(soap_fault(606, "Action Not Authorized").body) == ("606", "Action Not Authorized")
    assert parse_soap_fault(b"<s:Fault>UPnPError 401 Invalid Action") == ("401", None)
    assert parse_soap_fault(b"") == (None, None)


def test_denied_deviceinfo_does_not_abort_poll() -> None:
    snap = asyncio.run(_snapshot(make_client(deny="DeviceInfo#GetInfo")))
    assert snap["ok"] == 1 and snap["dsl_status"] == "Up" and snap["ds_rate"] > 50000
    assert snap["model"] is None
    err = snap["raw"]["tr064_errors"]["DeviceInfo#GetInfo"]
    assert "HTTP 500" in err and "606" in err and "FRITZ!Box Einstellungen" in err, err


def test_denied_dsl_reports_fault() -> None:
    try:
        asyncio.run(_snapshot(make_client(deny="WANDSLInterfaceConfig")))
    except FritzError as e:
        msg = str(e)
        assert "WANDSLInterfaceConfig#GetInfo: HTTP 500" in msg and "606 Action Not Authorized" in msg, msg
    else:
        raise AssertionError("FritzError erwartet")


def test_fault_logged_once() -> None:
    c = make_client(deny="DeviceInfo#GetInfo")
    records: list[logging.LogRecord] = []
    h = logging.Handler()
    h.emit = records.append  # type: ignore[method-assign]
    logging.getLogger("fritz").addHandler(h)
    try:
        async def run() -> None:
            for _ in range(3):
                await c.snapshot()
            await c.close()
        asyncio.run(run())
    finally:
        logging.getLogger("fritz").removeHandler(h)
    warnings = [r for r in records if r.levelno >= logging.WARNING and "DeviceInfo#GetInfo" in r.getMessage()]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]


def test_wrong_password_aborts() -> None:
    try:
        asyncio.run(_snapshot(make_client(password="falsch")))
    except FritzAuthError as e:
        assert "401" in str(e)
    else:
        raise AssertionError("FritzAuthError erwartet")


def test_invalid_http_filter() -> None:
    from app.main import InvalidHttpFilter

    f = InvalidHttpFilter()
    rec = lambda: logging.LogRecord("uvicorn.error", logging.WARNING, "", 0, "Invalid HTTP request received.", (), None)  # noqa: E731
    first = rec()
    assert f.filter(first) and "https://" in first.getMessage()
    assert not f.filter(rec())
    assert f.filter(logging.LogRecord("uvicorn.error", logging.INFO, "", 0, "Started", (), None))


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"✓ {name}")
    print("Alle TR-064-Fehlertests bestanden.")
