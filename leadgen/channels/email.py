"""Email channel: SMTP sending (threaded follow-ups, List-Unsubscribe) and IMAP reply detection."""

from __future__ import annotations

import email
import email.utils
import imaplib
import re
import smtplib
import ssl
import time
from email.message import EmailMessage
from typing import Any, Callable, Dict, List, Optional, Tuple


class EmailSender:
    def __init__(self, settings, smtp_factory: Optional[Callable[..., Any]] = None):
        self.s = settings
        self._factory = smtp_factory or smtplib.SMTP

    def build(self, to: str, subject: str, body: str, reply_to_id: str = "",
              references: str = "") -> EmailMessage:
        msg = EmailMessage()
        msg["From"] = email.utils.formataddr((self.s.sender_name or "", self.s.sender_email))
        msg["To"] = to
        msg["Subject"] = subject
        msg["Date"] = email.utils.formatdate(localtime=True)
        domain = self.s.sender_email.split("@")[-1] or "localhost"
        msg["Message-ID"] = email.utils.make_msgid(domain=domain)
        msg["List-Unsubscribe"] = f"<mailto:{self.s.sender_email}?subject=STOP>"
        if reply_to_id:  # keep follow-ups in the same thread
            msg["In-Reply-To"] = reply_to_id
            msg["References"] = (references + " " + reply_to_id).strip()
        msg.set_content(body)
        return msg

    def send(self, msg: EmailMessage) -> str:
        with self._factory(self.s.smtp_host, self.s.smtp_port, timeout=30) as smtp:
            smtp.ehlo()
            if self.s.smtp_port != 465:
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
            smtp.login(self.s.smtp_user, self.s.smtp_password)
            smtp.send_message(msg)
        return msg["Message-ID"]


def parse_reply(raw: bytes) -> Dict[str, Any]:
    msg = email.message_from_bytes(raw)
    refs = " ".join(filter(None, [msg.get("In-Reply-To", ""), msg.get("References", "")]))
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and not part.get_filename():
                body = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
                break
    else:
        payload = msg.get_payload(decode=True) or b""
        body = payload.decode(msg.get_content_charset() or "utf-8", "replace")
    # keep only the new text, drop the quoted thread
    new_text = re.split(r"\n(?:>|On .+wrote:|Le .+a écrit|Am .+schrieb)", body, maxsplit=1)[0].strip()
    return {
        "from": email.utils.parseaddr(msg.get("From", ""))[1].lower(),
        "subject": msg.get("Subject", ""),
        "message_id": msg.get("Message-ID", ""),
        "references": re.findall(r"<[^>]+>", refs),
        "text": new_text[:5000],
        "auto_reply": bool(msg.get("Auto-Submitted", "no").lower() != "no"
                           or re.search(r"out of office|absence|abwesenheit|automatic reply|réponse automatique",
                                        msg.get("Subject", ""), re.I)),
    }


class ReplyWatcher:
    """Polls the inbox and returns new replies (unseen messages)."""

    def __init__(self, settings, imap_factory: Optional[Callable[..., Any]] = None):
        self.s = settings
        self._factory = imap_factory or imaplib.IMAP4_SSL

    def fetch_new(self, since_days: int = 14) -> List[Dict[str, Any]]:
        if not (self.s.imap_host and self.s.imap_user and self.s.imap_password):
            return []
        since = time.strftime("%d-%b-%Y", time.localtime(time.time() - since_days * 86400))
        out = []
        imap = self._factory(self.s.imap_host)
        try:
            imap.login(self.s.imap_user, self.s.imap_password)
            imap.select("INBOX")
            _, data = imap.search(None, "UNSEEN", "SINCE", since)
            for num in (data[0] or b"").split():
                _, parts = imap.fetch(num, "(RFC822)")
                raw = next((p[1] for p in parts if isinstance(p, tuple)), b"")
                if raw:
                    out.append(parse_reply(raw))
        finally:
            try:
                imap.logout()
            except Exception:
                pass
        return out


def match_reply(db, reply: Dict[str, Any]) -> Optional[Tuple[int, Optional[int]]]:
    """Find which lead a reply belongs to: by thread id first, then by sender address."""
    for ref in reply["references"]:
        m = db.row("SELECT company_id, person_id FROM messages WHERE external_id=?", (ref,))
        if m:
            return m["company_id"], m["person_id"]
    m = db.row("SELECT company_id, person_id FROM messages WHERE direction='out' AND channel='email' "
               "AND lower(recipient)=? ORDER BY id DESC LIMIT 1", (reply["from"],))
    return (m["company_id"], m["person_id"]) if m else None
