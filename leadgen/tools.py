"""Client-side tools shared by the agents: polite fetching, site crawling, page reading with a
cheap model, and email verification. Web *search* (LinkedIn posts, Reddit, forums, job boards,
press) uses Anthropic's server-side web search tool, declared per agent in llm.AgentSpec.

Scope by design: public pages only, robots.txt respected, no logged-in scraping of social networks.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, List, Optional

from .llm import Agent, AgentSpec, Tool, schema
from .scraping import extract, mail
from .scraping.fetch import Fetcher, domain_of, normalize_site

PRIORITY_WORDS = extract.PRIORITY_PATH_WORDS


class WebTools:
    def __init__(self, fetcher: Optional[Fetcher] = None, reader: Optional[Callable[[str, str], Dict]] = None,
                 smtp_checks: bool = True):
        self.fetcher = fetcher or Fetcher(delay=1.5)
        self.reader = reader          # (page_text, question) -> dict, usually a Haiku agent
        self.smtp_checks = smtp_checks

    # ---- raw tools -------------------------------------------------------------------
    def fetch_page(self, url: str) -> Dict[str, Any]:
        page = self.fetcher.get(url)
        if not page.ok:
            return {"url": url, "error": page.error or f"HTTP {page.status}"}
        links = extract.find_links(page.text, page.url)
        return {
            "url": page.url,
            "text": extract.strip_tags(page.text)[:8000],
            "emails": extract.find_emails(page.text),
            "phones": extract.find_phones(extract.strip_tags(page.text)),
            "socials": extract.find_socials(links),
            "people": extract.find_people(extract.strip_tags(page.text)),
            "tech": extract.tech_signals(page.text, page.headers),
            "key_links": [u for u, t in links if extract.priority(u, t) < 100][:25],
        }

    def crawl_site(self, site: str, max_pages: int = 10) -> Dict[str, Any]:
        """Read a company site, contact / legal notice / team / jobs pages first."""
        base = normalize_site(site)
        dom = domain_of(base)
        queue, seen, pages = [(0, base + "/")], set(), []
        while queue and len(pages) < max_pages:
            queue.sort()
            _, url = queue.pop(0)
            key = url.split("#")[0].rstrip("/")
            if key in seen:
                continue
            seen.add(key)
            page = self.fetcher.get(url)
            if not page.ok:
                continue
            text = extract.strip_tags(page.text)
            links = extract.find_links(page.text, page.url)
            pages.append({
                "url": page.url,
                "excerpt": text[:1500],
                "emails": extract.find_emails(page.text),
                "people": extract.find_people(text),
                "hiring": bool(re.search(r"recrut|karriere|career|jobs|emploi|stellen", page.url, re.I)),
            })
            if len(pages) == 1:
                pages[0]["tech"] = extract.tech_signals(page.text, page.headers)
                pages[0]["socials"] = extract.find_socials(links)
            for href, anchor in links:
                if domain_of(href) == dom and not href.lower().endswith((".pdf", ".jpg", ".png", ".zip")):
                    prio = extract.priority(href, anchor)
                    if prio < 100 or len(pages) < 3:
                        queue.append((prio + 1, href))
        return {"domain": dom, "pages": pages}

    def read_page(self, url: str, question: str) -> Dict[str, Any]:
        """Fetch a long page and let the cheap reader model answer a precise question about it."""
        page = self.fetcher.get(url)
        if not page.ok:
            return {"url": url, "error": page.error or f"HTTP {page.status}"}
        text = extract.strip_tags(page.text)[:60_000]
        if self.reader is None:
            return {"url": page.url, "text": text[:6000]}
        return {"url": page.url, **self.reader(text, question)}

    def verify_email(self, email: str) -> Dict[str, Any]:
        email = email.strip().lower()
        if not extract.valid_email(email):
            return {"email": email, "status": "invalid"}
        if extract.is_generic(email):
            return {"email": email, "status": "generic", "detail": "generic inbox, not a decision-maker"}
        if not self.smtp_checks:
            mx = mail.mx_lookup(email.split("@")[1])
            return {"email": email, "status": "unknown" if mx else "no_mx", "provider": mail.mail_provider(mx)}
        return mail.verify(email)

    def email_candidates(self, full_name: str, domain: str, known_email: str = "", known_name: str = "") -> Dict[str, Any]:
        """Candidate addresses, the domain pattern first when a colleague's address is known."""
        pattern = mail.detect_pattern(known_email, known_name) if known_email and known_name else None
        return {"pattern": pattern, "candidates": mail.candidates(full_name, domain_of(domain), pattern)[:6]}

    # ---- as Claude tools --------------------------------------------------------------
    def as_tools(self, include: Optional[List[str]] = None) -> List[Tool]:
        tools = [
            Tool("fetch_page", "Fetch one public web page: text, emails, phones, social links, people with roles, "
                 "technology hints and the important internal links.",
                 schema({"url": {"type": "string", "description": "absolute http(s) URL"}}), self.fetch_page),
            Tool("crawl_site", "Crawl a company website (contact, legal notice, team, about and jobs pages first) "
                 "and return per-page excerpts, emails and named people.",
                 schema({"site": {"type": "string", "description": "domain or URL"},
                         "max_pages": {"type": "integer", "description": "1-15, default 10"}}, ["site"]),
                 lambda site, max_pages=10: self.crawl_site(site, max(1, min(int(max_pages), 15)))),
            Tool("read_page", "Read a long page (job ad, article, forum thread) and answer a precise question "
                 "about it, with quotes.",
                 schema({"url": {"type": "string"}, "question": {"type": "string"}}), self.read_page),
            Tool("verify_email", "Check an email address: syntax, generic inbox, MX and SMTP mailbox check "
                 "(statuses: verified, rejected, catch_all, unknown, no_mx, generic, invalid).",
                 schema({"email": {"type": "string"}}), self.verify_email),
            Tool("email_candidates", "Generate likely addresses for a person at a domain. Pass a colleague's known "
                 "address and name to learn the company's pattern. Candidates must be verified before use.",
                 schema({"full_name": {"type": "string"}, "domain": {"type": "string"},
                         "known_email": {"type": "string"}, "known_name": {"type": "string"}},
                        ["full_name", "domain"]), self.email_candidates),
        ]
        return [t for t in tools if include is None or t.name in include]


READER_SCHEMA = schema({
    "answer": {"type": "string"},
    "quotes": {"type": "array", "items": {"type": "string"}},
    "found": {"type": "boolean"},
})


def haiku_reader(client: Any, model: str, on_usage=None) -> Callable[[str, str], Dict]:
    """A cheap, tool-less reader: extracts the answer to one question from one page."""
    spec = AgentSpec(
        name="reader", model=model, effort="low", output_schema=READER_SCHEMA, max_turns=2, max_tokens=4000,
        system="You read one web page and answer one question about it. Use only the page. "
               "Quote the exact sentences that support the answer. If the page does not answer, set found=false.",
    )

    def read(text: str, question: str) -> Dict:
        res = Agent(client, spec, on_usage=on_usage).run(f"QUESTION: {question}\n\nPAGE:\n{text}")
        return res.data or {"answer": res.text, "quotes": [], "found": bool(res.text)}

    return read


def compact(obj: Any, limit: int = 4000) -> str:
    s = json.dumps(obj, ensure_ascii=False, default=str)
    return s if len(s) <= limit else s[:limit] + "…"
