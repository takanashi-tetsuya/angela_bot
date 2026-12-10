# Persistent scheduled text work

Angela's single personal Core now supports explicit owner-managed recurring text tasks.
Tasks persist in `data/autonomy/scheduled-work.sqlite`; the desktop and verified private
Telegram owner use the same database. No separate daemon, new model, tools, command
execution, external contact, or network access is granted to scheduled work. The
configured local mind text route performs one bounded inference per due wake.

Enable background thinking through the existing settings, or `/mind on` in the
verified Telegram private chat. Then:

- `/work add 60 整数論の問題を少しずつ考える`: immediate first eligible wake,
  then one step every 60 minutes (minimum 5 minutes, maximum 7 days).
- `/work list`: list task IDs and status; `/work show ID`: inspect latest checkpoint.
- `/work pause ID`, `/work resume ID`, `/work cancel ID`.
- `review` means model considers its **unverified draft** ready for owner review,
  not a verified solution. Resume explicitly to continue it.
- An offline period coalesces into one due wake, not a burst of missed calls.
  Foreground conversations, busy settings, disabled background thinking,
  shared daily model-call budget and backoff take precedence. A pause or
  cancellation during inference discards the stale result.

The operator may also manage tasks locally while Core is running:

```sh
.venv/bin/python -m services.mind.scheduled_work add --every 3600 '整数論の問題を少しずつ考える'
.venv/bin/python -m services.mind.scheduled_work list
.venv/bin/python -m services.mind.scheduled_work pause TASK_ID
```

Use the same ANGELA_HOME as Core. While Core is not running, no inference happens;
the database persists. New CLI tasks are picked up by the existing bounded poll.
`ScheduledWork` also distinguishes `origin` (`owner` long-term tasks vs Angela's
`self` todos, `kind` in `research`/`reminder`/`todo`, plus explicit `complete`)
projected into the single `personal_agenda` view. Proactive assistance candidates
first settle in `data/autonomy/proactive-notes.sqlite` (`services/mind/proactive_policy.py`)
as private notes and pass opt-in, quiet-hours, foreground-idle, settling-window,
confidence, cooldown, topic-dedup, and daily-cap restraint rules before any
outreach is reserved.
This supports local reasoning, owner-imported evidence and persistent checkpoints,
not autonomous external research or automatic public submission. Review notifications
and one-shot reminders are available in opted-in private Telegram conversations.
See [personal assistant integration](personal-assistant.md) for goal management,
evidence import, notification boundaries and persistent Core setup.

```sh
.venv/bin/python -m unittest tests.mind.test_proactive_and_budget tests.mind.test_scheduled_work tests.mind.test_followup_agenda tests.mind.test_personal_core -v
```
