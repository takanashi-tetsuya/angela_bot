"""Human-text provenance survives recent history without changing writer text."""
from dataclasses import FrozenInstanceError

import pytest

from services.core.chatbot.conversation import ChatTurn, ConversationSessionBuffer


def test_legacy_construction_and_session_defaults_remain_compatible():
    turn = ChatTurn("user", "Original content", "known-message")
    assert turn.message_id == "known-message"
    assert turn.content == "Original content"
    assert turn.source_user_text is None
    sessions = ConversationSessionBuffer()
    sessions.add("room", "user", "Original content", message_id="known-message")
    assert sessions.get("room") == [turn]


@pytest.mark.parametrize("source", ["Look at this", ""])
def test_augmented_writer_content_keeps_exact_human_text_separately(source):
    augmented = source + "\n\n[Generated image observation: a blue scarf]"
    turn = ChatTurn("user", augmented, source_user_text=source)
    assert turn.content == augmented
    assert turn.source_user_text == source
    with pytest.raises(FrozenInstanceError):
        turn.source_user_text = "Changed human statement"
    sessions = ConversationSessionBuffer()
    sessions.add("room", turn.role, turn.content, message_id=turn.message_id,
                 source_user_text=turn.source_user_text)
    sessions.add("room", "assistant", "Actual reply")
    recent = sessions.get("room")
    assert recent[0] == turn
    assert recent[0].source_user_text is not None
    assert recent[1].source_user_text is None
    # Appending the next real user turn retains the same provenance on the old
    # turn; the planner can distinguish it after it becomes recent history.
    sessions.add("room", "user", "Continue", source_user_text="Continue")
    assert sessions.get("room")[0] == turn
    assert [x.content for x in sessions.get("room")] == [augmented, "Actual reply", "Continue"]


def test_replayed_message_is_idempotent_only_with_same_human_source_binding():
    sessions = ConversationSessionBuffer()
    options = dict(message_id="same", source_user_text="Human text")
    sessions.add("room", "user", "Human text plus generated caption", **options)
    sessions.add("room", "user", "Human text plus generated caption", **options)
    assert len(sessions.get("room")) == 1
    for changed_source in (None, "", "Different human text"):
        with pytest.raises(ValueError, match="source text"):
            sessions.add("room", "user", "Human text plus generated caption",
                         message_id="same", source_user_text=changed_source)
    assert sessions.get("room")[0].source_user_text == "Human text"


@pytest.mark.parametrize("role,source", [("assistant", "human"), ("system", "human"),
                                         ("user", 3), ("user", False)])
def test_source_metadata_cannot_relabel_nonhuman_turns_or_coerce_invalid_values(role, source):
    with pytest.raises(ValueError, match="source_user_text"):
        ChatTurn(role, "Content", source_user_text=source)
    sessions = ConversationSessionBuffer()
    with pytest.raises(ValueError, match="source_user_text"):
        sessions.add("room", role, "Content", source_user_text=source)
    assert sessions.get("room") == []


def test_scope_clear_and_eviction_do_not_mix_source_metadata():
    sessions = ConversationSessionBuffer(max_messages=2, max_sessions=2)
    sessions.add("alice", "user", "Generated caption A", message_id="shared-id", source_user_text="")
    sessions.add("bob", "user", "Human B plus caption B", message_id="shared-id", source_user_text="Human B")
    assert sessions.get("alice")[0].source_user_text == ""
    assert sessions.get("bob")[0].source_user_text == "Human B"
    sessions.add("alice", "assistant", "Reply A")
    sessions.add("alice", "user", "Next A", source_user_text="Next A")
    assert [x.source_user_text for x in sessions.get("alice")] == [None, "Next A"]
    sessions.clear("alice")
    assert sessions.get("alice") == []
    assert sessions.get("bob")[0].source_user_text == "Human B"
