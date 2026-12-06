"""Mock-FRITZ!Box 7530: simuliert eine VDSL2-Leitung (17a, Vectoring) und spricht
TR-064 (SOAP + Digest-Auth), login_sid.lua (PBKDF2) und data.lua wie das Original.

Eigenständig startbar:  python -m app.mock_fritzbox  (Port 49999, Benutzer/Passwort: mock/mock)
Steuerung:  POST /mock/resync            -> sofortiger Resync (~60 s Sync-Verlust)
            POST /mock/outage?seconds=N  -> DSL für N Sekunden down
            POST /mock/deny?actions=DeviceInfo#GetInfo,...  -> diese Aktionen liefern HTTP 500 /
                 UPnPError 606 (fehlende Rechte); leer = zurücksetzen. Start-Vorgabe: MOCK_TR064_DENY
            POST /mock/quirks?dsl_status=Initializing&modem_only=true  -> NewStatus trotz Sync /
                 Modembetrieb (PPP/IP: UPnPError 401). Start-Vorgabe: MOCK_DSL_STATUS, MOCK_MODEM_ONLY
            GET  /mock/state
"""
from __future__ import annotations

import hashlib
import math
import os
import random
import re
import secrets
import time
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

STEP = 10.0


class LineSim:
    def __init__(self, t: float, resync_per_day: float = 3.0, seed: int | None = None):
        self.rng = random.Random(seed)
        self.t = t
        self.boot_t = t - 86400 * 9.3
        self.resync_per_day = resync_per_day
        self.link_retrain = 2
        self.init_errors = 0
        self.lof = 0
        self.resyncs_since_boot = 2
        self.down_until = 0.0
        self.forced_down_until = 0.0
        self.pending_sync = False
        self.bytes_rx = 812_345_678_901.0
        self.bytes_tx = 98_765_432_101.0
        self.snr_ds, self.snr_us = 9.5, 8.5
        # Nachstellen realer 7530-Eigenheiten: NewStatus trotz Sync z. B. "Initializing";
        # Modembetrieb (Einwahl macht der Router dahinter) -> PPP/IP-Aktionen liefern UPnPError 401
        self.status_quirk: str | None = os.getenv("MOCK_DSL_STATUS") or None
        self.modem_only = os.getenv("MOCK_MODEM_ONLY", "").lower() in ("1", "true", "yes", "ja", "on")
        self._sync(initial=True)

    # ---- Leitungsmodell ----
    def _noise(self, t: float) -> float:
        """Störpegel 0..1: Abendspitze (Crosstalk/Nachbarn) + Zufall."""
        hour = (time.localtime(t).tm_hour + time.localtime(t).tm_min / 60.0)
        evening = math.exp(-((hour - 20.5) ** 2) / 6.0)
        return max(0.0, min(1.0, 0.25 + 0.55 * evening + self.rng.gauss(0, 0.06)))

    def _sync(self, initial: bool = False) -> None:
        n = self._noise(self.t)
        self.sync_t = self.t
        self.ppp_t = self.t + (0 if initial else self.rng.uniform(15, 35))
        self.ds_rate = int(116_790 - n * self.rng.uniform(0, 9000)) // 10 * 10
        self.us_rate = int(46_719 - n * self.rng.uniform(0, 3000)) // 10 * 10
        self.ds_att, self.us_att = 14.2 + self.rng.uniform(-0.2, 0.2), 9.6 + self.rng.uniform(-0.2, 0.2)
        self.crc_ds = self.crc_us = self.fec_ds = self.fec_us = 0.0
        self.hec_ds = self.hec_us = 0.0
        self.es = self.ses = 0.0
        if initial:
            self.sync_t = self.t - 86400 * 2.1
            self.ppp_t = self.sync_t + 22

    def _drop(self, duration: float) -> None:
        self.down_until = self.t + duration
        self.pending_sync = True
        self.link_retrain += 1
        self.resyncs_since_boot += 1
        if self.rng.random() < 0.4:
            self.lof += 1
        if duration > 120:
            self.init_errors += 1

    def is_up(self) -> bool:
        return self.t >= self.down_until and self.t >= self.forced_down_until

    def step(self, dt: float) -> None:
        self.t += dt
        if not self.is_up():
            return
        if self.pending_sync:
            self.pending_sync = False
            self._sync()
        n = self._noise(self.t)
        self.snr_ds = round(10.0 - 4.5 * n + self.rng.gauss(0, 0.25), 1)
        self.snr_us = round(9.0 - 2.0 * n + self.rng.gauss(0, 0.2), 1)
        burst = 1.0 if self.rng.random() > 0.004 else self.rng.uniform(40, 400)
        crc = self.rng.expovariate(1.0) * dt * (0.002 + 0.06 * n ** 3) * burst
        self.crc_ds += round(crc)
        self.crc_us += round(crc * 0.3 * self.rng.random())
        self.fec_ds += round(dt * (6 + 90 * n ** 2) * self.rng.uniform(0.5, 1.5))
        self.fec_us += round(dt * (1 + 12 * n ** 2) * self.rng.uniform(0.5, 1.5))
        self.es += min(dt, round(crc * 0.7))
        self.ses += min(dt, round(crc * 0.05)) if burst > 1 else 0
        self.bytes_rx += dt * self.rng.uniform(0.2e6, 4e6) * (0.5 + n)
        self.bytes_tx += dt * self.rng.uniform(0.05e6, 0.6e6)
        p = self.resync_per_day * dt / 86400.0 * (0.4 + 2.5 * n ** 3)
        if self.snr_ds < 5.0 or self.rng.random() < p:
            self._drop(self.rng.uniform(35, 80) if self.rng.random() < 0.75 else self.rng.uniform(180, 600))

    def advance_to(self, t: float) -> None:
        while self.t + STEP <= t:
            self.step(STEP)
        if t > self.t:
            self.step(t - self.t)

    # ---- Protokollsicht ----
    def tr064(self, service: str, action: str) -> dict[str, Any]:
        up = self.is_up()
        ppp_up = up and self.t >= self.ppp_t
        svc = service.rsplit(":", 2)[-2] if ":" in service else service
        if svc == "DeviceInfo":
            return {"NewManufacturerName": "AVM", "NewModelName": "FRITZ!Box 7530 (Mock)",
                    "NewSerialNumber": "MOCK7530000001", "NewSoftwareVersion": "164.07.57",
                    "NewHardwareVersion": "FRITZ!Box 7530", "NewUpTime": int(self.t - self.boot_t)}
        if svc == "WANDSLInterfaceConfig" and action == "GetInfo":
            status = (self.status_quirk or "Up") if up else ("Initializing" if self.pending_sync else "NoSignal")
            return {"NewEnable": 1, "NewStatus": status,
                    "NewDataPath": "Fast", "NewUpstreamCurrRate": self.us_rate if up else 0,
                    "NewDownstreamCurrRate": self.ds_rate if up else 0,
                    "NewUpstreamMaxRate": int(self.us_rate * 1.08 + self.snr_us * 120) if up else 0,
                    "NewDownstreamMaxRate": int(self.ds_rate * 1.12 + self.snr_ds * 700) if up else 0,
                    "NewUpstreamNoiseMargin": int(self.snr_us * 10) if up else 0,
                    "NewDownstreamNoiseMargin": int(self.snr_ds * 10) if up else 0,
                    "NewUpstreamAttenuation": int(self.us_att * 10) if up else 0,
                    "NewDownstreamAttenuation": int(self.ds_att * 10) if up else 0,
                    "NewATURVendor": "4244434d", "NewATURCountry": "0400",
                    "NewUpstreamPower": 72 if up else 0, "NewDownstreamPower": 145 if up else 0}
        if svc == "WANDSLInterfaceConfig" and action == "GetStatisticsTotal":
            return {"NewReceiveBlocks": 0, "NewTransmitBlocks": 0, "NewCellDelin": 0,
                    "NewLinkRetrain": self.link_retrain, "NewInitErrors": self.init_errors,
                    "NewInitTimeouts": 0, "NewLossOfFraming": self.lof,
                    "NewErroredSecs": int(self.es), "NewSeverelyErroredSecs": int(self.ses),
                    "NewFECErrors": int(self.fec_ds), "NewATUCFECErrors": int(self.fec_us),
                    "NewHECErrors": int(self.hec_ds), "NewATUCHECErrors": int(self.hec_us),
                    "NewCRCErrors": int(self.crc_ds), "NewATUCCRCErrors": int(self.crc_us)}
        if svc == "WANDSLLinkConfig":
            return {"NewEnable": 1, "NewLinkType": "PPPoE", "NewLinkStatus": "Up" if up else "Down",
                    "NewDestinationAddress": "NONE", "NewATMEncapsulation": "LLC"}
        if svc == "WANCommonInterfaceConfig" and action == "GetCommonLinkProperties":
            return {"NewWANAccessType": "DSL", "NewLayer1UpstreamMaxBitRate": self.us_rate * 1000 if up else 0,
                    "NewLayer1DownstreamMaxBitRate": self.ds_rate * 1000 if up else 0,
                    "NewPhysicalLinkStatus": "Up" if up else "Down"}
        if svc == "WANCommonInterfaceConfig" and action == "GetTotalBytesReceived":
            return {"NewTotalBytesReceived": int(self.bytes_rx)}
        if svc == "WANCommonInterfaceConfig" and action == "GetTotalBytesSent":
            return {"NewTotalBytesSent": int(self.bytes_tx)}
        if svc in ("WANPPPConnection", "WANIPConnection") and self.modem_only:
            raise KeyError(f"{service}#{action}")
        if svc == "WANPPPConnection":
            return {"NewEnable": 1, "NewConnectionStatus": "Connected" if ppp_up else "Disconnected",
                    "NewUptime": int(self.t - self.ppp_t) if ppp_up else 0,
                    "NewLastConnectionError": "ERROR_NONE" if ppp_up else "ERROR_NO_CARRIER",
                    "NewExternalIPAddress": "203.0.113.42" if ppp_up else "0.0.0.0",
                    "NewConnectionType": "IP_Routed", "NewUserName": "mock@t-online.de"}
        raise KeyError(f"{service}#{action}")

    def datalua(self, page: str) -> dict[str, Any]:
        up = self.is_up()
        if page == "dslOv":
            return {"pid": "dslOv", "data": {"general": [
                {"text": "DSL-Standard", "val": "VDSL2" if up else "-"},
                {"text": "Leitungsprofil", "val": "17a" if up else "-"},
                {"text": "Vectoring", "val": "full" if up else "-"},
                {"text": "Verbindungsdauer (s)", "val": int(self.t - self.sync_t) if up else 0},
                {"text": "DSLAM-Hersteller", "val": "Broadcom (BDCM)"},
            ]}}
        if page == "dslStat":
            return {"pid": "dslStat", "data": {
                "negotiatedValues": [
                    {"text": "Aktuelle Datenrate", "ds": self.ds_rate if up else 0, "us": self.us_rate if up else 0},
                    {"text": "Störabstandsmarge (dB)", "ds": self.snr_ds if up else 0, "us": self.snr_us if up else 0},
                ],
                "errorCounters": [
                    {"text": "Fehlerhafte Sekunden (ES)", "ds": int(self.es), "us": 0},
                    {"text": "Stark fehlerhafte Sekunden (SES)", "ds": int(self.ses), "us": 0},
                    {"text": "CRC-Fehler", "ds": int(self.crc_ds), "us": int(self.crc_us)},
                    {"text": "FEC-Fehler", "ds": int(self.fec_ds), "us": int(self.fec_us)},
                    {"text": "HEC-Fehler", "ds": int(self.hec_ds), "us": int(self.hec_us)},
                ],
                "general": [{"text": "Resynchronisationen", "val": self.resyncs_since_boot}],
            }}
        return {"pid": page, "data": {}}

    def raw_snapshot(self) -> dict[str, Any]:
        """Gleiche Struktur wie FritzClient.snapshot()['raw'] – für das Vorbefüllen der Historie."""
        S = "urn:dslforum-org:service:"
        return {
            "device": self.tr064(S + "DeviceInfo:1", "GetInfo"),
            "dsl_info": self.tr064(S + "WANDSLInterfaceConfig:1", "GetInfo"),
            "dsl_stats": self.tr064(S + "WANDSLInterfaceConfig:1", "GetStatisticsTotal"),
            "dsl_link": self.tr064(S + "WANDSLLinkConfig:1", "GetInfo"),
            "wan_common": self.tr064(S + "WANCommonInterfaceConfig:1", "GetCommonLinkProperties"),
            "wan_bytes_rx": self.tr064(S + "WANCommonInterfaceConfig:1", "GetTotalBytesReceived"),
            "wan_bytes_tx": self.tr064(S + "WANCommonInterfaceConfig:1", "GetTotalBytesSent"),
            "ppp": {} if self.modem_only else self.tr064(S + "WANPPPConnection:1", "GetInfo"),
            "datalua_dslStat": self.datalua("dslStat"),
            "datalua_dslOv": self.datalua("dslOv"),
        }


