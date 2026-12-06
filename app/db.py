from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any

GAUGES = [
    "ds_rate", "us_rate", "ds_max", "us_max", "ds_snr", "us_snr", "ds_att", "us_att",
    "ds_power", "us_power", "box_uptime", "ppp_uptime", "dsl_uptime",
]
COUNTERS = ["crc_ds", "crc_us", "fec_ds", "fec_us", "hec_ds", "hec_us", "es", "ses", "link_retrain",
            "init_errors", "loss_of_framing", "resyncs_box", "bytes_rx", "bytes_tx"]
DELTAS = [c + "_d" for c in COUNTERS]
TEXTS = ["dsl_status", "link_status", "conn_status", "last_conn_error", "model", "firmware", "serial",
         "dslam_vendor", "line_mode", "profile", "vectoring", "dsl_sync", "dsl_status_box"]
SAMPLE_COLS = ["ts", "ok", "poll_ms"] + GAUGES + COUNTERS + DELTAS + TEXTS

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS samples (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  {", ".join(f"{c} {'REAL' if c not in TEXTS else 'TEXT'}" for c in SAMPLE_COLS)},
  raw TEXT
);
CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at REAL NOT NULL,
  ts_start REAL NOT NULL,
  ts_end REAL,
  type TEXT NOT NULL,
  source TEXT NOT NULL,
  title TEXT,
  status TEXT NOT NULL DEFAULT 'open',
  details TEXT,
  snapshot TEXT,
  window_before_min INTEGER,
  window_after_min INTEGER
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts_start);
"""


class DB:
    def __init__(self, path: str):
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        have = {r[1] for r in self.conn.execute("PRAGMA table_info(samples)")}
        for c in SAMPLE_COLS:
            if c not in have:
                self.conn.execute(f"ALTER TABLE samples ADD COLUMN {c} {'TEXT' if c in TEXTS else 'REAL'}")
        self.conn.commit()
        self.lock = threading.Lock()

    # ---------- samples ----------
    def last_sample(self, ok_only: bool = False) -> dict | None:
        q = "SELECT * FROM samples" + (" WHERE ok=1" if ok_only else "") + " ORDER BY ts DESC LIMIT 1"
        r = self.conn.execute(q).fetchone()
        return self._sample(r) if r else None

    def sample_before(self, ts: float, ok_only: bool = True) -> dict | None:
        q = "SELECT * FROM samples WHERE ts < ?" + (" AND ok=1" if ok_only else "") + " ORDER BY ts DESC LIMIT 1"
        r = self.conn.execute(q, (ts,)).fetchone()
        return self._sample(r) if r else None

    def insert_sample(self, s: dict[str, Any], prev: dict | None, max_gap: float = 300) -> dict:
        row = {c: s.get(c) for c in SAMPLE_COLS}
        # Deltas über lange Lücken (z. B. Container-Neustart) würden als einzelne Spitze erscheinen
        if prev and s.get("ts") and prev.get("ts") and s["ts"] - prev["ts"] > max_gap:
            prev = None
        for c in COUNTERS:
            cur, old = s.get(c), (prev or {}).get(c)
            if cur is None or old is None or not s.get("ok"):
                row[c + "_d"] = None
            else:
                row[c + "_d"] = cur - old if cur >= old else cur  # Zähler-Reset nach Resync/Neustart
        raw = s.get("raw")
        with self.lock:
            self.conn.execute(
                f"INSERT INTO samples ({','.join(SAMPLE_COLS)}, raw) VALUES ({','.join('?' * len(SAMPLE_COLS))}, ?)",
                [row[c] for c in SAMPLE_COLS] + [json.dumps(raw) if raw is not None else None],
            )
            self.conn.commit()
        return row

    def samples(self, t_from: float, t_to: float, max_points: int = 1500) -> list[dict]:
        n = self.conn.execute("SELECT COUNT(*) FROM samples WHERE ts BETWEEN ? AND ?", (t_from, t_to)).fetchone()[0]
        if n <= max_points:
            rows = self.conn.execute(
                f"SELECT {','.join(SAMPLE_COLS)} FROM samples WHERE ts BETWEEN ? AND ? ORDER BY ts", (t_from, t_to)
            ).fetchall()
            return [dict(r) for r in rows]
        bucket = (t_to - t_from) / max_points
        sel = ["MIN(ts) AS ts", "MIN(ok) AS ok", "AVG(poll_ms) AS poll_ms"]
        sel += [f"AVG({c}) AS {c}" if c.endswith("_uptime") else f"AVG(NULLIF({c}, 0)) AS {c}" for c in GAUGES]
        sel += [f"MAX({c}) AS {c}" for c in COUNTERS]
        sel += [f"SUM({c}) AS {c}" for c in DELTAS]
        sel += [f"MAX({c}) AS {c}" for c in TEXTS]
        rows = self.conn.execute(
            f"SELECT {','.join(sel)} FROM samples WHERE ts BETWEEN ? AND ? "
            f"GROUP BY CAST((ts - ?) / ? AS INTEGER) ORDER BY ts",
            (t_from, t_to, t_from, bucket),
        ).fetchall()
        return [dict(r) for r in rows]

    def samples_raw(self, t_from: float, t_to: float) -> list[dict]:
        rows = self.conn.execute(
            f"SELECT {','.join(SAMPLE_COLS)} FROM samples WHERE ts BETWEEN ? AND ? ORDER BY ts", (t_from, t_to)
        ).fetchall()
        return [dict(r) for r in rows]

    def aggregate(self, t_from: float, t_to: float) -> dict:
        sums = ",".join(f"SUM({c}) AS {c}" for c in DELTAS)
        r = self.conn.execute(
            f"SELECT COUNT(*) AS n, SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END) AS failed, "
            f"MIN(NULLIF(ds_snr, 0)) AS ds_snr_min, MIN(NULLIF(us_snr, 0)) AS us_snr_min, "
            f"MIN(NULLIF(ds_rate, 0)) AS ds_rate_min, MAX(ds_rate) AS ds_rate_max, {sums} "
            f"FROM samples WHERE ts BETWEEN ? AND ?",
            (t_from, t_to),
        ).fetchone()
        return dict(r)

    def _sample(self, r: sqlite3.Row) -> dict:
        d = dict(r)
        if d.get("raw"):
            d["raw"] = json.loads(d["raw"])
        return d

    def purge(self, retention_days: int) -> None:
        cutoff = time.time() - retention_days * 86400
        with self.lock:
            self.conn.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
            self.conn.commit()

    # ---------- events ----------
    def create_event(self, *, ts_start: float, type: str, source: str, title: str, details: dict | None = None,
                     snapshot: dict | None = None, status: str = "open", ts_end: float | None = None,
                     before: int = 60, after: int = 30) -> int:
        with self.lock:
            cur = self.conn.execute(
                "INSERT INTO events (created_at, ts_start, ts_end, type, source, title, status, details, snapshot,"
                " window_before_min, window_after_min) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (time.time(), ts_start, ts_end, type, source, title, status,
                 json.dumps(details or {}), json.dumps(snapshot) if snapshot else None, before, after),
            )
            self.conn.commit()
            return int(cur.lastrowid)

    def update_event(self, eid: int, **fields: Any) -> None:
        if "details" in fields and isinstance(fields["details"], dict):
            fields["details"] = json.dumps(fields["details"])
        if "snapshot" in fields and isinstance(fields["snapshot"], dict):
            fields["snapshot"] = json.dumps(fields["snapshot"])
        sets = ",".join(f"{k}=?" for k in fields)
        with self.lock:
            self.conn.execute(f"UPDATE events SET {sets} WHERE id=?", [*fields.values(), eid])
            self.conn.commit()

    def open_event(self, type: str) -> dict | None:
        r = self.conn.execute(
            "SELECT * FROM events WHERE type=? AND status='open' ORDER BY ts_start DESC LIMIT 1", (type,)
        ).fetchone()
        return self._event(r) if r else None

    def get_event(self, eid: int) -> dict | None:
        r = self.conn.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone()
        return self._event(r) if r else None

    def events(self, t_from: float | None = None, t_to: float | None = None, limit: int = 500) -> list[dict]:
        q, args = "SELECT * FROM events WHERE 1=1", []
        if t_from is not None:
            q += " AND COALESCE(ts_end, ts_start) >= ?"
            args.append(t_from)
        if t_to is not None:
            q += " AND ts_start <= ?"
            args.append(t_to)
        q += " ORDER BY ts_start DESC LIMIT ?"
        args.append(limit)
        return [self._event(r) for r in self.conn.execute(q, args).fetchall()]

    def delete_event(self, eid: int) -> None:
        with self.lock:
            self.conn.execute("DELETE FROM events WHERE id=?", (eid,))
            self.conn.commit()

    def _event(self, r: sqlite3.Row) -> dict:
        d = dict(r)
        d["details"] = json.loads(d["details"]) if d.get("details") else {}
        d["snapshot"] = json.loads(d["snapshot"]) if d.get("snapshot") else None
        end = d["ts_end"]
        d["duration_s"] = round(end - d["ts_start"], 1) if end else None
        return d
