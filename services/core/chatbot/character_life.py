"""Desktop-only boundary between chat, authorized human sources and Angela's notes."""
from __future__ import annotations

import json
import re
import unicodedata

from packages.protocol.contracts.delivery import exchange_turn_id
from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot.self_report import describe_ability, describe_options, describe_preference, question_kind
from services.mind.capabilities import general_conditions
from services.core.chatbot.web_answer import requested_search

_OWNER = "desktop:local"
_SESSION = _OWNER + ":session:default"
_PRODUCER = "desktop.dialogue"
_FOCUS_QUESTION = re.compile(
    r"(?:(?:你|妳)(?:現在|现在|剛才|刚才|最近|剛剛|刚刚)?(?:都)?(?:在想|想到|想著|想着)(?:什[麼么]|什么事)|"
    r"(?:今|さっき|最近)?(?:は)?何を考えて(?:い[るた]|た|る)(?:の|んだ)?|"
    r"what (?:are|were) you thinking about)", re.I)
_BOARD_REASON = re.compile(
    r"(?:你|妳)?(?:為什麼|为什么)(?:會|会)?(?:把(?:展牆|展墙|卡片|卡牌))?(?:這[樣样]|这[樣样]|那樣|那样)(?:排序|排列|排)|"
    r"(?:(?:展牆|展墙|卡片)(?:排列|排序|這樣排|这样排)?的)?(?:排列|排序)理由|"
    r"(?:どうして|なんで|なぜ)(?:カードを)?(?:こう|そう|この順番に|この順に)並べた(?:の|んだ)?|"
    r"why did you (?:arrange|order|sort) (?:them|the cards) (?:this|that) way", re.I)


def _direct_question(text: str) -> str:
    text = unicodedata.normalize("NFKC", text.strip()).strip("。?.! ")
    return re.sub(r"^(?:ねえ|安[吉琪]拉|アンジェラ|Angela)[、, ]*", "", text, flags=re.I)


def private_desktop(identity: PlatformIdentity, session: str | None) -> bool:
    return identity.key == _OWNER and session == _SESSION


def asks_screen_capability(text):
    return question_kind(_direct_question(text)) == "ability:screen.observe"


