"""Writer agent: short, specific, human messages, then a quality gate before anything is sent.

The model drafts; `lint()` rejects the usual AI-slop patterns (flattery, buzzwords, generic
openers, several asks, missing personal evidence) and asks for a rewrite, at most twice.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from ..llm import Agent, AgentSpec, schema

BANNED = [
    # generic openers / filler
    "i hope this email finds you well", "i hope you are well", "j'espère que vous allez bien",
    "je me permets de vous contacter", "ich hoffe, es geht ihnen gut", "in today's fast-paced",
    "dans un monde en constante évolution", "in der heutigen schnelllebigen",
    # hype
    "game-changer", "game changer", "revolutionize", "révolutionner", "revolutionieren", "cutting-edge",
    "synergy", "synergie", "leverage", "unlock", "skyrocket", "seamless", "best-in-class",
    "world-class", "next level", "boost your", "supercharge",
    # pushy / vague
    "n'hésitez pas", "don't hesitate", "zögern sie nicht", "just following up", "just checking in",
    "as per my last email", "quick question", "touching base",
]

DRAFT_SCHEMA = schema({
    "language": {"type": "string", "description": "ISO 639-1 code of the message"},
    "subject": {"type": "string", "description": "email subject, or empty for social messages"},
    "body": {"type": "string", "description": "plain text, no signature, no opt-out line (added later)"},
    "evidence_used": {"type": "string", "description": "the exact fact from our research the message is built on"},
})

SYSTEM = """You are the writer of an autonomous B2B prospecting team. You write first messages and
follow-ups that a busy decision-maker actually reads and answers.

Structure of a first message (max {max_words} words):
1. One line that proves we looked at THEIR company: the specific fact from the research
   (a job ad open for months, a review pattern, a post by the person...). No compliments.
2. What that fact usually costs a company like theirs, in one concrete sentence.
3. What we do about it, in one sentence, with one concrete result or number if the offer has one.
4. One simple, low-effort question as the only ask (e.g. "Worth a 15-minute call next week?").

Follow-ups: shorter (max 70 words), add ONE new useful element (a quick idea, a result, a question),
never guilt-trip, never "just following up". The last follow-up politely closes the loop.

Style: the language of the company's website, plain words, short sentences, first person, no emojis,
no links, no attachments, no bullet points, no exclamation marks, no subject in capitals.
Address the person by name. Never invent facts, numbers, clients or results not in the offer.

Channel rules: email = subject + body. linkedin / instagram / other social = no subject, max 60 words,
even more conversational.

What we sell:
{offer}
"""


def lint(draft: Dict[str, Any], person_name: str, evidence_terms: List[str], max_words: int,
         channel: str = "email") -> List[str]:
    issues: List[str] = []
    body = (draft.get("body") or "").strip()
    low = body.lower()
    words = len(re.findall(r"\w+", body))
    limit = 60 if channel != "email" else max_words
    if words > limit:
        issues.append(f"too long: {words} words (max {limit})")
    if words < 25:
        issues.append("too short to be specific")
    for phrase in BANNED:
        if phrase in low:
            issues.append(f"remove the phrase '{phrase}'")
    first = person_name.split()[0].lower() if person_name else ""
    if first and first not in low:
        issues.append("address the person by name")
    if evidence_terms and not any(t.lower() in low for t in evidence_terms if len(t) > 3):
        issues.append("mention the specific fact from the research")
    if body.count("?") > 2:
        issues.append("one question only")
    if re.search(r"https?://|www\.", low):
        issues.append("no links")
    if "!" in body:
        issues.append("no exclamation marks")
    if channel == "email" and not (draft.get("subject") or "").strip():
        issues.append("add a short subject")
    if (draft.get("subject") or "").isupper() and len(draft.get("subject", "")) > 3:
        issues.append("subject must not be in capitals")
    return issues


def evidence_terms(company: Dict[str, Any]) -> List[str]:
    terms = [company.get("name") or ""]
    for s in company.get("signals", [])[:3]:
        terms += [w for w in re.findall(r"[A-Za-zÀ-ÿ]{5,}", s.get("summary", ""))[:4]]
    return [t for t in terms if t]


class WriterAgent:
    def __init__(self, client, db, settings, on_usage=None, max_words: int = 120):
        self.client, self.db, self.s = client, db, settings
        self.on_usage = on_usage
        self.max_words = max_words

    def draft(self, company: Dict[str, Any], person: Dict[str, Any], channel: str, step: int,
              history: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        spec = AgentSpec(name="writer", model=self.s.models.writer, effort="high", output_schema=DRAFT_SCHEMA,
                         max_turns=3, system=SYSTEM.format(max_words=self.max_words, offer=self.s.offer().strip()))
        signals = "\n".join(f"- {s['summary']} (source: {s['evidence_url']})" for s in company.get("signals", [])[:5])
        past = "\n\n".join(f"[{m['channel']} step {m['step']}] {m['subject']}\n{m['body']}"
                           for m in (history or []) if m["direction"] == "out")
        kind = "first message" if step == 0 else ("follow-up #1" if step == 1 else "final follow-up")
        task = (f"Write the {kind} for channel '{channel}'.\n"
                f"Recipient: {person['name']}, {person['role']} at {company['name'] or company['domain']} "
                f"({company['industry']}, {company['city']} {company['country']}).\n"
                f"Their need (research): {company.get('pain_summary') or '-'}\n"
                f"Evidence:\n{signals or '-'}\n"
                f"Messages already sent:\n{past or 'none'}")
        terms = evidence_terms(company)
        agent = Agent(self.client, spec, on_usage=self.on_usage,
                      on_event=lambda k, t: self.db.event("writer", company["id"], k, t))
        draft: Dict[str, Any] = {}
        issues: List[str] = []
        for attempt in range(3):
            prompt = task if attempt == 0 else (
                task + "\n\nYour previous draft:\n" + draft.get("body", "") +
                "\n\nFix these problems and rewrite it:\n- " + "\n- ".join(issues))
            draft = agent.run(prompt).data or {}
            issues = lint(draft, person["name"], terms, self.max_words, channel)
            if not issues:
                break
        draft["issues"] = issues
        return draft
