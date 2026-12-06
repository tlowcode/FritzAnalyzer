"""FRITZ!Box client: TR-064 (SOAP, Digest-Auth) plus optional data.lua (web UI JSON)."""
from __future__ import annotations

import hashlib
import logging
import re
import time
import xml.etree.ElementTree as ET
from typing import Any

import httpx

from .config import Settings

log = logging.getLogger("fritz")

DEFAULT_CONTROL_URLS = {
    "urn:dslforum-org:service:DeviceInfo:1": "/upnp/control/deviceinfo",
    "urn:dslforum-org:service:WANDSLInterfaceConfig:1": "/upnp/control/wandslifconfig1",
    "urn:dslforum-org:service:WANDSLLinkConfig:1": "/upnp/control/wandsllinkconfig1",
    "urn:dslforum-org:service:WANCommonInterfaceConfig:1": "/upnp/control/wancommonifconfig1",
    "urn:dslforum-org:service:WANPPPConnection:1": "/upnp/control/wanpppconn1",
    "urn:dslforum-org:service:WANIPConnection:1": "/upnp/control/wanipconnection1",
}

SID_NONE = "0000000000000000"


class FritzError(Exception):
    pass


class FritzAuthError(FritzError):
    """401: falsche Zugangsdaten – betrifft alle Aktionen, daher Abbruch der Abfrage."""


UPNP_ERROR_HINTS = {
    "401": "Aktion wird von dieser FRITZ!Box/FRITZ!OS nicht unterstützt",
    "402": "ungültige Argumente",
    "501": "Aktion fehlgeschlagen (Dienst im aktuellen Betriebsmodus nicht aktiv?)",
    "606": "keine Berechtigung – Benutzer braucht das Recht „FRITZ!Box Einstellungen“",
    "714": "kein Eintrag vorhanden",
    "820": "interner Fehler der FRITZ!Box",
}


class Tr064Fault(FritzError):
    """SOAP-Fault (meist HTTP 500) einer einzelnen TR-064-Aktion."""

    def __init__(self, service: str, action: str, status: int, code: str | None, description: str | None):
        self.service, self.action, self.status = service, action, status
        self.code, self.description = code, description
        svc = service.rsplit(":", 2)[-2] if service.count(":") >= 2 else service
        self.key = f"{svc}#{action}"
        detail = f"UPnPError {code} {description or ''}".strip() if code else "kein UPnP-Fehlercode"
        hint = UPNP_ERROR_HINTS.get(code or "")
        super().__init__(f"TR-064 {self.key}: HTTP {status} ({detail}{' – ' + hint if hint else ''})")


def parse_soap_fault(content: bytes) -> tuple[str | None, str | None]:
    """errorCode/errorDescription aus einem UPnP-SOAP-Fault; (None, None) wenn nicht lesbar."""
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        text = content.decode("utf-8", "replace")
        m = re.search(r"errorCode>\s*(\d+)", text) or re.search(r"UPnPError\s+(\d+)", text)
        d = re.search(r"errorDescription>([^<]*)<", text)
        return (m.group(1) if m else None, d.group(1).strip() if d else None)
    code = desc = None
    for el in root.iter():
        tag = _strip_ns(el.tag)
        if tag == "errorCode":
            code = (el.text or "").strip() or None
        elif tag == "errorDescription":
            desc = (el.text or "").strip() or None
        elif tag == "faultstring" and desc is None and (el.text or "").strip() not in ("", "UPnPError"):
            desc = el.text.strip()
    return code, desc


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1]


