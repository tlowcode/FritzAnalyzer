"""Druckbare HTML-Berichte (Browser: Drucken → Als PDF speichern) als Nachweis gegenüber dem Provider."""
from __future__ import annotations

import html
import json
import time
from datetime import datetime
from typing import Any

from .db import DB
from .monitor import EVENT_TITLES

FIELDS = [
    ("dsl_status", "DSL-Status", ""), ("dsl_status_box", "DSL-Status laut Box (TR-064)", ""),
    ("conn_status", "Internet (PPP)", ""),
    ("ds_rate", "Sync-Rate ↓", "kbit/s"), ("us_rate", "Sync-Rate ↑", "kbit/s"),
    ("ds_max", "Max. erreichbar ↓", "kbit/s"), ("us_max", "Max. erreichbar ↑", "kbit/s"),
    ("ds_snr", "SNR-Marge ↓", "dB"), ("us_snr", "SNR-Marge ↑", "dB"),
    ("ds_att", "Dämpfung ↓", "dB"), ("us_att", "Dämpfung ↑", "dB"),
    ("ds_power", "Sendeleistung ↓", "dBm"), ("us_power", "Sendeleistung ↑", "dBm"),
    ("crc_ds", "CRC-Fehler ↓", ""), ("crc_us", "CRC-Fehler ↑", ""),
    ("fec_ds", "FEC-Fehler ↓", ""), ("fec_us", "FEC-Fehler ↑", ""),
    ("hec_ds", "HEC-Fehler ↓", ""), ("hec_us", "HEC-Fehler ↑", ""),
    ("es", "Fehlerhafte Sekunden (ES)", ""), ("ses", "Stark fehlerh. Sek. (SES)", ""),
    ("link_retrain", "Resyncs (LinkRetrain)", ""), ("resyncs_box", "Resyncs (FRITZ!Box)", ""),
    ("init_errors", "Init-Fehler", ""), ("loss_of_framing", "Loss of Framing", ""),
    ("dsl_uptime", "DSL-Verbindungsdauer", "s"), ("ppp_uptime", "PPP-Verbindungsdauer", "s"),
    ("line_mode", "DSL-Standard", ""), ("profile", "Profil", ""), ("vectoring", "Vectoring", ""),
    ("dslam_vendor", "DSLAM-Hersteller", ""), ("last_conn_error", "Letzter Verbindungsfehler", ""),
]

CSS = """
*{box-sizing:border-box}body{font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;color:#111;
margin:0;padding:28px 36px;font-size:12.5px;line-height:1.45}h1{font-size:22px;margin:0 0 4px}
h2{font-size:15px;margin:26px 0 8px;border-bottom:2px solid #1f6feb;padding-bottom:4px}
.meta{color:#555;margin-bottom:14px}table{border-collapse:collapse;width:100%;margin:6px 0}
th,td{border:1px solid #d0d7de;padding:4px 7px;text-align:left;vertical-align:top}th{background:#f3f6fa;font-weight:600}
td.n{text-align:right;font-variant-numeric:tabular-nums}.bad{color:#b42318;font-weight:600}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px 22px}.kv td:first-child{width:44%;color:#444}
.chart{margin:6px 0 12px;break-inside:avoid}.chart h3{font-size:12.5px;margin:4px 0}.legend span{margin-right:12px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:4px;vertical-align:-1px}
.note{background:#fff8e6;border:1px solid #f0d58c;padding:8px 10px;border-radius:6px}
.toolbar{position:sticky;top:0;background:#fff;padding:8px 0;margin-bottom:10px;border-bottom:1px solid #eee}
.toolbar button,.toolbar a{font:inherit;padding:6px 12px;border-radius:6px;border:1px solid #1f6feb;background:#1f6feb;
color:#fff;text-decoration:none;cursor:pointer;margin-right:6px}.toolbar a{background:#fff;color:#1f6feb}
pre{white-space:pre-wrap;word-break:break-all;font-size:10.5px;background:#f6f8fa;padding:8px;border-radius:6px}
footer{margin-top:28px;color:#777;font-size:11px}
@media print{.toolbar{display:none}body{padding:0}h2{break-after:avoid}@page{size:A4;margin:14mm}}
"""


