"""Decision-maker agent: finds the right person at a qualified company and a way to reach them.

The ladder is enforced in code, the search is done by the model:

  level 1  owner / CEO / managing director / founder
  level 2  C-level and partners (COO, CFO, CTO, CMO...)
  level 3  heads of the department the offer serves
  level 4  managers / team leads in that department
  level 5  other named staff who can introduce the right person

At each level the agent searches everywhere public (website, legal notice, registries, LinkedIn
profiles and posts via search results, press, events, Instagram/Facebook pages, review replies).
A person is accepted when:
  - identity is plausible: found in at least 2 independent sources, or 1 official company source,
    still in the role (no sign they left), plausibility >= 0.6;
  - and there is a usable contact: a verified or published *personal* email (never contact@,
    info@...), or a public profile on LinkedIn / Instagram / another channel.
If nobody qualifies, the ladder goes one level down. After level 5 the lead is dropped.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from ..llm import Agent, AgentSpec, schema
from ..scraping import extract
from ..scraping.fetch import domain_of

LEVELS = {
    1: "owner, CEO, managing director (gérant, PDG, Geschäftsführer), founder, president",
    2: "C-level executives and partners (COO, CFO, CTO, CMO, associates)",
    3: "head of the department our offer serves (operations, sales, IT, finance, HR...)",
    4: "managers or team leads in that department",
    5: "other named employees who could introduce us to the right person",
}

CONTACT_KINDS = ["email", "linkedin", "instagram", "facebook", "x", "phone", "other"]

LADDER_SCHEMA = schema({
    "candidates": {"type": "array", "items": schema({
        "name": {"type": "string"},
        "role": {"type": "string"},
        "sources": {"type": "array", "items": {"type": "string"}, "description": "URLs confirming name + role"},
        "still_in_role": {"type": "boolean"},
        "plausibility": {"type": "number", "description": "0..1"},
        "contacts": {"type": "array", "items": schema({
            "kind": {"type": "string", "enum": CONTACT_KINDS},
            "value": {"type": "string", "description": "email address or profile URL"},
            "status": {"type": "string", "enum": ["verified", "published", "profile", "unverified"]},
            "source_url": {"type": "string"},
        })},
    })},
    "notes": {"type": "string"},
})

SYSTEM = """You are the decision-maker agent of an autonomous B2B prospecting team.

Goal: identify real people at one company, at the requested level of the org chart, and the best
way to reach each of them. You do not give up easily: try every public source before answering.

Where to look: the company site (team, about, legal notice / imprint, press, careers), business
registries, LinkedIn profiles and posts through web_search results (do not log in), conference and
podcast pages, local press, Instagram/Facebook/X business pages, replies to Google reviews signed by
a manager, job ads naming a hiring manager.

Rules:
- Never invent a person, a role or an address. Every name needs source URLs.
- Generic inboxes (contact@, info@, hello@, office@, sales@...) are NOT a contact for a person.
- For an email: published on an official page -> status "published"; otherwise generate candidates
  with email_candidates and keep only what verify_email returns as "verified".
- If no email works, give the person's public LinkedIn / Instagram / other profile URL (status "profile").
- Check the person still holds the role (recent posts, current team page). Lower plausibility otherwise.
"""


def _usable_contacts(contacts: List[Dict[str, Any]], company_domain: str) -> List[Dict[str, Any]]:
    out = []
    for c in contacts:
        v = (c.get("value") or "").strip()
        if not v:
            continue
        if c.get("kind") == "email":
            if not extract.valid_email(v.lower()) or extract.is_generic(v.lower()):
                continue
            if c.get("status") not in ("verified", "published"):
                continue
        elif c.get("kind") in ("linkedin", "instagram", "facebook", "x", "other"):
            if not v.startswith("http"):
                continue
        elif c.get("kind") == "phone":
            pass
        out.append(c)
    return out


def accept(candidate: Dict[str, Any], company_domain: str) -> bool:
    sources = [s for s in candidate.get("sources", []) if s.startswith("http")]
    official = any(domain_of(s) == company_domain for s in sources)
    independent = len({domain_of(s) for s in sources}) >= 2
    plausible = float(candidate.get("plausibility", 0)) >= 0.6 and candidate.get("still_in_role", False)
    return plausible and (official or independent) and bool(_usable_contacts(candidate.get("contacts", []), company_domain))


class DecisionMakerAgent:
    def __init__(self, client, db, web, settings, on_usage=None):
        self.client, self.db, self.web, self.s = client, db, web, settings
        self.on_usage = on_usage

    def _search_level(self, company: Dict[str, Any], level: int, rejected: List[str]) -> Dict[str, Any]:
        spec = AgentSpec(
            name="decision_makers", model=self.s.models.decision_makers, effort="medium",
            tools=self.web.as_tools(), web_search_uses=15, output_schema=LADDER_SCHEMA, system=SYSTEM,
        )
        task = (f"Company: {company['name'] or company['domain']} - {company['website'] or company['domain']} "
                f"({company['industry']}, {company['city']} {company['country']}).\n"
                f"Their need: {company.get('pain_summary') or '-'}\n"
                f"Find people at level {level}: {LEVELS[level]}.\n"
                f"Already ruled out: {', '.join(rejected) or 'nobody'}.\n"
                "Return every real candidate you found at this level with sources and contacts.")
        agent = Agent(self.client, spec, on_usage=self.on_usage,
                      on_event=lambda k, t: self.db.event("decision_makers", company["id"], k, t))
        return agent.run(task).data or {"candidates": []}

    def run(self, company: Dict[str, Any], start_level: int = 1) -> Optional[int]:
        """Walk down the ladder. Returns the chosen person's id, or None when the ladder is exhausted."""
        rejected: List[str] = []
        for level in range(max(1, start_level), self.s.max_ladder_levels + 1):
            self.db.update_company(company["id"], ladder_level=level)
            self.db.event("decision_makers", company["id"], "ladder", f"searching level {level}: {LEVELS[level]}")
            found = self._search_level(company, level, rejected)
            ranked = sorted(found.get("candidates", []), key=lambda c: -float(c.get("plausibility", 0)))
            chosen = None
            for cand in ranked:
                good = accept(cand, company["domain"])
                pid = self.db.add_person(company["id"], cand["name"], cand["role"], level,
                                         float(cand.get("plausibility", 0)), cand.get("sources", []),
                                         is_target=good and chosen is None)
                for c in _usable_contacts(cand.get("contacts", []), company["domain"]):
                    self.db.add_contact(pid, company["id"], c["kind"], c["value"], c["status"], c.get("source_url", ""))
                if good and chosen is None:
                    chosen = pid
                elif not good:
                    rejected.append(cand["name"])
            if chosen:
                return chosen
        return None