def _num(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        m = re.search(r"-?\d+(?:[.,]\d+)?", str(v))
        return float(m.group(0).replace(",", ".")) if m else None


class FritzClient:
    def __init__(self, s: Settings):
        self.s = s
        self.base = f"http://{s.fritz_host}:{s.tr064_port}"
        self.web = f"http://{s.fritz_host}" + ("" if s.web_port == 80 else f":{s.web_port}")
        self.http = httpx.AsyncClient(timeout=s.request_timeout)
        self.auth = httpx.DigestAuth(s.fritz_user, s.fritz_password) if s.fritz_user or s.fritz_password else None
        self.control_urls: dict[str, str] = {}
        self.sid: str | None = None
        self.datalua_ok: bool | None = None
        self.datalua_retry_at = 0.0
        self.discovered = False
        self.faults: dict[str, str] = {}
        self._poll_faults: dict[str, str] = {}
        self.modem_only: bool | None = {"true": True, "1": True, "yes": True, "ja": True, "on": True,
                                        "false": False, "0": False, "no": False, "nein": False, "off": False
                                        }.get(s.modem_only)
        self.last_raw: dict[str, Any] | None = None
        self.last_sync: str | None = None

    async def close(self) -> None:
        await self.http.aclose()

    # ---------------- TR-064 ----------------
    async def discover(self) -> None:
        try:
            r = await self.http.get(f"{self.base}/tr64desc.xml")
            r.raise_for_status()
            root = ET.fromstring(r.content)
            urls = {}
            for svc in root.iter():
                if _strip_ns(svc.tag) != "service":
                    continue
                fields = {_strip_ns(c.tag): (c.text or "").strip() for c in svc}
                if fields.get("serviceType") and fields.get("controlURL"):
                    urls.setdefault(fields["serviceType"], fields["controlURL"])
            self.control_urls = urls
            self.discovered = bool(urls)
            wanted = [s.rsplit(":", 2)[-2] for s in DEFAULT_CONTROL_URLS]
            have = [s for s in wanted if any(f":{s}:" in k for k in urls)]
            log.info("TR-064: %d Dienste gefunden (genutzt: %s)", len(urls), ", ".join(have) or "keine")
        except Exception as e:  # noqa: BLE001
            log.warning("TR-064 Discovery fehlgeschlagen (%s), nutze Standard-URLs", e)
            self.control_urls = {}

    async def soap(self, service: str, action: str, **args: Any) -> dict[str, str]:
        if not self.control_urls:
            await self.discover()
        url = self.control_urls.get(service)
        if not url and not self.discovered:
            url = DEFAULT_CONTROL_URLS.get(service)
        if not url:
            raise FritzError(f"Dienst {service} nicht verfügbar")
        arg_xml = "".join(f"<{k}>{v}</{k}>" for k, v in args.items())
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
            f'<s:Body><u:{action} xmlns:u="{service}">{arg_xml}</u:{action}></s:Body></s:Envelope>'
        )
        headers = {"Content-Type": 'text/xml; charset="utf-8"', "SOAPAction": f'"{service}#{action}"'}
        r = await self.http.post(self.base + url, content=body, headers=headers, auth=self.auth)
        if log.isEnabledFor(logging.DEBUG):
            log.debug("TR-064 %s#%s → HTTP %d: %s", service.rsplit(":", 2)[-2], action, r.status_code, r.text)
        if r.status_code == 401:
            raise FritzAuthError("TR-064: Anmeldung fehlgeschlagen (401) – Benutzer/Passwort prüfen")
        if r.status_code >= 400:
            code, desc = parse_soap_fault(r.content)
            raise Tr064Fault(service, action, r.status_code, code, desc)
        root = ET.fromstring(r.content)
        out: dict[str, str] = {}
        for el in root.iter():
            if _strip_ns(el.tag).endswith("Response"):
                for c in el:
                    out[_strip_ns(c.tag)] = (c.text or "").strip()
        return out

    async def _try(self, service: str, action: str, quiet: bool = False) -> dict[str, str]:
        """Einzelne Aktion; Fehler (außer 401) liefern {} statt die ganze Abfrage abzubrechen.
        Fehler werden nur beim ersten Auftreten bzw. bei Änderung als Warnung geloggt (quiet: nur DEBUG)."""
        key = f"{service.rsplit(':', 2)[-2]}#{action}"
        try:
            out = await self.soap(service, action)
        except FritzAuthError:
            raise
        except Exception as e:  # noqa: BLE001
            msg = str(e) or e.__class__.__name__
            if quiet:
                log.debug("%s (erwartet im Modembetrieb)", msg)
                return {}
            self._poll_faults[key] = msg
            if self.faults.get(key) != msg:
                log.warning("%s", msg if isinstance(e, Tr064Fault) else f"TR-064 {key} fehlgeschlagen: {msg}")
            else:
                log.debug("%s", msg)
            self.faults[key] = msg
            return {}
        if self.faults.pop(key, None):
            log.info("TR-064 %s funktioniert wieder", key)
        return out

    # ---------------- data.lua ----------------
    async def login(self) -> str:
        r = await self.http.get(f"{self.web}/login_sid.lua", params={"version": "2"})
        root = ET.fromstring(r.content)
        sid = root.findtext("SID") or SID_NONE
        if sid != SID_NONE:
            return sid
        challenge = root.findtext("Challenge") or ""
        user = self.s.fritz_user or (root.findtext(".//User[@last='1']") or "")
        pw = self.s.fritz_password
        if challenge.startswith("2$"):
            _, it1, salt1, it2, salt2 = challenge.split("$")
            h1 = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt1), int(it1))
            h2 = hashlib.pbkdf2_hmac("sha256", h1, bytes.fromhex(salt2), int(it2))
            response = f"{salt2}${h2.hex()}"
        else:
            md5 = hashlib.md5(f"{challenge}-{pw}".encode("utf-16le")).hexdigest()
            response = f"{challenge}-{md5}"
        r = await self.http.post(
            f"{self.web}/login_sid.lua", params={"version": "2"}, data={"username": user, "response": response}
        )
        sid = ET.fromstring(r.content).findtext("SID") or SID_NONE
        if sid == SID_NONE:
            raise FritzError("data.lua: Anmeldung fehlgeschlagen")
        return sid

    async def datalua(self, page: str) -> dict | None:
        for attempt in range(2):
            if not self.sid:
                self.sid = await self.login()
            r = await self.http.post(
                f"{self.web}/data.lua", data={"xhr": "1", "sid": self.sid, "lang": "de", "page": page, "xhrId": "all"}
            )
            if r.status_code in (403, 303) or "login" in r.headers.get("content-type", "") or not r.text.strip().startswith("{"):
                self.sid = None
                continue
            if log.isEnabledFor(logging.DEBUG):
                log.debug("data.lua %s: %s", page, r.text)
            return r.json()
        return None

    async def _wan_connection(self, raw: dict[str, Any]) -> None:
        """PPP/IP-Verbindungsdaten. Im Modem-/Bridge-Betrieb (Einwahl macht ein Router dahinter)
        liefert die Box hier nichts Sinnvolles (z. B. UPnPError 401) – dann werden die Dienste übersprungen."""
        S = "urn:dslforum-org:service:"
        if self.modem_only:
            return
        probing = self.modem_only is None
        raw["ppp"] = await self._try(S + "WANPPPConnection:1", "GetInfo", quiet=probing)
        if not raw["ppp"]:
            raw["ip"] = await self._try(S + "WANIPConnection:1", "GetInfo", quiet=probing)
        if not probing:
            return
        conn = raw.get("ppp") or raw.get("ip") or {}
        status = str(conn.get("NewConnectionStatus") or "").lower()
        ctype = str(conn.get("NewConnectionType") or "").lower()
        if not conn or status == "unconfigured" or "bridged" in ctype:
            self.modem_only = True
            log.info("Modembetrieb erkannt (keine PPP-/IP-Verbindung auf der FRITZ!Box: %s) – "
                     "PPP/IP-Abfragen und PPP-Ereignisse entfallen. Erzwingen mit MODEM_ONLY=true/false.",
                     status or "Dienst liefert keine Daten")
            raw.pop("ppp", None)
            raw.pop("ip", None)
        else:
            self.modem_only = False
            log.info("Router-Betrieb erkannt (FRITZ!Box wählt sich selbst ein: %s)", conn.get("NewConnectionStatus"))

    # ---------------- Snapshot ----------------
    async def snapshot(self) -> dict[str, Any]:
        """Vollständiger Messpunkt. Rohdaten unter 'raw', normalisierte Werte als Top-Level-Keys."""
        t0 = time.time()
        raw: dict[str, Any] = {}
        self._poll_faults = {}
        S = "urn:dslforum-org:service:"
        raw["device"] = await self._try(S + "DeviceInfo:1", "GetInfo")
        raw["dsl_info"] = await self._try(S + "WANDSLInterfaceConfig:1", "GetInfo")
        raw["dsl_stats"] = await self._try(S + "WANDSLInterfaceConfig:1", "GetStatisticsTotal")
        raw["dsl_link"] = await self._try(S + "WANDSLLinkConfig:1", "GetInfo")
        raw["wan_common"] = await self._try(S + "WANCommonInterfaceConfig:1", "GetCommonLinkProperties")
        raw["wan_bytes_rx"] = await self._try(S + "WANCommonInterfaceConfig:1", "GetTotalBytesReceived")
        raw["wan_bytes_tx"] = await self._try(S + "WANCommonInterfaceConfig:1", "GetTotalBytesSent")
        await self._wan_connection(raw)
        if self._poll_faults:
            raw["tr064_errors"] = dict(self._poll_faults)
        raw["modem_only"] = self.modem_only
        self.last_raw = {"ts": t0, "raw": raw}
        if not raw["dsl_info"]:
            if self._poll_faults:
                raise FritzError("TR-064 liefert keine DSL-Daten – " + "; ".join(self._poll_faults.values()))
            raise FritzError("FRITZ!Box antwortet nicht auf TR-064")

        if self.s.use_datalua and time.time() >= self.datalua_retry_at:
            try:
                raw["datalua_dslStat"] = await self.datalua("dslStat")
                raw["datalua_dslOv"] = await self.datalua("dslOv")
                self.datalua_ok = True
            except Exception as e:  # noqa: BLE001
                log.warning("data.lua nicht verfügbar (%s) – nur TR-064, neuer Versuch in 10 min", e)
                self.datalua_ok = False
                self.sid = None
                self.datalua_retry_at = time.time() + 600
        snap = normalize(raw)
        snap["ts"] = t0
        snap["poll_ms"] = int((time.time() - t0) * 1000)
        snap["raw"] = raw
        reason = raw.get("sync_reason")
        if snap["dsl_sync"] != self.last_sync:
            log.info("DSL-Sync-Bewertung: %s (%s)", snap["dsl_sync"], reason)
            self.last_sync = snap["dsl_sync"]
        else:
            log.debug("DSL-Sync-Bewertung: %s (%s)", snap["dsl_sync"], reason)
        self.last_raw = {"ts": t0, "raw": raw, "normalized": {k: v for k, v in snap.items() if k != "raw"}}
        return snap


