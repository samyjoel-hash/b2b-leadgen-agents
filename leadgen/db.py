"""SQLite store: campaigns, companies (the pipeline state machine), signals, people, contacts,
messages, suppression list, events and model usage.

Every fact keeps its source URL, so a human can always check why an agent decided something.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

# Pipeline states of a company (a "lead")
DISCOVERED = "discovered"          # found by the research agent, not yet qualified
QUALIFIED = "qualified"            # has a real, evidenced pain
REJECTED = "rejected"              # no pain / out of target
DM_FOUND = "decision_maker_found"  # at least one plausible decision-maker with a usable contact
DROPPED = "dropped"                # ladder exhausted (5 levels) without a decision-maker
CONTACTED = "contacted"            # first message sent
FOLLOWUP_1 = "followup_1"
FOLLOWUP_2 = "followup_2"
REPLIED = "replied"
WON = "won"
LOST = "lost"
ABANDONED = "abandoned"            # no reply after the whole cadence: released
UNSUBSCRIBED = "unsubscribed"
BLOCKED = "blocked"                # compliance forbids contacting (market not enabled, suppression)

STAGES = [DISCOVERED, QUALIFIED, DM_FOUND, CONTACTED, FOLLOWUP_1, FOLLOWUP_2, REPLIED, WON]
CLOSED = {REJECTED, DROPPED, WON, LOST, ABANDONED, UNSUBSCRIBED, BLOCKED}

SCHEMA = """
CREATE TABLE IF NOT EXISTS campaigns (
  id INTEGER PRIMARY KEY, name TEXT, industry TEXT, country TEXT, region TEXT,
  target_count INTEGER DEFAULT 20, brief TEXT DEFAULT '', status TEXT DEFAULT 'active', created_at REAL
);
CREATE TABLE IF NOT EXISTS companies (
  id INTEGER PRIMARY KEY, campaign_id INTEGER REFERENCES campaigns(id),
  domain TEXT UNIQUE, name TEXT, industry TEXT, country TEXT, city TEXT, website TEXT,
  size_hint TEXT, pain_score INTEGER DEFAULT 0, pain_summary TEXT DEFAULT '',
  status TEXT DEFAULT 'discovered', ladder_level INTEGER DEFAULT 0,
  next_action_at REAL DEFAULT 0, locked_until REAL DEFAULT 0, attempts INTEGER DEFAULT 0,
  last_error TEXT DEFAULT '', source_url TEXT DEFAULT '', created_at REAL, updated_at REAL
);
CREATE INDEX IF NOT EXISTS companies_status ON companies(status, next_action_at);
CREATE TABLE IF NOT EXISTS signals (
  id INTEGER PRIMARY KEY, company_id INTEGER REFERENCES companies(id),
  kind TEXT, summary TEXT, evidence_url TEXT, strength INTEGER, observed_at TEXT, created_at REAL
);
CREATE TABLE IF NOT EXISTS people (
  id INTEGER PRIMARY KEY, company_id INTEGER REFERENCES companies(id),
  name TEXT, role TEXT, level INTEGER, plausibility REAL, sources TEXT DEFAULT '[]',
  is_target INTEGER DEFAULT 0, created_at REAL, UNIQUE(company_id, name)
);
CREATE TABLE IF NOT EXISTS contacts (
  id INTEGER PRIMARY KEY, person_id INTEGER REFERENCES people(id), company_id INTEGER,
  kind TEXT, value TEXT, status TEXT, source_url TEXT, created_at REAL, UNIQUE(person_id, kind, value)
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY, company_id INTEGER REFERENCES companies(id), person_id INTEGER,
  channel TEXT, direction TEXT, step INTEGER, subject TEXT, body TEXT, recipient TEXT,
  status TEXT, external_id TEXT, sent_at REAL, created_at REAL
);
CREATE INDEX IF NOT EXISTS messages_ext ON messages(external_id);
CREATE TABLE IF NOT EXISTS suppression (value TEXT PRIMARY KEY, reason TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, ts REAL, actor TEXT, company_id INTEGER, kind TEXT, text TEXT
);
CREATE TABLE IF NOT EXISTS usage (
  day TEXT, model TEXT, requests INTEGER DEFAULT 0, input_tokens INTEGER DEFAULT 0,
  output_tokens INTEGER DEFAULT 0, PRIMARY KEY(day, model)
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
"""


class DB:
    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            if path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    # ---- low level ----------------------------------------------------------------
    def rows(self, sql: str, args: Iterable[Any] = ()) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, tuple(args)).fetchall()]

    def row(self, sql: str, args: Iterable[Any] = ()) -> Optional[Dict[str, Any]]:
        r = self.rows(sql, args)
        return r[0] if r else None

    def run(self, sql: str, args: Iterable[Any] = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, tuple(args))
            self._conn.commit()
            return cur.lastrowid

    # ---- settings / control -----------------------------------------------------------
    def get_setting(self, key: str, default: str = "") -> str:
        r = self.row("SELECT value FROM settings WHERE key=?", (key,))
        return r["value"] if r else default

    def set_setting(self, key: str, value: str) -> None:
        self.run("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, value))

    @property
    def paused(self) -> bool:
        return self.get_setting("paused", "0") == "1"

    # ---- campaigns -------------------------------------------------------------------
    def create_campaign(self, name: str, industry: str, country: str, region: str,
                        target_count: int = 20, brief: str = "") -> int:
        cid = self.run("INSERT INTO campaigns (name, industry, country, region, target_count, brief, created_at)"
                       " VALUES (?,?,?,?,?,?,?)",
                       (name, industry, country.upper(), region, int(target_count), brief, time.time()))
        self.event("orchestrator", None, "campaign", f"#{cid} {name}: {industry} in {region}, {country}")
        return cid

    def campaigns(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        q = "SELECT c.*, (SELECT COUNT(*) FROM companies WHERE campaign_id=c.id) AS companies FROM campaigns c"
        return self.rows(q + (" WHERE status=?" if status else "") + " ORDER BY id DESC", (status,) if status else ())

    def campaign(self, cid: int) -> Optional[Dict[str, Any]]:
        return self.row("SELECT * FROM campaigns WHERE id=?", (cid,))

    # ---- companies ----------------------------------------------------------------
    def add_company(self, campaign_id: int, domain: str, **fields: Any) -> Optional[int]:
        """Insert a newly discovered company. Returns None if it is already known."""
        if self.row("SELECT id FROM companies WHERE domain=?", (domain,)):
            return None
        now = time.time()
        cols = ["campaign_id", "domain", *fields, "created_at", "updated_at"]
        return self.run(f"INSERT INTO companies ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                        (campaign_id, domain, *fields.values(), now, now))

    def update_company(self, company_id: int, **fields: Any) -> None:
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        self.run(f"UPDATE companies SET {sets}, updated_at=? WHERE id=?", (*fields.values(), time.time(), company_id))

    def set_status(self, company_id: int, status: str, actor: str, note: str = "",
                   next_action_at: float = 0) -> None:
        self.update_company(company_id, status=status, next_action_at=next_action_at, locked_until=0,
                            attempts=0, last_error="")
        self.event(actor, company_id, "status", f"-> {status}" + (f": {note}" if note else ""))

    def claim(self, statuses: List[str], lease_s: float = 1800) -> Optional[Dict[str, Any]]:
        """Atomically lease the next due company in one of the given states (one worker at a time)."""
        now = time.time()
        marks = ",".join("?" * len(statuses))
        with self._lock:
            r = self._conn.execute(
                f"SELECT co.* FROM companies co LEFT JOIN campaigns ca ON ca.id=co.campaign_id "
                f"WHERE co.status IN ({marks}) AND co.next_action_at<=? AND co.locked_until<? "
                f"AND (ca.status IS NULL OR ca.status='active') ORDER BY co.next_action_at, co.id LIMIT 1",
                (*statuses, now, now)).fetchone()
            if not r:
                return None
            self._conn.execute("UPDATE companies SET locked_until=?, attempts=attempts+1 WHERE id=?",
                               (now + lease_s, r["id"]))
            self._conn.commit()
            d = dict(r)
            d["attempts"] += 1
            return d

    def release(self, company_id: int, retry_in: float, error: str) -> None:
        self.update_company(company_id, locked_until=0, next_action_at=time.time() + retry_in, last_error=error[:500])

    def company(self, company_id: int) -> Optional[Dict[str, Any]]:
        c = self.row("SELECT * FROM companies WHERE id=?", (company_id,))
        if not c:
            return None
        c["signals"] = self.rows("SELECT * FROM signals WHERE company_id=? ORDER BY strength DESC, id", (company_id,))
        c["people"] = self.rows("SELECT * FROM people WHERE company_id=? ORDER BY level, plausibility DESC", (company_id,))
        for p in c["people"]:
            p["sources"] = json.loads(p["sources"] or "[]")
            p["contacts"] = self.rows("SELECT * FROM contacts WHERE person_id=? ORDER BY id", (p["id"],))
        c["messages"] = self.rows("SELECT * FROM messages WHERE company_id=? ORDER BY id", (company_id,))
        c["events"] = self.rows("SELECT * FROM events WHERE company_id=? ORDER BY id DESC LIMIT 50", (company_id,))
        return c

    def companies(self, status: Optional[str] = None, campaign_id: Optional[int] = None,
                  limit: int = 500) -> List[Dict[str, Any]]:
        q, args = "SELECT * FROM companies WHERE 1=1", []
        if status:
            q += " AND status=?"; args.append(status)
        if campaign_id:
            q += " AND campaign_id=?"; args.append(campaign_id)
        return self.rows(q + " ORDER BY updated_at DESC LIMIT ?", (*args, limit))

    def pipeline_counts(self) -> Dict[str, int]:
        return {r["status"]: r["n"] for r in self.rows("SELECT status, COUNT(*) n FROM companies GROUP BY status")}

    # ---- evidence -------------------------------------------------------------------
    def add_signal(self, company_id: int, kind: str, summary: str, evidence_url: str,
                   strength: int, observed_at: str = "") -> None:
        self.run("INSERT INTO signals (company_id, kind, summary, evidence_url, strength, observed_at, created_at)"
                 " VALUES (?,?,?,?,?,?,?)",
                 (company_id, kind, summary, evidence_url, max(1, min(5, int(strength))), observed_at, time.time()))

    def add_person(self, company_id: int, name: str, role: str, level: int, plausibility: float,
                   sources: List[str], is_target: bool = False) -> int:
        self.run("INSERT OR IGNORE INTO people (company_id, name, role, level, plausibility, sources, is_target, created_at)"
                 " VALUES (?,?,?,?,?,?,?,?)",
                 (company_id, name, role, level, plausibility, json.dumps(sources), int(is_target), time.time()))
        if is_target:
            self.run("UPDATE people SET is_target=1 WHERE company_id=? AND name=?", (company_id, name))
        return self.row("SELECT id FROM people WHERE company_id=? AND name=?", (company_id, name))["id"]

    def add_contact(self, person_id: int, company_id: int, kind: str, value: str, status: str, source_url: str) -> None:
        self.run("INSERT OR IGNORE INTO contacts (person_id, company_id, kind, value, status, source_url, created_at)"
                 " VALUES (?,?,?,?,?,?,?)", (person_id, company_id, kind, value.strip(), status, source_url, time.time()))

    def target(self, company_id: int) -> Optional[Dict[str, Any]]:
        """The decision-maker chosen for outreach, with contacts."""
        p = self.row("SELECT * FROM people WHERE company_id=? AND is_target=1 ORDER BY level LIMIT 1", (company_id,))
        if p:
            p["sources"] = json.loads(p["sources"] or "[]")
            p["contacts"] = self.rows("SELECT * FROM contacts WHERE person_id=? ORDER BY id", (p["id"],))
        return p

    # ---- messages ---------------------------------------------------------------------
    def add_message(self, company_id: int, person_id: Optional[int], channel: str, direction: str, step: int,
                    subject: str, body: str, recipient: str, status: str, external_id: str = "",
                    sent_at: Optional[float] = None) -> int:
        return self.run("INSERT INTO messages (company_id, person_id, channel, direction, step, subject, body, recipient,"
                        " status, external_id, sent_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (company_id, person_id, channel, direction, step, subject, body, recipient, status,
                         external_id, sent_at, time.time()))

    def set_message_status(self, message_id: int, status: str, external_id: str = "") -> None:
        sent = time.time() if status == "sent" else None
        self.run("UPDATE messages SET status=?, external_id=COALESCE(NULLIF(?, ''), external_id),"
                 " sent_at=COALESCE(?, sent_at) WHERE id=?", (status, external_id, sent, message_id))

    def message(self, message_id: int) -> Optional[Dict[str, Any]]:
        return self.row("SELECT * FROM messages WHERE id=?", (message_id,))

    def sent_today(self, channel: str) -> int:
        start = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
        return self.row("SELECT COUNT(*) n FROM messages WHERE channel=? AND direction='out' AND status='sent'"
                        " AND sent_at>=?", (channel, start))["n"]

    # ---- suppression / privacy ---------------------------------------------------------
    def suppress(self, value: str, reason: str) -> None:
        self.run("INSERT OR REPLACE INTO suppression VALUES (?,?,?)", (value.lower().strip(), reason, time.time()))

    def is_suppressed(self, *values: str) -> bool:
        vals = [v.lower().strip() for v in values if v]
        if not vals:
            return False
        marks = ",".join("?" * len(vals))
        return bool(self.row(f"SELECT 1 FROM suppression WHERE value IN ({marks})", vals))

    def purge_personal_data(self, company_id: int) -> None:
        """Data minimisation: once a lead is closed, forget the people and their contacts."""
        self.run("DELETE FROM contacts WHERE company_id=?", (company_id,))
        self.run("UPDATE messages SET person_id=NULL, recipient='[purged]', body='[purged]' WHERE company_id=?", (company_id,))
        self.run("DELETE FROM people WHERE company_id=?", (company_id,))
        self.event("system", company_id, "privacy", "personal data purged (retention)")

    # ---- events / usage -------------------------------------------------------------
    def event(self, actor: str, company_id: Optional[int], kind: str, text: str) -> None:
        self.run("INSERT INTO events (ts, actor, company_id, kind, text) VALUES (?,?,?,?,?)",
                 (time.time(), actor, company_id, kind, text[:4000]))

    def events(self, limit: int = 100, since_id: int = 0) -> List[Dict[str, Any]]:
        return self.rows("SELECT * FROM events WHERE id>? ORDER BY id DESC LIMIT ?", (since_id, limit))

    def add_usage(self, model: str, input_tokens: int, output_tokens: int) -> None:
        day = time.strftime("%Y-%m-%d")
        with self._lock:
            cur = self._conn.execute("UPDATE usage SET requests=requests+1, input_tokens=input_tokens+?,"
                                     " output_tokens=output_tokens+? WHERE day=? AND model=?",
                                     (input_tokens, output_tokens, day, model))
            if cur.rowcount == 0:
                self._conn.execute("INSERT INTO usage VALUES (?,?,1,?,?)", (day, model, input_tokens, output_tokens))
            self._conn.commit()

    def usage(self, days: int = 30) -> List[Dict[str, Any]]:
        return self.rows("SELECT * FROM usage ORDER BY day DESC, model LIMIT ?", (days * 5,))
