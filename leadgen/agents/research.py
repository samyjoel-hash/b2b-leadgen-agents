"""Research agent: finds companies with an urgent, evidenced need, then qualifies each one.

Two jobs:
- discover(campaign): search the public web (company sites, job boards, LinkedIn posts and
  company pages via search results, Reddit and industry forums, press, review sites) for
  companies in the target industry and area that show pain signals.
- qualify(company): dig into one company and keep it only if at least two independent signals,
  each backed by a URL, show a need that the offer solves.
"""

from __future__ import annotations

from typing import Any, Dict, List

from ..llm import Agent, AgentSpec, schema
from ..scraping.fetch import domain_of

# What "alarming need" looks like, per industry. The agent extends this with its own judgement.
SIGNALS: Dict[str, List[str]] = {
    "any": [
        "the same job ad reposted or open for months (understaffed, can't hire)",
        "job ads for repetitive manual roles (data entry, order processing, manual invoicing, scheduling)",
        "customer reviews complaining about slowness, unreachable service, lost orders or errors",
        "owner or managers publicly asking for tools or help (LinkedIn posts, Reddit, forums)",
        "rapid growth: new sites, fundraising, big contracts, headcount jumping",
        "outdated website or no online booking/ordering/customer portal",
        "new regulation deadline they visibly are not ready for (e.g. e-invoicing)",
        "leadership change: new CEO/COO/CFO in the last 6 months",
    ],
    "logistics": ["late deliveries in reviews", "hiring dispatchers repeatedly", "no tracking portal for clients"],
    "manufacturing": ["quality incidents or recalls", "hiring planners/schedulers", "ERP migration posts"],
    "professional services": ["partners complaining about admin load", "hiring assistants repeatedly"],
    "hospitality": ["reviews about booking chaos", "no online booking", "staff turnover posts"],
    "retail": ["stock-out complaints", "no e-commerce or a broken one", "manual order handling"],
    "healthcare": ["patients complaining they can't reach the practice", "hiring secretaries repeatedly"],
    "real estate": ["slow response complaints", "manual lead handling", "agents asking for CRM help"],
    "construction": ["quotes taking weeks", "hiring estimators", "paper-based site reporting"],
    "saas": ["support complaints", "churn mentions", "hiring many SDRs/CSMs at once"],
}


def signals_for(industry: str) -> List[str]:
    key = (industry or "").lower()
    extra = next((v for k, v in SIGNALS.items() if k != "any" and k in key), [])
    return SIGNALS["any"] + extra


SIGNAL_ITEM = schema({
    "kind": {"type": "string", "description": "short label, e.g. hiring_repeat, bad_reviews, public_ask"},
    "summary": {"type": "string", "description": "one factual sentence"},
    "evidence_url": {"type": "string"},
    "strength": {"type": "integer", "description": "1 weak .. 5 alarming"},
    "observed_at": {"type": "string", "description": "date seen on the source if any, else empty"},
})

DISCOVER_SCHEMA = schema({
    "companies": {"type": "array", "items": schema({
        "name": {"type": "string"},
        "website": {"type": "string"},
        "city": {"type": "string"},
        "why": {"type": "string", "description": "the first pain signal spotted"},
        "source_url": {"type": "string"},
    })},
})

QUALIFY_SCHEMA = schema({
    "qualified": {"type": "boolean"},
    "pain_score": {"type": "integer", "description": "0-100"},
    "pain_summary": {"type": "string", "description": "2-3 sentences: the need, why it is urgent, how the offer helps"},
    "size_hint": {"type": "string", "description": "employees or revenue if found, else empty"},
    "signals": {"type": "array", "items": SIGNAL_ITEM},
    "reason_if_rejected": {"type": "string"},
})

