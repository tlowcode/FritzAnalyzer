from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from .config import Settings
from .db import COUNTERS, DB, GAUGES, TEXTS
from .fritz import FritzClient

log = logging.getLogger("monitor")

EVENT_TITLES = {
    "dsl_down": "DSL-Synchronisation verloren",
    "resync": "DSL-Resynchronisation",
    "ppp_down": "Internetverbindung (PPP) getrennt",
    "ppp_reconnect": "PPP-Neueinwahl (DSL stabil)",
    "box_unreachable": "FRITZ!Box nicht erreichbar",
    "wan_outage": "WAN-Ausfall (UniFi-Webhook)",
    "manual": "Manueller Snapshot",
}
DSL_EVENTS = ("dsl_down", "resync")
RAW_EVERY = 20


def is_up(s: dict | None) -> bool:
    if not s or not s.get("ok"):
        return False
    if s.get("dsl_sync") in ("up", "down"):
        return s["dsl_sync"] == "up"
    return str(s.get("dsl_status") or "").lower() == "up"


def brief(s: dict | None) -> dict | None:
    """Kompakte Kennwerte eines Messpunkts (für Event-Details)."""
    if not s:
        return None
    return {k: s.get(k) for k in ["ts", "ok", *GAUGES, *COUNTERS, *TEXTS]}