def fmt_ts(ts: float | None, with_date: bool = True) -> str:
    if not ts:
        return "–"
    return datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M:%S" if with_date else "%H:%M:%S")


def fmt_dur(sec: float | None) -> str:
    if sec is None:
        return "–"
    sec = int(sec)
    d, r = divmod(sec, 86400)
    h, r = divmod(r, 3600)
    m, s = divmod(r, 60)
    if d:
        return f"{d} T {h} h {m} min"
    if h:
        return f"{h} h {m} min"
    return f"{m} min {s} s" if m else f"{s} s"


def fmt_val(key: str, v: Any, unit: str = "") -> str:
    if v is None or v == "":
        return "–"
    if key.endswith("_uptime"):
        return fmt_dur(v)
    if isinstance(v, float) and v.is_integer() and unit != "dB":
        v = int(v)
    if isinstance(v, (int, float)):
        s = f"{v:,.1f}" if isinstance(v, float) else f"{v:,}"
        s = s.replace(",", "X").replace(".", ",").replace("X", ".")
        return f"{s} {unit}".strip()
    return html.escape(str(v))


def svg_chart(series: list[tuple[str, str, list[tuple[float, float | None]]]], t0: float, t1: float,
              spans: list[tuple[float, float]], marker: float | None, unit: str, bars: bool = False,
              w: int = 720, h: int = 170) -> str:
    pl, pr, pt, pb = 52, 10, 8, 22
    vals = [v for _, _, pts in series for _, v in pts if v is not None]
    if not vals:
        return '<p class="meta">Keine Messwerte im Zeitraum.</p>'
    lo, hi = (0.0 if bars else min(vals)), max(vals)
    if hi == lo:
        hi = lo + 1
    pad = (hi - lo) * 0.08
    lo, hi = (lo if bars or lo == 0 else lo - pad), hi + pad
    X = lambda t: pl + (t - t0) / max(1, t1 - t0) * (w - pl - pr)  # noqa: E731
    Y = lambda v: pt + (1 - (v - lo) / (hi - lo)) * (h - pt - pb)  # noqa: E731
    out = [f'<svg viewBox="0 0 {w} {h}" width="100%" xmlns="http://www.w3.org/2000/svg" font-size="10">']
    for a, b in spans:
        out.append(f'<rect x="{X(max(a, t0)):.1f}" y="{pt}" width="{max(2, X(min(b, t1)) - X(max(a, t0))):.1f}" '
                   f'height="{h - pt - pb}" fill="#f85149" opacity="0.18"/>')
    for i in range(5):
        v = lo + (hi - lo) * i / 4
        y = Y(v)
        out.append(f'<line x1="{pl}" x2="{w - pr}" y1="{y:.1f}" y2="{y:.1f}" stroke="#e5e7eb"/>')
        lab = f"{v:,.0f}".replace(",", ".") if abs(hi) >= 100 else f"{v:.1f}".replace(".", ",")
        out.append(f'<text x="{pl - 4}" y="{y + 3:.1f}" text-anchor="end" fill="#555">{lab}</text>')
    for i in range(7):
        t = t0 + (t1 - t0) * i / 6
        out.append(f'<text x="{X(t):.1f}" y="{h - 6}" text-anchor="middle" fill="#555">'
                   f'{datetime.fromtimestamp(t).strftime("%H:%M" if t1 - t0 < 2 * 86400 else "%d.%m. %H:%M")}</text>')
    for _, color, pts in series:
        if bars:
            bw = max(1.0, (w - pl - pr) / max(1, len(pts)) * 0.8)
            for t, v in pts:
                if v:
                    out.append(f'<rect x="{X(t) - bw / 2:.1f}" y="{Y(v):.1f}" width="{bw:.1f}" '
                               f'height="{Y(lo) - Y(v):.1f}" fill="{color}" opacity="0.85"/>')
        else:
            seg: list[str] = []
            for t, v in pts + [(0, None)]:
                if v is None:
                    if len(seg) > 1:
                        out.append(f'<polyline fill="none" stroke="{color}" stroke-width="1.6" points="{" ".join(seg)}"/>')
                    seg = []
                else:
                    seg.append(f"{X(t):.1f},{Y(v):.1f}")
    if marker:
        out.append(f'<line x1="{X(marker):.1f}" x2="{X(marker):.1f}" y1="{pt}" y2="{h - pb}" stroke="#b42318" '
                   f'stroke-width="1.5" stroke-dasharray="4 3"/>')
    out.append(f'<text x="{pl}" y="{pt + 9}" fill="#888">{html.escape(unit)}</text></svg>')
    legend = "".join(f'<span><i style="background:{c}"></i>{html.escape(n)}</span>' for n, c, _ in series)
    return f'<div class="legend">{legend}</div>' + "".join(out)