SYSTEM = """You are the research agent of an autonomous B2B prospecting team.

Mission: find companies that urgently need what we sell, and prove it with public evidence.

How you work:
- Search widely with web_search: company websites, job boards and careers pages, LinkedIn company
  pages and posts (through search results), Reddit and industry forums, review sites, local press,
  public registries. Read promising pages with fetch_page, crawl_site and read_page.
- A signal counts only if you saw it on a page and give that page's URL. Never infer a signal you
  did not read. Prefer recent evidence (last 12 months).
- Stay in the target industry, area and company size. Skip big groups' subsidiaries unless the
  brief says otherwise.
- Never log into anything. Public pages only.

Pain signals to look for:
{signals}

What we sell:
{offer}
"""


def _spec(model: str, offer: str, industry: str, output_schema: Dict[str, Any], tools, max_turns: int) -> AgentSpec:
    return AgentSpec(
        name="research", model=model, effort="medium", tools=tools, web_search_uses=12,
        output_schema=output_schema, max_turns=max_turns,
        system=SYSTEM.format(signals="\n".join(f"- {s}" for s in signals_for(industry)), offer=offer.strip()),
    )


class ResearchAgent:
    def __init__(self, client, db, web, settings, on_usage=None):
        self.client, self.db, self.web, self.s = client, db, web, settings
        self.on_usage = on_usage

    def _agent(self, industry: str, output_schema, company_id=None, max_turns=30) -> Agent:
        spec = _spec(self.s.models.research, self.s.offer(), industry, output_schema,
                     self.web.as_tools(["fetch_page", "crawl_site", "read_page"]), max_turns)
        return Agent(self.client, spec, on_usage=self.on_usage,
                     on_event=lambda k, t: self.db.event("research", company_id, k, t))

    def discover(self, campaign: Dict[str, Any], how_many: int) -> List[int]:
        known = [c["domain"] for c in self.db.companies(campaign_id=campaign["id"], limit=300)]
        task = (f"Find {how_many} companies in the industry '{campaign['industry']}' located in "
                f"'{campaign['region']}', country {campaign['country']}.\n"
                f"Campaign brief: {campaign.get('brief') or '-'}\n"
                f"Already known (skip): {', '.join(known[:150]) or 'none'}\n"
                "Return only companies with their own website and at least one visible pain signal.")
        res = self._agent(campaign["industry"], DISCOVER_SCHEMA).run(task)
        added = []
        for c in (res.data or {}).get("companies", []):
            dom = domain_of(c.get("website", ""))
            if not dom or "." not in dom:
                continue
            cid = self.db.add_company(campaign["id"], dom, name=c.get("name", ""), website=c.get("website", ""),
                                      city=c.get("city", ""), industry=campaign["industry"],
                                      country=campaign["country"], source_url=c.get("source_url", ""),
                                      pain_summary=c.get("why", ""))
            if cid:
                added.append(cid)
                self.db.event("research", cid, "discovered", f"{c.get('name')} ({dom}): {c.get('why', '')[:200]}")
        return added

    def qualify(self, company: Dict[str, Any]) -> bool:
        task = (f"Qualify this company: {company['name'] or company['domain']} ({company['website'] or company['domain']}), "
                f"industry {company['industry']}, {company['city']} {company['country']}.\n"
                f"First hint: {company.get('pain_summary') or '-'} (source: {company.get('source_url') or '-'})\n"
                "Investigate the site, careers/jobs, reviews, LinkedIn and forum mentions. "
                "qualified=true only with at least 2 independent signals with URLs, "
                "and a need our offer can solve.")
        res = self._agent(company["industry"], QUALIFY_SCHEMA, company["id"]).run(task)
        d = res.data or {}
        signals = [s for s in d.get("signals", []) if s.get("evidence_url", "").startswith("http")]
        for s in signals:
            self.db.add_signal(company["id"], s["kind"], s["summary"], s["evidence_url"], s["strength"],
                               s.get("observed_at", ""))
        sources = {domain_of(s["evidence_url"]) for s in signals}
        ok = bool(d.get("qualified")) and len(signals) >= 2 and len(sources) >= 1
        self.db.update_company(company["id"], pain_score=int(d.get("pain_score", 0)),
                               pain_summary=d.get("pain_summary", "")[:2000], size_hint=d.get("size_hint", ""))
        return ok
