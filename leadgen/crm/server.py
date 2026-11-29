"""CRM: a small JSON API + single-page UI over the pipeline database.

Bound to 127.0.0.1 by default (use an SSH tunnel on the VPS). Exposing it on another interface
requires LEADGEN_CRM_TOKEN.
"""

from __future__ import annotations

import json
import mimetypes
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional

from .. import db as S

STATIC = Path(__file__).resolve().parent / "static"
OPERATOR_STATUSES = {S.WON, S.LOST, S.REPLIED, S.ABANDONED}


def make_server(db, settings, on_social_sent: Optional[Callable[[int, bool], None]] = None) -> ThreadingHTTPServer:
    token = settings.crm_token
    if settings.crm_host not in ("127.0.0.1", "localhost") and not token:
        raise SystemExit("Refusing to expose the CRM without LEADGEN_CRM_TOKEN")

    class Handler(BaseHTTPRequestHandler):
        server_version = "leadgen-crm"

        def log_message(self, *args: Any) -> None:
            pass

        def _send(self, code: int, body: Any, ctype: str = "application/json; charset=utf-8") -> None:
            data = body if isinstance(body, bytes) else (
                body.encode() if isinstance(body, str) else json.dumps(body, ensure_ascii=False, default=str).encode())
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'")
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self) -> bool:
            if not token:
                return True
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
            return self.headers.get("Authorization") == f"Bearer {token}" or q.get("token") == token

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        def do_GET(self) -> None:
            u = urllib.parse.urlsplit(self.path)
            parts = [p for p in u.path.split("/") if p]
            q = dict(urllib.parse.parse_qsl(u.query))
            if not parts or parts[0] != "api":
                name = "index.html" if not parts else parts[-1]
                f = STATIC / name
                if f.is_file() and f.parent == STATIC:
                    return self._send(200, f.read_bytes(), mimetypes.guess_type(name)[0] or "text/plain")
                return self._send(404, {"error": "not found"})
            if not self._authorized():
                return self._send(401, {"error": "unauthorized"})
            if parts == ["api", "overview"]:
                return self._send(200, {"counts": db.pipeline_counts(), "stages": S.STAGES,
                                        "campaigns": db.campaigns(), "paused": db.paused,
                                        "usage": db.usage(7), "events": db.events(40)})
            if parts == ["api", "companies"]:
                rows = db.companies(q.get("status") or None, int(q["campaign"]) if q.get("campaign") else None)
                return self._send(200, rows)
            if len(parts) == 3 and parts[1] == "companies" and parts[2].isdigit():
                c = db.company(int(parts[2]))
                return self._send(200, c) if c else self._send(404, {"error": "not found"})
            if parts == ["api", "to-send"]:
                return self._send(200, db.rows(
                    "SELECT m.*, c.name AS company, p.name AS person FROM messages m JOIN companies c ON c.id=m.company_id "
                    "LEFT JOIN people p ON p.id=m.person_id WHERE m.status IN ('pending_manual','needs_review') ORDER BY m.id"))
            self._send(404, {"error": "not found"})

        def do_POST(self) -> None:
            if not self._authorized():
                return self._send(401, {"error": "unauthorized"})
            parts = [p for p in urllib.parse.urlsplit(self.path).path.split("/") if p]
            try:
                body = self._body()
            except ValueError:
                return self._send(400, {"error": "invalid JSON"})
            if parts == ["api", "campaigns"]:
                need = ("name", "industry", "region", "country")
                if not all(str(body.get(k, "")).strip() for k in need):
                    return self._send(400, {"error": "name, industry, region and country are required"})
                cid = db.create_campaign(body["name"], body["industry"], body["country"], body["region"],
                                         int(body.get("target_count", 20)), body.get("brief", ""))
                return self._send(200, {"id": cid})
            if len(parts) == 4 and parts[1] == "companies" and parts[3] == "status":
                status = body.get("status")
                if status not in OPERATOR_STATUSES:
                    return self._send(400, {"error": f"status must be one of {sorted(OPERATOR_STATUSES)}"})
                db.set_status(int(parts[2]), status, "operator", body.get("note", "")[:300])
                return self._send(200, {"ok": True})
            if len(parts) == 4 and parts[1] == "messages" and parts[3] in ("sent", "skip"):
                if on_social_sent:
                    on_social_sent(int(parts[2]), parts[3] == "sent")
                return self._send(200, {"ok": True})
            if parts in (["api", "pause"], ["api", "resume"]):
                db.set_setting("paused", "1" if parts[1] == "pause" else "0")
                return self._send(200, {"paused": parts[1] == "pause"})
            self._send(404, {"error": "not found"})

    return ThreadingHTTPServer((settings.crm_host, settings.crm_port), Handler)
