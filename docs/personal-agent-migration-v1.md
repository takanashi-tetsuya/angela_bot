# Personal Agent Core migration (v1.1)

The accepted direction is a self-contained Python Core, using the public DeepSeek Harness and OpenHands architectures as references, not runtime dependencies. See [the previous architecture decision](personal-agent-architecture.md).

## First integration checkpoint

- The existing authenticated Core admits foreground turns through one lease, independent of transport; during migration old adapter leases are retained. Background work cannot resume until all leases are released.
- The verified personal conversation records transport-admission and acknowledgement status in a bounded RAM-only event projection, separate from model output and persistent delivery receipts. Failed or cancelled turns never become successful transport acknowledgements.
- Owner binding continues to protect the canonical conversation even when the recent-context disk store is disabled.
- Existing scheduled text work and existing character-authored open questions/commitments are projected into one typed agenda. The stores remain authoritative; no duplicate task rows or new execution grants. Reflection review closure is not a verified task completion.
- `/goals list` reads both sources; `/goals cancel thought:note-...` closes an existing reflection review without erasing its source. Existing owner task operations stay unchanged. Remote text does not expose local-only notes.
- Existing self-authored reflections already persist and can be reconsidered by the character's enabled idle thought loop. This checkpoint does not create an additional autonomous execution system.

## Working-context lifecycle checkpoint

The session buffer now owns the ephemeral compaction summary and last delivered memory receipt under the same authenticated canonical owner scope as the dialogue. Desktop and Telegram see the same derived state; clearing or forgetting source dialogue invalidates both derived artifacts. In-flight summarization is cancelled if that state is invalidated while the model is running. Original working-context persistence and delivery recovery are unchanged. No model tools or execution permissions are added.

## Restart recovery checkpoint

The existing delivery ledger now marks future acknowledged personal exchanges eligible for recent-context recovery, without duplicating conversation text or writing the recent-context snapshot on ordinary turns. Startup replays a bounded recent window from confirmed rows into RAM before retrying pending commits. Old unmarked deliveries, unacknowledged sends, raw command notices and changed owner bindings are not imported. Clear/forget tombstones remain authoritative. The new ledger columns are additive; the previous database and data are retained.

## Delivery-bound memory evidence checkpoint

The conversation agent captures source-reference metadata against the current working-context revision before handing a reply to either finalization path. The actual delivery outbox now publishes that receipt only after confirmed acknowledgement, not at preparation or on uncertain sends. Clear/forget invalidates pending candidates; they never move across owner scopes. Receipts are intentionally RAM-only and not presented as proof of the model's internal reasoning. Recovery after a full process restart restores dialogue only, not unrecorded evidence metadata.

## Agenda visibility checkpoint

The unified agenda now shows whether an existing owner entry is a reminder or text-work draft, and the next scheduled time (UTC) only when it is active. The same authenticated owner can inspect a reflection by ID from either frontend; private reflections remain redacted remotely, and a reflection awaiting review is never reported as verified work. Paused reminders and text tasks retain their state after restart; no new execution modes were introduced.

## Joined model and transport lifecycle checkpoint

The verified owner's existing admitted turn now records the actual recall, writer preparation, generation, review and reply-ready stages in its bounded in-process status history, on the same turn ID as transport acknowledgement. Direct commands and recovered deliveries do not invent model stages. Cancelled turns keep their observed stage but do not claim successful delivery, and concurrent or late child tasks cannot attach events to another completed turn. The metadata contains no conversation text or execution grants.

## Cross-surface command ordering checkpoint

The already-authorized private Telegram memory and agenda commands now go through the same admission, session lock and delivery outbox as desktop commands. A clear on Telegram waits for an in-flight desktop answer before clearing shared working context, and a raw command acknowledgement does not become a new conversation exchange. Group, enrollment, transport-specific check-in and mind commands retain their existing routes; no permissions change. An offline test exercises the actual desktop adapter and Telegram command handler with one Core, mocked local model and transport, real SQLite and the existing memory backend.

## Native tool outcome receipt checkpoint

The existing native local chat loop records each bounded memory/public-read observation's registered name and actual status. No arguments, raw responses, tool-call IDs, credentials or private text are retained in this metadata. The most recent delivered personal answer's RAM-only receipt exposes those outcomes to both authenticated surfaces and to a later model request about tool history. Failed/unacknowledged answers, withdrawn working context and process restarts do not leave a visible receipt. The executor and its previous bounds are unchanged.

## Native dialogue execution-state migration

The first protocol-independent typed dialogue loop is now located in
`services/core/personal_dialogue_turn.py`; the local model's protocol adapter
is in `services/core/chatbot/local_dialogue_provider.py`. The old public
search integration no longer owns the decision/observation state machine.
The loop's direct-answer and iterative-read paths are independently tested.
Existing read permissions, privacy boundaries and result budgets remain
unchanged. This migrates one real foreground inference path, not every model
provider or background task runner.

## Reviewed registered test lifecycle

The existing explicitly registered sandbox test's approval request, submitted
decision, denial, confirmed completion and unconfirmed/failed result are
recorded as metadata-only events of the verified personal Core turn. The
Telegram review commands use the same Core admission and acknowledgement
pipeline as desktop review commands. No command, output, token or approval ID
is copied into session status; the existing Gateway remains authoritative.
This does not introduce arbitrary shell execution or extend the allowed
operations.

## Testing / remaining migration

Run `python -m unittest tests.mind.test_personal_agenda tests.mind.test_task_facade tests.mind.test_followup_agenda tests.mind.test_personal_core tests.mind.test_durable_working_context`.

Cloud unit tests do not substitute for real Qwen4, Telegram, Godot, audio or GPU testing. The refactor branch is not production-ready. Remaining work: unify the actual lifecycle of dialogue, memory, and background state, test all existing entry points with the installed dependencies, verify real 64K context, and compare the existing and new branch on the operator's 3090. No migration clears or copies the original memory files. Do not merge until data and behavior parity is verified.
