"""End-to-End-Test im Mock-Modus.

Startet Fritz!Analyze mit Mock-FRITZ!Box in einem Unterprozess, löst einen DSL-Ausfall aus,
schickt einen UniFi-Webhook und prüft Ereignisse, Berichte und Exporte.

    python tests/e2e_mock.py
"""
from __future__ import annotations

import csv
import io
import os
import socket
import subprocess
import sys
import tempfile
import time

import httpx

TOKEN = "e2e-secret"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(cond, timeout: float, what: str):
    end = time.time() + timeout
    while time.time() < end:
        res = cond()
        if res:
            return res
        time.sleep(0.5)
    raise AssertionError(f"Timeout: {what}")


def main() -> int:
    port, mock_port = free_port(), free_port()
    tmp = tempfile.mkdtemp()
    env = {**os.environ, "FRITZ_MOCK": "true", "MOCK_PORT": str(mock_port), "MOCK_SEED_HOURS": "6",
           "DB_PATH": os.path.join(tmp, "e2e.db"), "WEBHOOK_TOKEN": TOKEN, "POLL_INTERVAL": "2",
           "OUTAGE_WINDOW_AFTER_MIN": "1", "MOCK_RESYNC_PER_DAY": "0"}
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port)],
                            cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    base = f"http://127.0.0.1:{port}"
    c = httpx.Client(base_url=base, timeout=20)
    ok = False
    try:
        def up():
            try:
                return c.get("/healthz").json().get("last_poll")
            except Exception:  # noqa: BLE001
                return None
        wait_for(up, 60, "Server-Start")
        print("✓ Server läuft, erste Abfrage erfolgt")

        st = c.get("/api/status").json()
        cur = st["current"]
        assert cur["dsl_status"] == "Up" and cur["ds_rate"] > 50000, cur
        assert cur["profile"] == "17a" and cur["vectoring"] == "full", "data.lua-Werte fehlen"
        assert cur["dslam_vendor"] == "BDCM", cur["dslam_vendor"]
        print(f"✓ Status: {cur['ds_rate']}/{cur['us_rate']} kbit/s, SNR {cur['ds_snr']} dB, Profil {cur['profile']}")

        n = len(c.get("/api/samples?range=6h").json()["samples"])
        assert n > 100, n
        print(f"✓ Zeitreihe: {n} Messpunkte (6 h)")

        assert c.post("/api/webhook/outage", json={"x": 1}).status_code == 401
        assert c.post("/api/webhook/outage?token=falsch", json={"x": 1}).status_code == 401
        print("✓ Webhook ohne/mit falschem Token abgelehnt (401)")

        httpx.post(f"http://127.0.0.1:{mock_port}/mock/outage?seconds=8")
        payload = {"alarm": {"name": "WAN-Ausfall Internet 1"}, "text": "WAN1 offline", "device": "UDM-Pro",
                   "timestamp": int(time.time())}
        r = c.post("/api/webhook/outage", json=payload, headers={"X-Webhook-Token": TOKEN})
        assert r.status_code == 200, r.text
        wid = r.json()["event_id"]
        print(f"✓ Webhook angenommen → Ereignis #{wid}")
        r2 = c.post(f"/api/webhook/outage?token={TOKEN}", json=payload)
        assert r2.json()["event_id"] == wid, "Wiederholter Webhook sollte zusammengeführt werden"
        print("✓ Wiederholter Webhook innerhalb des Merge-Fensters zusammengeführt")

        def dsl_closed():
            evs = c.get("/api/events?types=dsl_down&range=1h").json()["events"]
            return next((e for e in evs if e["status"] == "closed" and e["ts_start"] > time.time() - 120), None)
        ev = wait_for(dsl_closed, 40, "automatisch erkannter DSL-Ausfall")
        print(f"✓ Polling erkannte DSL-Ausfall #{ev['id']} ({ev['duration_s']} s)")

        r = c.post("/api/webhook/recovery", headers={"Authorization": f"Bearer {TOKEN}"}, json={"text": "WAN1 online"})
        assert r.json()["closed_event_id"] == wid
        d = c.get(f"/api/events/{wid}").json()
        e = d["event"]
        assert e["type"] == "wan_outage" and e["status"] == "closed" and e["source"] == "webhook"
        assert e["snapshot"]["raw"]["dsl_info"], "Snapshot ohne TR-064-Rohdaten"
        assert e["details"]["payload"]["alarm"]["name"] == "WAN-Ausfall Internet 1"
        assert len(e["details"]["repeats"]) == 1
        assert len(d["samples"]) > 10
        print(f"✓ Webhook-Ereignis enthält Snapshot, Payload und {len(d['samples'])} Messpunkte im Fenster")

        html = c.get(f"/events/{wid}/report").text
        for needle in ("Störungsprotokoll", "WAN-Ausfall Internet 1", "<svg", "SNR-Marge", "Weitere Ereignisse"):
            assert needle in html, needle
        print("✓ Ereignisbericht (HTML/druckbar) vollständig")
        assert "Leitungsbericht" in c.get("/report?range=6h").text
        print("✓ Zeitraum-Bericht")

        js = c.get("/api/events.json").json()
        assert any(x["id"] == wid for x in js["events"])
        rows = list(csv.reader(io.StringIO(c.get("/api/events.csv").text), delimiter=";"))
        assert rows[0][0] == "id" and len(rows) >= 3
        srows = c.get("/api/samples.csv?range=1h").text.splitlines()
        assert srows[0].startswith("zeit_iso;ts;ok") and len(srows) > 10
        assert c.get(f"/api/events/{wid}/export.json").status_code == 200
        print(f"✓ Exporte: events.json ({len(js['events'])}), events.csv ({len(rows) - 1}), samples.csv ({len(srows) - 1})")

        httpx.post(f"http://127.0.0.1:{mock_port}/mock/deny", params={"actions": "DeviceInfo#GetInfo"})
        n0 = c.get("/healthz").json()["last_poll"]
        wait_for(lambda: c.get("/healthz").json()["last_poll"] > n0 + 2, 20, "Abfrage mit gesperrtem DeviceInfo")
        h = c.get("/healthz").json()
        assert h["last_error"] is None, h
        assert c.get("/api/status").json()["current"]["dsl_status"] == "Up"
        httpx.post(f"http://127.0.0.1:{mock_port}/mock/deny")
        print("✓ UPnPError 606 bei DeviceInfo#GetInfo bricht die Abfrage nicht ab")

        dbg = c.get("/api/debug/last-poll").json()
        assert dbg["last_poll"]["raw"]["dsl_info"] and dbg["last_poll"]["raw"]["sync_reason"], dbg
        assert dbg["status"]["modem_only"] is False
        print("✓ Debug-Endpunkt liefert Rohdaten und Sync-Bewertung")

        m = c.post("/api/events/manual", json={"note": "test"}).json()
        assert m["type"] == "manual"
        print("✓ Manueller Snapshot")
        assert "Fritz!Analyze" in c.get("/").text
        print("\nAlle E2E-Tests bestanden.")
        ok = True
    finally:
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
        if not ok:
            print("---- Server-Log ----\n" + out[-6000:])
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
