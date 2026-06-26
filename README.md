# Telegram Codex Bot

This bot lets one authorized Telegram chat talk to the local Codex CLI and
upload files into a local inbox for follow-up prompts.

It reads credentials from `/home/lev/.config/codex-telegram.env` by default.
Keep that file outside GitHub and do not commit it:

```text
TELEGRAM_BOT_TOKEN=...
TELEGRAM_CHAT_ID=...
```

The repository intentionally ignores the credential file, runtime state, logs,
and the local upload inbox so you can publish the repo without exposing
secrets or Telegram content.

Run it from this repository:

```bash
python3 telegram_codex_bot.py
```

Useful environment overrides:

- `TELEGRAM_CODEX_CONFIG`: path to the env file.
- `TELEGRAM_CODEX_STATE`: path to the JSON state file.
- `TELEGRAM_CODEX_CWD`: working directory passed to Codex.
- `TELEGRAM_CODEX_INBOX`: explicit local folder for uploads. If unset, uploads
  go under `telegram_uploads/<chat_id>/` inside the current Codex working
  directory.
- `TELEGRAM_CODEX_MODEL`: model passed to Codex.
- `TELEGRAM_CODEX_PROFILE`: Codex profile passed to Codex.
- `TELEGRAM_CODEX_SANDBOX`: `read-only`, `workspace-write`, or `danger-full-access`.
- `TELEGRAM_CODEX_SEARCH`: set to `1` to pass `--search`.
- `TELEGRAM_CODEX_REPLAY_PENDING`: set to `1` to process pending Telegram updates on first run.

Bot commands:

- `/help`: show commands.
- `/status`: show current session settings.
- `/uploads`: show the upload inbox and pending uploads.
- `/inbox PATH`: set the upload inbox for future files.
- `/clearuploads`: forget pending uploads waiting for a follow-up prompt.
- `/reset`: forget the saved Codex session for this chat.
- `/cwd PATH`: set the working directory for future turns.
- `/model MODEL`: set or clear the model override.
- `/profile PROFILE`: set or clear the Codex profile.
- `/sandbox MODE`: set the Codex sandbox mode.
- `/search on|off`: toggle web search.
- `/chatid`: show the current Telegram chat id.

Normal text messages are sent as prompts to Codex. The bot starts a new
`codex exec --json` session on first use and resumes that session on later
turns.

When you send a document, photo, video, audio clip, voice message, or similar
attachment, the bot downloads it into the local inbox. If the upload has a
caption, that caption is sent to Codex together with the saved file paths. If
the upload has no caption, send a follow-up text message and the pending files
will be included in that prompt.

Typical flow:

1. Send a file to Telegram.
2. The bot stores it under `telegram_uploads/<chat_id>/` unless you set
   `TELEGRAM_CODEX_INBOX` or `/inbox PATH`.
3. Add a caption if you want Codex to act immediately, or send a normal text
   message afterwards to refer to the uploaded files.

Notes:

- The bot only accepts the configured chat id from the env file.
- `TELEGRAM_CODEX_MODEL` and the `/model` command are optional overrides; if
  neither is set, the Codex CLI default model is used.
- `/clearuploads` and `/reset` clear pending uploads from the saved per-chat
  state.

On first run, the bot discards pending Telegram updates by default so old
messages are not unexpectedly executed as Codex prompts.
