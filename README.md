# Telegram Codex Bridge

Send Codex task alerts to your private Telegram chat, answer a task question by replying in Telegram, and start or continue Codex work in configured projects. The relay needs Python 3.11+, SQLite 3.38+ and an authenticated Codex CLI with App Server support.

## Install

1. Clone the repository and symlink the checkout into Codex skills.

       git clone https://github.com/scoredashapp/telegram-codex-bridge.git ~/telegram-codex-bridge
       mkdir -p ~/.codex/skills ~/.config/telegram-codex-bridge
       ln -s ~/telegram-codex-bridge ~/.codex/skills/telegram-codex-bridge
       chmod 700 ~/.config/telegram-codex-bridge

2. Save the following structure as **~/.config/telegram-codex-bridge/config.json**, set permissions to 600, then fill in your values. Generate the webhook secret with Python's **secrets.token_urlsafe(32)**. The chat ID must be the Telegram user ID of the owner in their private chat. Open the bot in Telegram and send **/start** so Telegram permits replies.

       {
         "bot_token": "REPLACE_WITH_YOUR_BOT_TOKEN",
         "chat_id": 123456789,
         "user_id": 123456789,
         "webhook_secret": "REPLACE_WITH_A_RANDOM_SECRET",
         "port": 8894,
         "default_project": "example",
         "projects": {"example": "/absolute/path/to/your/project"},
         "codex": "/absolute/path/to/codex"
       }

3. Run the relay locally.

       python3 scripts/bridge.py serve

4. Route a stable public HTTPS endpoint to **127.0.0.1:8894** on the same machine and register it.

       python3 scripts/bridge.py register https://your-endpoint.example
       python3 scripts/bridge.py webhook-info

   For development, install **cloudflared** and run **python3 scripts/bridge.py quick-tunnel** in another terminal. The command registers the temporary URL after the health check passes. Keep the relay and the tunnel running. A Quick Tunnel is for development and its URL may change when restarted. For continuous service, use a named tunnel, keep the Mac awake, and run the relay under your service manager. The bridge preserves an unrelated existing Telegram webhook.

## Telegram control panel

Install the owner-only command menu once after registration, then open the panel:

    python3 scripts/bridge.py install-menu
    python3 scripts/bridge.py panel

Open **Menu** beside the message field or send **/panel**. Use the inline buttons for status, projects, chats, new tasks and results. Select a chat or tap **New task**, then type your instructions. Navigation, queued tasks and results update the same bot message. An approval or task question has its own replyable message. For yes-or-no questions, use **ask --yes-no** to add choice buttons. Substantial alerts sent explicitly through the skill are separate messages.

## Commands

| In Telegram | Result |
| --- | --- |
| /panel | Open or refresh the control panel |\n| /projects | List configured project aliases |
| /status example | Show queued and running Telegram jobs and their latest activity |
| /chats example | List recent Codex chats for a configured workspace |
| /new example List what remains to ship | Start a persistent Codex chat in that project |
| /continue example CHAT_ID Run the remaining local tests | Continue a chat in the same workspace |
| /answer QUESTION_ID yes | Reply to the specific task question |

Unprefixed requests start a new Codex chat in the default project. Common progress questions report bridge status. The bridge shows known job progress rather than estimating percentages. Codex chats are stored by the local App Server. Their appearance in any particular Desktop sidebar depends on the local client and workspace.

To integrate an AI task, use **SKILL.md** or call **scripts/bridge.py notify --event EVENT --text MESSAGE**. Use **ask --text QUESTION** to send a replyable question and **reply QUESTION_ID** to read its answer in the waiting task. Reply directly to the bot's question or use **/answer**. When a Telegram-launched Codex job asks a blocking question through the bridge, a reply queues a continuation in the same Codex chat. To continue any other finished workflow, use **/continue** with its Codex chat ID. This is a task-level reply channel. It does not answer native Codex Desktop approval dialogs or grant additional sandbox permissions.

The relay accepts Telegram's secret header and checks both the owner sender and private chat. Update IDs prevent replay. The local config and queue are outside the checkout. Codex runs only in configured workspace roots using the workspace-write sandbox, with shell network access disabled and approval escalation unavailable. Keep the webhook secret and bot token private. Revoke any token shared outside your password manager or secret storage.

See the official [Telegram webhook API](https://core.telegram.org/bots/api#setwebhook) and [Cloudflare Quick Tunnels documentation](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/).