SERVICES = [
    ("DeviceInfo", "deviceinfo"), ("WANDSLInterfaceConfig", "wandslifconfig1"),
    ("WANDSLLinkConfig", "wandsllinkconfig1"), ("WANCommonInterfaceConfig", "wancommonifconfig1"),
    ("WANPPPConnection", "wanpppconn1"), ("WANIPConnection", "wanipconnection1"),
]
TR64DESC = (
    '<?xml version="1.0"?><root xmlns="urn:dslforum-org:device-1-0"><device>'
    "<deviceType>urn:dslforum-org:device:InternetGatewayDevice:1</deviceType>"
    "<friendlyName>FRITZ!Box 7530 (Mock)</friendlyName><serviceList>"
    + "".join(
        f"<service><serviceType>urn:dslforum-org:service:{n}:1</serviceType>"
        f"<serviceId>urn:{n}-com:serviceId:{n}1</serviceId><controlURL>/upnp/control/{u}</controlURL>"
        f"<eventSubURL>/upnp/control/{u}</eventSubURL><SCPDURL>/{u}SCPD.xml</SCPDURL></service>"
        for n, u in SERVICES
    )
    + "</serviceList></device></root>"
)


def soap_fault(code: int, description: str) -> Response:
    xml = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
           's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body><s:Fault>'
           "<faultcode>s:Client</faultcode><faultstring>UPnPError</faultstring><detail>"
           '<UPnPError xmlns="urn:dslforum-org:control-1-0">'
           f"<errorCode>{code}</errorCode><errorDescription>{description}</errorDescription>"
           "</UPnPError></detail></s:Fault></s:Body></s:Envelope>")
    return Response(xml, status_code=500, media_type='text/xml; charset="utf-8"')