# ---------------- Normalisierung ----------------

def _datalua_values(obj: Any) -> dict[str, tuple[Any, Any]]:
    """Durchsucht data.lua-JSON nach Zeilen der Form {text/label: ..., ds: .., us: ..}."""
    found: dict[str, tuple[Any, Any]] = {}

    def walk(o: Any) -> None:
        if isinstance(o, dict):
            label = o.get("text") or o.get("label") or o.get("name") or o.get("title")
            ds = o.get("ds", o.get("downstream", o.get("rx")))
            us = o.get("us", o.get("upstream", o.get("tx")))
            if isinstance(label, str) and (ds is not None or us is not None or "val" in o or "value" in o):
                if ds is None and us is None:
                    ds = o.get("val", o.get("value"))
                found[label.strip().lower()] = (ds, us)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(obj)
    return found


def _pick(vals: dict[str, tuple[Any, Any]], *needles: str, exclude: tuple[str, ...] = ()) -> tuple[Any, Any]:
    for label, v in vals.items():
        if all(n in label for n in needles) and not any(x in label for x in exclude):
            return v
    return (None, None)


def normalize(raw: dict[str, Any]) -> dict[str, Any]:
    dev, info, st = raw.get("device", {}), raw.get("dsl_info", {}), raw.get("dsl_stats", {})
    link, common, ppp = raw.get("dsl_link", {}), raw.get("wan_common", {}), raw.get("ppp") or raw.get("ip") or {}

    def tenth(v: Any) -> float | None:
        n = _num(v)
        return round(n / 10.0, 1) if n is not None else None

    s: dict[str, Any] = {
        "ok": 1,
        "model": dev.get("NewModelName"),
        "firmware": dev.get("NewSoftwareVersion"),
        "serial": dev.get("NewSerialNumber"),
        "box_uptime": _num(dev.get("NewUpTime")),
        "dsl_status": info.get("NewStatus") or None,
        "link_status": link.get("NewLinkStatus") or common.get("NewPhysicalLinkStatus") or None,
        "conn_status": ppp.get("NewConnectionStatus") or None,
        "ppp_uptime": _num(ppp.get("NewUptime")),
        "last_conn_error": ppp.get("NewLastConnectionError") or None,
        "ds_rate": _num(info.get("NewDownstreamCurrRate")),
        "us_rate": _num(info.get("NewUpstreamCurrRate")),
        "ds_max": _num(info.get("NewDownstreamMaxRate")),
        "us_max": _num(info.get("NewUpstreamMaxRate")),
        "ds_snr": tenth(info.get("NewDownstreamNoiseMargin")),
        "us_snr": tenth(info.get("NewUpstreamNoiseMargin")),
        "ds_att": tenth(info.get("NewDownstreamAttenuation")),
        "us_att": tenth(info.get("NewUpstreamAttenuation")),
        "ds_power": tenth(info.get("NewDownstreamPower")),
        "us_power": tenth(info.get("NewUpstreamPower")),
        "dslam_vendor": info.get("NewATURVendor") or None,
        "line_mode": info.get("NewStandardUsed") or info.get("NewModulationType") or None,
        "crc_ds": _num(st.get("NewCRCErrors")),
        "crc_us": _num(st.get("NewATUCCRCErrors")),
        "fec_ds": _num(st.get("NewFECErrors")),
        "fec_us": _num(st.get("NewATUCFECErrors")),
        "hec_ds": _num(st.get("NewHECErrors")),
        "hec_us": _num(st.get("NewATUCHECErrors")),
        "es": _num(st.get("NewErroredSecs")),
        "ses": _num(st.get("NewSeverelyErroredSecs")),
        "link_retrain": _num(st.get("NewLinkRetrain")),
        "init_errors": _num(st.get("NewInitErrors")),
        "loss_of_framing": _num(st.get("NewLossOfFraming")),
        "bytes_rx": _num(raw.get("wan_bytes_rx", {}).get("NewTotalBytesReceived")),
        "bytes_tx": _num(raw.get("wan_bytes_tx", {}).get("NewTotalBytesSent")),
        "dsl_uptime": None,
        "profile": None,
        "vectoring": None,
        "resyncs_box": None,
    }

    # data.lua ergänzt/überschreibt Werte, die TR-064 auf vielen FRITZ!OS-Versionen nicht (korrekt) liefert
    vals = {}
    for key in ("datalua_dslStat", "datalua_dslOv"):
        if raw.get(key):
            vals.update(_datalua_values(raw[key]))
    if vals:
        def setpair(kd: str, ku: str, *needles: str) -> None:
            ds, us = _pick(vals, *needles)
            if _num(ds) is not None:
                s[kd] = _num(ds)
            if ku and _num(us) is not None:
                s[ku] = _num(us)

        setpair("crc_ds", "crc_us", "crc")
        setpair("fec_ds", "fec_us", "fec")
        setpair("hec_ds", "hec_us", "hec")
        es = _pick(vals, "errored seconds", exclude=("severely",))[0] or _pick(
            vals, "fehlerhafte sekunden", exclude=("stark",)
        )[0]
        ses = _pick(vals, "severely")[0] or _pick(vals, "stark fehlerhafte")[0]
        if _num(es) is not None:
            s["es"] = _num(es)
        if _num(ses) is not None:
            s["ses"] = _num(ses)
        res = _pick(vals, "resync")[0] or _pick(vals, "neusynchron")[0]
        if _num(res) is not None:
            s["resyncs_box"] = _num(res)
        prof = _pick(vals, "profil")[0] or _pick(vals, "profile")[0]
        if prof:
            s["profile"] = str(prof)
        vec = _pick(vals, "vectoring")[0]
        if vec is not None:
            s["vectoring"] = str(vec)
        mode = _pick(vals, "dsl-standard")[0] or _pick(vals, "modulation")[0] or _pick(vals, "standard")[0]
        if mode:
            s["line_mode"] = str(mode)
        up = _pick(vals, "verbindungsdauer")[0] or _pick(vals, "dsl-synchron")[0] or _pick(vals, "line uptime")[0]
        if _num(up) is not None:
            s["dsl_uptime"] = _num(up)

    v = s["dslam_vendor"]
    if v and re.fullmatch(r"(?:[0-9a-fA-F]{2}){2,8}", v):
        txt = bytes.fromhex(v).decode("ascii", "ignore")
        if txt.isprintable() and txt.strip():
            s["dslam_vendor"] = txt.strip()

    if s["dsl_status"] is None and s["ds_rate"] is None:
        s["ok"] = 0
    dl_rate = _num((_pick(vals, "aktuelle datenrate")[0] or _pick(vals, "current data rate")[0]) if vals else None)
    sync, reason = derive_sync(
        info.get("NewStatus"), s["ds_rate"], link.get("NewLinkStatus"), common.get("NewPhysicalLinkStatus"),
        s["dsl_uptime"], dl_rate,
    )
    raw["sync_reason"] = reason
    s["dsl_sync"] = sync
    s["dsl_status_box"] = s["dsl_status"]
    if sync == "up":
        s["dsl_status"] = "Up"
    elif sync == "down" and str(s["dsl_status"] or "").lower() == "up":
        s["dsl_status"] = "Down"
    return s


