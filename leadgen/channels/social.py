"""Social channels (LinkedIn, Instagram, Facebook/Messenger, X): assisted sending.

LinkedIn and Meta do not offer an official API to start a conversation with a stranger, and
automating a personal account breaks their terms and gets it banned. So the system does all
the work (finds the profile, writes the message, tracks the follow-ups) and hands the operator a
ready-to-send card on Telegram: open the profile, paste, tap "Sent". The CRM then counts it as
contacted and the follow-up clock starts.

`SocialChannel` is an interface: an adapter for an official messaging API can replace
`AssistedSocialChannel` without touching the pipeline.
"""

from __future__ import annotations

from typing import Optional, Protocol

SOCIAL_KINDS = ("linkedin", "instagram", "facebook", "x")


class Notifier(Protocol):
    def send_card(self, text: str, buttons: list) -> None: ...


class SocialChannel(Protocol):
    def deliver(self, message_id: int, kind: str, profile_url: str, person: str, company: str, body: str) -> str:
        """Return the message status: 'sent' or 'pending_manual'."""


class AssistedSocialChannel:
    def __init__(self, notifier: Optional[Notifier]):
        self.notifier = notifier

    def deliver(self, message_id: int, kind: str, profile_url: str, person: str, company: str, body: str) -> str:
        if self.notifier is None:
            return "pending_manual"  # visible in the CRM "to send" list
        self.notifier.send_card(
            f"✉️ {kind.upper()} · {person} ({company})\n{profile_url}\n\n{body}",
            [[{"text": "✅ Sent", "callback_data": f"sent:{message_id}"},
              {"text": "⏭ Skip", "callback_data": f"skip:{message_id}"}]],
        )
        return "pending_manual"
