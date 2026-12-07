"""Explicit local-owner binding; never a transport credential or tool grant."""
from dataclasses import dataclass
import os
import re
from .identity import PlatformIdentity

DESKTOP_SESSION = "desktop:local:session:default"


@dataclass(frozen=True)
class PersonalOwner:
    telegram_id: str

    def __post_init__(self):
        if not re.fullmatch(r"[1-9][0-9]{0,18}", self.telegram_id):
            raise ValueError("ANGELA_TELEGRAM_MIND_USER_ID must be a numeric owner ID")

    @property
    def telegram_session(self):
        return f"telegram:{self.telegram_id}:root:{self.telegram_id}"

    @classmethod
    def configured(cls):
        value = os.getenv("ANGELA_TELEGRAM_MIND_USER_ID", "").strip()
        return cls(value) if value else None

    def desktop(self, identity, session):
        return identity.key == "desktop:local" and session == DESKTOP_SESSION

    def telegram(self, identity, session):
        return identity.key == f"telegram:{self.telegram_id}" and session == self.telegram_session

    def allows(self, identity, session):
        return self.desktop(identity, session) or self.telegram(identity, session)

    def memory_scope(self, identity, session):
        # Preserve the existing Telegram owner's scope and speaker; only the
        # verified local desktop's exact private session is mapped onto it.
        if self.allows(identity, session):
            return PlatformIdentity("telegram", self.telegram_id), self.telegram_session
        return identity, session

    def session_key(self, key):
        return self.telegram_session if key == DESKTOP_SESSION else key
