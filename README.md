# Google Groups Bulk Member Automation

Bulk add members to Google Workspace groups with welcome notifications.

Three options:

| Method | Notification sender | Captcha | Best for |
|--------|--------------------|---------|----------|
| **BrowserAct UI automation (recommended)** | `Google Groups <noreply@groups.google.com>` | BrowserAct built-in | Persistent browser sessions, captcha assist, remote login |
| **Playwright UI automation** | `Google Groups <noreply@groups.google.com>` | CapMonster Cloud | Local Playwright-only setup |
| **Apps Script + Sheet** | Custom email via `MailApp` | None | Simple sheet-based workflow |
| **Python Admin SDK CLI** | Custom email via Gmail API | None | Large API-driven imports |

## Recommended: BrowserAct UI automation

Uses the [BrowserAct](https://www.browseract.com) CLI to automate **Members → Add members**. Google sends the standard group notification from `noreply@groups.google.com`. Built-in captcha assistance replaces CapMonster for most flows.

### Setup

```bash
uv tool install browser-act-cli --python 3.12
cp config/config.example.env config/.env
```

Edit `config/.env`:

```env
GOOGLE_GROUPS_MEMBERS_URL=https://groups.google.com/a/girda.org.in/g/tt/members
WELCOME_MESSAGE=Welcome to the group!
BROWSER_ACT_BROWSER_NAME=groups-bulk
```

Create a BrowserAct browser (one-time):

```bash
browser-act browser create --name groups-bulk --type chrome --desc "Google Groups bulk member add"
```

### First-time Google login

```bash
python scripts/groups_browseract_bulk_add.py --login-only --headed --env-file config/.env
```

Sign in via the remote-assist link, then press Enter in the terminal.

### Bulk add from CSV

```bash
python scripts/groups_browseract_bulk_add.py members.csv --headed --env-file config/.env
```

Useful flags:

| Flag | Purpose |
|------|---------|
| `--browser-id ID` | BrowserAct browser to use (overrides env) |
| `--batch-size 50` | Emails per Add members dialog submission |
| `--welcome-message "..."` | Message shown in the Google Groups UI |
| `--direct-add` | Enable "Directly add members" (skip invite acceptance) |
| `--delay 3` | Pause between batches |
| `--dry-run` | Validate CSV without opening the dialog |

---

## Playwright UI automation (CapMonster)

This automates the same **Members → Add members** screen using Playwright locally. Google sends the standard group notification from `noreply@groups.google.com`.

### Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
cp config/config.example.env config/.env
```

Edit `config/.env`:

```env
GOOGLE_GROUPS_MEMBERS_URL=https://groups.google.com/a/girda.org.in/g/tt/members
CAPMONSTER_API_KEY=your_capmonster_api_key
WELCOME_MESSAGE=Welcome to the group!
```

Get a CapMonster API key at [capmonster.cloud](https://capmonster.cloud).

### First-time Google login

```bash
python scripts/groups_ui_bulk_add.py --login-only --env-file config/.env
```

Sign in to Google in the browser window. When you see the Members page, press Enter in the terminal. Your session is saved in `.browser-profile/`.

### Bulk add from CSV

`members.example.csv`:

```csv
email
alice@example.com
bob@example.com
```

Run:

```bash
python scripts/groups_ui_bulk_add.py members.csv --env-file config/.env
```

Useful flags:

| Flag | Purpose |
|------|---------|
| `--batch-size 50` | Emails per Add members dialog submission |
| `--welcome-message "..."` | Message shown in the Google Groups UI |
| `--direct-add` | Enable "Directly add members" (skip invite acceptance) |
| `--delay 3` | Pause between batches |
| `--dry-run` | Validate CSV without opening the dialog |

### How captcha solving works

1. Script opens the Add members dialog and submits member emails
2. If Google shows reCAPTCHA, the script extracts the sitekey from the page
3. CapMonster Cloud solves it (`RecaptchaV2` or `RecaptchaV2Enterprise`)
4. The token is injected and the form is submitted again

### Notes

- Keep batch sizes moderate (default 50) to reduce captcha frequency
- Run with a visible browser first (`--headless` off by default) to confirm selectors match your UI
- External members (outside your org) may trigger captcha more often — your screenshot shows this case

---

## Option A: Google Sheet automation (Apps Script)

### Setup

1. Create a Google Sheet with columns: `email | group | role | status | detail`
2. Open **Extensions → Apps Script**
3. Copy in `apps-script/BulkGroupMembers.gs` and `apps-script/appsscript.json`
4. Enable **Admin SDK API** as `AdminDirectory`
5. Use **Extensions → Google Groups Bulk Add**

Sends a custom welcome email via `MailApp`, not `noreply@groups.google.com`.

---

## Option B: Python Admin SDK CLI

For API-based imports without browser automation.

```bash
python scripts/bulk_add_members.py members.csv --env-file config/.env
```

Requires a service account with domain-wide delegation. Sends custom HTML welcome emails via Gmail API.

---

## Repository layout

```
scripts/
  groups_browseract_bulk_add.py  # BrowserAct CLI (recommended)
  groups_ui_bulk_add.py          # Playwright + CapMonster
  capmonster_client.py           # CapMonster Cloud API client
  bulk_add_members.py            # Admin SDK bulk CLI
apps-script/              # Google Sheet automation
templates/                # Custom welcome email HTML (Admin SDK path)
config/                   # Environment config
members.example.csv       # Sample input
```