def charts_html(samples: list[dict], t0: float, t1: float, spans: list[tuple[float, float]],
                marker: float | None) -> str:
    def ser(key: str, zero_none: bool = False) -> list[tuple[float, float | None]]:
        return [(s["ts"], None if (s.get(key) is None or (zero_none and not s.get(key))) else s[key]) for s in samples]

    blocks = [
        ("Synchronisationsrate", "kbit/s", [("Sync ↓", "#1f6feb", ser("ds_rate")), ("Sync ↑", "#2da44e", ser("us_rate")),
                                            ("Max ↓", "#8fb8ff", ser("ds_max", True)), ("Max ↑", "#9be3a8", ser("us_max", True))], False),
        ("SNR-Marge", "dB", [("SNR ↓", "#1f6feb", ser("ds_snr", True)), ("SNR ↑", "#2da44e", ser("us_snr", True))], False),
        ("Dämpfung", "dB", [("Dämpfung ↓", "#1f6feb", ser("ds_att", True)), ("Dämpfung ↑", "#2da44e", ser("us_att", True))], False),
        ("CRC-Fehler je Intervall", "Anzahl", [("CRC ↓", "#d1242f", ser("crc_ds_d")), ("CRC ↑", "#fb8f44", ser("crc_us_d"))], True),
        ("Fehlersekunden je Intervall", "s", [("ES", "#bf8700", ser("es_d")), ("SES", "#d1242f", ser("ses_d"))], True),
    ]
    return "".join(
        f'<div class="chart"><h3>{title}</h3>{svg_chart(series, t0, t1, spans, marker, unit, bars)}</div>'
        for title, unit, series, bars in blocks
    )


def kv_table(snap: dict | None, compare: dict | None = None) -> str:
    if not snap:
        return '<p class="meta">Kein Messpunkt verfügbar.</p>'
    head = "<tr><th>Parameter</th><th>Zum Ereignis</th>" + ("<th>Letzter guter Wert davor</th>" if compare else "") + "</tr>"
    rows = []
    for key, label, unit in FIELDS:
        v = snap.get(key)
        if v is None and not (compare and compare.get(key) is not None):
            continue
        cls = ""
        if key in ("dsl_status",) and str(v).lower() != "up":
            cls = "bad"
        if key == "conn_status" and str(v).lower() != "connected":
            cls = "bad"
        row = f"<tr><td>{label}</td><td class='n {cls}'>{fmt_val(key, v, unit)}</td>"
        if compare:
            row += f"<td class='n'>{fmt_val(key, compare.get(key), unit)}</td>"
        rows.append(row + "</tr>")
    return f"<table class='kv'>{head}{''.join(rows)}</table>"


