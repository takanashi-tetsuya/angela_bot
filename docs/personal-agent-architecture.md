# Personal Agent Core

## Design decision

Angela is a single-person companion with multiple input/output surfaces, rather than a coding assistant with a companion skin. Keep Python and the existing authenticated Core. Use the [OpenHands SDK architecture](https://github.com/OpenHands/docs/blob/main/docs/sdk/arch/overview.mdx) as the main reference for typed events, separated conversation lifecycle, and immutable configuration. Borrow the capability/provider separation and session-log projections from [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/architecture.md). Do not import their entire runtimes or imply that Angela implements their full capability set.

Execution and review follow the OpenAI Codex model. The vendored `third_party/codex` snapshot (pinned at `rust-v0.166.0`) already carries the upstream Linux sandbox helper (bubblewrap + seccomp with a legacy Landlock path) and the Guardian reviewer template and schema. Angela builds on that snapshot as the reference for two things it does not yet run:

- **Sandboxed command execution.** General shell capability is admitted only through the Codex-style sandbox helper: read-only by default, writable roots declared per task, network off unless explicitly granted, workspace-only paths, scrubbed environment, and time/output limits. Host shell, home directory, credentials and hidden paths stay outside every sandbox profile.
- **Layered review.** Each action is judged by hard policy first, then the optional local Guardian-style reviewer (the vendored blocking review template and tenant policy). A model denial, failure, or invalid verdict denies the action. Anything policy marks unsafe still requires explicit human approval with a full preview. Review sees only the current tool request, never the full conversation or other applications' history.

OpenHands contributes the event/observation structure for tool results; DeepSeek Harness contributes capability/provider separation. Neither is a runtime dependency, and neither replaces the Codex sandbox and review references.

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

## Sandbox and review roadmap (not yet granted)

The Codex-style execution capability above is a documented direction, not a current grant. The existing gateway levels stay in force until the roadmap below lands:

- L0 read-only diagnostics and workspace reads: automatic, unchanged.
- L1 registered tests: rootless Podman, unchanged.
- L2 file writes and scoped reads: preview plus human approval, unchanged.
- L3 system configuration, deletion, elevation: still rejected; the sandbox roadmap does not change this default.

### Approval modes (operator-selected, mirroring Codex)

- **Manual**: every action except automatic L0 reads pauses for explicit human confirmation with a full preview.
- **Auto-review**: hard policy first, then the local Guardian-style reviewer; actions the reviewer allows run in the sandbox without pausing. A reviewer denial, failure, or invalid verdict denies the action. Anything the hard policy reserves for humans still stops for approval.
- **Full access**: sandboxed execution proceeds without per-action confirmation. This is not unrestricted host access: sandbox boundaries, workspace-only paths, and the permanent denials below still apply.

### Permanent boundaries in every mode

- `sudo`, privilege elevation, system configuration, and file deletion are rejected at the Gateway in all modes, including full access. The operator runs those outside Angela.
- The home directory, credentials, and hidden paths are outside every sandbox profile.
- Review sees only the current tool request, never the full conversation.

### Resource notes

- All reasoning routes currently use the single Qwen4 route on the one RTX 3090.
- Guardian review uses the existing local guardian model configuration. It starts on demand and releases after each review; review launches queue behind foreground generation so the guardian weights and Qwen4 do not contend for VRAM at the same time.

Admitting sandboxed general execution requires, at minimum:

1. Building and pinning the vendored `codex-linux-sandbox` helper, with the host's `bwrap`/`seccomp` capability verified per deployment.
2. A new policy level that names writable roots, network posture, and time limits per task, enforced by the helper rather than by prompt text.
3. Guardian-style review wired to the existing local guardian model, fail-closed on any reviewer fault, applied per the selected approval mode on top of the hard policy.
4. Execution receipts (already implemented in the task ledger) extended to sandboxed commands, so retries and interrupted actions are resolvable.
5. Acceptance tests proving: workspace-only paths, no credential access, network posture, approval flow, and that reviewer failure denies rather than fails open.

Until then, model-visible execution stays inside the existing closed tool set.

## Direction

- Keep one canonical personal session, using existing RAM-backed recent context and verified delivery records as the source of dialogue history.
- Treat current task state and actual observations as state records separate from the personality. A failed or interrupted request must not be counted as completed.
- Preserve source provenance, temporal metadata, and deletion semantics when projecting memory and compressing history.
- Keep the role/persona as a rendering and decision-context provider, not a second owner of conversation state.
- Keep Telegram, console, and Godot as adapters; avoid creating a new independent memory store per interface.
- Future migrations should remove duplicated *conversation* pipelines only after entry-point and restart tests prove parity. Do not silently broaden tool grants during state refactoring; the sandbox roadmap above is the only planned widening, and it lands as an explicit, tested grant.
