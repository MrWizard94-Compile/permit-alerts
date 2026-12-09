"""SQLite storage: permits seen (dedup), clients, deliveries, Stripe events, runs, LLM usage.

One file (default state/seen_permits.db). WAL mode + busy timeout so the
webhook listener and the daily job can share it safely on one machine.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .models import Permit

SCHEMA = """
CREATE TABLE IF NOT EXISTS permits (
    permit_key     TEXT PRIMARY KEY,           -- "<source>:<permit number>"  (the dedup key)
    source         TEXT NOT NULL,
    permit_number  TEXT NOT NULL,
    event_date     TEXT,
    valuation      REAL,
    record_json    TEXT NOT NULL,              -- normalized fields (facts copied from API)
    raw_json       TEXT,                       -- the untouched API record, for audit
    qualifies      INTEGER NOT NULL,           -- 0 = purely single-family residential (dropped)
    scope          TEXT NOT NULL,
    fit_json       TEXT NOT NULL,              -- {"hvac": "why it fits", ...}
    analyzed_by    TEXT NOT NULL,              -- "rules" or "<provider>:<model>"
    first_seen_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_permits_seen ON permits(first_seen_at);

CREATE TABLE IF NOT EXISTS clients (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    name                    TEXT,
    email                   TEXT,
    cities                  TEXT NOT NULL,      -- comma list of source keys, e.g. "nyc" or "nyc,chicago"
    trades                  TEXT NOT NULL,      -- comma list: hvac,electrical,signage,roofing,fitout
    min_valuation           INTEGER NOT NULL DEFAULT 100000,
    channel                 TEXT NOT NULL CHECK (channel IN ('email','slack')),
    slack_webhook_url       TEXT,
    status                  TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused')),
    notes                   TEXT,
    stripe_customer_id      TEXT,
    stripe_subscription_id  TEXT UNIQUE,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deliveries (
    client_id     INTEGER NOT NULL REFERENCES clients(id),
    permit_key    TEXT NOT NULL REFERENCES permits(permit_key),
    delivered_at  TEXT NOT NULL,
    PRIMARY KEY (client_id, permit_key)        -- never send the same permit to the same client twice
);

CREATE TABLE IF NOT EXISTS stripe_events (
    event_id      TEXT PRIMARY KEY,
    type          TEXT NOT NULL,
    created       INTEGER,
    action        TEXT,
    processed_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at   TEXT NOT NULL,
    ny_date      TEXT NOT NULL,
    mode         TEXT NOT NULL,                -- live | dry-run | mock
    scheduled    INTEGER NOT NULL DEFAULT 0,
    ok           INTEGER,
    summary_json TEXT
);

CREATE TABLE IF NOT EXISTS llm_usage (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    at             TEXT NOT NULL,
    provider       TEXT NOT NULL,
    model          TEXT NOT NULL,
    input_tokens   INTEGER NOT NULL,
    output_tokens  INTEGER NOT NULL,
    est_cost_usd   REAL NOT NULL
);
"""



# ------------------------------------------------------------------ migrations (added Dec 9, 2026)
def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def migrate(conn: sqlite3.Connection) -> None:
    """Add columns/tables that older databases don't have yet. Safe to run on every connect."""
    cols = _columns(conn, "clients")
    if "plan" not in cols:   # 'standard' ($79) or 'exclusive_seat' ($149)
        conn.execute("ALTER TABLE clients ADD COLUMN plan TEXT NOT NULL DEFAULT 'standard'")
    if "zone" not in cols:   # seat zone key, e.g. chinorth (NULL for standard clients)
        conn.execute("ALTER TABLE clients ADD COLUMN zone TEXT")
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS pest_subscribers (
        id                      INTEGER PRIMARY KEY AUTOINCREMENT,
        name                    TEXT,
        email                   TEXT,
        city                    TEXT,               -- chicago | boston (from checkout custom field "city")
        service_area            TEXT,               -- optional free text from checkout
        status                  TEXT NOT NULL DEFAULT 'active',   -- active | paused
        stripe_customer_id      TEXT,
        stripe_subscription_id  TEXT UNIQUE,
        checkout_session_id     TEXT,
        subscribed_at           TEXT NOT NULL,      -- UTC ISO, from the Stripe event time
        first_digest_at         TEXT,               -- when the first digest was built+queued
        notes                   TEXT,
        updated_at              TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS pest_deliveries (
        subscriber_id  INTEGER NOT NULL REFERENCES pest_subscribers(id),
        record_key     TEXT NOT NULL,               -- "<city>:<inspection id or license>:<inspection date>"
        queued_at      TEXT NOT NULL,
        PRIMARY KEY (subscriber_id, record_key)     -- a record is never put in the same subscriber's digest twice
    );
    CREATE TABLE IF NOT EXISTS pest_outbox (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        subscriber_id  INTEGER NOT NULL REFERENCES pest_subscribers(id),
        kind           TEXT NOT NULL,               -- first | weekly
        to_email       TEXT NOT NULL,
        subject        TEXT NOT NULL,
        body_text      TEXT NOT NULL,
        body_html      TEXT NOT NULL,
        csv_text       TEXT,
        status         TEXT NOT NULL DEFAULT 'draft',   -- draft | approved | sent | cancelled
        created_at     TEXT NOT NULL,
        sent_at        TEXT,
        note           TEXT
    );
    """)
    conn.commit()


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect(path: str | Path) -> sqlite3.Connection:
    path = Path(path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    conn.commit()
    migrate(conn)
    return conn


# ------------------------------------------------------------------ permits
def unseen(conn: sqlite3.Connection, permits: Iterable[Permit]) -> list[Permit]:
    out = []
    for p in permits:
        if not conn.execute("SELECT 1 FROM permits WHERE permit_key = ?", (p.key,)).fetchone():
            out.append(p)
    return out


def save_analyzed(conn: sqlite3.Connection, p: Permit, *, qualifies: bool, scope: str, fit: dict[str, str],
                  analyzed_by: str, seen_at: str | None = None) -> None:
    conn.execute(
        """INSERT OR IGNORE INTO permits (permit_key, source, permit_number, event_date, valuation, record_json,
               raw_json, qualifies, scope, fit_json, analyzed_by, first_seen_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (p.key, p.source, p.permit_number, p.event_date, p.valuation, json.dumps(p.to_row()),
         json.dumps(p.raw, default=str), int(qualifies), scope, json.dumps(fit), analyzed_by, seen_at or now_iso()),
    )
    conn.commit()


def load_permit(row: sqlite3.Row) -> dict[str, Any]:
    permit = Permit.from_row(json.loads(row["record_json"]), json.loads(row["raw_json"] or "{}"))
    return {
        "permit": permit,
        "qualifies": bool(row["qualifies"]),
        "scope": row["scope"],
        "fit": json.loads(row["fit_json"]),
        "analyzed_by": row["analyzed_by"],
        "first_seen_at": row["first_seen_at"],
    }


def recent_permits(conn: sqlite3.Connection, since_iso: str) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM permits WHERE first_seen_at >= ? ORDER BY valuation DESC", (since_iso,))
    return [load_permit(r) for r in rows]


def delivered_keys(conn: sqlite3.Connection, client_id: int) -> set[str]:
    return {r[0] for r in conn.execute("SELECT permit_key FROM deliveries WHERE client_id = ?", (client_id,))}


def record_deliveries(conn: sqlite3.Connection, client_id: int, keys: Iterable[str]) -> None:
    at = now_iso()
    conn.executemany("INSERT OR IGNORE INTO deliveries (client_id, permit_key, delivered_at) VALUES (?,?,?)",
                     [(client_id, k, at) for k in keys])
    conn.commit()


def prune_raw(conn: sqlite3.Connection, older_than_iso: str) -> None:
    """Keep the dedup keys forever but drop bulky raw JSON after a while."""
    conn.execute("UPDATE permits SET raw_json = NULL WHERE first_seen_at < ? AND raw_json IS NOT NULL", (older_than_iso,))
    conn.commit()


# ------------------------------------------------------------------ clients
CLIENT_FIELDS = ("name", "email", "cities", "trades", "min_valuation", "channel", "slack_webhook_url", "status",
                 "notes", "stripe_customer_id", "stripe_subscription_id", "plan", "zone")


def add_client(conn: sqlite3.Connection, **fields: Any) -> int:
    data = {k: fields.get(k) for k in CLIENT_FIELDS}
    data["status"] = data["status"] or "active"
    data["min_valuation"] = int(data["min_valuation"] or 100_000)
    data["plan"] = data.get("plan") or "standard"
    at = now_iso()
    cur = conn.execute(
        f"INSERT INTO clients ({', '.join(CLIENT_FIELDS)}, created_at, updated_at) "
        f"VALUES ({', '.join('?' for _ in CLIENT_FIELDS)}, ?, ?)",
        (*[data[k] for k in CLIENT_FIELDS], at, at),
    )
    conn.commit()
    return int(cur.lastrowid)


def update_client(conn: sqlite3.Connection, client_id: int, **fields: Any) -> None:
    sets = {k: v for k, v in fields.items() if k in CLIENT_FIELDS}
    if not sets:
        return
    conn.execute(
        f"UPDATE clients SET {', '.join(f'{k} = ?' for k in sets)}, updated_at = ? WHERE id = ?",
        (*sets.values(), now_iso(), client_id),
    )
    conn.commit()


def get_client(conn: sqlite3.Connection, client_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM clients WHERE id = ?", (client_id,)).fetchone()


def find_client_by_stripe(conn: sqlite3.Connection, subscription_id: str | None, customer_id: str | None) -> sqlite3.Row | None:
    if subscription_id:
        row = conn.execute("SELECT * FROM clients WHERE stripe_subscription_id = ?", (subscription_id,)).fetchone()
        if row:
            return row
    if customer_id:
        return conn.execute("SELECT * FROM clients WHERE stripe_customer_id = ? ORDER BY id DESC",
                            (customer_id,)).fetchone()
    return None


def list_clients(conn: sqlite3.Connection, status: str | None = None) -> list[sqlite3.Row]:
    if status:
        return list(conn.execute("SELECT * FROM clients WHERE status = ? ORDER BY id", (status,)))
    return list(conn.execute("SELECT * FROM clients ORDER BY id"))


# ------------------------------------------------------------------ misc
def log_llm_usage(conn: sqlite3.Connection, provider: str, model: str, tin: int, tout: int, cost: float) -> None:
    conn.execute("INSERT INTO llm_usage (at, provider, model, input_tokens, output_tokens, est_cost_usd) VALUES (?,?,?,?,?,?)",
                 (now_iso(), provider, model, tin, tout, cost))
    conn.commit()


def start_run(conn: sqlite3.Connection, ny_date: str, mode: str, scheduled: bool) -> int:
    cur = conn.execute("INSERT INTO runs (started_at, ny_date, mode, scheduled) VALUES (?,?,?,?)",
                       (now_iso(), ny_date, mode, int(scheduled)))
    conn.commit()
    return int(cur.lastrowid)


def finish_run(conn: sqlite3.Connection, run_id: int, ok: bool, summary: dict[str, Any]) -> None:
    conn.execute("UPDATE runs SET ok = ?, summary_json = ? WHERE id = ?", (int(ok), json.dumps(summary), run_id))
    conn.commit()


def ran_today(conn: sqlite3.Connection, ny_date: str) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM runs WHERE ny_date = ? AND scheduled = 1 AND mode = 'live' AND ok IS NOT NULL", (ny_date,)
    ).fetchone())