def page(title: str, body: str) -> str:
    return (f"<!doctype html><html lang='de'><head><meta charset='utf-8'><title>{html.escape(title)}</title>"
            f"<meta name='viewport' content='width=device-width,initial-scale=1'><style>{CSS}</style></head><body>"
            f"<div class='toolbar'><button onclick='window.print()'>Drucken / als PDF speichern</button>"
            f"<a href='/'>Zum Dashboard</a></div>{body}"
            f"<footer>Erstellt von Fritz!Analyze am {fmt_ts(time.time())}. Messwerte wurden automatisiert per TR-064/"
            f"data.lua von der FRITZ!Box abgefragt und unverändert gespeichert. Zeiten in lokaler Zeit des Servers "
            f"({time.strftime('%Z')}).</footer></body></html>")


def device_info(db: DB, snap: dict | None) -> dict:
    s = snap or db.last_sample(ok_only=True) or {}
    return {"model": s.get("model"), "firmware": s.get("firmware"), "serial": s.get("serial")}


def event_report(db: DB, ev: dict, line_label: str = "") -> str:
    t_ev, t_end = ev["ts_start"], ev["ts_end"] or ev["ts_start"]
    t0 = t_ev - (ev["window_before_min"] or 60) * 60
    t1 = min(time.time(), t_end + (ev["window_after_min"] or 30) * 60)
    samples = db.samples(t0, t1, max_points=600)
    nearby = [e for e in db.events(t0, t1) if e["id"] != ev["id"]]
    spans = [(e["ts_start"], e["ts_end"] or e["ts_start"] + 30) for e in nearby + [ev]
             if e["type"] in ("dsl_down", "ppp_down", "box_unreachable", "wan_outage", "resync")]
    snap = ev.get("snapshot") or {}
    det = ev["details"]
    before = det.get("before") or det.get("last_good")
    dev = device_info(db, snap)
    agg = db.aggregate(t0, t1)

    body = [f"<h1>Störungsprotokoll #{ev['id']}: {html.escape(ev['title'] or ev['type'])}</h1>",
            f"<div class='meta'>{html.escape(line_label) + ' · ' if line_label else ''}"
            f"{html.escape(dev.get('model') or 'FRITZ!Box')} · FRITZ!OS {html.escape(dev.get('firmware') or '–')}"
            f" · Seriennr. {html.escape(dev.get('serial') or '–')}</div>",
            "<div class='grid'><table class='kv'>",
            f"<tr><td>Ereignistyp</td><td>{html.escape(EVENT_TITLES.get(ev['type'], ev['type']))}</td></tr>",
            f"<tr><td>Quelle</td><td>{'UniFi-Webhook' if ev['source'] == 'webhook' else 'Automatische Erkennung' if ev['source'] == 'auto' else html.escape(ev['source'])}</td></tr>",
            f"<tr><td>Beginn</td><td>{fmt_ts(t_ev)}</td></tr>",
            f"<tr><td>Ende</td><td>{fmt_ts(ev['ts_end']) if ev['ts_end'] else 'offen / unbekannt'}</td></tr>",
            f"<tr><td>Dauer</td><td>{fmt_dur(ev['duration_s'])}</td></tr></table><table class='kv'>",
            f"<tr><td>Betrachtungsfenster</td><td>{fmt_ts(t0)} – {fmt_ts(t1, False)}</td></tr>",
            f"<tr><td>Messpunkte im Fenster</td><td>{agg['n'] or 0} (davon {agg['failed'] or 0} ohne Antwort)</td></tr>",
            f"<tr><td>CRC-Fehler im Fenster ↓/↑</td><td>{fmt_val('x', agg['crc_ds_d'] or 0)} / {fmt_val('x', agg['crc_us_d'] or 0)}</td></tr>",
            f"<tr><td>ES / SES im Fenster</td><td>{fmt_val('x', agg['es_d'] or 0)} / {fmt_val('x', agg['ses_d'] or 0)}</td></tr>",
            f"<tr><td>Min. SNR-Marge ↓/↑</td><td>{fmt_val('x', agg['ds_snr_min'], 'dB')} / {fmt_val('x', agg['us_snr_min'], 'dB')}</td></tr>",
            "</table></div>"]
    if det.get("reasons"):
        body.append("<p class='note'>Erkannt durch: " + "; ".join(html.escape(r) for r in det["reasons"]) + "</p>")
    if det.get("note"):
        body.append(f"<p class='meta'>{html.escape(det['note'])}</p>")
    if ev["type"] == "wan_outage" and not det.get("fritzbox_reachable", True):
        body.append(f"<p class='note'>FRITZ!Box war zum Zeitpunkt des Webhooks nicht erreichbar: "
                    f"{html.escape(str(det.get('poll_error')))}</p>")

    body.append("<h2>DSL-Werte zum Zeitpunkt des Ereignisses</h2>")
    body.append(kv_table(snap if snap.get("ok") else None, before))
    if det.get("after") or det.get("after_window"):
        body.append("<h2>DSL-Werte danach</h2>" + kv_table(det.get("after") or det.get("after_window")))
    body.append(f"<h2>Verlauf {fmt_ts(t0)} – {fmt_ts(t1, False)}</h2>")
    body.append("<p class='meta'>Rot hinterlegt: Ausfall-/Störungsphasen. Gestrichelte Linie: Ereigniszeitpunkt.</p>")
    body.append(charts_html(samples, t0, t1, spans, t_ev))
    if nearby:
        body.append("<h2>Weitere Ereignisse im Zeitfenster</h2>" + events_table(nearby))
    if det.get("payload") is not None:
        body.append("<h2>Webhook-Daten (UniFi)</h2><pre>" +
                    html.escape(json.dumps(det.get("payload"), ensure_ascii=False, indent=2)[:6000]) + "</pre>")
    body.append(samples_table(samples))
    return page(f"Störungsprotokoll #{ev['id']}", "".join(body))


