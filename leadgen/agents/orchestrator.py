"""Orchestrator ("the master"): the operator talks to it from Telegram.

It supervises the pipeline through tools: launch and adjust campaigns, read the pipeline, open a
lead, pause or resume everything, mark outcomes, and produce the daily report. The pipeline
itself runs on its own; the orchestrator steers it and explains what happens.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List

from .. import db as S
from ..llm import Agent, AgentSpec, Tool, schema

SYSTEM = """You are the orchestrator of an autonomous B2B prospecting system. You supervise five
agents (research, decision-makers, writer, sender, follow-up) and a CRM. The operator talks to you
on Telegram.

- Answer in the operator's language, briefly, with real numbers from your tools. Never invent figures.
- To start prospecting, create a campaign (industry, region, country, number of companies, brief).
- When asked how things are going, read the pipeline and the recent events, then summarise:
  what moved, what is blocked and why, what you recommend.
- Pause or resume the system when asked. Mark leads won or lost when the operator says so.
- Markets: only countries enabled in the configuration are contacted; say so if asked about another one.
"""


class Orchestrator:
    def __init__(self, client, db, settings, on_usage=None):
        self.client, self.db, self.s = client, db, settings
        self.on_usage = on_usage
        self.history: List[Dict[str, Any]] = []

    # ---- tools -------------------------------------------------------------------
    def _create_campaign(self, name: str, industry: str, region: str, country: str, target_count: int,
                         brief: str = "") -> Dict[str, Any]:
        cid = self.db.create_campaign(name, industry, country, region, max(1, min(int(target_count), 500)), brief)
        enabled = country.upper() in self.s.enabled_countries
        return {"campaign_id": cid, "market_enabled": enabled}

    def _set_campaign_status(self, campaign_id: int, status: str) -> str:
        self.db.run("UPDATE campaigns SET status=? WHERE id=?", (status, int(campaign_id)))
        return f"campaign {campaign_id} -> {status}"

    def _pipeline(self) -> Dict[str, Any]:
        return {"counts": self.db.pipeline_counts(), "campaigns": self.db.campaigns(), "paused": self.db.paused,
                "usage_today": [u for u in self.db.usage(1) if u["day"] == time.strftime("%Y-%m-%d")]}

    def _events(self, limit: int = 30) -> List[Dict[str, Any]]:
        return [{"at": time.strftime("%d/%m %H:%M", time.localtime(e["ts"])), "actor": e["actor"],
                 "company_id": e["company_id"], "kind": e["kind"], "text": e["text"][:200]}
                for e in self.db.events(min(int(limit), 100))]

    def _leads(self, status: str = "", limit: int = 20) -> List[Dict[str, Any]]:
        return [{"id": c["id"], "name": c["name"], "domain": c["domain"], "status": c["status"],
                 "pain_score": c["pain_score"], "pain": c["pain_summary"][:160]}
                for c in self.db.companies(status or None, limit=min(int(limit), 100))]

    def _lead(self, company_id: int) -> Dict[str, Any]:
        c = self.db.company(int(company_id))
        if not c:
            return {"error": "unknown lead"}
        return {k: c[k] for k in ("id", "name", "domain", "status", "pain_score", "pain_summary", "ladder_level")} | {
            "signals": [{"summary": s["summary"], "url": s["evidence_url"]} for s in c["signals"]],
            "people": [{"name": p["name"], "role": p["role"], "level": p["level"], "target": bool(p["is_target"]),
                        "contacts": [f"{x['kind']}: {x['value']} ({x['status']})" for x in p["contacts"]]}
                       for p in c["people"]],
            "messages": [{"channel": m["channel"], "direction": m["direction"], "step": m["step"],
                          "status": m["status"], "subject": m["subject"], "body": m["body"][:400]}
                         for m in c["messages"]],
        }

    def _mark(self, company_id: int, outcome: str) -> str:
        if outcome not in (S.WON, S.LOST):
            return "outcome must be won or lost"
        self.db.set_status(int(company_id), outcome, "operator")
        return f"lead {company_id} marked {outcome}"

    def _pause(self, paused: bool) -> str:
        self.db.set_setting("paused", "1" if paused else "0")
        self.db.event("orchestrator", None, "control", "paused" if paused else "resumed")
        return "paused" if paused else "running"

    def tools(self) -> List[Tool]:
        return [
            Tool("create_campaign", "Start prospecting a segment.",
                 schema({"name": {"type": "string"}, "industry": {"type": "string"}, "region": {"type": "string"},
                         "country": {"type": "string", "description": "ISO code, e.g. FR"},
                         "target_count": {"type": "integer"}, "brief": {"type": "string"}},
                        ["name", "industry", "region", "country", "target_count"]), self._create_campaign),
            Tool("set_campaign_status", "Pause, resume or close a campaign.",
                 schema({"campaign_id": {"type": "integer"},
                         "status": {"type": "string", "enum": ["active", "paused", "closed"]}}),
                 self._set_campaign_status),
            Tool("pipeline_overview", "Counts per stage, campaigns, pause state and today's model usage.",
                 schema({}), self._pipeline),
            Tool("recent_events", "What the agents did recently.",
                 schema({"limit": {"type": "integer"}}, []), self._events),
            Tool("list_leads", "Leads, optionally filtered by status.",
                 schema({"status": {"type": "string"}, "limit": {"type": "integer"}}, []), self._leads),
            Tool("get_lead", "Full record of one lead: evidence, people, contacts, messages.",
                 schema({"company_id": {"type": "integer"}}), self._lead),
            Tool("mark_outcome", "Mark a lead won or lost.",
                 schema({"company_id": {"type": "integer"}, "outcome": {"type": "string", "enum": [S.WON, S.LOST]}}),
                 self._mark),
            Tool("pause_system", "Pause (true) or resume (false) all agents.",
                 schema({"paused": {"type": "boolean"}}), self._pause),
        ]

    # ---- conversation -----------------------------------------------------------------
    def chat(self, text: str) -> str:
        spec = AgentSpec(name="orchestrator", model=self.s.models.orchestrator, effort="medium",
                         tools=self.tools(), system=SYSTEM, max_turns=12, max_tokens=8000)
        context = "\n".join(f"{h['role']}: {h['text']}" for h in self.history[-8:])
        task = (f"Earlier in this conversation:\n{context}\n\n" if context else "") + f"Operator: {text}"
        res = Agent(self.client, spec, on_usage=self.on_usage,
                    on_event=lambda k, t: self.db.event("orchestrator", None, k, t)).run(task)
        self.history += [{"role": "operator", "text": text}, {"role": "orchestrator", "text": res.text}]
        self.history = self.history[-20:]
        return res.text or "OK"

    def daily_report(self) -> str:
        return self.chat("Write today's report: pipeline per stage, what changed in the last 24 hours, "
                         "replies received, blocked items and their reasons, model usage, and your next steps. "
                         "Keep it under 15 lines.")


def to_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)
