# Personal Agent Core

## Design decision

Angela is a single-person companion with multiple input/output surfaces, rather than a coding assistant with a companion skin. Keep Python and the existing authenticated Core. Use the [OpenHands SDK architecture](https://github.com/OpenHands/docs/blob/main/docs/sdk/arch/overview.mdx) as the main reference for typed events, separated conversation lifecycle, and immutable configuration. Borrow the capability/provider separation and session-log projections from [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/architecture.md). Do not import their entire runtimes or imply that Angela implements their full capability set.

## First migration (implemented)

The platform-independent `PersonalConversationAgent` now owns the admitted conversation turn. `ConversationCoordinator` is the compatibility boundary that builds an `IncomingTurn` and supplies the existing retrieval, memory, model, persona, review and delivery services. The sequence is admitted → recalled → prepared → generated → reviewed → reply_ready. Immutable lifecycle transitions produce a metadata-only projection; this is not a new durable session event log and does not copy private dialogue or reasoning.

Delivery still belongs to the existing outbox. A ready reply does not imply it was sent, and only confirmed delivery may become persistent dialogue. The existing bounded read-only tool paths, permission checks, and context compaction stay unchanged. No new execution grants are introduced. This is a structural first migration, not a complete general-purpose Agent runtime.

## Protocol-independent personal dialogue turn loop

The local native-dialogue path now separates three responsibilities:

- `PersonalDialogueTurn` owns typed read intent/observation pairing, the allowed
  read state, and the actual decide → read → observe → decide loop until a final
  answer. Its state can be exercised without a model or HTTP client.
- `LocalDialogueProvider` translates model decisions and observations into the
  existing OpenAI-compatible wire format. It has no read effect authority.
- The existing personal dialogue integration supplies its two previously scoped
  read implementations (personal memory and published-name lookup). The core's
  closed capability set and limits remain fixed; no shell, generic tool
  registration, external-action authority, or autonomous background execution
  capabilities are introduced by this migration.

Writer review and acknowledgment remain separate from the local dialogue loop:
a final model answer is not an acknowledgment. Native outcomes still become
the existing owner-scoped receipt only through confirmed delivery.

## Direction

- Keep one canonical personal session, using existing RAM-backed recent context and verified delivery records as the source of dialogue history.
- Treat current task state and actual observations as state records separate from the personality. A failed or interrupted request must not be counted as completed.
- Preserve source provenance, temporal metadata, and deletion semantics when projecting memory and compressing history.
- Keep the role/persona as a rendering and decision-context provider, not a second owner of conversation state.
- Keep Telegram, console, and Godot as adapters; avoid creating a new independent memory store per interface.
- Future migrations should remove duplicated *conversation* pipelines only after entry-point and restart tests prove parity. Do not silently broaden tool grants during state refactoring.
