"""Runtime configuration.

Secrets and personal settings come only from environment variables (or a private env file
loaded by systemd). Nothing personal lives in the repository.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parent.parent


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


@dataclass
class Models:
    """Which Claude model plays which role. Opus reasons and writes, Haiku reads in bulk."""

    orchestrator: str = "claude-opus-5-5"
    research: str = "claude-opus-5-5"
    decision_makers: str = "claude-opus-5-5"
    writer: str = "claude-opus-5-5"
    reader: str = "claude-haiku-5-5"


@dataclass
class Cadence:
    """Follow-up rhythm: days to wait after each touch before the next one."""

    first_followup_days: float = 2
    second_followup_days: float = 2
    abandon_after_days: float = 3


@dataclass
class Settings:
    db_path: str = field(default_factory=lambda: _env("LEADGEN_DB", str(Path.home() / ".leadgen" / "leadgen.db")))
    offer_path: str = field(default_factory=lambda: _env("LEADGEN_OFFER", str(ROOT / "config" / "offer.md")))
    models: Models = field(default_factory=Models)
    cadence: Cadence = field(default_factory=Cadence)

    # sending
    sender_name: str = field(default_factory=lambda: _env("LEADGEN_SENDER_NAME"))
    sender_email: str = field(default_factory=lambda: _env("LEADGEN_SENDER_EMAIL"))
    company_legal: str = field(default_factory=lambda: _env("LEADGEN_COMPANY_LEGAL"))  # legal footer line
    smtp_host: str = field(default_factory=lambda: _env("SMTP_HOST"))
    smtp_port: int = field(default_factory=lambda: _int("SMTP_PORT", 587))
    smtp_user: str = field(default_factory=lambda: _env("SMTP_USER"))
    smtp_password: str = field(default_factory=lambda: _env("SMTP_PASSWORD"))
    imap_host: str = field(default_factory=lambda: _env("IMAP_HOST"))
    imap_user: str = field(default_factory=lambda: _env("IMAP_USER"))
    imap_password: str = field(default_factory=lambda: _env("IMAP_PASSWORD"))
    daily_email_cap: int = field(default_factory=lambda: _int("LEADGEN_DAILY_EMAIL_CAP", 40))
    send_window: str = field(default_factory=lambda: _env("LEADGEN_SEND_WINDOW", "08-18"))  # local hours
    send_weekends: bool = field(default_factory=lambda: _env("LEADGEN_SEND_WEEKENDS", "0") == "1")

    # markets the operator has explicitly enabled (ISO codes); see compliance.py
    enabled_countries: List[str] = field(
        default_factory=lambda: [c.strip().upper() for c in _env("LEADGEN_COUNTRIES", "FR").split(",") if c.strip()])
    retention_days: int = field(default_factory=lambda: _int("LEADGEN_RETENTION_DAYS", 90))

    # control
    telegram_token: str = field(default_factory=lambda: _env("TELEGRAM_BOT_TOKEN"))
    telegram_chat_id: str = field(default_factory=lambda: _env("TELEGRAM_CHAT_ID"))
    crm_token: str = field(default_factory=lambda: _env("LEADGEN_CRM_TOKEN"))
    crm_host: str = field(default_factory=lambda: _env("LEADGEN_CRM_HOST", "127.0.0.1"))
    crm_port: int = field(default_factory=lambda: _int("LEADGEN_CRM_PORT", 8820))

    # pipeline
    workers: Dict[str, int] = field(default_factory=lambda: {"research": 2, "decision": 2, "outreach": 1})
    max_ladder_levels: int = 5

    def offer(self) -> str:
        p = Path(self.offer_path)
        if p.exists():
            return p.read_text(encoding="utf-8")
        template = ROOT / "config" / "offer.template.md"
        return template.read_text(encoding="utf-8") if template.exists() else ""

    @property
    def email_ready(self) -> bool:
        return bool(self.smtp_host and self.sender_email and self.smtp_user and self.smtp_password)
