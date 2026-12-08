# Personal continuity: persistent follow-up agenda

The public product descriptions of [ChatGPT memory](https://help.openai.com/en/articles/8590148-memory-in-chatgpt) and [Pulse](https://openai.com/index/introducing-chatgpt-pulse/) motivate distinct history, persistent memory, asynchronous reflection and useful proactive updates. This is an independent functional design, not a reconstruction of any private OpenAI implementation.

Angela already has an owner-bound conversation ledger and Mem0 retrieval, a source-linked MindStore journal, a bounded MindRuntime scheduler, shared desktop/Telegram state, and receipt-gated proactive contact. This change improves continuity rather than adding a parallel agent loop. Earlier questions/commitments remain in a bounded agenda until their review is closed; a due item can be retained without creating a duplicate note or speaking to the owner. A review is not task completion, a new authorization, or proof that a statement is true.

## Behavior

- Up to four earliest pending questions/commitments are surfaced alongside new events and relevant notes, even after a process restart and when no new chat arrives.
- The local model may keep a due item for reconsideration or close its review. A quiet keep persists the same note with a new review time, at least five minutes later. Existing budget, foreground interruption, consent, backoff and delivery constraints remain in force.
- Source withdrawal invalidates derived follow-ups; existing SQLite journal schema is unchanged. No model-generated command, external research job, or network access is added.
- Output remains Japanese, input instructions are English. A deterministic test double exercises the real scheduler; it does not establish Qwen4 behavioral quality.

Run `python -m unittest tests.mind.test_followup_agenda tests.mind.test_personal_core -v` in the installed environment. Verify actual Qwen4 review choices in an opt-in local session before treating this as a reliable personal assistant. This is one increment toward the public-facing functionality, not a claim of full Dot parity or persistent neural consciousness.
