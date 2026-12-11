# Personal Agent Core

## Design decision

Angela is a single-person companion with multiple input/output surfaces, rather than a coding assistant with a companion skin. Keep Python and the existing authenticated Core. Use the [OpenHands SDK architecture](https://github.com/OpenHands/docs/blob/main/docs/sdk/arch/overview.mdx) as the main reference for typed events, separated conversation lifecycle, and immutable configuration. Borrow the capability/provider separation and session-log projections from [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/architecture.md). Do not import their entire runtimes or imply that Angela implements their full capability set.

Execution and review follow the OpenAI Codex model. The vendored `third_party/codex` snapshot (pinned at `rust-v0.166.0`) supplies the upstream Linux sandbox helper (`codex-linux-sandbox`: bubblewrap + seccomp) and the Guardian reviewer template and schema. Angela enforces two layers on top of that snapshot:

- **Sandboxed command execution.** General shell capability is admitted only through the Codex-style sandbox helper: read-only by default, writable roots declared per task, network off unless explicitly granted, workspace-only paths, scrubbed environment, and time/output limits. Host shell, home directory, credentials and hidden paths stay outside every sandbox profile.
- **Layered review.** Each action is judged by hard policy first, then the optional local Guardian-style reviewer (the vendored blocking review template and tenant policy). A model denial, failure, or invalid verdict denies the action. Anything policy marks unsafe still requires explicit human approval with a full preview. Review sees only the current tool request, never the full conversation or other applications' history.

OpenHands contributes the event/observation structure for tool results; DeepSeek Harness contributes capability/provider separation. Neither is a runtime dependency, and neither replaces the Codex sandbox and review references.

## First migration (implemented)

The platform-independent `PersonalConversationAgent` now owns the admitted conversation turn. `ConversationCoordinator` is the compatibility boundary that builds an `IncomingTurn` and supplies the existing retrieval, memory, model, persona, review and delivery services. The sequence is admitted → recalled → prepared → generated → reviewed → reply_ready. Immutable lifecycle transitions produce a metadata-only projection; this is not a new durable session event log and does not copy private dialogue or reasoning.

Delivery still belongs to the existing outbox. A ready reply does not imply it was sent, and only confirmed delivery may become persistent dialogue. The existing bounded read-only tool paths, permission checks, and context compaction stay unchanged. No new execution grants are introduced. This is a structural first migration, not a complete general-purpose Agent runtime.

## Protocol-independent personal dialogue turn loop

The local native-dialogue path now separates three responsibilities:

- `PersonalDialogueTurn` owns typed action/observation pairing, the allowed
  capability state, and the actual decide → action → observe → decide loop until
  a final answer. Its state can be exercised without a model or HTTP client.
- `LocalDialogueProvider` translates model decisions and observations into the
  existing OpenAI-compatible wire format. It has no direct execution or read
  effect authority.
- The existing personal dialogue integration supplies its two previously scoped
  read implementations (personal memory and published-name lookup), and—only
  when explicitly attached by the caller—a `GatewaySandboxBridge`
  (`services/core/sandbox_dialogue_bridge.py`) for `run_command`. Every
  sandbox proposal passes strictly through `SandboxGateway` (hard boundaries,
  approval mode / Guardian fail-closed review, durable `TaskLedger` receipts,
  and the verified `codex-linux-sandbox` helper); models can never call the
  helper directly or supply raw permission profiles.
- Execution outcomes (`ok`, `failed`, `timed_out`, `denied`,
  `approval_required`, `interrupted`, `unavailable`) return to the turn loop as
  typed `SandboxObservation` records. Retries and interrupted runs resolve from
  the task ledger's durable execution receipts without silent re-execution, and
  command outputs are truncated/summarized to a token budget aligned with
  `context_compaction.context_budget()` before entering model context or
  working memory.

Writer review and acknowledgment remain separate from the local dialogue loop:
a final model answer is not an acknowledgment. Native outcomes still become
the existing owner-scoped receipt only through confirmed delivery.

### Prompt and tool definitions

The writer builds named sections with
[`PromptAssembly`](../services/core/chatbot/prompts/assembly.py). Local
personal text turns place changing clock, recall evidence and turn guidance in
the reference message at the end of the history; other routes keep their
existing system-message layout. Static sections do not assert that optional
reference data exists or is absent. An unchanged persona and admitted tool set
can reuse the same system prefix.

Each of public search, personal recall, consolidated notes and the sandbox
bridge owns a [`ToolDefinition`](../services/core/chatbot/tool_description.py)
with its description, parameter schema and optional additional guidance. The
native dialogue integration derives the offered schemas and guidance from the
same admitted capability collection. The writer and native provider carry the
same named system sections, so the common observation rule appears only once.
A single reference-data section explains optional memories, notes, and receipts
independently of note-writing permission. Changing Gateway approval status is
a per-turn application reference. Tool admission, the action/observation loop,
Gateway review and delivery receipts retain their own responsibilities.

Persona profiles define identity and speaking style; `reply_language` produces
the language instruction for the writer and any user-facing persona prompt.
Ordinary dialogue uses general evidence and style rules. Detailed factual
attribution guidance is attached on knowledge or creative routes, while the
existing weather and registered-test handlers supply capability status only
when the subject is relevant, using their existing authorization checks.

## Sandboxed execution and layered review (implemented, opt-in per task)

The Codex-style execution and review stack is implemented under `services/tool_gateway/` (`codex_sandbox.py`, `managed_proxy.py`, `approval_policy.py`, `codex_guard.py`, `sandbox_gateway.py`) and integrated into `PersonalDialogueTurn` via `GatewaySandboxBridge` (`services/core/sandbox_dialogue_bridge.py`). Unless a caller explicitly attaches a `GatewaySandboxBridge` and the operator has installed the root-owned, SHA-256-pinned helper (`/usr/local/lib/angela/codex-linux-sandbox`), sandbox execution stays fail-closed and model-visible execution remains inside the existing closed tool set:

- L0 read-only diagnostics and workspace reads: automatic, unchanged.
- L1 registered tests: rootless Podman, unchanged.
- L2 file writes, scoped reads, and `/test_review` (`reviewed_run_test`): preview plus human approval, unchanged (even if `ANGELA_APPROVAL_MODE` is changed).
- L3 system configuration, deletion, elevation: permanently rejected in every approval mode.

### Approval modes (operator-selected, mirroring Codex)

- **Manual**: every action except automatic L0 reads pauses for explicit human confirmation with a full preview.
- **Auto-review**: hard policy first, then the local Guardian-style reviewer; actions the reviewer allows run in the sandbox without pausing. A reviewer denial, failure, or invalid verdict denies the action. Anything the hard policy reserves for humans still stops for approval.
- **Full access**: sandboxed execution proceeds without per-action confirmation. This is not unrestricted host access: sandbox boundaries, workspace-only paths, and the permanent denials below still apply.

### Writable roots

`tool_workspace/` is the default writable root for every sandboxed task. A task may additionally declare extra writable roots at creation or proposal time; the Gateway validates each declaration (no home-directory root, no symlinks, no hidden paths), records it in the approval preview and receipt, and the sandbox mounts exactly the declared roots for that task. First-time declaration of a new directory requires one human confirmation; later tasks inside the same task may reuse confirmed roots without re-confirming.

### Network posture

Sandboxed execution uses a managed-proxy posture: sandboxed processes reach the network only through a Gateway-managed proxy that enforces a per-task domain allowlist, and direct network access inside the sandbox is blocked. The proxy allowlist is declared per task together with the writable roots. Tasks that need no network simply run with an empty allowlist.

### Permanent boundaries in every mode

- `sudo`, privilege elevation, system configuration, and file deletion are rejected at the Gateway in all modes, including full access. The operator runs those outside Angela.
- The home directory, credentials, and hidden paths are outside every sandbox profile.
- Review sees only the current tool request, never the full conversation.

### Resource notes

- All reasoning routes currently use the single Qwen4 route on the one RTX 3090; foreground generation always takes priority, and background deliberation and reviews queue behind it.
- Background deliberation starts from `min_interval=300s` (`ANGELA_MIND_MIN_INTERVAL`) and `daily_llm_budget=60` (capped at 240), tuned by measurement; background requests carry their own timeout so they cannot hold the queue. Measured on the local RTX 3090 (`Qwen4-35B-A3B` via `scripts/benchmark_background_budget.py`, 2026-12-09): idle foreground TTFT 101.5 ms (total 221.6 ms), background deliberation 574.9 ms (~0.19% GPU duty cycle at 300 s, ~34.5 s/day at budget 60), `enter_foreground()` cancellation in 0.8 ms with preempted foreground TTFT 515.7 ms.
- Guardian review uses the loopback model selected from the same deployment profile as Core. The structured review has its own deadline and output limit.

### Verification checklist (verified)

1. Vendored `codex-linux-sandbox` built, installed as root-owned `0755` with SHA-256 pin (`scripts/install_sandbox_helper.sh`), and verified against system `bwrap`/seccomp.
2. Gateway-managed loopback HTTP/CONNECT proxy (`services/tool_gateway/managed_proxy.py`) enforces per-task domain allowlists, blocks non-global IPs (SSRF/DNS rebinding) and disallowed ports, and keeps direct network access blocked inside the sandbox.
3. Per-task writable roots, domain allowlists, and resource caps (default 30 s timeout / 120 s max, 32 KiB output / 256 KiB max) are enforced by Gateway and the sandbox helper rather than prompt text.
4. Guardian-style review passes the isolated request payload to the configured local model and fails closed in `auto_review` mode on missing configuration, unavailability, timeout, or invalid verdicts.
5. Durable execution receipts (`receipts.sqlite`, including `confirmed_roots` and `sandbox_executions`) record sandboxed actions so retries and interrupted executions resolve cleanly without silent re-execution.
6. Automated unit and live acceptance tests (`tests/security/test_codex_sandbox.py`, `tests/security/test_sandbox_phase2.py`, `tests/mind/test_sandbox_dialogue_turn.py`, `tests/mind/test_proactive_and_budget.py`, `tests/mind/test_phase5_memory_and_integration.py`) verify workspace scoping, no credential/home/recovery access, proxy-enforced network posture, approval flows, fail-closed Guardian behavior, and context-budget output truncation.

## Direction

- Keep one canonical personal session, using existing RAM-backed recent context (`RecentContextStore`, batch-persisted every 8 exchanges or 300 s and immediately committing privacy `clear`/`forget` tombstones for crash recovery) and verified delivery records as the source of dialogue history.
- Active long-term memory recall (`native_memory_tool.recall_personal`) returns structured temporal bounds, revision signals, and linked source associations alongside original evidence, while keeping system instructions and tool guidance in concise English separate from delivered persona dialogue in working memory.
- Treat current task state and actual observations as state records separate from the personality. A failed or interrupted request must not be counted as completed.
- Preserve source provenance, temporal metadata, and deletion semantics when projecting memory and compressing history.
- Keep the role/persona as a rendering and decision-context provider, not a second owner of conversation state.
- Keep Telegram, console, and Godot as adapters; avoid creating a new independent memory store per interface. Use `services/core/surface_audit.py` (`audit_surfaces()`) to inspect live readiness across Godot desktop, Telegram, Qwen3-TTS, psychology, motion, and the root-pinned `codex-linux-sandbox` helper.
- Future migrations should remove duplicated *conversation* pipelines only after entry-point and restart tests prove parity. Do not silently broaden tool grants during state refactoring; the sandbox roadmap above is the only planned widening, and it lands as an explicit, tested grant.