class Monitor:
    def __init__(self, s: Settings, db: DB):
        self.s = s
        self.db = db
        self.client = FritzClient(s)
        self.prev: dict | None = db.last_sample()
        self.eff_up = is_up(self.prev)
        self.last_up: dict | None = self.prev if self.eff_up else None
        self.down_streak = 0
        self.down_first: dict | None = None
        self.last_error: str | None = None
        self.last_poll: float | None = None
        self.n = 0
        self.lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._bg: set[asyncio.Task] = set()

    # ---------- Erfassung ----------
    async def poll(self) -> dict:
        async with self.lock:
            try:
                snap = await self.client.snapshot()
                self.last_error = None
            except Exception as e:  # noqa: BLE001
                self.last_error = str(e) or e.__class__.__name__
                log.warning("Abfrage fehlgeschlagen: %s", self.last_error)
                snap = {"ts": time.time(), "ok": 0, "raw": {"error": self.last_error}}
            self.last_poll = snap["ts"]
            self.process(snap)
            return snap

    def process(self, snap: dict) -> list[int]:
        prev = self.prev
        events = self.detect(snap, prev)
        self.n += 1
        keep_raw = events or self.n % RAW_EVERY == 0 or not snap.get("ok")
        row = dict(snap)
        if not keep_raw:
            row["raw"] = None
        self.db.insert_sample(row, prev if prev and prev.get("ok") else None,
                              max_gap=max(120, 3 * self.s.poll_interval))
        if snap.get("ok"):
            self.prev = snap
        else:
            self.prev = {**(prev or {}), "ok": 0, "ts": snap["ts"]} if prev else snap
        return events

    def _new(self, type: str, ts: float, snap: dict, details: dict, status: str = "open",
             ts_end: float | None = None, source: str = "auto") -> int:
        eid = self.db.create_event(
            ts_start=ts, ts_end=ts_end, type=type, source=source, title=EVENT_TITLES.get(type, type),
            details=details, snapshot=snap, status=status,
            before=self.s.window_before_min, after=self.s.window_after_min,
        )
        log.info("Ereignis #%d: %s", eid, EVENT_TITLES.get(type, type))
        return eid

    def _close(self, type: str, ts: float, snap: dict, extra: dict | None = None) -> int | None:
        ev = self.db.open_event(type)
        if not ev:
            return None
        details = ev["details"]
        details["after"] = brief(snap)
        details.update(extra or {})
        self.db.update_event(ev["id"], ts_end=ts, status="closed", details=details)
        return ev["id"]

    def detect(self, snap: dict, prev: dict | None) -> list[int]:
        ts = snap["ts"]
        out: list[int] = []
        prev_ok = prev if prev and prev.get("ok") else None

        if not snap.get("ok"):
            if not self.db.open_event("box_unreachable"):
                out.append(self._new("box_unreachable", ts, snap,
                                     {"error": snap.get("raw", {}).get("error"), "before": brief(prev_ok)}))
            return out
        if eid := self._close("box_unreachable", ts, snap):
            out.append(eid)
            if prev_ok and snap.get("box_uptime") and prev_ok.get("box_uptime") and \
                    snap["box_uptime"] < prev_ok["box_uptime"]:
                self.db.update_event(eid, title="FRITZ!Box-Neustart / nicht erreichbar")

        was_up = self.eff_up and prev_ok is not None
        reason = (snap.get("raw") or {}).get("sync_reason")
        if snap.get("dsl_sync") == "unknown":
            up = was_up
            log.debug("DSL-Sync unklar (%s) – behalte vorherigen Zustand: %s", reason, "up" if up else "down")
        else:
            up = is_up(snap)
        self.eff_up = up
        confirm = self.s.dsl_down_confirm
        ref = prev_ok if was_up else None

        # DSL-Sync verloren / wiederhergestellt – "verloren" erst nach `confirm` übereinstimmenden Abfragen
        if not up:
            self.down_streak += 1
            if self.down_streak == 1:
                self.down_first = snap
            first = self.down_first or snap
            if self.down_streak >= confirm:
                if not self.db.open_event("dsl_down"):
                    log.info("DSL-Sync verloren bestätigt (%d Abfragen): %s", self.down_streak, reason)
                    out.append(self._new("dsl_down", first["ts"], first, {
                        "dsl_status": snap.get("dsl_status"), "dsl_status_box": snap.get("dsl_status_box"),
                        "sync_reason": reason, "confirmations": self.down_streak,
                        "before": brief(self.last_up), "last_up_ts": self.last_up["ts"] if self.last_up else None,
                    }))
            else:
                log.info("DSL meldet nicht synchron (%d/%d) – warte auf Bestätigung: %s", self.down_streak, confirm, reason)
        else:
            if 0 < self.down_streak < confirm:
                log.info("Einzelne Down-Abfrage nicht bestätigt – kein DSL-Ausfall-Ereignis")
                ref = self.last_up
            self.down_streak, self.down_first = 0, None
            if eid := self._close("dsl_down", ts, snap, {"resynced_rates": [snap.get("ds_rate"), snap.get("us_rate")]}):
                out.append(eid)

        # Resync zwischen zwei Abfragen (Status beide Male "Up")
        if up and ref:
            prev_ok = ref
            reasons = []
            for key, label in (("link_retrain", "LinkRetrain-Zähler"), ("resyncs_box", "Resync-Zähler")):
                if snap.get(key) is not None and prev_ok.get(key) is not None and snap[key] > prev_ok[key]:
                    reasons.append(f"{label} {int(prev_ok[key])} → {int(snap[key])}")
            if snap.get("dsl_uptime") is not None and prev_ok.get("dsl_uptime") is not None \
                    and snap["dsl_uptime"] + 5 < prev_ok["dsl_uptime"]:
                reasons.append("DSL-Verbindungsdauer zurückgesetzt")
            if (snap.get("ds_rate"), snap.get("us_rate")) != (prev_ok.get("ds_rate"), prev_ok.get("us_rate")) \
                    and snap.get("dsl_uptime") is None:
                reasons.append(f"Sync-Rate geändert {prev_ok.get('ds_rate')}/{prev_ok.get('us_rate')} → "
                               f"{snap.get('ds_rate')}/{snap.get('us_rate')}")
            if reasons:
                out.append(self._new("resync", prev_ok["ts"], snap, {
                    "reasons": reasons, "before": brief(prev_ok), "after": brief(snap),
                    "note": "Resync zwischen zwei Abfragen erkannt – genaue Dauer < Abfrageintervall",
                }, status="closed", ts_end=ts))

        if up:
            self.last_up = snap

        # PPP-Verbindung (entfällt im Modembetrieb – die Einwahl macht dann der Router dahinter)
        if self.client.modem_only:
            if eid := self._close("ppp_down", ts, snap, {"note": "Modembetrieb erkannt – PPP wird nicht überwacht"}):
                out.append(eid)
            return out
        conn = str(snap.get("conn_status") or "")
        recent_dsl = any(
            e["type"] in DSL_EVENTS and (e["ts_end"] or ts) >= ts - 180
            for e in self.db.events(t_from=ts - 900, t_to=ts, limit=20)
        )
        if up and conn and conn.lower() != "connected":
            if not self.db.open_event("ppp_down") and not recent_dsl:
                out.append(self._new("ppp_down", ts, snap, {"conn_status": conn,
                                                             "last_error": snap.get("last_conn_error"),
                                                             "before": brief(prev_ok)}))
        elif conn.lower() == "connected":
            if eid := self._close("ppp_down", ts, snap):
                out.append(eid)
            elif up and was_up and not recent_dsl and snap.get("ppp_uptime") is not None and \
                    prev_ok.get("ppp_uptime") and snap["ppp_uptime"] + 5 < prev_ok["ppp_uptime"]:
                out.append(self._new("ppp_reconnect", prev_ok["ts"], snap, {
                    "before": brief(prev_ok), "after": brief(snap),
                    "note": "PPP-Uptime zurückgesetzt bei stabiler DSL-Synchronisation (z. B. Zwangstrennung)",
                }, status="closed", ts_end=ts))
        return out

    # ---------- Webhook / manueller Snapshot ----------
    async def capture(self, type: str, source: str, details: dict) -> dict:
        t_trigger = time.time()
        snap = await self.poll()
        last_good = self.db.sample_before(t_trigger - 1)
        details = {**details, "trigger_ts": t_trigger, "last_good": brief(last_good),
                   "fritzbox_reachable": bool(snap.get("ok")), "poll_error": None if snap.get("ok") else self.last_error}

        if type == "wan_outage":
            ev = self.db.open_event("wan_outage")
            if ev and t_trigger - ev["ts_start"] <= self.s.webhook_merge_sec:
                ev["details"].setdefault("repeats", []).append({"ts": t_trigger, "payload": details.get("payload")})
                self.db.update_event(ev["id"], details=ev["details"])
                return self.db.get_event(ev["id"]) or ev

        eid = self._new(type, t_trigger, snap, details, status="open" if type == "wan_outage" else "closed",
                        ts_end=None if type == "wan_outage" else t_trigger, source=source)
        task = asyncio.create_task(self._post_capture(eid))
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)
        return self.db.get_event(eid) or {"id": eid}

    async def _post_capture(self, eid: int) -> None:
        await asyncio.sleep(self.s.window_after_min * 60)
        ev = self.db.get_event(eid)
        if ev:
            ev["details"]["after_window"] = brief(self.db.last_sample(ok_only=True))
            self.db.update_event(eid, details=ev["details"])

    def close_webhook(self, details: dict) -> dict | None:
        ev = self.db.open_event("wan_outage")
        if not ev:
            return None
        ev["details"]["recovery"] = details
        ev["details"]["after"] = brief(self.db.last_sample(ok_only=True))
        self.db.update_event(ev["id"], ts_end=time.time(), status="closed", details=ev["details"])
        return self.db.get_event(ev["id"])

    # ---------- Loop ----------
    async def run(self) -> None:
        await self.client.discover()
        last_purge = 0.0
        while True:
            start = time.time()
            await self.poll()
            if start - last_purge > 86400:
                self.db.purge(self.s.retention_days)
                last_purge = start
            await asyncio.sleep(max(1.0, self.s.poll_interval - (time.time() - start)))

    def start(self) -> None:
        self._task = asyncio.create_task(self.run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        await self.client.close()

    def status(self) -> dict[str, Any]:
        return {"last_poll": self.last_poll, "last_error": self.last_error,
                "datalua": self.client.datalua_ok, "poll_interval": self.s.poll_interval,
                "modem_only": self.client.modem_only, "dsl_up": self.eff_up,
                "dsl_down_pending": self.down_streak if 0 < self.down_streak < self.s.dsl_down_confirm else 0}

    def debug(self) -> dict[str, Any]:
        c = self.client
        return {"status": self.status(), "modem_only_setting": self.s.modem_only,
                "dsl_down_confirm": self.s.dsl_down_confirm, "control_urls": c.control_urls,
                "tr064_faults": c.faults, "last_poll": c.last_raw}
