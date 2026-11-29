"""Outreach (sending) and follow-up logic.

Outreach picks the channel for a decision-maker, asks the writer for a message, runs the
compliance gate, sends, and schedules the next follow-up.

Follow-up timing is deterministic code, not a model decision:
  first touch  --(2 days, no reply)-->  follow-up 1  --(2 days)-->  follow-up 2  --(3 days)-->  abandoned
Every step is written by the writer agent with the full history, on the same channel when it
still works (email threads stay in one thread).
"""

from __future__ import annotations

import time
from typing import Any, Dict, Optional, Tuple

from .. import db as S
from ..channels.social import SOCIAL_KINDS
from ..compliance import Compliance

DAY = 86400.0
STEP_STATUS = {0: S.CONTACTED, 1: S.FOLLOWUP_1, 2: S.FOLLOWUP_2}


def pick_channel(person: Dict[str, Any], country: str, compliance: Compliance) -> Optional[Tuple[str, str]]:
    """Best usable channel: a verified email, then a published one, then a social profile."""
    contacts = person.get("contacts", [])
    emails = [c for c in contacts if c["kind"] == "email" and c["status"] in ("verified", "published")]
    emails.sort(key=lambda c: 0 if c["status"] == "verified" else 1)
    email_ok = compliance.market_rule(country) != "opt_in"
    if emails and email_ok:
        return "email", emails[0]["value"]
    for kind in ("linkedin", "instagram", "facebook", "x"):
        prof = next((c for c in contacts if c["kind"] == kind), None)
        if prof:
            return kind, prof["value"]
    return None


class Outreach:
    def __init__(self, db, settings, writer, compliance: Compliance, email_sender=None, social=None):
        self.db, self.s, self.writer = db, settings, writer
        self.compliance = compliance
        self.email = email_sender
        self.social = social

    def next_delay(self, step: int) -> float:
        c = self.s.cadence
        return {0: c.first_followup_days, 1: c.second_followup_days}.get(step, c.abandon_after_days) * DAY

    def touch(self, company: Dict[str, Any], step: int) -> str:
        """Write and send message `step` (0 = first) to the lead's decision-maker. Returns the new status."""
        full = self.db.company(company["id"])
        person = self.db.target(company["id"])
        if not person:
            return S.DROPPED
        gate = self.compliance.can_contact_company(full["country"])
        if not gate.allowed:
            self.db.event("outreach", company["id"], "blocked", gate.reason)
            return S.BLOCKED
        history = [m for m in full["messages"] if m["direction"] == "out" and m["status"] in ("sent", "pending_manual")]
        last_channel = history[-1]["channel"] if history else None
        choice = pick_channel(person, full["country"], self.compliance)
        if not choice:
            self.db.event("outreach", company["id"], "blocked", "no usable channel for this market")
            return S.BLOCKED
        channel, recipient = choice
        if last_channel == "email" and channel != "email":
            channel, recipient = "email", history[-1]["recipient"]

        draft = self.writer.draft(full, person, channel, step, history)
        if draft.get("issues"):
            self.db.event("writer", company["id"], "quality", "draft kept for review: " + "; ".join(draft["issues"]))
            mid = self.db.add_message(company["id"], person["id"], channel, "out", step, draft.get("subject", ""),
                                      draft.get("body", ""), recipient, "needs_review")
            raise RuntimeError(f"draft #{mid} failed the quality gate twice")

        if channel == "email":
            return self._send_email(full, person, step, draft, recipient, history)
        return self._send_social(full, person, step, draft, channel, recipient)

    def _send_email(self, company, person, step, draft, recipient, history) -> str:
        thread = next((m for m in reversed(history) if m["channel"] == "email" and m["external_id"]), None)
        decision = self.compliance.check_email(company["country"], recipient, step, is_reply_thread=False)
        if not decision.allowed:
            if decision.retry_at:
                self.db.event("outreach", company["id"], "deferred", decision.reason)
                raise Deferred(decision.retry_at)
            self.db.event("outreach", company["id"], "blocked", decision.reason)
            return S.BLOCKED
        if self.email is None or not self.s.email_ready:
            raise RuntimeError("email channel not configured (SMTP_* / LEADGEN_SENDER_EMAIL)")
        language = draft.get("language") or "en"
        body = draft["body"].rstrip() + "\n\n" + (self.s.sender_name or "") + "\n\n" + self.compliance.footer(language)
        subject = draft.get("subject") or (thread["subject"] if thread else "")
        if thread and not subject.lower().startswith(("re:", "aw:")):
            subject = "Re: " + thread["subject"]
        msg = self.email.build(recipient, subject, body, reply_to_id=thread["external_id"] if thread else "")
        mid = self.db.add_message(company["id"], person["id"], "email", "out", step, subject, body, recipient, "sending")
        message_id = self.email.send(msg)
        self.db.set_message_status(mid, "sent", message_id)
        self.db.event("outreach", company["id"], "sent", f"email step {step} to {person['name']}")
        return STEP_STATUS[step]

    def _send_social(self, company, person, step, draft, channel, profile_url) -> str:
        mid = self.db.add_message(company["id"], person["id"], channel, "out", step, "", draft["body"],
                                  profile_url, "pending_manual")
        status = self.social.deliver(mid, channel, profile_url, person["name"], company["name"] or company["domain"],
                                     draft["body"]) if self.social else "pending_manual"
        self.db.set_message_status(mid, status)
        self.db.event("outreach", company["id"], "queued", f"{channel} step {step} ready for {person['name']}")
        return STEP_STATUS[step]


class Deferred(Exception):
    """Not now (cap or sending window): try again at `retry_at`."""

    def __init__(self, retry_at: float):
        super().__init__(f"deferred until {time.ctime(retry_at)}")
        self.retry_at = retry_at


def due_followup_step(status: str) -> Optional[int]:
    """Which message a due lead needs next, None meaning: the cadence is over, abandon."""
    return {S.CONTACTED: 1, S.FOLLOWUP_1: 2}.get(status)
