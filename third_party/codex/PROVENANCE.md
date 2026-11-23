# OpenAI Codex

These directories are unmodified copies from `openai/codex`, tag `rust-v0.166.0`, commit `6ff1e1ca3b30fc8b914720681fcf5fe62e95f856`. The two top-level license files are also copied verbatim. Keep the directory names relative to the upstream repository. [Upstream release source](https://github.com/openai/codex/tree/6ff1e1ca3b30fc8b914720681fcf5fe62e95f856)

The Linux sandbox runs via the matching official CLI distribution. The Python gateway invokes the native sandbox for host diagnostics and the official Linux helper's externally isolated profile inside rootless Podman for tests. Angela builds the review output parser and schema directly from `codex-rs/ext/guardian-reviewer/src/assessment.rs`. Its local classifier uses the upstream blocking review template and tenant policy. Instructions for building the adapter are in [the gateway guide](../../docs/tool-gateway.md).

To verify a snapshot, use `git archive` at the pinned commit for `LICENSE`, `NOTICE`, `codex-rs/linux-sandbox`, `codex-rs/ext/guardian-reviewer` and `codex-rs/prompts/templates/guardian`, then compare each extracted file. The enum bindings and command-line adapter in `infra/codex_guardian` belong to the integration.
