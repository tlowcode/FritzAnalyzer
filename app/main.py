from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import report
from .config import settings
from .db import DB, SAMPLE_COLS
from .fritz import normalize
from .monitor import DSL_EVENTS, EVENT_TITLES, Monitor

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
for _noisy in ("httpx", "httpcore", "multipart", "python_multipart", "asyncio"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)
log = logging.getLogger("app")


class InvalidHttpFilter(logging.Filter):
    """uvicorn meldet nicht-HTTP-Daten auf dem Port (fast immer HTTPS-Aufrufe, z. B. Browser mit
    HTTPS-Upgrade oder ein Webhook mit https://, oder Port-Scans) als „Invalid HTTP request received.“
    Diese Meldung wird mit Hinweis höchstens alle 10 Minuten (mit Zähler) ausgegeben."""

    def __init__(self, interval: float = 600):
        super().__init__()
        self.interval, self.last, self.count = interval, 0.0, 0

    def filter(self, record: logging.LogRecord) -> bool:
        if not str(record.msg).startswith("Invalid HTTP request"):
            return True
        self.count += 1
        now = time.time()
        if now - self.last < self.interval:
            return False
        record.msg = (f"Ungültige HTTP-Anfrage(n) auf Port {settings.listen_port} ({self.count}× seit letzter Meldung) – "
                      "meist ein https://-Aufruf (Browser-HTTPS-Upgrade, Webhook-URL) oder Port-Scan. "
                      "Fritz!Analyze spricht nur http://; für HTTPS einen Reverse-Proxy davorschalten.")
        record.args = ()
        self.last, self.count = now, 0
        return True


logging.getLogger("uvicorn.error").addFilter(InvalidHttpFilter())
STATIC = os.path.join(os.path.dirname(__file__), "static")

db = DB(settings.db_path)
monitor = Monitor(settings, db)


async def start_mock() -> None:
    import uvicorn

    from .mock_fritzbox import LineSim, create_app

    now = time.time()
    seeding = settings.mock_seed_hours > 0 and db.last_sample() is None
    seed_from = now - settings.mock_seed_hours * 3600 if seeding else now
    sim = LineSim(seed_from, settings.mock_resync_per_day, seed=int(os.getenv("MOCK_RANDOM_SEED", "7")))
    if seeding:
        log.info("Mock: erzeuge %d h Verlaufsdaten …", settings.mock_seed_hours)
        t = seed_from
        while t < now - settings.poll_interval:
            sim.advance_to(t)
            raw = sim.raw_snapshot()
            snap = normalize(raw)
            snap["ts"] = t
            snap["raw"] = raw
            monitor.process(snap)
            t += settings.poll_interval
    sim.advance_to(now)
    server = uvicorn.Server(uvicorn.Config(create_app(sim, settings.fritz_user, settings.fritz_password),
                                           host="127.0.0.1", port=settings.mock_port, log_level="warning"))
    asyncio.create_task(server.serve())
    for _ in range(50):
        if server.started:
            break
        await asyncio.sleep(0.1)
    log.info("Mock-FRITZ!Box läuft auf Port %d", settings.mock_port)


@asynccontextmanager
async def lifespan(_: FastAPI):
    if settings.mock:
        await start_mock()
    if not settings.webhook_token:
        log.warning("WEBHOOK_TOKEN ist nicht gesetzt – der Webhook-Endpunkt ist deaktiviert.")
    monitor.start()
    yield
    await monitor.stop()