DSL_DOWN_STATES = ("nosignal", "down", "error", "disabled", "nolink")


def derive_sync(status: Any, ds_rate: float | None, link: Any, phys: Any,
                dl_uptime: float | None, dl_rate: float | None) -> tuple[str, str]:
    """DSL-Synchronisation aus mehreren Quellen: 'up', 'down' oder 'unknown' (widersprüchlich) + Begründung.

    WANDSLInterfaceConfig.NewStatus ist auf manchen FRITZ!OS-Versionen bzw. im Modembetrieb unzuverlässig
    (z. B. dauerhaft "Initializing" trotz Sync). Deshalb zählen Rate > 0, WANDSLLinkConfig.NewLinkStatus,
    WANCommonInterfaceConfig.NewPhysicalLinkStatus und data.lua (Verbindungsdauer/Datenrate) mit."""
    st = str(status or "").strip().lower()
    signals = {
        "NewStatus": status, "Rate↓": ds_rate, "LinkStatus": link, "PhysicalLinkStatus": phys,
        "data.lua-Dauer": dl_uptime, "data.lua-Rate": dl_rate,
    }
    desc = ", ".join(f"{k}={v}" for k, v in signals.items() if v not in (None, ""))
    ups, downs = [], []
    for name, val in (("LinkStatus", link), ("PhysicalLinkStatus", phys)):
        v = str(val or "").strip().lower()
        if v == "up":
            ups.append(name)
        elif v in DSL_DOWN_STATES:
            downs.append(name)
    for name, val in (("data.lua-Dauer", dl_uptime), ("data.lua-Rate", dl_rate)):
        if val is not None:
            (ups if val > 0 else downs).append(name)
    rate_up = ds_rate is not None and ds_rate > 0
    if st == "up" and rate_up:
        return "up", f"NewStatus=Up und Rate>0 ({desc})"
    if st == "up" and ds_rate is None and not downs:
        return "up", f"NewStatus=Up, keine Rate geliefert ({desc})"
    if rate_up and (ups or not downs) and st not in DSL_DOWN_STATES:
        return "up", f"Rate>0{', bestätigt durch ' + '/'.join(ups) if ups else ''}; NewStatus={status} ignoriert ({desc})"
    if not rate_up and not ups and (st != "up"):
        return "down", f"keine Rate und kein Up-Signal ({desc})"
    return "unknown", f"widersprüchlich ({desc})"
