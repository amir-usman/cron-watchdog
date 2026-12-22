# Telegram alerts — setup

1. In Telegram, talk to [@BotFather](https://t.me/BotFather), send
   `/newbot`, follow the prompts, and copy the bot token it gives you.
2. Send any message to your new bot (bots cannot message you first).
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser
   and find `"chat":{"id": ...}` — that number is your chat id.
4. Put both values in the environment where the checker runs — never
   in config, never in the repo:

```bash
export CRON_WATCHDOG_TELEGRAM_BOT_TOKEN="<your-bot-token>"
export CRON_WATCHDOG_TELEGRAM_CHAT_ID="<your-chat-id>"
```

For systemd, put them in `/etc/cron-watchdog.env` (see
`cron-watchdog.service`) and restrict its permissions:
`sudo chmod 600 /etc/cron-watchdog.env`.

5. Register a job with the telegram channel and verify:

```bash
python3 bin/cron_watchdog.py add nightly-backup --every 1d --grace 2h \
    --channels telegram,log
python3 bin/cron_watchdog.py doctor
```

`doctor` confirms the variables are set (by name only — values are
never printed). If a token ever leaks, revoke it with BotFather's
`/revoke` and issue a new one.