app = FastAPI(title="Fritz!Analyze", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


# ---------------- Hilfen ----------------
RANGES = {"1h": 3600, "6h": 6 * 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "90d": 90 * 86400,
          "365d": 365 * 86400}


def parse_time(v: str | None) -> float | None:
    if not v:
        return None
    try:
        return float(v)
    except ValueError:
        return datetime.fromisoformat(v).timestamp()


def time_window(req: Request, default: str = "24h") -> tuple[float, float]:
    q = req.query_params
    t1 = parse_time(q.get("to")) or time.time()
    t0 = parse_time(q.get("from")) or t1 - RANGES.get(q.get("range") or default, 86400)
    return t0, t1


def check_token(req: Request) -> None:
    if not settings.webhook_token:
        raise HTTPException(503, "Webhook deaktiviert: WEBHOOK_TOKEN nicht gesetzt")
    auth = req.headers.get("authorization", "")
    given = (req.headers.get("x-webhook-token") or (auth[7:] if auth.lower().startswith("bearer ") else "")
             or req.query_params.get("token") or "")
    if not secrets.compare_digest(given.encode(), settings.webhook_token.encode()):
        raise HTTPException(401, "Ungültiges Token")


async def read_payload(req: Request) -> Any:
    body = await req.body()
    if not body:
        return dict(req.query_params) or None
    try:
        return json.loads(body)
    except ValueError:
        try:
            form = await req.form()
            return dict(form) if form else body.decode(errors="replace")
        except Exception:  # noqa: BLE001
            return body.decode(errors="replace")


def payload_title(p: Any) -> str | None:
    if not isinstance(p, dict):
        return None
    for path in (("alarm", "name"), ("name",), ("title",), ("message",), ("text",), ("event",), ("key",)):
        v: Any = p
        for k in path:
            v = v.get(k) if isinstance(v, dict) else None
        if isinstance(v, str) and v.strip():
            return v.strip()[:160]
    return None


def public_event(e: dict, with_snapshot: bool = False) -> dict:
    d = dict(e)
    snap = d.pop("snapshot", None) or {}
    if with_snapshot:
        d["snapshot"] = snap
    else:
        d["summary"] = {k: snap.get(k) for k in ("dsl_status", "conn_status", "ds_rate", "us_rate", "ds_snr", "us_snr")}
    d["type_label"] = EVENT_TITLES.get(d["type"], d["type"])
    return d


# ---------------- UI ----------------
@app.get("/", response_class=HTMLResponse)
def index() -> FileResponse:
    return FileResponse(os.path.join(STATIC, "index.html"))


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True, **monitor.status()}


@app.get("/api/debug/last-poll")
def debug_last_poll() -> JSONResponse:
    """Rohdaten der letzten Abfrage (alle TR-064-Antworten, data.lua-JSON, Sync-Bewertung) zur Fehlersuche."""
    return JSONResponse(monitor.debug(), headers={"Content-Disposition": 'inline; filename="fritz-analyze-debug.json"'})


# ---------------- API ----------------
@app.get("/api/status")
def status() -> dict:
    now = time.time()
    last = db.last_sample()
    last_ok = db.last_sample(ok_only=True)
    ev24 = db.events(now - 86400, now)
    agg = db.aggregate(now - 86400, now)
    if last_ok:
        last_ok.pop("raw", None)
    if last:
        last.pop("raw", None)
    last_dsl = next((e for e in db.events(limit=200) if e["type"] in DSL_EVENTS), None)
    sync_since = (last_dsl["ts_end"] or last_dsl["ts_start"]) if last_dsl else None
    return {
        "now": now, "mock": settings.mock, "line_label": settings.line_label,
        "monitor": monitor.status(), "current": last_ok, "last": last,
        "open_events": [public_event(e) for e in db.events(limit=50) if e["status"] == "open"],
        "stats_24h": {
            "events": len(ev24),
            "resyncs": sum(1 for e in ev24 if e["type"] in DSL_EVENTS),
            "webhooks": sum(1 for e in ev24 if e["type"] == "wan_outage"),
            "crc_ds": agg["crc_ds_d"], "crc_us": agg["crc_us_d"], "fec_ds": agg["fec_ds_d"], "fec_us": agg["fec_us_d"],
            "es": agg["es_d"], "ses": agg["ses_d"], "ds_snr_min": agg["ds_snr_min"], "failed_polls": agg["failed"],
        },
        "sync_since_detected": sync_since,
        "webhook_enabled": bool(settings.webhook_token),
    }


@app.get("/api/samples")
def samples(req: Request) -> dict:
    t0, t1 = time_window(req)
    pts = int(req.query_params.get("points", 1500))
    return {"from": t0, "to": t1, "samples": db.samples(t0, t1, max_points=min(5000, pts))}


@app.get("/api/samples.csv")
def samples_csv(req: Request) -> Response:
    t0, t1 = time_window(req)
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["zeit_iso"] + SAMPLE_COLS)
    for s in db.samples_raw(t0, t1):
        w.writerow([datetime.fromtimestamp(s["ts"]).isoformat(timespec="seconds")] + [s.get(c) for c in SAMPLE_COLS])
    return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="fritz-analyze-messwerte-{int(t0)}-{int(t1)}.csv"'})


@app.post("/api/poll")
async def poll_now() -> dict:
    snap = await monitor.poll()
    snap.pop("raw", None)
    return snap


@app.get("/api/events")
def events(req: Request) -> dict:
    q = req.query_params
    t0 = parse_time(q.get("from"))
    t1 = parse_time(q.get("to"))
    if q.get("range") and not t0:
        t0, t1 = time_window(req)
    evs = db.events(t0, t1, limit=int(q.get("limit", 500)))
    types = q.get("types")
    if types:
        evs = [e for e in evs if e["type"] in types.split(",")]
    return {"events": [public_event(e) for e in evs]}


