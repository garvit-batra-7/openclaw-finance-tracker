# Openclaw Finance

An add-on for [OpenClaw](https://docs.openclaw.ai), made for Indian banks, that tracks your money on your own Linux computer
with a free local AI model.

Reads bank alert emails without changing them, stores each payment in a local database, and shows it at
<http://localhost:8765>: spending, balances, card bills, budgets, goals, Splitwise, investments and a month-end estimate.
Openclaw's **finance** agent answers questions about it and sends a short update at 8 AM.

**Supported alerts:** Axis (account, UPI, cards), HDFC (UPI, cards), ICICI (cards), Upstox (funds and shares).
Other banks need a new parser, see below.

## What you need

- Linux with systemd. Built and used on Ubuntu 24.04.
- Python 3.10 or newer, with `python3-venv`.
- About 4 GB of disk for the free local model. It was used with a 4 GB graphics card and 16 GB of RAM; without a graphics card it is slower.

## Install

1. Install [Ollama](https://ollama.com/download), then get the model:

   ```bash
   ollama pull qwen3.5:4b
   ```

2. Install [OpenClaw](https://docs.openclaw.ai/install) and set it up, if you have not yet.
   Choose **Ollama**, then **Local only**, then `qwen3.5:4b`:

   ```bash
   openclaw onboard --install-daemon
   ```

3. Download this repository to a folder where it can stay, because it runs from there.

   ```bash
   git clone https://github.com/garvit-batra-7/openclaw-finance-tracker.git && cd openclaw-finance-tracker
   ```

4. Run the installer:

   ```bash
   ./install.py
   ```

5. Edit `config.json`:

   | Setting | Meaning |
   | --- | --- |
   | `owner` | Your name as banks print it. Used to spot transfers between your own accounts |
   | `mailboxes` | `["imap"]` or `["gmail"]`, see below. Use both only if the alerts go to two different mailboxes |
   | `account_names` | Optional. Your own names, by the code in the alerts: `{"XX1234": "Salary account"}` |

6. Connect your mailbox, one of these:

   **imap (easier).** Create an *app password*, not your normal password:
   [Gmail](https://myaccount.google.com/apppasswords) or [iCloud](https://support.apple.com/102654).
   Put it in `credentials/imap.json`. The host is `imap.gmail.com` for Gmail and `imap.mail.me.com` for iCloud.
   If your alerts are filed into a folder, set `folder` to its name.

   **gmail.** Uses Google's sign-in. In [Google Cloud](https://console.cloud.google.com), create a project, turn on the
   Gmail API, create an OAuth client of type *Desktop app*, and save its file as `credentials/gmail_oauth.json`. Then:

   ```bash
   .venv/bin/python scripts/auth_gmail.py
   ```

   While the Google project is in "Testing", Google ends the sign-in after 7 days.

7. Run `./install.py` again. It starts the dashboard, the 7 AM sync and the 8 AM update.

8. Read the last 30 days now, or go further back:

   ```bash
   systemctl --user start openclaw-finance.service
   ```

   ```bash
   .venv/bin/python scripts/run_pipeline.py --since 2026-01-01
   ```

9. On the dashboard, enter the current balance of each account once. Alerts do not state it, so until then cash shows as zero.
   Accounts and cards appear by themselves after their first alert.

The 8 AM update goes to the chat channel you last used with Openclaw, so talk to it once from there first.

You can run the installer as often as you like. It keeps your settings, and it stops rather than replace a `finance` agent
that you made yourself. To try it beside an Openclaw you already use, set up a separate profile first with
`openclaw --profile test onboard`, then run `./install.py --profile test --no-services`.

## Use it from your phone

Openclaw listens only on the computer itself. The simplest private way in is
[Tailscale Serve](https://docs.openclaw.ai/gateway/tailscale). Do not open the port to the internet.
Then open Openclaw on the phone and pick the **finance** agent.

## Daily times

| Time | What runs | See its log |
| --- | --- | --- |
| 07:00 | Email sync | `journalctl --user -u openclaw-finance` |
| 08:00 | Money update in Openclaw | `openclaw cron list` |

If the computer is off at 7, the sync starts when you next sign in.

## Good to know

- Payments the rules are unsure about are marked for review. Pick a category, and choose to apply it to every payment to that shop or person.
- Load an Upstox holdings report with `.venv/bin/python scripts/import_holdings.py report.xlsx`.
- For Splitwise, load its spreadsheet export on the dashboard, or tell the finance agent what you paid and what your share was.
- Back up `data/finance.db`. It holds everything.
- The dashboard has no password, but it only answers on this computer.
- The month-end figure is an estimate, and nothing here is financial advice.

## Privacy

`config.json`, `credentials/`, `data/` and `reports/` stay on your computer, and Git ignores them. Never share them.
Outside requests are for your mailbox, share and fund prices, and news about the companies and funds you hold.

If your **main** Openclaw agent uses a cloud model, it may be able to call the finance tools too. To prevent that, add
`finance__*` to that agent's `tools.deny` list.

## Update

```bash
git pull && ./install.py && systemctl --user restart openclaw-finance-dashboard && openclaw gateway restart
```

## Remove

```bash
systemctl --user disable --now openclaw-finance.timer openclaw-finance-dashboard.service
```

```bash
openclaw agents delete finance && openclaw mcp unset finance
```

Remove the "Daily money update" job with `openclaw cron list` and `openclaw cron rm <id>`, then delete this folder.
That also deletes your data, so back up `data/finance.db` first if you want to keep it.

## Add another bank

1. Add the alert's sender to `SENDERS` in `scripts/collect_emails.py`.
2. Add a block for that sender to `parse_email()` in `scripts/parse_transactions.py`. Start its label with the bank's
   name, such as `"SBI UPI"`.
3. Add a test with a made-up alert, then run:

   ```bash
   .venv/bin/python tests/test_tracker.py
   ```
