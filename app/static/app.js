"use strict";

const $ = (id) => document.getElementById(id);
const nf0 = new Intl.NumberFormat("de-DE", { maximumFractionDigits: 0 });
const nf1 = new Intl.NumberFormat("de-DE", { minimumFractionDigits: 1, maximumFractionDigits: 1 });
const nf2 = new Intl.NumberFormat("de-DE", { minimumFractionDigits: 1, maximumFractionDigits: 2 });
const fmtTs = (ts) => ts ? new Date(ts * 1000).toLocaleString("de-DE", { day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "–";
const n = (v, f = nf0) => (v === null || v === undefined || Number.isNaN(v)) ? "–" : f.format(v);
const mbit = (k) => (k === null || k === undefined) ? "–" : nf2.format(k / 1000);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function dur(sec) {
  if (sec === null || sec === undefined) return "–";
  sec = Math.max(0, Math.floor(sec));
  const d = Math.floor(sec / 86400), h = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
  if (d) return `${d} T ${h} h`;
  if (h) return `${h} h ${m} min`;
  if (m) return `${m} min ${s} s`;
  return `${s} s`;
}

const state = { range: "24h", from: null, to: null, events: [], charts: {} };

function windowParams() {
  if (state.from) return `from=${state.from}&to=${state.to}`;
  return `range=${state.range}`;
}

/* ---------- Charts ---------- */
Chart.defaults.color = "#8b949e";
Chart.defaults.borderColor = "#21262d";
Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
Chart.defaults.font.size = 11.5;

const eventBands = {
  id: "eventBands",
  beforeDatasetsDraw(chart) {
    const { ctx, chartArea: a, scales: { x } } = chart;
    if (!a) return;
    ctx.save();
    for (const e of state.events) {
      const s = e.ts_start * 1000, end = (e.ts_end || (e.status === "open" ? Date.now() / 1000 : e.ts_start + 30)) * 1000;
      if (end < x.min || s > x.max) continue;
      const x0 = Math.max(a.left, x.getPixelForValue(s)), x1 = Math.min(a.right, x.getPixelForValue(end));
      const col = { wan_outage: "248,81,73", dsl_down: "255,166,87", resync: "227,179,65", ppp_down: "210,168,255",
        ppp_reconnect: "210,168,255", box_unreachable: "139,148,158", manual: "121,192,255" }[e.type] || "248,81,73";
      ctx.fillStyle = `rgba(${col},0.16)`;
      ctx.fillRect(x0, a.top, Math.max(2, x1 - x0), a.bottom - a.top);
      ctx.fillStyle = `rgba(${col},0.9)`;
      ctx.fillRect(x0, a.top, Math.max(2, x1 - x0), 3);
    }
    ctx.restore();
  },
};
Chart.register(eventBands);

function makeChart(id, datasets, opts = {}) {
  return new Chart($(id), {
    type: opts.bar ? "bar" : "line",
    data: { datasets },
    options: {
      responsive: true, maintainAspectRatio: false, animation: false, parsing: false, normalized: true,
      interaction: { mode: "index", intersect: false },
      elements: { point: { radius: 0, hitRadius: 6 }, line: { borderWidth: 1.6, tension: 0.15 } },
      scales: {
        x: { type: "time", time: { tooltipFormat: "dd.MM.yyyy HH:mm:ss", displayFormats: { minute: "HH:mm", hour: "HH:mm", day: "dd.MM." } },
          grid: { color: "#1b2129" }, ticks: { maxRotation: 0, autoSkipPadding: 18 }, stacked: !!opts.bar },
        y: { beginAtZero: !!opts.zero, grace: opts.bar ? 0 : "6%", grid: { color: "#1b2129" }, stacked: !!opts.bar, ticks: { callback: (v) => (Math.abs(v) < 10 && !Number.isInteger(v) ? nf1.format(v) : nf0.format(v)) } },
      },
      plugins: {
        legend: { labels: { boxWidth: 10, boxHeight: 10, usePointStyle: false } },
        tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${c.parsed.y === null ? "–" : (opts.fmt || nf1.format)(c.parsed.y)}` } },
      },
      ...(opts.bar ? { datasets: { bar: { barPercentage: 1, categoryPercentage: 1 } } } : {}),
    },
  });
}

function ds(label, color, extra = {}) {
  return { label, data: [], borderColor: color, backgroundColor: color, spanGaps: false, ...extra };
}

function initCharts() {
  const C = { blue: "#4493f8", green: "#3fb950", lblue: "rgba(68,147,248,0.45)", lgreen: "rgba(63,185,80,0.45)", red: "#f85149", orange: "#f0883e", yellow: "#d29922", purple: "#a371f7" };
  state.charts.rate = makeChart("chRate", [ds("Sync ↓", C.blue), ds("Sync ↑", C.green),
    ds("Max ↓", C.lblue, { borderDash: [4, 3] }), ds("Max ↑", C.lgreen, { borderDash: [4, 3] })], { fmt: nf2.format });
  state.charts.snr = makeChart("chSnr", [ds("SNR ↓", C.blue), ds("SNR ↑", C.green)]);
  state.charts.err = makeChart("chErr", [ds("CRC ↓", C.red), ds("CRC ↑", C.orange), ds("FEC ↓ (÷100)", "rgba(163,113,247,0.55)")], { bar: true, zero: true, fmt: nf0.format });
  state.charts.es = makeChart("chEs", [ds("ES", C.yellow), ds("SES", C.red)], { bar: true, zero: true, fmt: nf0.format });
  state.charts.att = makeChart("chAtt", [ds("Dämpfung ↓", C.blue), ds("Dämpfung ↑", C.green)]);
  state.charts.up = makeChart("chUp", [ds("DSL", C.blue), ds("PPP", C.purple)], { zero: true });
}

function series(samples, key, { div = 1, zeroNull = false } = {}) {
  return samples.map((s) => {
    let v = s[key];
    if (v === null || v === undefined || (zeroNull && !v) || !s.ok) v = null;
    else v = v / div;
    return { x: s.ts * 1000, y: v };
  });
}

function updateCharts(samples, t0, t1) {
  const set = (c, arr) => {
    arr.forEach((d, i) => { c.data.datasets[i].data = d; });
    c.options.scales.x.min = t0 * 1000;
    c.options.scales.x.max = t1 * 1000;
    c.update("none");
  };
  const ch = state.charts;
  set(ch.rate, [series(samples, "ds_rate", { div: 1000, zeroNull: true }), series(samples, "us_rate", { div: 1000, zeroNull: true }),
    series(samples, "ds_max", { div: 1000, zeroNull: true }), series(samples, "us_max", { div: 1000, zeroNull: true })]);
  set(ch.snr, [series(samples, "ds_snr", { zeroNull: true }), series(samples, "us_snr", { zeroNull: true })]);
  set(ch.err, [series(samples, "crc_ds_d"), series(samples, "crc_us_d"), series(samples, "fec_ds_d", { div: 100 })]);
  set(ch.es, [series(samples, "es_d"), series(samples, "ses_d")]);
  set(ch.att, [series(samples, "ds_att", { zeroNull: true }), series(samples, "us_att", { zeroNull: true })]);
  set(ch.up, [series(samples, "dsl_uptime", { div: 3600 }), series(samples, "ppp_uptime", { div: 3600 })]);
}

/* ---------- Status ---------- */
async function loadStatus() {
  const r = await fetch("/api/status");
  const st = await r.json();
  const c = st.current || {};
  const last = st.last || {};
  $("mockBadge").classList.toggle("hidden", !st.mock);
  $("deviceLine").textContent = [st.line_label, c.model || "FRITZ!Box", c.firmware ? `FRITZ!OS ${c.firmware}` : null,
    c.line_mode, c.profile ? `Profil ${c.profile}` : null, c.vectoring ? `Vectoring ${c.vectoring}` : null].filter(Boolean).join(" · ");
  $("lastPoll").textContent = st.monitor.last_poll ? `Letzte Abfrage ${new Date(st.monitor.last_poll * 1000).toLocaleTimeString("de-DE")}` : "";

  const pill = $("statusPill");
  const modem = !!st.monitor.modem_only;
  const dslUp = (st.monitor.dsl_up ?? String(c.dsl_status || "").toLowerCase() === "up") && !!last.ok;
  const pppUp = String(c.conn_status || "").toLowerCase() === "connected";
  if (!last.ok) { pill.className = "pill bad"; pill.textContent = "FRITZ!Box nicht erreichbar"; }
  else if (!dslUp) { pill.className = "pill bad"; pill.textContent = `DSL ${c.dsl_status_box || c.dsl_status || "down"}`; }
  else if (st.monitor.dsl_down_pending) { pill.className = "pill warn"; pill.textContent = "DSL synchron? (wird geprüft)"; }
  else if (modem) { pill.className = "pill ok"; pill.textContent = "DSL synchron · Modembetrieb"; }
  else if (!pppUp) { pill.className = "pill warn"; pill.textContent = "DSL synchron · Internet getrennt"; }
  else { pill.className = "pill ok"; pill.textContent = "DSL synchron · online"; }

  const alert = $("alertBox");
  const openEv = st.open_events || [];
  if (st.monitor.last_error || openEv.length) {
    alert.classList.remove("hidden");
    alert.innerHTML = [st.monitor.last_error ? `Abfragefehler: ${esc(st.monitor.last_error)}` : null,
      ...openEv.map((e) => `Offenes Ereignis #${e.id}: ${esc(e.title)} seit ${fmtTs(e.ts_start)}`)].filter(Boolean).join("<br>");
  } else alert.classList.add("hidden");

  const s24 = st.stats_24h;
  const boxSt = c.dsl_status_box && c.dsl_status_box !== c.dsl_status ? ` <small title="Status laut FRITZ!Box (TR-064 NewStatus)">(Box: ${esc(c.dsl_status_box)})</small>` : "";
  $("cConn").innerHTML = `<span class="${dslUp ? "good" : "bad"}">${esc(dslUp ? "Up" : c.dsl_status || "–")}</span>${boxSt} <small>/ ${esc(modem ? "Modem" : c.conn_status || "–")}</small>`;
  $("cConnSub").textContent = [c.line_mode, c.profile, c.vectoring ? `Vect. ${c.vectoring}` : null, c.dslam_vendor ? `DSLAM ${c.dslam_vendor}` : null].filter(Boolean).join(" · ") || "–";
  $("cRate").innerHTML = `${mbit(c.ds_rate)} <small>/</small> ${mbit(c.us_rate)} <small>Mbit/s</small>`;
  $("cRateSub").textContent = `Max. erreichbar ${mbit(c.ds_max)} / ${mbit(c.us_max)} Mbit/s`;
  const snrCls = (v) => v === null || v === undefined ? "" : v < 6 ? "bad" : v < 8 ? "warnc" : "good";
  $("cSnr").innerHTML = `<span class="${snrCls(c.ds_snr)}">${n(c.ds_snr, nf1)}</span> <small>/</small> <span class="${snrCls(c.us_snr)}">${n(c.us_snr, nf1)}</span> <small>dB</small>`;
  $("cSnrSub").textContent = `Minimum 24 h ↓: ${n(s24.ds_snr_min, nf1)} dB`;
  $("cAtt").innerHTML = `${n(c.ds_att, nf1)} <small>/</small> ${n(c.us_att, nf1)} <small>dB</small>`;
  $("cAttSub").textContent = `Sendeleistung ${n(c.ds_power, nf1)} / ${n(c.us_power, nf1)} dBm`;
  $("cCrc").innerHTML = `${n(s24.crc_ds)} <small>/</small> ${n(s24.crc_us)}`;
  $("cCrcSub").textContent = `FEC ${n(s24.fec_ds)} / ${n(s24.fec_us)}`;
  $("cEs").innerHTML = `${n(s24.es)} <small>/</small> <span class="${s24.ses ? "warnc" : ""}">${n(s24.ses)}</span>`;
  $("cEsSub").textContent = `Seit Sync: ES ${n(c.es)} · SES ${n(c.ses)}`;
  $("cRes").innerHTML = `<span class="${s24.resyncs ? "warnc" : "good"}">${n(s24.resyncs)}</span> <small>/ ${n(s24.events)}</small>`;
  $("cResSub").textContent = `Webhooks ${n(s24.webhooks)} · LinkRetrain gesamt ${n(c.link_retrain)}`;
  const syncDur = c.dsl_uptime ?? (st.sync_since_detected ? st.now - st.sync_since_detected : null);
  $("cUp").textContent = dslUp ? dur(syncDur) : "–";
  $("cUpSub").textContent = modem ? `Box ${dur(c.box_uptime)}` : `PPP ${dur(c.ppp_uptime)} · Box ${dur(c.box_uptime)}`;

  const base = `${location.origin}/api/webhook/outage?token=<WEBHOOK_TOKEN>`;
  $("hookUrl").textContent = `${base}\n${location.origin}/api/webhook/recovery?token=<WEBHOOK_TOKEN>   (optional: Wiederherstellung)`;
  $("hookState").textContent = st.webhook_enabled ? "Webhook aktiv." : "Webhook deaktiviert – WEBHOOK_TOKEN in der docker-compose.yml setzen.";
}

/* ---------- Daten ---------- */
async function loadSamples() {
  const r = await fetch(`/api/samples?${windowParams()}`);
  const d = await r.json();
  updateCharts(d.samples, d.from, d.to);
  $("lnkCsv").href = `/api/samples.csv?${windowParams()}`;
  $("lnkReport").href = `/report?${windowParams()}`;
}

async function loadEvents() {
  const inRange = $("evInRange").checked;
  const type = $("evFilter").value;
  const qs = [inRange ? windowParams() : "", type ? `types=${type}` : "", "limit=1000"].filter(Boolean).join("&");
  const r = await fetch(`/api/events?${qs}`);
  const d = await r.json();
  state.events = d.events;
  const exportQs = inRange ? `?${windowParams()}` : "";
  $("lnkEvJson").href = `/api/events.json${exportQs}`;
  $("lnkEvCsv").href = `/api/events.csv${exportQs}`;
  $("evCount").textContent = `(${d.events.length})`;
  const body = $("evBody");
  if (!d.events.length) { body.innerHTML = `<tr><td colspan="8" class="muted">Keine Ereignisse im Zeitraum.</td></tr>`; return; }
  body.innerHTML = d.events.map((e) => {
    const s = e.summary || {};
    const src = e.source === "webhook" ? "UniFi-Webhook" : e.source === "auto" ? "automatisch" : e.source;
    const durTxt = e.duration_s !== null ? dur(e.duration_s) : (e.status === "open" ? "läuft" : "–");
    return `<tr>
      <td>#${e.id}</td><td>${fmtTs(e.ts_start)}</td><td>${durTxt}</td>
      <td><span class="tag t-${esc(e.type)}">${esc(e.type_label)}</span>${e.status === "open" ? '<span class="open">OFFEN</span>' : ""}
        ${e.title && e.title !== e.type_label ? `<span class="muted"> ${esc(e.title)}</span>` : ""}</td>
      <td>${esc(src)}</td>
      <td>${mbit(s.ds_rate)} / ${mbit(s.us_rate)}</td><td>${n(s.ds_snr, nf1)} / ${n(s.us_snr, nf1)}</td>
      <td><a class="btn ghost sm" href="/events/${e.id}/report" target="_blank">Bericht</a>
          <a class="btn ghost sm" href="/api/events/${e.id}/export.json">JSON</a>
          <button class="btn ghost sm danger" data-del="${e.id}" title="Ereignis löschen">✕</button></td></tr>`;
  }).join("");
}

async function refresh() {
  try {
    await Promise.all([loadStatus(), loadEvents()]);
    await loadSamples();
  } catch (err) {
    console.error(err);
    $("alertBox").classList.remove("hidden");
    $("alertBox").textContent = `Dashboard-Fehler: ${err}`;
  }
}

/* ---------- UI ---------- */
function toLocalInput(d) {
  const p = (x) => String(x).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
}

$("rangeSeg").addEventListener("click", (ev) => {
  const b = ev.target.closest("button");
  if (!b) return;
  document.querySelectorAll("#rangeSeg button").forEach((x) => x.classList.toggle("on", x === b));
  state.range = b.dataset.r; state.from = state.to = null;
  refresh();
});
$("btnCustom").addEventListener("click", () => {
  const f = $("fromIn").value, t = $("toIn").value;
  if (!f || !t) return;
  state.from = Math.floor(new Date(f).getTime() / 1000); state.to = Math.floor(new Date(t).getTime() / 1000);
  document.querySelectorAll("#rangeSeg button").forEach((x) => x.classList.remove("on"));
  refresh();
});
$("btnPoll").addEventListener("click", async () => { await fetch("/api/poll", { method: "POST" }); refresh(); });
$("btnSnapshot").addEventListener("click", async () => {
  const b = $("btnSnapshot"); b.disabled = true; b.textContent = "Speichere …";
  try { await fetch("/api/events/manual", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ note: "Manueller Snapshot aus dem Dashboard" }) }); }
  finally { b.disabled = false; b.textContent = "Snapshot speichern"; refresh(); }
});
$("evFilter").addEventListener("change", loadEvents);
$("evInRange").addEventListener("change", loadEvents);
$("evBody").addEventListener("click", async (ev) => {
  const id = ev.target.dataset.del;
  if (!id || !confirm(`Ereignis #${id} wirklich löschen?`)) return;
  await fetch(`/api/events/${id}`, { method: "DELETE" });
  refresh();
});

const now = new Date();
$("toIn").value = toLocalInput(now);
$("fromIn").value = toLocalInput(new Date(now - 86400000));
initCharts();
refresh();
setInterval(refresh, 30000);
