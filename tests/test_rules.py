import datetime as dt
import time
import unittest

from leadgen.agents.decision_makers import DecisionMakerAgent, accept
from leadgen.agents.writer import lint
from leadgen.compliance import Compliance, is_unsubscribe
from leadgen.db import DB

from fakes import GOOD_DRAFT, FakeSettings


class ComplianceTests(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        self.c = Compliance(self.db, FakeSettings(enabled_countries=["FR", "DE"]))

    def test_markets(self):
        self.assertTrue(self.c.check_email("FR", "camille@exemple-logistique.example", 0).allowed)
        de = self.c.check_email("DE", "kim@beispiel.example", 0)
        self.assertFalse(de.allowed)
        self.assertIn("consent", de.reason)
        self.assertFalse(self.c.check_email("ES", "a@b.example", 0).allowed)  # not enabled

    def test_suppression_and_cap(self):
        self.db.suppress("exemple-logistique.example", "asked")
        self.assertFalse(self.c.check_email("FR", "camille@exemple-logistique.example", 0).allowed)
        c = Compliance(self.db, FakeSettings(daily_email_cap=0))
        d = c.check_email("FR", "x@other.example", 0)
        self.assertFalse(d.allowed)
        self.assertIsNotNone(d.retry_at)

    def test_window(self):
        c = Compliance(self.db, FakeSettings(send_window="08-18", send_weekends=False))
        saturday = dt.datetime(2026, 11, 28, 10, 0)
        d = c.check_email("FR", "x@other.example", 0, now=saturday)
        self.assertFalse(d.allowed)
        self.assertEqual(dt.datetime.fromtimestamp(d.retry_at).weekday(), 0)  # Monday morning

    def test_footer_and_unsubscribe(self):
        self.assertIn("STOP", self.c.footer("fr"))
        self.assertIn("Example SAS", self.c.footer("fr"))
        self.assertTrue(is_unsubscribe("STOP merci"))
        self.assertTrue(is_unsubscribe("Bitte austragen."))
        self.assertFalse(is_unsubscribe("Oui, appelons-nous jeudi"))


class LadderTests(unittest.TestCase):
    def cand(self, **kw):
        base = {"name": "Camille Exemple", "role": "Gérante", "still_in_role": True, "plausibility": 0.8,
                "sources": ["https://exemple-logistique.example/equipe"],
                "contacts": [{"kind": "email", "value": "camille@exemple-logistique.example", "status": "published",
                              "source_url": "https://exemple-logistique.example/contact"}]}
        base.update(kw)
        return base

    def test_accept_rules(self):
        d = "exemple-logistique.example"
        self.assertTrue(accept(self.cand(), d))
        generic = [{"kind": "email", "value": "contact@exemple-logistique.example", "status": "published"}]
        self.assertFalse(accept(self.cand(contacts=generic), d))
        unverified = [{"kind": "email", "value": "c.exemple@exemple-logistique.example", "status": "unverified"}]
        self.assertFalse(accept(self.cand(contacts=unverified), d))
        profile = [{"kind": "linkedin", "value": "https://www.linkedin.com/in/fictional-profile", "status": "profile"}]
        self.assertTrue(accept(self.cand(contacts=profile), d))
        self.assertFalse(accept(self.cand(still_in_role=False), d))
        self.assertFalse(accept(self.cand(sources=["https://annuaire.example/x"]), d))  # one external source
        self.assertTrue(accept(self.cand(sources=["https://annuaire.example/x", "https://presse.example/y"]), d))

    def test_ladder_walks_down_then_drops(self):
        db = DB(":memory:")
        camp = db.create_campaign("c", "logistics", "FR", "Lyon")
        cid = db.add_company(camp, "exemple-logistique.example", name="Exemple Logistique", country="FR")
        company = db.company(cid)
        agent = DecisionMakerAgent(None, db, None, FakeSettings())
        answers = {1: {"candidates": [self.cand(contacts=[{"kind": "email", "value": "info@exemple-logistique.example",
                                                            "status": "published"}])]},
                   2: {"candidates": []},
                   3: {"candidates": [self.cand(name="Sam Fictif", role="Responsable des opérations")]}}
        agent._search_level = lambda c, level, rejected: answers.get(level, {"candidates": []})
        pid = agent.run(company)
        target = db.target(cid)
        self.assertEqual(pid, target["id"])
        self.assertEqual(target["name"], "Sam Fictif")
        self.assertEqual(target["level"], 3)
        self.assertEqual(db.company(cid)["ladder_level"], 3)
        # the generic inbox of level 1 was never stored as a contact
        self.assertFalse(db.rows("SELECT * FROM contacts WHERE value LIKE 'info@%'"))

        agent._search_level = lambda c, level, rejected: {"candidates": []}
        cid2 = db.add_company(camp, "autre.example", name="Autre", country="FR")
        self.assertIsNone(agent.run(db.company(cid2)))
        self.assertEqual(db.company(cid2)["ladder_level"], 5)


class WriterLintTests(unittest.TestCase):
    terms = ["Exemple Logistique", "annonce", "commandes"]

    def test_good_draft_passes(self):
        self.assertEqual(lint(GOOD_DRAFT, "Camille Exemple", self.terms, 120), [])

    def test_slop_is_rejected(self):
        bad = dict(GOOD_DRAFT, body="Bonjour, j'espère que vous allez bien ! Notre solution cutting-edge va "
                                    "révolutionner votre entreprise. N'hésitez pas à me contacter sur https://x.example "
                                    "pour un appel ? Et une démo ? Et un devis ? Merci beaucoup pour tout votre temps.")
        issues = " | ".join(lint(bad, "Camille Exemple", self.terms, 120))
        for expected in ("j'espère que vous allez bien", "cutting-edge", "révolutionner", "address the person",
                         "one question", "no links", "exclamation"):
            self.assertIn(expected, issues)

    def test_social_length(self):
        issues = lint(dict(GOOD_DRAFT, subject=""), "Camille Exemple", self.terms, 120, channel="linkedin")
        self.assertTrue(any("too long" in i for i in issues))


class PrivacyTests(unittest.TestCase):
    def test_purge(self):
        db = DB(":memory:")
        camp = db.create_campaign("c", "x", "FR", "Lyon")
        cid = db.add_company(camp, "exemple.example", country="FR")
        pid = db.add_person(cid, "Camille Exemple", "Gérante", 1, 0.9, ["https://exemple.example"], True)
        db.add_contact(pid, cid, "email", "camille@exemple.example", "published", "https://exemple.example")
        db.add_message(cid, pid, "email", "out", 0, "s", "body", "camille@exemple.example", "sent", "<1@x>", time.time())
        db.purge_personal_data(cid)
        c = db.company(cid)
        self.assertEqual(c["people"], [])
        self.assertEqual(c["messages"][0]["recipient"], "[purged]")


if __name__ == "__main__":
    unittest.main()
