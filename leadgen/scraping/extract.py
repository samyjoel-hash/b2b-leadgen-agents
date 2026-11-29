"""Extraction from HTML: emails, phones, social links, people, JSON-LD, tech signals."""

import html as htmllib
import json
import re
import urllib.parse
from typing import Dict, List, Tuple

GENERIC_LOCALS = {
    "contact", "info", "infos", "information", "hello", "bonjour", "accueil", "office",
    "admin", "administration", "support", "sales", "vente", "ventes", "commercial",
    "service", "serviceclient", "service-client", "sav", "compta", "comptabilite",
    "facturation", "billing", "rh", "hr", "recrutement", "jobs", "careers", "emploi",
    "candidature", "communication", "presse", "press", "marketing", "webmaster",
    "noreply", "no-reply", "donotreply", "postmaster", "abuse", "privacy", "rgpd", "dpo",
    "legal", "juridique", "reservation", "reservations", "booking", "commande",
    "commandes", "secretariat", "direction", "team", "equipe", "general", "mail",
}

ROLE_WORDS = [
    "président", "president", "directeur général", "directrice générale", "dg", "ceo",
    "gérant", "gérante", "fondateur", "fondatrice", "founder", "co-fondateur", "cofounder",
    "directeur", "directrice", "director", "head of", "responsable", "manager", "dirigeant",
    "associé", "associée", "partner", "owner", "propriétaire", "cto", "coo", "cfo", "cmo",
    "daf", "drh", "directeur de la publication", "responsable de la publication",
]

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24}")
OBFUSCATED_RE = re.compile(
    r"([A-Za-z0-9._%+-]+)\s*(?:\[\s*at\s*\]|\(\s*at\s*\)|\s+at\s+|\[@\]|\(@\)|\{at\})\s*"
    r"([A-Za-z0-9-]+(?:\s*(?:\[\s*dot\s*\]|\(\s*dot\s*\)|\s+dot\s+|\.)\s*[A-Za-z0-9-]+)+)",
    re.I,
)
PHONE_RE = re.compile(r"(?:(?:\+|00)33[\s.-]?|0)[1-9](?:[\s.-]?\d{2}){4}|\+\d{1,3}[\s.-]?\(?\d{1,4}\)?(?:[\s.-]?\d{2,4}){2,4}")
SOCIAL_HOSTS = {
    "linkedin.com": "linkedin", "facebook.com": "facebook", "instagram.com": "instagram",
    "twitter.com": "twitter", "x.com": "twitter", "youtube.com": "youtube",
    "tiktok.com": "tiktok", "pinterest.com": "pinterest",
}
BAD_EMAIL_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".css", ".js")
BAD_EMAIL_DOMAINS = {"example.com", "domain.com", "email.com", "sentry.io", "wixpress.com",
                     "sentry-next.wixpress.com", "yourdomain.com", "votredomaine.fr"}

PRIORITY_PATH_WORDS = [
    "contact", "mentions", "legal", "equipe", "team", "about", "a-propos", "apropos",
    "qui-sommes", "notre-histoire", "societe", "entreprise", "direction", "management",
    "recrutement", "carriere", "careers", "jobs", "presse", "press", "impressum",
]


def strip_tags(html: str) -> str:
    html = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", html)
    html = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</h\d>|</tr>", "\n", html)
    text = re.sub(r"<[^>]+>", " ", html)
    text = htmllib.unescape(text)
    text = re.sub(r"[ \t\xa0]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def decode_cfemail(hexstr: str) -> str:
    try:
        key = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2))
    except ValueError:
        return ""


def clean_email(e: str) -> str:
    e = urllib.parse.unquote(e).strip().strip(".,;:'\"()<>[]").lower()
    return e.split("?")[0]


def valid_email(e: str) -> bool:
    if not EMAIL_RE.fullmatch(e):
        return False
    local, _, dom = e.partition("@")
    if e.endswith(BAD_EMAIL_SUFFIXES) or dom in BAD_EMAIL_DOMAINS:
        return False
    if len(local) > 64 or re.fullmatch(r"[0-9a-f]{16,}", local):  # tracking hashes
        return False
    return True


def is_generic(email: str) -> bool:
    local = email.split("@")[0].lower()
    base = re.split(r"[.+_-]", local)[0]
    return local in GENERIC_LOCALS or base in GENERIC_LOCALS


def find_emails(html: str) -> List[str]:
    found = []
    for m in re.finditer(r'data-cfemail="([0-9a-fA-F]+)"', html):
        found.append(decode_cfemail(m.group(1)))
    for m in re.finditer(r'mailto:([^"\'?>\s]+)', html, re.I):
        found.append(m.group(1))
    text = htmllib.unescape(html)
    found += EMAIL_RE.findall(text)
    for user, dom in OBFUSCATED_RE.findall(strip_tags(html)):
        dom = re.sub(r"\s*(?:\[\s*dot\s*\]|\(\s*dot\s*\)|\s+dot\s+)\s*", ".", dom, flags=re.I)
        found.append(user + "@" + re.sub(r"\s+", "", dom))
    out = []
    for e in map(clean_email, found):
        if valid_email(e) and e not in out:
            out.append(e)
    return out


def find_phones(text: str) -> List[str]:
    out = []
    for p in PHONE_RE.findall(text):
        digits = re.sub(r"\D", "", p)
        if 9 <= len(digits) <= 15 and p.strip() not in out:
            out.append(p.strip())
    return out[:10]