def _parse_deny(spec: str) -> set[str]:
    return {x.strip() for x in spec.split(",") if x.strip()}


def create_app(sim: LineSim, user: str = "mock", password: str = "mock", deny: str | None = None) -> FastAPI:
    """deny: kommaseparierte Liste "Dienst#Aktion" (z. B. "DeviceInfo#GetInfo"), die wie bei einem
    FRITZ!Box-Benutzer ohne ausreichende Rechte mit HTTP 500 / UPnPError 606 antworten."""
    app = FastAPI(title="Mock FRITZ!Box 7530")
    realm = "F!Box SOAP-Auth"
    nonces: set[str] = set()
    sids: set[str] = set()
    denied = _parse_deny(os.getenv("MOCK_TR064_DENY", "") if deny is None else deny)
    salt1, salt2, it1, it2 = secrets.token_hex(16), secrets.token_hex(16), 1000, 100

    def sync() -> None:
        sim.advance_to(time.time())

    def check_digest(req: Request) -> bool:
        h = req.headers.get("authorization", "")
        if not h.startswith("Digest "):
            return False
        p = dict(re.findall(r'(\w+)="?([^",]+)"?', h[7:]))
        if p.get("username") != user or p.get("nonce") not in nonces:
            return False
        ha1 = hashlib.md5(f"{user}:{realm}:{password}".encode()).hexdigest()
        ha2 = hashlib.md5(f"{req.method}:{p.get('uri')}".encode()).hexdigest()
        if p.get("qop"):
            exp = hashlib.md5(f"{ha1}:{p['nonce']}:{p['nc']}:{p['cnonce']}:{p['qop']}:{ha2}".encode()).hexdigest()
        else:
            exp = hashlib.md5(f"{ha1}:{p['nonce']}:{ha2}".encode()).hexdigest()
        return secrets.compare_digest(exp, p.get("response", ""))

    @app.get("/tr64desc.xml")
    def desc() -> Response:
        return Response(TR64DESC, media_type="text/xml")

    @app.post("/upnp/control/{name}")
    async def control(name: str, req: Request) -> Response:
        if not check_digest(req):
            nonce = secrets.token_hex(8)
            nonces.add(nonce)
            return Response(status_code=401, headers={
                "WWW-Authenticate": f'Digest realm="{realm}", nonce="{nonce}", algorithm=MD5, qop="auth"'})
        sync()
        service, _, action = req.headers.get("soapaction", "").strip('"').partition("#")
        svc = service.rsplit(":", 2)[-2] if service.count(":") >= 2 else service
        if f"{svc}#{action}" in denied or svc in denied:
            return soap_fault(606, "Action Not Authorized")
        try:
            vals = sim.tr064(service, action)
        except KeyError:
            return soap_fault(401, "Invalid Action")
        body = "".join(f"<{k}>{v}</{k}>" for k, v in vals.items())
        xml = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
               f'<u:{action}Response xmlns:u="{service}">{body}</u:{action}Response></s:Body></s:Envelope>')
        return Response(xml, media_type="text/xml")

    @app.api_route("/login_sid.lua", methods=["GET", "POST"])
    async def login(req: Request) -> Response:
        sid = "0000000000000000"
        if req.method == "POST":
            form = await req.form()
            h1 = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt1), it1)
            h2 = hashlib.pbkdf2_hmac("sha256", h1, bytes.fromhex(salt2), it2)
            if form.get("username") == user and form.get("response") == f"{salt2}${h2.hex()}":
                sid = secrets.token_hex(8)
                sids.add(sid)
        xml = (f"<?xml version='1.0' encoding='utf-8'?><SessionInfo><SID>{sid}</SID>"
               f"<Challenge>2${it1}${salt1}${it2}${salt2}</Challenge><BlockTime>0</BlockTime>"
               f"<Rights></Rights><Users><User last='1'>{user}</User></Users></SessionInfo>")
        return Response(xml, media_type="text/xml")

    @app.post("/data.lua")
    async def data(req: Request) -> Response:
        form = await req.form()
        if form.get("sid") not in sids:
            return Response("<html>login</html>", status_code=403, media_type="text/html")
        sync()
        return JSONResponse(sim.datalua(str(form.get("page"))))

    @app.post("/mock/resync")
    def resync() -> dict:
        sync()
        sim._drop(60)
        return {"ok": True, "down_until": sim.down_until}

    @app.post("/mock/outage")
    def outage(seconds: int = 120) -> dict:
        sync()
        sim._drop(seconds)
        return {"ok": True, "down_until": sim.down_until}

    @app.post("/mock/deny")
    def set_deny(actions: str = "") -> dict:
        denied.clear()
        denied.update(_parse_deny(actions))
        return {"ok": True, "denied": sorted(denied)}

    @app.post("/mock/quirks")
    def quirks(dsl_status: str = "", modem_only: bool | None = None) -> dict:
        sim.status_quirk = dsl_status or None
        if modem_only is not None:
            sim.modem_only = modem_only
        return {"ok": True, "dsl_status": sim.status_quirk, "modem_only": sim.modem_only}

    @app.get("/mock/state")
    def state() -> dict:
        sync()
        return {"t": sim.t, "up": sim.is_up(), "ds_rate": sim.ds_rate, "us_rate": sim.us_rate,
                "snr_ds": getattr(sim, "snr_ds", None), "link_retrain": sim.link_retrain}

    return app


if __name__ == "__main__":
    import uvicorn

    s = LineSim(time.time(), float(os.getenv("MOCK_RESYNC_PER_DAY", "3")))
    s.advance_to(time.time() + 1)
    uvicorn.run(create_app(s), host="0.0.0.0", port=int(os.getenv("MOCK_PORT", "49999")))
