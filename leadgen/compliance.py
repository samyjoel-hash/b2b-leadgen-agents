"""Outreach rules per market, applied in code before anything is sent.

The agents write; this module decides whether a message may leave. It is deliberately strict:
an unknown market or an unclear case means "do not send".

Summary of the defaults (not legal advice, check with counsel for your situation):
- FR, BE, ES, IT, NL, PL, IE, UK, US, CA (opt-out regimes for B2B): cold email to a professional
  address is acceptable when the message relates to the recipient's job, identifies the sender
  and offers a free, easy opt-out.
- DE, AT, CH (opt-in regimes, e.g. German UWG §7): unsolicited advertising email needs prior
  consent, also between businesses. Email first-touch is blocked; only replies and consented
  contacts may be emailed.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Dict, Optional

OPT_OUT = "opt_out"   # cold B2B email allowed with identification + opt-out
OPT_IN = "opt_in"     # prior consent required

MARKETS: Dict[str, str] = {
    "FR": OPT_OUT, "BE": OPT_OUT, "ES": OPT_OUT, "IT": OPT_OUT, "NL": OPT_OUT, "PL": OPT_OUT,
    "IE": OPT_OUT, "UK": OPT_OUT, "GB": OPT_OUT, "US": OPT_OUT, "CA": OPT_OUT, "LU": OPT_OUT,
    "DE": OPT_IN, "AT": OPT_IN, "CH": OPT_IN,
}

OPT_OUT_LINE = {
    "fr": "Si vous ne souhaitez plus recevoir de message de ma part, répondez simplement « STOP ».",
    "en": "If you'd rather not hear from me again, just reply \"STOP\".",
    "de": "Wenn Sie keine weiteren Nachrichten wünschen, antworten Sie einfach mit „STOP“.",
    "es": "Si prefiere no recibir más mensajes, responda simplemente «STOP».",
    "it": "Se preferisce non ricevere altri messaggi, risponda semplicemente «STOP».",
    "nl": "Wilt u geen berichten meer ontvangen? Antwoord dan simpelweg \"STOP\".",
}

UNSUBSCRIBE_WORDS = ("stop", "unsubscribe", "désinscri", "desinscri", "abmelden", "austragen",
                     "remove me", "no more", "pas intéressé", "kein interesse", "not interested")


@dataclass
class Decision:
    allowed: bool
    reason: str
    retry_at: Optional[float] = None


class Compliance:
    def __init__(self, db, settings):
        self.db = db
        self.s = settings

    def market_rule(self, country: str) -> Optional[str]:
        return MARKETS.get((country or "").upper())

    def can_contact_company(self, country: str) -> Decision:
        c = (country or "").upper()
        if c not in self.s.enabled_countries:
            return Decision(False, f"market {c or '?'} is not enabled (LEADGEN_COUNTRIES)")
        if self.market_rule(c) is None:
            return Decision(False, f"no outreach rule defined for {c}")
        return Decision(True, "ok")

    def check_email(self, country: str, recipient: str, step: int, is_reply_thread: bool = False,
                    now: Optional[dt.datetime] = None) -> Decision:
        c = (country or "").upper()
        base = self.can_contact_company(c)
        if not base.allowed:
            return base
        domain = recipient.split("@")[-1]
        if self.db.is_suppressed(recipient, domain):
            return Decision(False, "recipient or domain is on the suppression list")
        if self.market_rule(c) == OPT_IN and not is_reply_thread:
            return Decision(False, f"{c} requires prior consent for advertising email: use another channel")
        if self.db.sent_today("email") >= self.s.daily_email_cap:
            return Decision(False, "daily email cap reached",
                            retry_at=_next_window_start(self.s.send_window, now, getattr(self.s, "send_weekends", False)))
        weekends = getattr(self.s, "send_weekends", False)
        if not _in_window(self.s.send_window, now, weekends):
            return Decision(False, "outside the sending window",
                            retry_at=_next_window_start(self.s.send_window, now, weekends))
        return Decision(True, "ok")

    def footer(self, language: str) -> str:
        lines = [OPT_OUT_LINE.get(language[:2].lower(), OPT_OUT_LINE["en"])]
        if self.s.company_legal:
            lines.append(self.s.company_legal)
        return "\n".join(lines)


def is_unsubscribe(text: str) -> bool:
    head = (text or "").strip().lower()[:300]
    return any(w in head for w in UNSUBSCRIBE_WORDS)


def _hours(window: str):
    try:
        a, b = window.split("-")
        return int(a), int(b)
    except ValueError:
        return 8, 18


def _in_window(window: str, now: Optional[dt.datetime] = None, weekends: bool = False) -> bool:
    now = now or dt.datetime.now()
    start, end = _hours(window)
    return (weekends or now.weekday() < 5) and start <= now.hour < end


def _next_window_start(window: str, now: Optional[dt.datetime] = None, weekends: bool = False) -> float:
    now = now or dt.datetime.now()
    start, _ = _hours(window)
    day = now
    for _ in range(8):
        candidate = day.replace(hour=start, minute=0, second=0, microsecond=0)
        if candidate > now and (weekends or candidate.weekday() < 5):
            return candidate.timestamp()
        day = day + dt.timedelta(days=1)
    return (now + dt.timedelta(hours=12)).timestamp()
