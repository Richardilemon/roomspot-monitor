# roomspot-monitor

Monitors [Roomspot](https://www.roomspot.nl) and sends a Telegram alert for
every new listing that is either a special offer (`isExtraAanbod == true`) or
aimed at the `student` or `regulier` target group (`doelgroepen`), and whose
total rent is at most EUR 600, unless it qualifies for rent allowance
(`huurtoeslagMogelijk == true`). Edit `WATCHED_TARGET_GROUPS` and `MAX_RENT` in
`roomspot_monitor.py` to change the scope.

## How it works

- A GitHub Actions workflow polls the Roomspot portal every 5 minutes
  (`python roomspot_monitor.py --once`).
- New listings are diffed against `seen.json`, which the workflow commits
  back to the repo after each run.
- The very first run, and the first run after the watched scope changes,
  records a baseline without alerting.

## Setup

Set these repository Actions secrets:

| Secret | Description |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Bot token from [@BotFather](https://t.me/BotFather) |
| `TELEGRAM_CHAT_ID` | Chat/user ID the alerts go to |
| `BIRTH_DATE` | Optional, `YYYY-MM-DD`. New listings whose age range (`minimumAge`/`maximumAge` on the listing detail) excludes your current age are skipped. |

Without them, the script prints alerts to stdout instead of sending.

## Run locally

```sh
python3 roomspot_monitor.py --once   # single poll
python3 roomspot_monitor.py --digest # one summary of all open matching listings
python3 roomspot_monitor.py          # loop every 5 minutes
```
