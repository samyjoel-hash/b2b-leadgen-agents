"""Polite HTTP fetcher: robots.txt, per-domain rate limit, retries, charset detection.

Standard library only (Python 3.9+).
"""

import gzip
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import zlib
from dataclasses import dataclass, field
from typing import Dict, Optional

USER_AGENT = "Mozilla/5.0 (compatible; lead-engine/0.1)"
MAX_BYTES = 3_000_000


@dataclass
class Page:
    url: str
    status: int
    text: str = ""
    content_type: str = ""
    headers: Dict[str, str] = field(default_factory=dict)
    error: str = ""

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300 and not self.error


class Fetcher:
    def __init__(self, delay: float = 1.5, timeout: float = 15.0, retries: int = 2,
                 respect_robots: bool = True, user_agent: str = USER_AGENT):
        self.delay = delay
        self.timeout = timeout
        self.retries = retries
        self.respect_robots = respect_robots
        self.user_agent = user_agent
        self._last: Dict[str, float] = {}
        self._robots: Dict[str, Optional[urllib.robotparser.RobotFileParser]] = {}
        self._lock = threading.Lock()
        self._ctx = ssl.create_default_context()

    # ---- politeness -------------------------------------------------------
    def _wait_turn(self, host: str) -> None:
        with self._lock:
            now = time.monotonic()
            wait = self._last.get(host, 0) + self.delay - now
            self._last[host] = max(now, self._last.get(host, 0) + self.delay)
        if wait > 0:
            time.sleep(wait)

    def allowed(self, url: str) -> bool:
        if not self.respect_robots:
            return True
        parts = urllib.parse.urlsplit(url)
        base = f"{parts.scheme}://{parts.netloc}"
        if base not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            page = self._raw_get(base + "/robots.txt", check_robots=False)
            if page.ok:
                rp.parse(page.text.splitlines())
                self._robots[base] = rp
            else:
                self._robots[base] = None  # no robots.txt -> everything allowed
        rp = self._robots[base]
        return True if rp is None else rp.can_fetch(self.user_agent, url)

    # ---- fetching ---------------------------------------------------------
    def get(self, url: str) -> Page:
        if not self.allowed(url):
            return Page(url, 0, error="blocked by robots.txt")
        return self._raw_get(url)

    def _raw_get(self, url: str, check_robots: bool = True) -> Page:
        host = urllib.parse.urlsplit(url).netloc.lower()
        last_error = ""
        for attempt in range(self.retries + 1):
            self._wait_turn(host)
            req = urllib.request.Request(url, headers={
                "User-Agent": self.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "fr,en;q=0.8",
                "Accept-Encoding": "gzip, deflate",
            })
            try:
                with urllib.request.urlopen(req, timeout=self.timeout, context=self._ctx) as resp:
                    raw = resp.read(MAX_BYTES)
                    headers = {k.lower(): v for k, v in resp.headers.items()}
                    return Page(resp.geturl(), resp.status, decode(raw, headers),
                                headers.get("content-type", ""), headers)
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504) and attempt < self.retries:
                    time.sleep(2 ** attempt * 2)
                    continue
                return Page(url, e.code, error=f"HTTP {e.code}")
            except (urllib.error.URLError, socket.timeout, ConnectionError, ssl.SSLError) as e:
                last_error = str(getattr(e, "reason", e))
                if attempt < self.retries:
                    time.sleep(2 ** attempt)
                    continue
        return Page(url, 0, error=last_error or "network error")


def decode(raw: bytes, headers: Dict[str, str]) -> str:
    enc = headers.get("content-encoding", "")
    try:
        if "gzip" in enc:
            raw = gzip.decompress(raw)
        elif "deflate" in enc:
            raw = zlib.decompress(raw, -zlib.MAX_WBITS)
    except (OSError, zlib.error):
        pass
    charset = None
    m = re.search(r"charset=([\w-]+)", headers.get("content-type", ""), re.I)
    if m:
        charset = m.group(1)
    else:
        m = re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", raw[:4000], re.I)
        if m:
            charset = m.group(1).decode("ascii", "ignore")
    for cs in (charset, "utf-8", "latin-1"):
        if not cs:
            continue
        try:
            return raw.decode(cs)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", "replace")


def normalize_site(url_or_domain: str) -> str:
    s = url_or_domain.strip()
    if not re.match(r"https?://", s, re.I):
        s = "https://" + s
    parts = urllib.parse.urlsplit(s)
    return f"{parts.scheme}://{parts.netloc.lower()}"


def domain_of(url: str) -> str:
    host = urllib.parse.urlsplit(url if "//" in url else "//" + url).netloc.lower()
    host = host.split(":")[0]
    return host[4:] if host.startswith("www.") else host