def events_table(events: list[dict]) -> str:
    rows = "".join(
        f"<tr><td>#{e['id']}</td><td>{fmt_ts(e['ts_start'])}</td><td>{fmt_ts(e['ts_end']) if e['ts_end'] else '–'}</td>"
        f"<td class='n'>{fmt_dur(e['duration_s'])}</td><td>{html.escape(e['title'] or e['type'])}</td>"
        f"<td>{'Webhook' if e['source'] == 'webhook' else 'auto' if e['source'] == 'auto' else html.escape(e['source'])}</td>"
        f"<td class='n'>{fmt_val('ds_rate', (e.get('snapshot') or {}).get('ds_rate'))} / "
        f"{fmt_val('us_rate', (e.get('snapshot') or {}).get('us_rate'))}</td></tr>"
        for e in sorted(events, key=lambda x: x["ts_start"])
    )
    return ("<table><tr><th>Nr.</th><th>Beginn</th><th>Ende</th><th>Dauer</th><th>Ereignis</th><th>Quelle</th>"
            f"<th>Sync ↓/↑ (kbit/s)</th></tr>{rows}</table>")


def samples_table(samples: list[dict], limit: int = 120) -> str:
    if not samples:
        return ""
    step = max(1, len(samples) // limit)
    sel = samples[::step]
    rows = "".join(
        f"<tr><td>{fmt_ts(s['ts'])}</td><td>{html.escape(str(s.get('dsl_status') or ('keine Antwort' if not s.get('ok') else '–')))}</td>"
        f"<td class='n'>{fmt_val('r', s.get('ds_rate'))}</td><td class='n'>{fmt_val('r', s.get('us_rate'))}</td>"
        f"<td class='n'>{fmt_val('s', s.get('ds_snr'), 'dB')}</td><td class='n'>{fmt_val('s', s.get('us_snr'), 'dB')}</td>"
        f"<td class='n'>{fmt_val('c', s.get('crc_ds_d'))}</td><td class='n'>{fmt_val('c', s.get('fec_ds_d'))}</td>"
        f"<td class='n'>{fmt_val('c', s.get('es_d'))}</td></tr>"
        for s in sel
    )
    note = f" (jeder {step}. Messpunkt)" if step > 1 else ""
    return (f"<h2>Messwerte{note}</h2><table><tr><th>Zeit</th><th>DSL</th><th>Sync ↓</th><th>Sync ↑</th>"
            f"<th>SNR ↓</th><th>SNR ↑</th><th>CRC ↓ Δ</th><th>FEC ↓ Δ</th><th>ES Δ</th></tr>{rows}</table>")


def range_report(db: DB, t0: float, t1: float, line_label: str = "") -> str:
    events = db.events(t0, t1, limit=5000)
    samples = db.samples(t0, t1, max_points=800)
    agg = db.aggregate(t0, t1)
    spans = [(e["ts_start"], e["ts_end"] or e["ts_start"] + 30) for e in events
             if e["type"] in ("dsl_down", "ppp_down", "box_unreachable", "wan_outage", "resync")]
    dev = device_info(db, None)
    counts: dict[str, int] = {}
    down_total = 0.0
    for e in events:
        counts[e["type"]] = counts.get(e["type"], 0) + 1
        if e["type"] in ("dsl_down", "ppp_down", "wan_outage") and e["duration_s"]:
            down_total += e["duration_s"]
    summary = "".join(f"<tr><td>{html.escape(EVENT_TITLES.get(k, k))}</td><td class='n'>{v}</td></tr>"
                      for k, v in sorted(counts.items(), key=lambda x: -x[1]))
    body = [f"<h1>Leitungsbericht {fmt_ts(t0)} – {fmt_ts(t1)}</h1>",
            f"<div class='meta'>{html.escape(line_label) + ' · ' if line_label else ''}"
            f"{html.escape(dev.get('model') or 'FRITZ!Box')} · FRITZ!OS {html.escape(dev.get('firmware') or '–')}"
            f" · Seriennr. {html.escape(dev.get('serial') or '–')}</div>",
            "<div class='grid'><table class='kv'><tr><th colspan='2'>Ereignisse</th></tr>",
            summary or "<tr><td colspan='2'>Keine Ereignisse</td></tr>",
            f"<tr><td>Summierte Ausfallzeit (DSL/PPP/WAN)</td><td class='n'>{fmt_dur(down_total)}</td></tr></table>",
            "<table class='kv'><tr><th colspan='2'>Leitungswerte im Zeitraum</th></tr>",
            f"<tr><td>Messpunkte</td><td class='n'>{agg['n'] or 0}</td></tr>",
            f"<tr><td>Sync-Rate ↓ min/max</td><td class='n'>{fmt_val('r', agg['ds_rate_min'], 'kbit/s')} / {fmt_val('r', agg['ds_rate_max'], 'kbit/s')}</td></tr>",
            f"<tr><td>Min. SNR-Marge ↓/↑</td><td class='n'>{fmt_val('x', agg['ds_snr_min'], 'dB')} / {fmt_val('x', agg['us_snr_min'], 'dB')}</td></tr>",
            f"<tr><td>CRC-Fehler ↓/↑</td><td class='n'>{fmt_val('x', agg['crc_ds_d'] or 0)} / {fmt_val('x', agg['crc_us_d'] or 0)}</td></tr>",
            f"<tr><td>ES / SES</td><td class='n'>{fmt_val('x', agg['es_d'] or 0)} / {fmt_val('x', agg['ses_d'] or 0)}</td></tr>",
            "</table></div>",
            "<h2>Verlauf</h2>", charts_html(samples, t0, t1, spans, None)]
    if events:
        body.append("<h2>Ereignisliste</h2>" + events_table(events))
    return page("Leitungsbericht", "".join(body))
