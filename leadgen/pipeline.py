"""The pipeline engine: runs every agent continuously, one lead at a time per worker.

  campaign ──research.discover──> discovered ──research.qualify──> qualified | rejected
  qualified ──decision_makers──> decision_maker_found | dropped (ladder exhausted)
  decision_maker_found ──outreach(0)──> contacted ──(+2d)──> followup_1 ──(+2d)──> followup_2 ──(+3d)──> abandoned
  any open stage ──reply──> replied        any stage ──STOP──> unsubscribed (data purged)

Leads are leased (`locked_until`), so a crashed worker never blocks a lead for long, and the whole
state lives in SQLite: the process can restart at any time.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from . import db as S
from .agents.outreach import DAY, Deferred, Outreach, due_followup_step
from .channels.email import match_reply
from .compliance import is_unsubscribe

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3


class Pipeline:
    def __init__(self, db, settings, research, decision_makers, outreach: Outreach,
                 reply_watcher=None, notify: Optional[Callable[[str], None]] = None):
        self.db, self.s = db, settings
        self.research, self.dm, self.outreach = research, decision_makers, outreach
        self.replies = reply_watcher
        self.notify = notify or (lambda text: None)
        self.stop = threading.Event()
        self.threads: List[threading.Thread] = []

    # ---- one step of each stage (also used directly by tests) ------------------------
    def discover_step(self) -> int:
        added = 0
        for camp in self.db.campaigns("active"):
            have = self.db.row("SELECT COUNT(*) n FROM companies WHERE campaign_id=?", (camp["id"],))["n"]
            last = float(self.db.get_setting(f"discover_at:{camp['id']}", "0"))
            if have >= camp["target_count"] or time.time() - last < 1800:
                continue
            self.db.set_setting(f"discover_at:{camp['id']}", str(time.time()))
            new = self.research.discover(camp, min(10, camp["target_count"] - have))
            added += len(new)
            self.db.event("research", None, "discover", f"campaign #{camp['id']}: +{len(new)} companies")
        return added

    def qualify_step(self) -> bool:
        return self._process([S.DISCOVERED], self._qualify)

    def decision_step(self) -> bool:
        return self._process([S.QUALIFIED], self._decision)

    def outreach_step(self) -> bool:
        return self._process([S.DM_FOUND, S.CONTACTED, S.FOLLOWUP_1, S.FOLLOWUP_2], self._outreach)

    # ---- handlers ------------------------------------------------------------------
    def _qualify(self, c: Dict[str, Any]) -> None:
        gate = self.outreach.compliance.can_contact_company(c["country"])
        if not gate.allowed:
            self.db.set_status(c["id"], S.BLOCKED, "compliance", gate.reason)
            return
        ok = self.research.qualify(c)
        self.db.set_status(c["id"], S.QUALIFIED if ok else S.REJECTED, "research",
                           "" if ok else "not enough evidenced pain")

    def _decision(self, c: Dict[str, Any]) -> None:
        pid = self.dm.run(c, start_level=max(1, c.get("ladder_level") or 1))
        if pid:
            p = self.db.row("SELECT name, role FROM people WHERE id=?", (pid,))
            self.db.set_status(c["id"], S.DM_FOUND, "decision_makers", f"{p['name']} ({p['role']})")
        else:
            self.db.set_status(c["id"], S.DROPPED, "decision_makers",
                               f"no reachable decision-maker after {self.s.max_ladder_levels} levels")

    def _outreach(self, c: Dict[str, Any]) -> None:
        status = c["status"]
        if status == S.DM_FOUND:
            step: Optional[int] = 0
        else:
            last = self.db.row("SELECT * FROM messages WHERE company_id=? AND direction='out' ORDER BY id DESC LIMIT 1",
                               (c["id"],))
            if last and last["status"] == "pending_manual":  # the operator has not sent it yet
                self.db.release(c["id"], DAY / 2, "waiting for the operator to send the social message")
                return
            step = due_followup_step(status)
        if step is None:
            self.db.set_status(c["id"], S.ABANDONED, "follow_up", "no reply after the full cadence: lead released")
            return
        new_status = self.outreach.touch(c, step)
        delay = self.outreach.next_delay(step) if new_status not in S.CLOSED else 0
        self.db.set_status(c["id"], new_status, "follow_up" if step else "outreach",
                           f"step {step}", next_action_at=time.time() + delay if delay else 0)

    def _process(self, statuses: List[str], handler: Callable[[Dict[str, Any]], None]) -> bool:
        if self.db.paused:
            return False
        c = self.db.claim(statuses)
        if not c:
            return False
        try:
            handler(c)
        except Deferred as d:
            self.db.update_company(c["id"], locked_until=0, next_action_at=d.retry_at, attempts=0)
        except Exception as e:
            log.exception("stage failed for company %s", c["id"])
            err = f"{type(e).__name__}: {e}"
            self.db.event("pipeline", c["id"], "error", err)
            if c["attempts"] >= MAX_ATTEMPTS:
                self.db.release(c["id"], DAY, err)
                self.db.update_company(c["id"], attempts=0)
                self.notify(f"⚠️ {c['name'] or c['domain']}: {err[:300]} (retry in 24h)")
            else:
                self.db.release(c["id"], 900 * c["attempts"], err)
        return True

    # ---- replies ------------------------------------------------------------------
    def replies_step(self) -> int:
        if not self.replies:
            return 0
        n = 0
        for r in self.replies.fetch_new():
            hit = match_reply(self.db, r)
            if not hit:
                continue
            company_id, person_id = hit
            if r["auto_reply"]:
                self.db.event("replies", company_id, "auto_reply", r["subject"][:200])
                continue
            self.db.add_message(company_id, person_id, "email", "in", -1, r["subject"], r["text"], r["from"],
                                "received", r["message_id"], time.time())
            if is_unsubscribe(r["text"]):
                self.db.suppress(r["from"], "unsubscribe request")
                self.db.set_status(company_id, S.UNSUBSCRIBED, "replies", "asked to stop")
                self.db.purge_personal_data(company_id)
                continue
            self.db.set_status(company_id, S.REPLIED, "replies", "the prospect answered")
            c = self.db.company(company_id)
            self.notify(f"📩 Reply from {r['from']} ({c['name'] or c['domain']}):\n\n{r['text'][:1200]}")
            n += 1
        return n

    def mark_social_sent(self, message_id: int, sent: bool) -> None:
        m = self.db.message(message_id)
        if not m:
            return
        self.db.set_message_status(message_id, "sent" if sent else "skipped")
        if sent:
            self.db.update_company(m["company_id"], next_action_at=time.time() + self.outreach.next_delay(m["step"]))

    # ---- housekeeping ------------------------------------------------------------------
    def retention_step(self) -> int:
        cutoff = time.time() - self.s.retention_days * DAY
        closed = sorted(S.CLOSED - {S.WON})
        marks = ",".join("?" * len(closed))
        old = self.db.rows(f"SELECT id FROM companies WHERE status IN ({marks}) AND updated_at<? "
                           "AND id IN (SELECT company_id FROM people)", (*closed, cutoff))
        for r in old:
            self.db.purge_personal_data(r["id"])
        return len(old)

    # ---- threads ------------------------------------------------------------------
    def _loop(self, name: str, step: Callable[[], Any], idle: float) -> None:
        while not self.stop.is_set():
            try:
                busy = step()
            except Exception:
                log.exception("%s loop error", name)
                busy = False
            self.stop.wait(0.5 if busy else idle)

    def start(self) -> None:
        plan = [("discover", self.discover_step, 300, 1),
                ("qualify", self.qualify_step, 20, self.s.workers.get("research", 1)),
                ("decision", self.decision_step, 20, self.s.workers.get("decision", 1)),
                ("outreach", self.outreach_step, 30, self.s.workers.get("outreach", 1)),
                ("replies", self.replies_step, 300, 1),
                ("retention", self.retention_step, 6 * 3600, 1)]
        for name, step, idle, n in plan:
            for i in range(n):
                t = threading.Thread(target=self._loop, args=(name, step, idle), name=f"{name}-{i}", daemon=True)
                t.start()
                self.threads.append(t)

    def shutdown(self, wait: float = 10) -> None:
        self.stop.set()
        for t in self.threads:
            t.join(timeout=wait)
