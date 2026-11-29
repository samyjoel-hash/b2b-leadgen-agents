"""Test doubles: a scripted Anthropic client and fictional data (no real people or companies)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Union

Reply = Union[Dict[str, Any], Callable[[Dict[str, Any]], Dict[str, Any]]]


def text_block(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text)


def tool_use(name: str, args: Dict[str, Any], id_: str = "tu_1") -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", name=name, input=args, id=id_)


def response(content: List[Any], stop: str = "end_turn", model: str = "claude-opus-5-5") -> SimpleNamespace:
    return SimpleNamespace(content=content, stop_reason=stop, model=model, stop_details=None,
                           usage=SimpleNamespace(input_tokens=100, output_tokens=20))


def final_json(data: Dict[str, Any]) -> SimpleNamespace:
    return response([text_block(json.dumps(data))])


class FakeClient:
    """Answers each request with the next scripted response (or a function of the request)."""

    def __init__(self, script: List[Any]):
        self.script = list(script)
        self.requests: List[Dict[str, Any]] = []
        self.messages = SimpleNamespace(create=self._create)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **req: Any) -> Any:
        # snapshot: the agent keeps appending to the same list
        self.requests.append({**req, "messages": list(req["messages"])})
        nxt = self.script.pop(0) if self.script else final_json({})
        return nxt(req) if callable(nxt) else nxt


class FakeSettings:
    def __init__(self, **kw: Any):
        from leadgen.config import Cadence, Models
        self.models = Models()
        self.cadence = Cadence()
        self.enabled_countries = ["FR", "DE"]
        self.daily_email_cap = 40
        self.send_window = "00-24"
        self.send_weekends = True
        self.company_legal = "Example SAS, 1 rue de l'Exemple, 75000 Paris"
        self.sender_name = "Alex Example"
        self.sender_email = "alex@sender.example"
        self.smtp_host, self.smtp_port, self.smtp_user, self.smtp_password = "smtp.example", 587, "u", "p"
        self.imap_host = self.imap_user = self.imap_password = ""
        self.retention_days = 90
        self.max_ladder_levels = 5
        self.workers = {"research": 1, "decision": 1, "outreach": 1}
        self.crm_token, self.crm_host, self.crm_port = "", "127.0.0.1", 0
        self.__dict__.update(kw)

    def offer(self) -> str:
        return "We automate order intake for SMEs. Typical result: 10 hours saved per week."

    @property
    def email_ready(self) -> bool:
        return True


class FakeEmailSender:
    def __init__(self):
        self.sent = []

    def build(self, to, subject, body, reply_to_id="", references=""):
        return {"to": to, "subject": subject, "body": body, "in_reply_to": reply_to_id}

    def send(self, msg):
        self.sent.append(msg)
        return f"<m{len(self.sent)}@sender.example>"


GOOD_DRAFT = {
    "language": "fr",
    "subject": "Votre annonce de gestionnaire de commandes",
    "body": ("Bonjour Camille, j'ai vu que l'annonce de gestionnaire de commandes de Exemple Logistique est en "
             "ligne depuis quatre mois. Quand un poste comme celui-ci reste ouvert, ce sont souvent les équipes "
             "qui ressaisissent les commandes à la main le soir. Nous automatisons la saisie des commandes pour "
             "des PME comme la vôtre, en moyenne dix heures gagnées par semaine. Un échange de quinze minutes "
             "la semaine prochaine vous serait-il utile ?"),
    "evidence_used": "job ad open for four months",
}

SOCIAL_DRAFT = {
    "language": "de",
    "subject": "",
    "body": ("Hallo Camille, Ihre Stellenanzeige für die Auftragserfassung bei Exemple Logistique ist seit vier "
             "Monaten online. Wir automatisieren genau diese Erfassung für Mittelständler, im Schnitt zehn Stunden "
             "pro Woche weniger. Wäre ein kurzer Austausch nächste Woche interessant?"),
    "evidence_used": "job ad open for four months",
}


def writer_reply(req):
    """Social channels get a short draft, email gets the full one."""
    task = str(req["messages"][0]["content"])
    draft = SOCIAL_DRAFT if "channel 'linkedin'" in task else GOOD_DRAFT
    return final_json(draft)
