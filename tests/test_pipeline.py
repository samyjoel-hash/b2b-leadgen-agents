import json
import threading
import time
import unittest
import urllib.request

from leadgen import db as S
from leadgen.agents.outreach import Outreach
from leadgen.agents.writer import WriterAgent
from leadgen.channels.email import match_reply, parse_reply
from leadgen.compliance import Compliance
from leadgen.crm.server import make_server
from leadgen.db import DB
from leadgen.pipeline import Pipeline
from leadgen.telegram import TelegramBot

from fakes import FakeClient, FakeEmailSender, FakeSettings, writer_reply


class FakeResearch:
    def __init__(self, db):
        self.db = db

    def discover(self, campaign, n):
        cid = self.db.add_company(campaign["id"], "exemple-logistique.example", name="Exemple Logistique",
                                  country=campaign["country"], industry=campaign["industry"], city="Lyon")
        return [cid] if cid else []

    def qualify(self, company):
        self.db.add_signal(company["id"], "hiring_repeat", "Annonce de gestionnaire de commandes ouverte depuis 4 mois",
                           "https://jobs.example/annonce/1", 4)
        self.db.update_company(company["id"], pain_score=80, pain_summary="Saisie manuelle des commandes")
        return True


class FakeDecisionMakers:
    def __init__(self, db, contact=("email", "camille@exemple-logistique.example", "verified")):
        self.db, self.contact = db, contact

    def run(self, company, start_level=1):
        pid = self.db.add_person(company["id"], "Camille Exemple", "Gérante", 1, 0.9,
                                 ["https://exemple-logistique.example/equipe"], is_target=True)
        kind, value, status = self.contact
        self.db.add_contact(pid, company["id"], kind, value, status, "https://exemple-logistique.example/equipe")
        return pid


class FakeReplies:
    def __init__(self):
        self.queue = []

    def fetch_new(self):
        out, self.queue = self.queue, []
        return out


def build(country="FR", contact=None):
    db = DB(":memory:")
    s = FakeSettings()
    client = FakeClient([writer_reply] * 10)
    sender = FakeEmailSender()
    notes = []
    replies = FakeReplies()
    out = Outreach(db, s, WriterAgent(client, db, s), Compliance(db, s), email_sender=sender, social=None)
    p = Pipeline(db, s, FakeResearch(db), FakeDecisionMakers(db, *( [contact] if contact else [])), out,
                 reply_watcher=replies, notify=notes.append)
    db.create_campaign("Logistique Lyon", "logistics", country, "Lyon", target_count=1)
    return db, p, sender, notes, replies


def fast_forward(db):
    db.run("UPDATE companies SET next_action_at=0")


class PipelineTests(unittest.TestCase):
    def test_full_cadence_until_abandoned(self):
        db, p, sender, notes, _ = build()
        self.assertEqual(p.discover_step(), 1)
        p.qualify_step()
        p.decision_step()
        p.outreach_step()
        c = db.companies()[0]
        self.assertEqual(c["status"], S.CONTACTED)
        self.assertGreater(c["next_action_at"], time.time() + 1.9 * 86400)  # 2 days
        self.assertFalse(p.outreach_step())  # nothing due yet

        fast_forward(db); p.outreach_step()
        self.assertEqual(db.companies()[0]["status"], S.FOLLOWUP_1)
        fast_forward(db); p.outreach_step()
        self.assertEqual(db.companies()[0]["status"], S.FOLLOWUP_2)
        fast_forward(db); p.outreach_step()
        self.assertEqual(db.companies()[0]["status"], S.ABANDONED)

        self.assertEqual(len(sender.sent), 3)
        first, second = sender.sent[0], sender.sent[1]
        self.assertIn("STOP", first["body"])                       # opt-out footer
        self.assertEqual(second["in_reply_to"], "<m1@sender.example>")  # same thread
        self.assertTrue(second["subject"].startswith("Re: "))

    def test_reply_stops_followups_and_notifies(self):
        db, p, sender, notes, replies = build()
        p.discover_step(); p.qualify_step(); p.decision_step(); p.outreach_step()
        replies.queue.append({"from": "camille@exemple-logistique.example", "subject": "Re: annonce",
                              "message_id": "<r1@x>", "references": ["<m1@sender.example>"],
                              "text": "Oui, appelons-nous jeudi.", "auto_reply": False})
        self.assertEqual(p.replies_step(), 1)
        self.assertEqual(db.companies()[0]["status"], S.REPLIED)
        self.assertTrue(any("jeudi" in n for n in notes))
        fast_forward(db)
        self.assertFalse(p.outreach_step())  # replied leads are never followed up

    def test_unsubscribe_purges(self):
        db, p, sender, notes, replies = build()
        p.discover_step(); p.qualify_step(); p.decision_step(); p.outreach_step()
        replies.queue.append({"from": "camille@exemple-logistique.example", "subject": "Re", "message_id": "<r2@x>",
                              "references": [], "text": "STOP", "auto_reply": False})
        p.replies_step()
        c = db.company(db.companies()[0]["id"])
        self.assertEqual(c["status"], S.UNSUBSCRIBED)
        self.assertEqual(c["people"], [])
        self.assertTrue(db.is_suppressed("camille@exemple-logistique.example"))

    def test_germany_uses_social_not_email(self):
        db, p, sender, notes, _ = build("DE", ("linkedin", "https://www.linkedin.com/in/fictional-profile", "profile"))
        p.discover_step(); p.qualify_step(); p.decision_step(); p.outreach_step()
        c = db.company(db.companies()[0]["id"])
        self.assertEqual(sender.sent, [])
        self.assertEqual(c["messages"][0]["channel"], "linkedin")
        self.assertEqual(c["messages"][0]["status"], "pending_manual")
        fast_forward(db); p.outreach_step()
        self.assertEqual(db.company(c["id"])["status"], S.CONTACTED)  # waits for the operator
        p.mark_social_sent(c["messages"][0]["id"], True)
        self.assertEqual(db.message(c["messages"][0]["id"])["status"], "sent")

    def test_paused_and_errors(self):
        db, p, *_ = build()
        db.set_setting("paused", "1")
        p.discover_step()
        self.assertFalse(p.qualify_step())
        db.set_setting("paused", "0")

        def boom(c):
            raise RuntimeError("site down")
        p.research.qualify = boom
        p.qualify_step()
        c = db.companies()[0]
        self.assertEqual(c["status"], S.DISCOVERED)
        self.assertIn("site down", c["last_error"])
        self.assertGreater(c["next_action_at"], time.time())


