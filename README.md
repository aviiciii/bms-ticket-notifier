# BMS Ticket Checker

Checks BookMyShow every 15 minutes using GitHub Actions and sends a Telegram
message when bookable showtimes appear for the configured movie, cinema, and
date. It stops sending repeat alerts after the first successful notification.

The default watch is **Avengers: Doomsday** (`ET00526287`) at **Rakki Cinemas
(`RAKK`), Chennai** for **17 December 2026**.

## Configure Telegram

In the Telegram app, send `/start` to your bot. Find your chat ID using the
Telegram Bot API `getUpdates` endpoint, and add both values to this repository
under **Settings → Secrets and variables → Actions → Repository secrets**:

| Secret | Value |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Your bot token from BotFather |
| `TELEGRAM_CHAT_ID` | The chat ID where the bot should send the alert |

Never put the bot token in source code, workflow variables, or issue comments.
If it has been exposed, revoke it with BotFather and save the replacement as a
repository secret.

## Run and monitor

The **BMS Ticket Checker** workflow runs on a 15-minute schedule. You can also
start it manually from **Actions → BMS Ticket Checker → Run workflow**.
GitHub may delay scheduled runs, so checks are not guaranteed to happen exactly
every 15 minutes.

The workflow saves `bms_alert_state.json` after Telegram accepts the alert, so
subsequent runs stop checking and do not send duplicates. To start monitoring
again, reset that file to `{}` and push the change.

If a run fails, check its log under **Actions**. API errors are reported as
failures rather than being treated as an indication that tickets are not open.
BookMyShow's showtime endpoint is unofficial and may change or reject automated
requests. The v5 endpoint may not provide ticket prices, so the alert omits
prices when they are unavailable.

## Local development

Requires Python 3.14+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --frozen
uv run python -m unittest
```

`BMS_URL`, `BMS_DATE`, and `BMS_THEATRE_CODE` can override the default watch.
For local runs that might send an alert, set `TELEGRAM_BOT_TOKEN` and
`TELEGRAM_CHAT_ID` in your shell environment; do not commit them.

The previous `bms_state.json` file belongs to the old email/change-tracking
checker and is no longer used.
