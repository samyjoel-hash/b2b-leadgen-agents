"""Wires everything together: one process runs the pipeline, the Telegram bot and the CRM."""

from __future__ import annotations

import logging
import signal
import threading
import time
from typing import Any, Optional

from .agents.decision_makers import DecisionMakerAgent
from .agents.orchestrator import Orchestrator
from .agents.outreach import Outreach
from .agents.research import ResearchAgent
from .agents.writer import WriterAgent
from .channels.email import EmailSender, ReplyWatcher
from .channels.social import AssistedSocialChannel
from .compliance import Compliance
from .config import Settings
from .crm.server import make_server
from .db import DB
from .pipeline import Pipeline
from .telegram import TelegramBot
from .tools import WebTools, haiku_reader

log = logging.getLogger("leadgen")


class App:
    def __init__(self, settings: Optional[Settings] = None, client: Any = None):
        from .llm import make_client

        self.s = settings or Settings()
        self.db = DB(self.s.db_path)
        self.client = client or make_client()
        usage = self.db.add_usage
        self.bot = TelegramBot(self.s.telegram_token, self.s.telegram_chat_id) \
            if self.s.telegram_token and self.s.telegram_chat_id else None
        self.web = WebTools(reader=haiku_reader(self.client, self.s.models.reader, usage))
        self.compliance = Compliance(self.db, self.s)
        self.orchestrator = Orchestrator(self.client, self.db, self.s, usage)
        self.pipeline = Pipeline(
            self.db, self.s,
            research=ResearchAgent(self.client, self.db, self.web, self.s, usage),
            decision_makers=DecisionMakerAgent(self.client, self.db, self.web, self.s, usage),
            outreach=Outreach(self.db, self.s, WriterAgent(self.client, self.db, self.s, usage), self.compliance,
                              email_sender=EmailSender(self.s) if self.s.email_ready else None,
                              social=AssistedSocialChannel(self.bot)),
            reply_watcher=ReplyWatcher(self.s),
            notify=self.notify,
        )

    def notify(self, text: str) -> None:
        if self.bot:
            try:
                self.bot.send(text)
            except Exception as e:
                log.warning("telegram notify failed: %s", e)

    def _wire_bot(self) -> None:
        bot = self.bot
        bot.on_text = self.orchestrator.chat
        bot.on_command = {
            "status": lambda: "\n".join(f"{k}: {v}" for k, v in sorted(self.db.pipeline_counts().items())) or "empty",
            "pause": lambda: (self.db.set_setting("paused", "1"), "⏸ Paused")[1],
            "resume": lambda: (self.db.set_setting("paused", "0"), "▶️ Running")[1],
            "report": self.orchestrator.daily_report,
        }

        def callback(data: str) -> str:
            action, _, mid = data.partition(":")
            if mid.isdigit() and action in ("sent", "skip"):
                self.pipeline.mark_social_sent(int(mid), action == "sent")
                return "Logged ✅" if action == "sent" else "Skipped"
            return ""

        bot.on_callback = callback

    def _daily_report_loop(self, stop: threading.Event, hour: int = 18) -> None:
        while not stop.wait(60):
            today = time.strftime("%Y-%m-%d")
            if time.localtime().tm_hour == hour and self.db.get_setting("report_day") != today:
                self.db.set_setting("report_day", today)
                try:
                    self.notify("📊 " + self.orchestrator.daily_report())
                except Exception as e:
                    log.warning("daily report failed: %s", e)

    def run(self) -> None:
        stop = threading.Event()

        def shutdown(signum, _frame):
            log.info("signal %s, stopping", signum)
            stop.set()

        signal.signal(signal.SIGTERM, shutdown)
        signal.signal(signal.SIGINT, shutdown)

        crm = make_server(self.db, self.s, on_social_sent=self.pipeline.mark_social_sent)
        threading.Thread(target=crm.serve_forever, daemon=True, name="crm").start()
        self.pipeline.start()
        threading.Thread(target=self._daily_report_loop, args=(stop,), daemon=True, name="report").start()
        if self.bot:
            self._wire_bot()
            threading.Thread(target=self.bot.run_forever, daemon=True, name="telegram").start()
        log.info("running: CRM http://%s:%s, telegram=%s, email=%s, markets=%s", self.s.crm_host, self.s.crm_port,
                 bool(self.bot), self.s.email_ready, ",".join(self.s.enabled_countries))
        self.notify("🟢 Lead system online.")
        stop.wait()
        if self.bot:
            self.bot.stop.set()
        self.pipeline.shutdown()
        crm.shutdown()