class CharacterLife:
    """Read shareable notes for a writer and project only live, audience-bound SENNMEM sources."""

    def __init__(self, runtime):
        self.runtime = runtime

    def allows(self, identity, session):
        return private_desktop(identity, session)

    @property
    def mode(self):
        return self.runtime.mode

    def _notes(self):
        if self.mode != "active" or self.runtime.owner != _OWNER or self.runtime.store is None:
            return []
        snapshot = self.runtime.store.snapshot()
        if snapshot.owner != _OWNER:
            return []
        return sorted(snapshot.notes, key=lambda note: (note.id == snapshot.focus, note.at), reverse=True)

    def writer_notes(self, identity, session) -> tuple[str, ...]:
        if not private_desktop(identity, session):
            return ()
        # Feature choices have their own grounded representation in writer_self_state.
        return tuple(note.text for note in self._notes() if note.audience == "shareable" and not note.feature_preference)[:2]

    def writer_self_state(self, identity, session):
        if (not private_desktop(identity, session) or self.mode != "active" or self.runtime.owner != _OWNER
                or not getattr(self.runtime, "active", False)):
            return {}
        options = self.runtime.self_capabilities()
        # Only a local answer may reveal consent, audio settings and private wishes. The
        # ordinary writer gets interface names and the limits of what it can verify.
        public = general_conditions(options)
        latest = self.runtime.store.feature_preference()
        choice = latest.feature_preference.model_dump() if latest and latest.audience == "shareable" else None
        return {"capabilities": public, "shareable_preference": choice}

    async def local_feature_reply(self, text, previous=None):
        if (self.mode != "active" or self.runtime.owner != _OWNER or not getattr(self.runtime, "active", False)
                or text.lstrip().startswith("/") or len(text) > 220 or requested_search(text) is not None):
            return None
        old_topic, old_id = previous or (None, None)
        question = question_kind(_direct_question(text), old_topic)
        if not question:
            return None
        if question == "reason" and old_topic == "abilities":
            return None
        topic = old_topic if question == "reason" else question
        if topic.startswith("ability:"):
            return describe_ability(topic.split(":", 1)[1], self.runtime.self_capabilities()), (topic, None)
        if topic == "abilities":
            return describe_options(self.runtime.self_capabilities(), detail=True), (topic, None)
        if question == "reason":
            note = self.runtime.store.feature_preference(note_id=old_id) if old_id else None
        else:
            reconsider = question.startswith("reconsider")
            topic = "extension" if question in {"extension", "reconsider_extension"} else "preference"
            note = await self.runtime.consider_feature(topic, reconsider=reconsider)
        options = self.runtime.self_capabilities()
        answer = "" if question == "reason" else describe_options(options, detail=False)
        basis = self.runtime.store.preference_basis(note.id) if note else []
        if note is None and question != "reason":
            if self.runtime.last_outcome in {"busy", "disabled", "budget_or_backoff"}:
                answer += "今は新しい考えをまとめる時間を取れないの。"
            elif self.runtime.last_outcome in {"unavailable", "stale", "interrupted"}:
                answer += "今は手帳に新しい希望を残せなかったわ。"
        answer += describe_preference(note, options, basis)
        if note is None and question != "reason":
            previous_choice = self.runtime.store.feature_preference(extension_only=topic == "extension")
            if previous_choice:
                answer += describe_preference(previous_choice, options, (), historical=True)
        return answer, (topic, note.id if note else None)

    def writer_previous_speech(self, identity, session) -> str | None:
        store = self.runtime.store
        if (not private_desktop(identity, session) or self.mode != "active" or self.runtime.owner != _OWNER
                or store is None or store.owner != _OWNER):
            return None
        spoken = store.recent_shared_speech()
        if not spoken:
            return None
        # A more recent stock line or screen question can supersede the shared thought.
        latest = self.runtime.budget.last_spontaneous(_OWNER)
        if latest and latest["id"] != spoken["id"] and latest["at"] >= spoken["at"]:
            return None
        return spoken["text"]

    def local_focus_reply(self, text: str) -> str | None:
        # This reply goes straight to the local desktop. A cloud writer, public search,
        # answer journal or voice history must never be fed the private notebook.
        if (self.mode != "active" or self.runtime.owner != _OWNER or text.lstrip().startswith("/")
                or requested_search(text) is not None):
            return None
        question = _direct_question(text)
        if _BOARD_REASON.fullmatch(question):
            return self._board_reason()
        if not _FOCUS_QUESTION.fullmatch(question):
            return None
        notes = self._notes()
        if notes and notes[0].feature_preference:
            note = notes[0]
            return describe_preference(note, self.runtime.self_capabilities(), self.runtime.store.preference_basis(note.id))
        if notes and notes[0].text.strip():
            return f"さっき、こう考えていたの。『{notes[0].text}』"
        if notes:
            return "気になっていることはあるわ。まだうまく日本語でまとめられていないの。"
        return "今はまだ、話せるほどまとまった考えはないわ。"

    def _board_reason(self) -> str:
        if self.runtime.store is None or self.runtime.store.owner != _OWNER:
            return "今は展示の記録を確認できないわ。"
        board, receipt, note = self.runtime.store.last_board_reason()
        if receipt is None:
            return "まだ私がカードを並べ替えた記録はないわ。"
        version = json.loads(receipt.text)["version"]
        prefix = f"私が並べ替えたのは第{version}版よ。"
        if board.last_editor == "user" and board.version > version:
            prefix += "今の配置は、そのあとあなたが変えたものね。"
        if note is None or not note.text.strip():
            return prefix + "そのときの理由までは、今確認できないわ。"
        return prefix + f"あのときはこう考えていたの。『{note.text}』"

    def forget(self, identity, session, source_id) -> None:
        if self.runtime.owner == _OWNER and private_desktop(identity, session):
            self.runtime.revoke_dialogue(source_id)

    def project(self, memory, identity, session, delivery_id, store_identity, *, reply_text=None) -> None:
        if not private_desktop(identity, session):
            return
        if self.runtime.owner != _OWNER or (self.runtime.store and self.runtime.store.owner != _OWNER):
            raise PermissionError("Delivery belongs to a different character")
        if self.runtime.store is None:
            raise RuntimeError("Character store unavailable")
        if not store_identity or memory.storage_identity != store_identity:
            raise RuntimeError("Delivery belongs to a different source store")
        source_id = exchange_turn_id(delivery_id, "user")
        text = memory.delivered_source_text(identity, session, source_id)
        if text is None:
            self.forget(identity, session, source_id)
        else:
            # The ledger is the record of delivery. The SENNMEM source, which can be
            # withdrawn, is the only authority on what the user actually reported.
            self.runtime.store.append_event(_PRODUCER, source_id, "dialogue.delivered", text[:900],
                                            audience="local", foreground=True)
            if isinstance(reply_text, str) and reply_text.strip():
                self.runtime.store.append_event(_PRODUCER, f"{source_id}:reply", "dialogue.assistant",
                                                reply_text.strip()[:900], audience="local", foreground=True)
            self.runtime.wake()

    def record_assistant_reply(self, identity, session, *, reply_id: str, text: str) -> None:
        if (not private_desktop(identity, session) or self.mode not in {"active", "shadow"}
                or self.runtime.store is None or not isinstance(text, str) or not text.strip()):
            return
        self.runtime.store.append_event(_PRODUCER, str(reply_id)[:180], "dialogue.assistant",
                                        text.strip()[:900], audience="local", foreground=True)
        self.runtime.wake()

    def record_sandbox_result(self, identity, session, *, execution_id: str, summary: str,
                              kind: str = "sandbox.result") -> None:
        if (not private_desktop(identity, session) or self.mode not in {"active", "shadow"}
                or self.runtime.store is None or not isinstance(summary, str) or not summary.strip()):
            return
        self.runtime.store.append_event("sandbox.gateway", f"fg:{str(execution_id)[:170]}", kind,
                                        summary.strip()[:900], audience="shareable", foreground=True)
        self.runtime.wake()