def find_links(html: str, base_url: str) -> List[Tuple[str, str]]:
    """Return (absolute_url, anchor_text) pairs."""
    links = []
    for m in re.finditer(r'(?is)<a\b[^>]*href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', html):
        href = htmllib.unescape(m.group(1)).strip()
        if href.lower().startswith(("mailto:", "tel:", "javascript:", "data:")):
            continue
        links.append((urllib.parse.urljoin(base_url, href), strip_tags(m.group(2))[:120]))
    return links


def find_socials(links: List[Tuple[str, str]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for url, _ in links:
        host = urllib.parse.urlsplit(url).netloc.lower().replace("www.", "")
        for h, name in SOCIAL_HOSTS.items():
            if host == h or host.endswith("." + h):
                if "share" in url or "intent" in url:
                    continue
                out.setdefault(name, url)
    return out


def json_ld(html: str) -> List[dict]:
    items = []
    for m in re.finditer(r'(?is)<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html):
        try:
            data = json.loads(m.group(1).strip())
        except ValueError:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            d = stack.pop()
            if isinstance(d, dict):
                items.append(d)
                if "@graph" in d and isinstance(d["@graph"], list):
                    stack.extend(d["@graph"])
    return items


NAME = r"([A-ZÀ-Ý][a-zà-ÿ'-]+(?:[ -][A-ZÀ-Ý][a-zà-ÿ'-]+)? +[A-ZÀ-Ý][A-Za-zÀ-ÿ'-]+(?:[ -][A-ZÀ-Ý][A-Za-zÀ-ÿ'-]+)?)"


def find_people(text: str) -> List[Dict[str, str]]:
    """People with a role, e.g. 'Directeur de la publication : Jean Dupont' or 'Jean Dupont, CEO'."""
    people: List[Dict[str, str]] = []
    roles = "|".join(sorted((re.escape(r) for r in ROLE_WORDS), key=len, reverse=True))
    pats = [
        re.compile(rf"(?i:({roles}))[^\n:]{{0,40}}?[ \t]*[:\-–][ \t]*(?:(?:M\.|Mme|Mr|Mrs|Monsieur|Madame)[ \t]+)?{NAME}"),
        re.compile(rf"{NAME}[ \t]*[,\-–|][ \t]*(?i:({roles}))"),
    ]
    # "Directeur Général Mr Paul MARTIN (p.martin@...)" - one person per line, civility before the name
    civ = re.compile(rf"(?m)^[ \t]*([^\n:()@]{{2,60}}?)[ \t]+(?:Mr|Mme|Mlle|M\.|Monsieur|Madame)[ \t]+{NAME}")
    for m in civ.finditer(text):
        role, name = m.group(1).strip(" -–|,").lower(), re.sub(r"\s+", " ", m.group(2)).strip()
        if role and len(role.split()) <= 6 and not any(p["name"] == name for p in people):
            line_end = text.find("\n", m.end())
            ctx = text[m.start(): line_end if line_end > 0 else m.end() + 80]
            people.append({"name": name, "role": role, "context": ctx.strip()})
    for i, pat in enumerate(pats):
        for m in pat.finditer(text):
            role, name = (m.group(1), m.group(2)) if i == 0 else (m.group(2), m.group(1))
            name = re.sub(r"\s+", " ", name).strip()
            if len(name.split()) < 2 or any(w.lower() in ROLE_WORDS for w in name.split()):
                continue
            ctx = text[max(0, m.start() - 60): m.end() + 60].replace("\n", " ")
            entry = {"name": name, "role": role.strip().lower(), "context": ctx.strip()}
            if not any(p["name"] == name for p in people):
                people.append(entry)
    return people[:20]


def tech_signals(html: str, headers: Dict[str, str]) -> Dict[str, object]:
    s: Dict[str, object] = {}
    years = [int(y) for y in re.findall(r"(?:©|&copy;|copyright)\s*(?:\d{4}\s*[-–]\s*)?(\d{4})", html, re.I)]
    if years:
        s["copyright_year"] = max(years)
    m = re.search(r"jquery[.-]?(\d)\.(\d+)", html, re.I)
    if m:
        s["jquery"] = f"{m.group(1)}.{m.group(2)}"
    gen = re.search(r'<meta[^>]+name=["\']generator["\'][^>]+content=["\']([^"\']+)', html, re.I)
    if gen:
        s["generator"] = gen.group(1)
    for cms, needle in (("wordpress", "wp-content"), ("wix", "wixstatic"), ("shopify", "cdn.shopify"),
                        ("squarespace", "squarespace"), ("webflow", "webflow"), ("joomla", "/media/jui/"),
                        ("prestashop", "prestashop"), ("drupal", "drupal")):
        if needle in html.lower():
            s.setdefault("cms", cms)
    s["has_form"] = bool(re.search(r"<form\b", html, re.I))
    s["has_viewport"] = bool(re.search(r'name=["\']viewport', html, re.I))
    s["has_booking"] = bool(re.search(r"calendly|doctolib|zenchef|thefork|resy|booking|réserv", html, re.I))
    s["has_chat"] = bool(re.search(r"intercom|crisp\.chat|tawk\.to|hubspot|zendesk|livechat", html, re.I))
    s["has_analytics"] = bool(re.search(r"googletagmanager|gtag\(|google-analytics|matomo|plausible", html, re.I))
    if "server" in headers:
        s["server"] = headers["server"][:60]
    return s


def priority(url: str, text: str) -> int:
    hay = (urllib.parse.urlsplit(url).path + " " + text).lower()
    for i, w in enumerate(PRIORITY_PATH_WORDS):
        if w in hay:
            return i
    return 100
