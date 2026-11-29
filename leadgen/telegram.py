"""Telegram control: the operator talks to the orchestrator and receives alerts.

Only the configured chat id is served; every other chat is ignored. Long polling, so the VPS
needs no public port.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional

log = logging.getLogger(__name__)

HELP = ("Talk to me normally, for example:\n"
        "• « Lance une campagne : 30 cabinets comptables à Lyon »\n"
        "• « Où en est le pipeline ? »\n"
        "Commands: /status /pause /resume /report /help")


class TelegramBot:
    def __init__(self, token: str, chat_id: str, transport: Optional[Callable[[str, Dict], Dict]] = None):
        self.token = token
        self.chat_id = str(chat_id)
        self._call = transport or self._http
        self.offset = 0
        self.stop = threading.Event()
        self.on_text: Callable[[str], str] = lambda text: "not wired"
        self.on_command: Dict[str, Callable[[], str]] = {}
        self.on_callback: Callable[[str], str] = lambda data: ""

    def _http(self, method: str, params: Dict) -> Dict:
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        data = json.dumps(params).encode()
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=int(params.get("timeout", 0)) + 15) as r:
            return json.loads(r.read().decode())

    # ---- outgoing -----------------------------------------------------------------
    def send(self, text: str) -> None:
        for i in range(0, len(text), 4000):  # Telegram's limit is 4096 characters
            self._call("sendMessage", {"chat_id": self.chat_id, "text": text[i:i + 4000],
                                       "disable_web_page_preview": True})

    def send_card(self, text: str, buttons: List[List[Dict[str, str]]]) -> None:
        self._call("sendMessage", {"chat_id": self.chat_id, "text": text[:4000], "disable_web_page_preview": True,
                                   "reply_markup": {"inline_keyboard": buttons}})

    # ---- incoming -----------------------------------------------------------------
    def handle(self, update: Dict[str, Any]) -> Optional[str]:
        if "callback_query" in update:
            cq = update["callback_query"]
            if str(cq.get("message", {}).get("chat", {}).get("id")) != self.chat_id:
                return None
            reply = self.on_callback(cq.get("data", ""))
            self._call("answerCallbackQuery", {"callback_query_id": cq["id"], "text": reply[:190]})
            return reply
        msg = update.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != self.chat_id or not msg.get("text"):
            return None  # strangers are ignored
        text = msg["text"].strip()
        if text.startswith("/"):
            cmd = text.split()[0][1:].split("@")[0].lower()
            if cmd in ("help", "start"):
                answer = HELP
            elif cmd in self.on_command:
                answer = self.on_command[cmd]()
            else:
                answer = "Unknown command. " + HELP
        else:
            try:
                answer = self.on_text(text)
            except Exception as e:
                log.exception("orchestrator failed")
                answer = f"⚠️ {type(e).__name__}: {e}"
        self.send(answer)
        return answer

    def poll_once(self, timeout: int = 30) -> int:
        res = self._call("getUpdates", {"offset": self.offset, "timeout": timeout,
                                        "allowed_updates": ["message", "callback_query"]})
        updates = res.get("result", []) if res.get("ok") else []
        for u in updates:
            self.offset = max(self.offset, u["update_id"] + 1)
            self.handle(u)
        return len(updates)

    def run_forever(self) -> None:
        while not self.stop.is_set():
            try:
                self.poll_once()
            except Exception as e:
                log.warning("telegram polling error: %s", e)
                self.stop.wait(10)
            time.sleep(0.2)
