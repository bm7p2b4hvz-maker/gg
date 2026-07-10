# Google Groups Bulk Member Automation

Bulk add members to Google Workspace groups and send a customizable welcome email to each new member.

Two ways to run it:

1. **Google Apps Script + Google Sheet** — best for admins who want a simple UI and no local setup
2. **Python CLI + CSV** — best for large imports, scheduled jobs, or CI pipelines

## What it does

For each member:

1. Checks whether they are already in the group
2. Adds them via the Admin SDK (`members.insert`)
3. Sends a welcome email (unless skipped)
4. Records the result (`added`, `skipped`, or `error`)

## Prerequisites

- Google Workspace (not personal Gmail)
- A super admin or a delegated admin with permission to manage group membership
- For the Python CLI: a Google Cloud project with:
  - Admin SDK API enabled
  - Gmail API enabled (for welcome emails)
  - A service account with **domain-wide delegation**
  - OAuth scopes authorized in Admin Console:
    - `https://www.googleapis.com/auth/admin.directory.group.member`
    - `https://www.googleapis.com/auth/gmail.send`

## Option A: Google Sheet automation (Apps Script)

### Setup

1. Create a Google Sheet with these columns:

   | email | group | role | status | detail |
   |-------|-------|------|--------|--------|
   | alice@yourdomain.com | team@yourdomain.com | MEMBER | | |

2. Open **Extensions → Apps Script**
3. Copy in:
   - `apps-script/BulkGroupMembers.gs`
   - `apps-script/appsscript.json` (replace the default manifest)
4. In Apps Script: **Services (+)** → add **Admin SDK API** as `AdminDirectory`
5. Edit `CONFIG` at the top of `BulkGroupMembers.gs`:
   - `DEFAULT_GROUP_EMAIL` if every row uses the same group
   - `WELCOME_SUBJECT` and `WELCOME_HTML` for your message
6. Reload the spreadsheet — use **Extensions → Google Groups Bulk Add**

### Usage

- **Process pending rows** — processes rows with an empty `status` column
- **Process selected rows** — re-runs only the highlighted rows

Rows are updated in place with `status` and `detail`.

## Option B: Python CLI (CSV bulk import)

### Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp config/config.example.env config/.env
# Edit config/.env with your service account path and admin email
```

### CSV format

`members.example.csv`:

```csv
email,group,role
alice@yourdomain.com,team@yourdomain.com,MEMBER
bob@yourdomain.com,team@yourdomain.com,MEMBER
```

- `email` — required
- `group` — optional if you pass `--group team@yourdomain.com`
- `role` — optional (`MEMBER`, `MANAGER`, or `OWNER`; default `MEMBER`)

### Run

```bash
python scripts/bulk_add_members.py members.csv --env-file config/.env
```

Useful flags:

| Flag | Purpose |
|------|---------|
| `--dry-run` | Validate CSV without calling Google APIs |
| `--skip-welcome` | Add members without sending email |
| `--group EMAIL` | Default group when CSV has no `group` column |
| `--welcome-template templates/welcome_email.html` | Custom HTML template |
| `--results results.csv` | Output summary file |
| `--delay 0.2` | Pause between API calls (rate limiting) |

### Welcome email template variables

- `{{email}}` / `{{member_email}}` — member address
- `{{group}}` / `{{group_name}}` — group address

## Google Cloud service account setup

1. Create a service account in Google Cloud Console
2. Download the JSON key
3. In Workspace Admin Console → **Security → API controls → Domain-wide delegation**:
   - Add the service account client ID
   - Authorize the scopes listed above
4. Set `GOOGLE_DELEGATED_ADMIN_EMAIL` to a Workspace admin the service account can impersonate

## Notes

- There is no native batch endpoint — members are added one at a time
- Google may also send its own group welcome email if enabled in Admin Console; your custom email is separate
- Re-running is safe: existing members are skipped
- For thousands of members, use `--delay` to reduce rate-limit errors

## Repository layout

```
apps-script/          # Google Sheet automation
scripts/              # Python bulk CLI
templates/            # Welcome email HTML
config/               # Environment config example
members.example.csv   # Sample input
```