class EmailTests(unittest.TestCase):
    RAW = (b"From: Camille Exemple <camille@exemple-logistique.example>\r\nSubject: Re: Votre annonce\r\n"
           b"Message-ID: <r9@exemple>\r\nIn-Reply-To: <m1@sender.example>\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
           b"Oui, jeudi 10h ?\r\n\r\nLe lun. 30 nov. 2026, Alex a \xc3\xa9crit :\r\n> Bonjour Camille")

    def test_parse_and_match(self):
        r = parse_reply(self.RAW)
        self.assertEqual(r["from"], "camille@exemple-logistique.example")
        self.assertEqual(r["text"], "Oui, jeudi 10h ?")
        self.assertFalse(r["auto_reply"])
        db = DB(":memory:")
        cid = db.add_company(db.create_campaign("c", "x", "FR", "Lyon"), "exemple-logistique.example")
        db.add_message(cid, None, "email", "out", 0, "s", "b", "camille@exemple-logistique.example", "sent",
                       "<m1@sender.example>")
        self.assertEqual(match_reply(db, r)[0], cid)


class TelegramTests(unittest.TestCase):
    def test_only_owner_is_served(self):
        calls = []
        bot = TelegramBot("t", "42", transport=lambda m, p: calls.append((m, p)) or {"ok": True, "result": []})
        bot.on_text = lambda text: f"echo {text}"
        bot.on_command = {"status": lambda: "3 leads"}
        bot.on_callback = lambda data: "logged " + data
        self.assertIsNone(bot.handle({"message": {"chat": {"id": 7}, "text": "hello"}}))
        self.assertEqual(bot.handle({"message": {"chat": {"id": 42}, "text": "hello"}}), "echo hello")
        self.assertEqual(bot.handle({"message": {"chat": {"id": 42}, "text": "/status"}}), "3 leads")
        self.assertEqual(bot.handle({"callback_query": {"id": "c", "data": "sent:5", "message": {"chat": {"id": 42}}}}),
                         "logged sent:5")
        self.assertTrue(all(p.get("chat_id", "42") == "42" for m, p in calls if m == "sendMessage"))


class CRMTests(unittest.TestCase):
    def test_api(self):
        db = DB(":memory:")
        srv = make_server(db, FakeSettings(crm_token="secret"))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"

        def call(path, body=None, token="secret"):
            req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                                         headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as r:
                return json.loads(r.read())

        try:
            with self.assertRaises(urllib.error.HTTPError):
                call("/api/overview", token="wrong")
            cid = call("/api/campaigns", {"name": "n", "industry": "logistics", "region": "Lyon", "country": "FR"})["id"]
            self.assertEqual(call("/api/overview")["campaigns"][0]["id"], cid)
            with urllib.request.urlopen(base + "/", timeout=5) as r:
                self.assertIn(b"Lead CRM", r.read())
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
