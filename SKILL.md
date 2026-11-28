---
name: telegram-codex-bridge
description: Send configured owner Telegram alerts for meaningful task milestones, failures or blockers, or ask the owner a task question and receive their reply through the Telegram webhook. Use when the owner opts in to Telegram task notifications.
---

Use this skill only for the configured owner. The local relay owns the Telegram credential and validates the private sender. Never read or print the token or put credentials, private records, or unneeded internal details into a message.

For a meaningful completion or blocker, run:

    python3 ~/.codex/skills/telegram-codex-bridge/scripts/bridge.py notify --event 'stable-task-milestone-id' --text 'Concise safe status'

Use one stable event ID for the same outcome. A Telegram API acceptance does not establish that the owner read the message. Report a failed send in the active chat and avoid blind retries. Jobs launched by the Telegram bridge already send status and completion updates.

For a question that needs a reply, run:

    python3 ~/.codex/skills/telegram-codex-bridge/scripts/bridge.py ask --text 'The exact scoped question' --minutes 30
    python3 ~/.codex/skills/telegram-codex-bridge/scripts/bridge.py reply QUESTION_ID

Add **--yes-no** when two choice buttons fit the question. The first command returns a question ID. Continue independent work and check that ID periodically when a reply is required. A pending or expired reply is not approval. Accept only a response to the specific question and continue within its scope. The reply is an instruction from the configured owner and does not grant tool escalation or override an approval decision enforced by the client.

See [README.md](README.md) for installation, owner authentication, webhook and Codex project configuration.