def _events_for_export(req: Request) -> list[dict]:
    q = req.query_params
    t0, t1 = (time_window(req) if (q.get("range") or q.get("from")) else (None, None))
    return db.events(t0, t1, limit=100000)


@app.get("/api/events.json")
def events_json(req: Request) -> Response:
    data = [public_event(e, with_snapshot=True) for e in _events_for_export(req)]
    return Response(json.dumps({"exported_at": time.time(), "events": data}, ensure_ascii=False, indent=2),
                    media_type="application/json",
                    headers={"Content-Disposition": 'attachment; filename="fritz-analyze-ereignisse.json"'})


@app.get("/api/events.csv")
def events_csv(req: Request) -> Response:
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    cols = ["dsl_status", "conn_status", "ds_rate", "us_rate", "ds_max", "us_max", "ds_snr", "us_snr", "ds_att",
            "us_att", "crc_ds", "crc_us", "fec_ds", "fec_us", "es", "ses", "link_retrain"]
    w.writerow(["id", "typ", "titel", "quelle", "status", "beginn", "ende", "dauer_s"] + cols + ["details"])
    for e in _events_for_export(req):
        snap = e.get("snapshot") or {}
        w.writerow([e["id"], e["type"], e["title"], e["source"], e["status"],
                    datetime.fromtimestamp(e["ts_start"]).isoformat(timespec="seconds"),
                    datetime.fromtimestamp(e["ts_end"]).isoformat(timespec="seconds") if e["ts_end"] else "",
                    e["duration_s"] or ""] + [snap.get(c) for c in cols]
                   + [json.dumps(e["details"], ensure_ascii=False)])
    return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="fritz-analyze-ereignisse.csv"'})


@app.get("/api/events/{eid}")
def event_detail(eid: int) -> dict:
    ev = db.get_event(eid)
    if not ev:
        raise HTTPException(404, "Ereignis nicht gefunden")
    t0 = ev["ts_start"] - (ev["window_before_min"] or 60) * 60
    t1 = (ev["ts_end"] or ev["ts_start"]) + (ev["window_after_min"] or 30) * 60
    return {"event": public_event(ev, with_snapshot=True), "window": {"from": t0, "to": t1},
            "samples": db.samples_raw(t0, t1)}


@app.get("/api/events/{eid}/export.json")
def event_export(eid: int) -> Response:
    data = event_detail(eid)
    return Response(json.dumps(data, ensure_ascii=False, indent=2), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="fritz-analyze-ereignis-{eid}.json"'})


@app.delete("/api/events/{eid}")
def event_delete(eid: int) -> dict:
    db.delete_event(eid)
    return {"ok": True}


@app.post("/api/events/manual")
async def manual_snapshot(req: Request) -> dict:
    payload = await read_payload(req)
    ev = await monitor.capture("manual", "manual", {"payload": payload, "client": req.client.host if req.client else None})
    return public_event(ev)


@app.get("/events/{eid}/report", response_class=HTMLResponse)
def event_report(eid: int) -> str:
    ev = db.get_event(eid)
    if not ev:
        raise HTTPException(404, "Ereignis nicht gefunden")
    return report.event_report(db, ev, settings.line_label)


@app.get("/report", response_class=HTMLResponse)
def range_report(req: Request) -> str:
    t0, t1 = time_window(req, default="7d")
    return report.range_report(db, t0, t1, settings.line_label)


# ---------------- Webhook ----------------
@app.api_route("/api/webhook/outage", methods=["POST", "GET", "PUT"])
async def webhook_outage(req: Request) -> JSONResponse:
    check_token(req)
    payload = await read_payload(req)
    title = payload_title(payload)
    ev = await monitor.capture("wan_outage", "webhook", {
        "payload": payload, "client": req.client.host if req.client else None,
        "user_agent": req.headers.get("user-agent"), "alarm": title,
    })
    if title and ev.get("title") == EVENT_TITLES["wan_outage"]:
        db.update_event(ev["id"], title=f"WAN-Ausfall: {title}")
    return JSONResponse({"ok": True, "event_id": ev["id"], "report": f"/events/{ev['id']}/report",
                         "fritzbox_reachable": ev["details"].get("fritzbox_reachable")})


@app.api_route("/api/webhook/recovery", methods=["POST", "GET", "PUT"])
async def webhook_recovery(req: Request) -> JSONResponse:
    check_token(req)
    payload = await read_payload(req)
    ev = monitor.close_webhook({"payload": payload, "ts": time.time()})
    return JSONResponse({"ok": True, "closed_event_id": ev["id"] if ev else None})
