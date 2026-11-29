"""Email intelligence: MX lookup, provider detection, SMTP verification, pattern learning.

Only an address that a mail server explicitly accepts (and whose domain is NOT a catch-all)
is ever marked "verified". Everything else keeps an honest status.

Statuses:
  verified   - RCPT TO accepted (250/251) and a random address on the domain was rejected
  rejected   - RCPT TO refused (550/551/553...)  -> the address does not exist
  catch_all  - the domain accepts every address, so acceptance proves nothing
  unknown    - could not check (port 25 blocked, greylisting, timeout, provider blocks checks)
  no_mx      - the domain has no mail server
"""

import json
import random
import re
import shutil
import smtplib
import socket
import string
import subprocess
import unicodedata
import urllib.request
from typing import Dict, List, Optional, Tuple

DOH = ["https://cloudflare-dns.com/dns-query", "https://dns.google/resolve"]
_MX_CACHE: Dict[str, List[Tuple[int, str]]] = {}
_CATCHALL_CACHE: Dict[str, Optional[bool]] = {}

PROVIDERS = {
    "google": ("google.com", "googlemail.com"),
    "microsoft365": ("outlook.com", "protection.outlook.com"),
    "ovh": ("ovh.net", "ovh.com"),
    "ionos": ("ionos.", "1and1", "kundenserver.de"),
    "gandi": ("gandi.net",),
    "orange": ("orange.fr", "wanadoo.fr"),
    "zoho": ("zoho.",),
    "proofpoint": ("pphosted.com",),
    "mimecast": ("mimecast.com",),
}


def mx_lookup(domain: str) -> List[Tuple[int, str]]:
    domain = domain.lower().strip(".")
    if domain in _MX_CACHE:
        return _MX_CACHE[domain]
    records: List[Tuple[int, str]] = []
    if shutil.which("dig"):
        try:
            out = subprocess.run(["dig", "+short", "MX", domain], capture_output=True,
                                 text=True, timeout=8).stdout
            for line in out.splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[0].isdigit():
                    records.append((int(parts[0]), parts[1].rstrip(".").lower()))
        except (subprocess.SubprocessError, OSError):
            pass
    if not records:
        for url in DOH:
            try:
                req = urllib.request.Request(f"{url}?name={domain}&type=MX",
                                             headers={"Accept": "application/dns-json"})
                with urllib.request.urlopen(req, timeout=8) as r:
                    data = json.loads(r.read().decode())
                for a in data.get("Answer", []) or []:
                    if a.get("type") == 15:
                        pref, host = a["data"].split()
                        records.append((int(pref), host.rstrip(".").lower()))
                if records or data.get("Status") == 3:
                    break
            except (OSError, ValueError, KeyError):
                continue
    records.sort()
    _MX_CACHE[domain] = records
    return records


def mail_provider(mx: List[Tuple[int, str]]) -> str:
    hosts = " ".join(h for _, h in mx)
    for name, needles in PROVIDERS.items():
        if any(n in hosts for n in needles):
            return name
    return "other" if mx else "none"


def _rcpt(mx_host: str, addresses: List[str], helo: str, timeout: float) -> Dict[str, Tuple[int, str]]:
    res: Dict[str, Tuple[int, str]] = {}
    with smtplib.SMTP(mx_host, 25, timeout=timeout, local_hostname=helo) as s:
        s.ehlo_or_helo_if_needed()
        try:
            if s.has_extn("starttls"):
                s.starttls()
                s.ehlo()
        except (smtplib.SMTPException, OSError):
            pass
        s.mail(f"verify@{helo}")
        for a in addresses:
            code, msg = s.rcpt(a)
            res[a] = (code, msg.decode("utf-8", "replace") if isinstance(msg, bytes) else str(msg))
    return res


def port25_open(timeout: float = 5.0) -> bool:
    """Quick check that this machine can reach port 25 at all (many ISPs/clouds block it)."""
    for host in ("gmail-smtp-in.l.google.com", "mx1.ovh.net"):
        try:
            with socket.create_connection((host, 25), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def verify(email: str, helo: str = "localhost", timeout: float = 12.0) -> Dict[str, object]:
    email = email.strip().lower()
    domain = email.split("@")[-1]
    mx = mx_lookup(domain)
    out: Dict[str, object] = {"email": email, "mx": mx[0][1] if mx else "", "provider": mail_provider(mx)}
    if not mx:
        out.update(status="no_mx", detail="domain has no MX record")
        return out
    probe = "".join(random.choices(string.ascii_lowercase + string.digits, k=14)) + "@" + domain
    last_err = ""
    for _, host in mx[:2]:
        try:
            r = _rcpt(host, [email, probe], helo, timeout)
        except (smtplib.SMTPException, OSError) as e:
            last_err = str(e)[:200]
            continue
        code, msg = r[email]
        p_code, _ = r[probe]
        _CATCHALL_CACHE[domain] = 200 <= p_code < 300
        if 200 <= code < 300:
            if 200 <= p_code < 300:
                out.update(status="catch_all", detail="the domain accepts any address")
            else:
                out.update(status="verified", detail=f"{code} {msg[:120]}")
        elif code in (550, 551, 552, 553, 554) and not re.search(r"block|spam|policy|reputation|denied|banned", msg, re.I):
            out.update(status="rejected", detail=f"{code} {msg[:120]}")
        else:
            out.update(status="unknown", detail=f"{code} {msg[:120]}")
        return out
    out.update(status="unknown", detail=f"SMTP unreachable (port 25 blocked?): {last_err}")
    return out


# ---- name / pattern handling ----------------------------------------------------------

def ascii_slug(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z-]", "", s.replace(" ", "-"))


def split_name(full: str) -> Tuple[str, str]:
    parts = [p for p in re.split(r"\s+", full.strip()) if p]
    if len(parts) < 2:
        return ascii_slug(full), ""
    # French style "DUPONT Jean": an all-caps word is the last name
    if parts[0].isupper() and not parts[-1].isupper():
        return ascii_slug(" ".join(parts[1:])), ascii_slug(parts[0])
    return ascii_slug(parts[0]), ascii_slug(" ".join(parts[1:]))


PATTERNS = {
    "first.last": lambda f, l: f"{f}.{l}",
    "flast": lambda f, l: f"{f[:1]}{l}",
    "f.last": lambda f, l: f"{f[:1]}.{l}",
    "first": lambda f, l: f,
    "firstlast": lambda f, l: f"{f}{l}",
    "first_last": lambda f, l: f"{f}_{l}",
    "first-last": lambda f, l: f"{f}-{l}",
    "last.first": lambda f, l: f"{l}.{f}",
    "lastf": lambda f, l: f"{l}{f[:1]}",
    "last": lambda f, l: l,
    "firstl": lambda f, l: f"{f}{l[:1]}",
}


def detect_pattern(email: str, full_name: str) -> Optional[str]:
    local = email.split("@")[0].lower()
    f, l = split_name(full_name)
    if not f or not l:
        return None
    for name, fn in PATTERNS.items():
        if fn(f, l) == local or fn(f.replace("-", ""), l.replace("-", "")) == local:
            return name
    return None


def candidates(full_name: str, domain: str, known_pattern: Optional[str] = None) -> List[str]:
    f, l = split_name(full_name)
    if not f or not l:
        return []
    order = list(PATTERNS)
    if known_pattern in PATTERNS:
        order.remove(known_pattern)
        order.insert(0, known_pattern)
    out = []
    for p in order:
        local = PATTERNS[p](f.replace("-", ""), l.replace("-", ""))
        e = f"{local}@{domain}"
        if local and e not in out:
            out.append(e)
    return out
