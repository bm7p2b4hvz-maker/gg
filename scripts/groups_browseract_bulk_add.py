#!/usr/bin/env python3
"""
Bulk add Google Group members via BrowserAct CLI.

Automates Members -> Add members so Google sends notifications from
noreply@groups.google.com. Uses browser-act for browser control and
built-in captcha assistance when needed.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

OPEN_PAGE_ADD_MEMBERS_JS = """
() => {
  const dialogs = Array.from(document.querySelectorAll('[role="dialog"]'));
  const candidates = Array.from(document.querySelectorAll('[aria-label], button, [role="button"]')).filter((el) => {
    const label = (el.getAttribute('aria-label') || '').trim();
    return label === 'Add members';
  });
  for (const element of candidates) {
    if (dialogs.some((dialog) => dialog.contains(element))) continue;
    const rect = element.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) continue;
    element.click();
    return true;
  }
  return false;
}
"""

DIALOG_VISIBLE_JS = """
() => {
  const isVisible = (el) => {
    const text = el.innerText || '';
    if (!text.includes('Group members') || !text.includes('Welcome message')) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0) {
      return false;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 200 && rect.height > 200;
  };
  const dialog = document.querySelector('[role="dialog"]');
  if (dialog && isVisible(dialog)) return true;
  for (const el of document.querySelectorAll('div')) {
    if (isVisible(el)) return true;
  }
  return false;
}
"""

MARK_DIALOG_JS = """
() => {
  document.querySelectorAll('[data-gg-dialog]').forEach((el) => el.removeAttribute('data-gg-dialog'));
  for (const dialog of document.querySelectorAll('[role="dialog"]')) {
    const text = dialog.innerText || '';
    if (!text.includes('Group members') || !text.includes('Welcome message')) continue;
    const rect = dialog.getBoundingClientRect();
    if (rect.width <= 200 || rect.height <= 200) continue;
    dialog.setAttribute('data-gg-dialog', 'add-members');
    return true;
  }
  return false;
}
"""

FIND_DIALOG_HELPER = """
const findAddMembersDialog = () => {
  const marked = document.querySelector('[data-gg-dialog="add-members"]');
  if (marked) return marked;
  for (const dialog of document.querySelectorAll('[role="dialog"]')) {
    const text = dialog.innerText || '';
    if (text.includes('Group members') && text.includes('Welcome message')) return dialog;
  }
  return null;
};
const dialogButtons = (dialog, label) =>
  Array.from(dialog.querySelectorAll('button, [role="button"]')).filter((btn) => {
    const text = (btn.innerText || btn.textContent || btn.getAttribute('aria-label') || '').trim();
    return text === label;
  });
"""

MARK_FIELD_JS = """
(arg) => {
""" + FIND_DIALOG_HELPER + """
  const { labelText, index } = arg;
  document.querySelectorAll('[data-gg-field]').forEach((el) => el.removeAttribute('data-gg-field'));
  const root = findAddMembersDialog();
  if (!root) return { ok: false, reason: 'dialog not found' };
  const editables = Array.from(
    root.querySelectorAll(
      'textarea, input:not([type="hidden"]):not([type="checkbox"]), [contenteditable="true"], [role="textbox"]'
    )
  ).filter((el) => {
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  });
  const mark = (field) => {
    field.setAttribute('data-gg-field', labelText);
    return { ok: true, tag: field.tagName, count: editables.length };
  };
  for (const node of root.querySelectorAll('*')) {
    const text = (node.innerText || node.textContent || '').trim();
    if (text !== labelText) continue;
    let parent = node.parentElement;
    for (let depth = 0; depth < 8 && parent; depth += 1) {
      const field = parent.querySelector(
        'textarea, input:not([type="hidden"]):not([type="checkbox"]), [contenteditable="true"], [role="textbox"]'
      );
      if (field && editables.includes(field)) return mark(field);
      parent = parent.parentElement;
    }
  }
  for (const field of editables) {
    const aria = field.getAttribute('aria-label') || '';
    const placeholder = field.getAttribute('placeholder') || '';
    if (aria.includes(labelText) || placeholder.includes(labelText)) return mark(field);
  }
  if (typeof index === 'number' && editables[index]) return mark(editables[index]);
  return { ok: false, reason: 'field not found', count: editables.length };
}
"""

PASTE_FIELD_JS = """
(arg) => {
  const { labelText, text } = arg;
  const field = document.querySelector(`[data-gg-field="${labelText}"]`);
  if (!field) return { ok: false, reason: 'marked field missing' };
  field.scrollIntoView({ block: 'center' });
  field.focus();
  field.click();
  if (field.tagName === 'TEXTAREA' || field.tagName === 'INPUT') field.value = '';
  else if (field.isContentEditable) field.textContent = '';
  const transfer = new DataTransfer();
  transfer.setData('text/plain', text);
  field.dispatchEvent(new ClipboardEvent('paste', { bubbles: true, cancelable: true, clipboardData: transfer }));
  if (field.tagName === 'TEXTAREA' || field.tagName === 'INPUT') {
    if (!field.value) field.value = text;
  } else if (field.isContentEditable && !(field.textContent || '').trim()) {
    field.textContent = text;
  }
  field.dispatchEvent(new InputEvent('input', { bubbles: true, cancelable: true, inputType: 'insertFromPaste', data: text }));
  field.dispatchEvent(new Event('change', { bubbles: true }));
  return { ok: true };
}
"""

MEMBERS_STATE_JS = """
(emails) => {
""" + FIND_DIALOG_HELPER + """
  const dialog = findAddMembersDialog();
  if (!dialog) return { open: false, committed: false };
  const field =
    dialog.querySelector('[data-gg-field="Group members"]') ||
    Array.from(
      dialog.querySelectorAll(
        'textarea, input:not([type="hidden"]):not([type="checkbox"]), [contenteditable="true"], [role="textbox"]'
      )
    ).find((el) => {
      const rect = el.getBoundingClientRect();
      return rect.width > 0 && rect.height > 0;
    });
  const fieldValue = field ? (field.value || field.textContent || field.innerText || '').trim() : '';
  const chipHints = Array.from(
    dialog.querySelectorAll('[aria-label*="@"], [data-email], [data-value*="@"], [data-chip], [role="option"]')
  ).filter((el) => {
    const hint = el.getAttribute('aria-label') || el.getAttribute('data-email') || el.getAttribute('data-value') || el.textContent || '';
    return hint.includes('@');
  });
  const removeButtons = Array.from(
    dialog.querySelectorAll('[aria-label*="Remove"], [aria-label*="remove"]')
  ).filter((el) => {
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  });
  const body = dialog.innerText || '';
  const foundInText = emails.filter((email) => body.includes(email));
  const buttons = dialogButtons(dialog, 'Add members');
  const submit = buttons[buttons.length - 1];
  const submitEnabled = Boolean(submit && submit.getAttribute('aria-disabled') !== 'true' && !submit.disabled);
  const chipCount = Math.max(chipHints.length, removeButtons.length);
  const committed =
    submitEnabled ||
    (fieldValue.length === 0 && (chipCount > 0 || foundInText.length >= Math.min(emails.length, 1)));
  return { open: true, committed, fieldValue: fieldValue.slice(0, 120), chipCount, submitEnabled };
}
"""

SUBMIT_READY_JS = """
() => {
""" + FIND_DIALOG_HELPER + """
  const dialog = findAddMembersDialog();
  if (!dialog) return { ready: false, reason: 'no dialog' };
  const hasEmail = dialog.innerText.includes('@');
  const buttons = dialogButtons(dialog, 'Add members');
  const submit = buttons[buttons.length - 1];
  if (!submit) return { ready: false, reason: 'no submit button', hasEmail, buttonCount: buttons.length };
  const disabled = submit.disabled || submit.getAttribute('aria-disabled') === 'true';
  const style = window.getComputedStyle(submit);
  const visible = style.display !== 'none' && style.visibility !== 'hidden';
  return { ready: hasEmail && visible && !disabled, hasEmail, disabled, visible, buttonCount: buttons.length };
}
"""

CLICK_DIALOG_SUBMIT_JS = """
() => {
""" + FIND_DIALOG_HELPER + """
  const dialog = findAddMembersDialog();
  if (!dialog) return false;
  const buttons = dialogButtons(dialog, 'Add members');
  const submit = buttons[buttons.length - 1];
  if (!submit) return false;
  submit.scrollIntoView({ block: 'center' });
  submit.click();
  return true;
}
"""

CLOSE_DIALOG_JS = """
() => {
""" + FIND_DIALOG_HELPER + """
  const dialog = findAddMembersDialog();
  if (!dialog) return false;
  const cancelButtons = dialogButtons(dialog, 'Cancel');
  const cancel = cancelButtons[cancelButtons.length - 1];
  if (cancel) {
    cancel.click();
    return true;
  }
  return false;
}
"""

SET_DIRECT_ADD_JS = """
(enabled) => {
""" + FIND_DIALOG_HELPER + """
  const dialog = findAddMembersDialog();
  if (!dialog) return { ok: false, reason: 'no dialog' };
  const checkbox = dialog.querySelector('input[type="checkbox"]');
  if (!checkbox) return { ok: false, reason: 'checkbox not found' };
  const checked = checkbox.checked;
  if (checked !== enabled) checkbox.click();
  return { ok: true, checked: checkbox.checked };
}
"""


@dataclass
class BatchResult:
    emails: list[str]
    status: str
    detail: str = ""


class BrowserActError(RuntimeError):
    pass


class BrowserActSession:
    def __init__(self, session_name: str) -> None:
        self.session_name = session_name

    def run(self, *args: str, check: bool = True) -> str:
        command = ["browser-act", "--session", self.session_name, *args]
        result = subprocess.run(command, capture_output=True, text=True)
        output = (result.stdout or "") + (result.stderr or "")
        if check and result.returncode != 0:
            raise BrowserActError(output.strip() or f"Command failed: {' '.join(command)}")
        return output.strip()

    def run_global(self, *args: str, check: bool = True) -> str:
        command = ["browser-act", *args]
        result = subprocess.run(command, capture_output=True, text=True)
        output = (result.stdout or "") + (result.stderr or "")
        if check and result.returncode != 0:
            raise BrowserActError(output.strip() or f"Command failed: {' '.join(command)}")
        return output.strip()

    def eval_json(self, js: str, arg=None):
        if arg is None:
            expression = f"JSON.stringify(({js})())"
        else:
            payload = json.dumps(arg)
            expression = f"JSON.stringify(({js})({payload}))"
        raw = self.run("eval", expression)
        line = raw.splitlines()[-1].strip()
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            return raw

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def wait_stable(self, timeout_ms: int = 30000) -> None:
        self.run("wait", "stable", "--timeout", str(timeout_ms))

    def navigate(self, url: str) -> None:
        self.run("navigate", url)
        self.wait_stable()

    def keys(self, key_sequence: str) -> None:
        self.run("keys", key_sequence)

    def screenshot(self, path: Path) -> None:
        self.run("screenshot", str(path), "--full")


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def read_emails_csv(path: Path) -> list[str]:
    emails: list[str] = []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise SystemExit("CSV is missing a header row.")
        normalized = {name.strip().lower(): name for name in reader.fieldnames}
        if "email" not in normalized:
            raise SystemExit("CSV must include an 'email' column.")
        for row in reader:
            email = (row.get(normalized["email"]) or "").strip()
            if email:
                emails.append(email)
    return emails


def chunk_emails(emails: list[str], batch_size: int) -> list[list[str]]:
    return [emails[i : i + batch_size] for i in range(0, len(emails), batch_size)]


def session_is_active(session: BrowserActSession) -> bool:
    listing = session.run_global("session", "list", check=False)
    return f"session_name: {session.session_name}" in listing or f"session_name={session.session_name}" in listing


def ensure_members_page(
    session: BrowserActSession,
    *,
    browser_id: str,
    members_url: str,
    headed: bool,
) -> None:
    if session_is_active(session):
        session.navigate(members_url)
        return
    open_args = ["browser", "open", browser_id, members_url]
    if headed:
        open_args.append("--headed")
    session.run(*open_args)


def page_has_add_members_button(session: BrowserActSession) -> bool:
    state = session.run("state")
    return bool(re.search(r"Add members", state, re.I))


def wait_for_login(session: BrowserActSession, members_url: str, timeout_seconds: int) -> None:
    session.navigate(members_url)
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        state = session.run("state", check=False)
        if "accounts.google.com" in state:
            session.sleep(1)
            continue
        if page_has_add_members_button(session):
            return
        session.sleep(1)
    raise SystemExit(
        "Google login was not completed in time. Re-run with --login-only, sign in, "
        "then run the bulk import again."
    )


def dialog_is_visible(session: BrowserActSession) -> bool:
    return bool(session.eval_json(DIALOG_VISIBLE_JS))


def wait_for_add_members_dialog(session: BrowserActSession, timeout_seconds: float = 20) -> None:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        if dialog_is_visible(session):
            session.wait_stable()
            session.sleep(0.4)
            return
        session.sleep(0.25)
    raise BrowserActError("Add members dialog did not open.")


def parse_state_output(state: str) -> list[dict[str, str | int]]:
    elements: list[dict[str, str | int]] = []
    pattern = re.compile(r"\[(\d+)\]<(.+?)(?:/>|>(.*))?$")
    for line in state.splitlines():
        match = pattern.search(line.strip())
        if not match:
            continue
        tag_and_attrs = match.group(2).strip()
        tag = tag_and_attrs.split(None, 1)[0]
        attrs = tag_and_attrs[len(tag) :].strip()
        elements.append({"index": int(match.group(1)), "tag": tag, "attrs": attrs})
    return elements


def find_index_by_aria_label(state: str, label: str, *, tag_hint: str = "") -> int | None:
    for element in parse_state_output(state):
        attrs = str(element["attrs"])
        tag = str(element["tag"])
        if f"aria-label={label}" not in attrs and f'aria-label="{label}"' not in attrs:
            continue
        if tag_hint and tag_hint not in tag:
            continue
        return int(element["index"])
    return None


def wait_for_field_index(session: BrowserActSession, label: str, timeout_seconds: float = 15) -> int:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        state = session.run("state")
        index = find_index_by_aria_label(state, label)
        if index is not None:
            return index
        session.sleep(0.4)
    raise BrowserActError(f"Could not find the {label} field in the dialog.")


def find_dialog_footer_add_members_index(session: BrowserActSession) -> int:
    state = session.run("state")
    matches = []
    for element in parse_state_output(state):
        attrs = str(element["attrs"])
        if "aria-label=Add members" in attrs:
            matches.append(int(element["index"]))
    if not matches:
        raise BrowserActError("Could not find the dialog Add members button.")
    return matches[-1]


def open_add_members_dialog(session: BrowserActSession) -> None:
    session.eval_json(CLOSE_DIALOG_JS)
    session.sleep(0.3)
    clicked = session.eval_json(OPEN_PAGE_ADD_MEMBERS_JS)
    if not clicked:
        raise BrowserActError("Could not find the page-level Add members button.")
    wait_for_add_members_dialog(session)


def fill_member_emails(session: BrowserActSession, emails: list[str]) -> None:
    session.wait_stable()
    members_index = wait_for_field_index(session, "Group members")

    for email in emails:
        session.run("input", str(members_index), email)
        session.keys("Enter")
        session.sleep(0.6)

    session.keys("Tab")
    session.sleep(0.8)


def fill_welcome_message(session: BrowserActSession, welcome_message: str) -> None:
    if not welcome_message:
        return
    try:
        welcome_index = wait_for_field_index(session, "Welcome message", timeout_seconds=10)
        session.run("input", str(welcome_index), welcome_message)
    except BrowserActError as error:
        print(f"Warning: could not fill welcome message: {error}", file=sys.stderr)


def set_direct_add_members(session: BrowserActSession, enabled: bool) -> None:
    result = session.eval_json(SET_DIRECT_ADD_JS, enabled)
    if not result.get("ok"):
        print(f"Warning: could not set direct-add option: {result}", file=sys.stderr)


def submit_add_members(session: BrowserActSession) -> None:
    clicked = session.eval_json(CLICK_DIALOG_SUBMIT_JS)
    if not clicked:
        index = find_dialog_footer_add_members_index(session)
        session.run("click", str(index))
    session.sleep(2)


def wait_for_submission_result(
    session: BrowserActSession,
    timeout_seconds: float = 45,
    *,
    allow_captcha: bool = True,
) -> str:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        state = session.run("state", check=False)
        lowered = state.lower()
        if allow_captcha and ("recaptcha" in lowered or "i'm not a robot" in lowered):
            return "captcha_required"
        if not dialog_is_visible(session):
            return "submitted"
        if allow_captcha and any(word in lowered for word in ("captcha", "robot")):
            return "captcha_required"
        if any(word in lowered for word in ("added", "invited", "sent")):
            return "submitted"
        session.sleep(1)
    return "timeout"


def solve_captcha_if_needed(session: BrowserActSession) -> bool:
    output = session.run("solve-captcha", check=False)
    if "solved=True" in output or "solved=true" in output.lower():
        session.sleep(2)
        return True
    if "no captcha" in output.lower():
        return False
    print(f"Warning: captcha solver returned: {output}", file=sys.stderr)
    return False


def process_batch(
    session: BrowserActSession,
    *,
    emails: list[str],
    welcome_message: str,
    direct_add: bool,
    dry_run: bool,
    debug_screenshot: Path | None = None,
) -> BatchResult:
    if dry_run:
        return BatchResult(emails, "dry_run", f"Would add {len(emails)} member(s)")

    try:
        open_add_members_dialog(session)
        print("  Filling member emails...")
        fill_member_emails(session, emails)
        print("  Filling welcome message...")
        fill_welcome_message(session, welcome_message)
        print("  Setting direct-add option...")
        set_direct_add_members(session, direct_add)
        print("  Clicking Add members...")
        submit_add_members(session)
        print("  Waiting for result...")
        result = wait_for_submission_result(session)

        if result == "captcha_required":
            print("  Solving captcha with BrowserAct...")
            solved = solve_captcha_if_needed(session)
            if not solved:
                assist = session.run(
                    "remote-assist",
                    "--objective",
                    "Complete the Google reCAPTCHA and submit Add members",
                    check=False,
                )
                print(assist)
                raise BrowserActError(
                    "Captcha requires manual completion. Use the remote-assist link, "
                    "solve the challenge, click Add members, then re-run the batch."
                )
            submit_add_members(session)
            result = wait_for_submission_result(session, allow_captcha=False)

        if result != "submitted":
            session.eval_json(CLOSE_DIALOG_JS)
            return BatchResult(emails, "error", f"Submission ended with status: {result}")

        session.eval_json(CLOSE_DIALOG_JS)
        return BatchResult(emails, "added", "Members submitted through Google Groups UI via BrowserAct")
    except BrowserActError as error:
        if debug_screenshot:
            session.screenshot(debug_screenshot)
        session.eval_json(CLOSE_DIALOG_JS)
        return BatchResult(emails, "error", str(error))


def write_results(path: Path, results: list[BatchResult]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=["emails", "status", "detail"])
        writer.writeheader()
        for result in results:
            writer.writerow(
                {
                    "emails": ";".join(result.emails),
                    "status": result.status,
                    "detail": result.detail,
                }
            )


def resolve_browser_id(session: BrowserActSession, browser_id: str | None, browser_name: str | None) -> str:
    if browser_id:
        return browser_id
    listing = session.run_global("browser", "list")
    if browser_name:
        match = re.search(rf'^id=(\S+)\s+name="{re.escape(browser_name)}"', listing, re.M)
        if match:
            return match.group(1)
    match = re.search(r'^id=(\S+)\s+name="groups-bulk"', listing, re.M)
    if match:
        return match.group(1)
    raise SystemExit(
        "Set BROWSER_ACT_BROWSER_ID or pass --browser-id. "
        "Create a browser with: browser-act browser create --name groups-bulk --type chrome --desc \"Google Groups bulk member add\""
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_file", nargs="?", type=Path, help="CSV file with an email column")
    parser.add_argument("--members-url", help="Google Groups members page URL")
    parser.add_argument("--env-file", type=Path, default=Path("config/.env"))
    parser.add_argument("--browser-id", help="BrowserAct browser ID")
    parser.add_argument("--browser-name", default="groups-bulk", help="BrowserAct browser name to resolve")
    parser.add_argument("--session", default="groups-bulk", help="BrowserAct session name")
    parser.add_argument("--welcome-message", default="", help="Optional welcome message shown in the UI")
    parser.add_argument("--batch-size", type=int, default=50, help="Emails per Add members submission")
    parser.add_argument("--delay", type=float, default=3.0, help="Pause between batches")
    parser.add_argument("--headed", action="store_true", help="Open browser in headed mode")
    parser.add_argument("--login-only", action="store_true", help="Open browser for manual Google login")
    parser.add_argument(
        "--direct-add",
        action="store_true",
        default=None,
        help="Enable 'Directly add members' (default: on, use --no-direct-add to disable)",
    )
    parser.add_argument("--no-direct-add", action="store_true", help="Send invites instead of directly adding members")
    parser.add_argument("--results", type=Path, default=Path("browseract-results.csv"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--debug-screenshot", type=Path, default=None, help="Save screenshot when a batch fails")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    load_env_file(args.env_file)

    members_url = args.members_url or os.environ.get("GOOGLE_GROUPS_MEMBERS_URL")
    if not members_url:
        raise SystemExit("Set GOOGLE_GROUPS_MEMBERS_URL or pass --members-url.")

    welcome_message = args.welcome_message or os.environ.get("WELCOME_MESSAGE", "")
    if args.no_direct_add:
        direct_add = False
    elif args.direct_add:
        direct_add = True
    else:
        direct_add = os.environ.get("DIRECT_ADD_MEMBERS", "true").lower() in {"1", "true", "yes"}

    session = BrowserActSession(args.session)
    browser_id = resolve_browser_id(
        session,
        args.browser_id or os.environ.get("BROWSER_ACT_BROWSER_ID"),
        args.browser_name or os.environ.get("BROWSER_ACT_BROWSER_NAME"),
    )

    if not args.csv_file and not args.login_only:
        raise SystemExit("Provide a CSV file unless you are using --login-only.")

    if args.csv_file:
        emails = read_emails_csv(args.csv_file)
        if not emails:
            print("No emails found.", file=sys.stderr)
            return 1
    else:
        emails = []

    if args.dry_run:
        batches = chunk_emails(emails, args.batch_size)
        results = [
            BatchResult(batch, "dry_run", f"Would add {len(batch)} member(s)")
            for batch in batches
        ]
        write_results(args.results, results)
        summary = {
            "batches": len(results),
            "added": 0,
            "errors": 0,
            "dry_run": len(results),
        }
        print(json.dumps(summary, indent=2))
        print(f"Wrote {args.results}")
        return 0

    if args.login_only:
        ensure_members_page(
            session,
            browser_id=browser_id,
            members_url=members_url,
            headed=args.headed,
        )
        assist = session.run("remote-assist", "--objective", "Sign in to Google and open the Google Groups members page")
        print(assist)
        print("Complete Google sign-in in the remote assist window, then press Enter here.")
        input()
        session.run_global("session", "close", args.session)
        return 0

    ensure_members_page(
        session,
        browser_id=browser_id,
        members_url=members_url,
        headed=args.headed,
    )
    wait_for_login(session, members_url, timeout_seconds=120)

    batches = chunk_emails(emails, args.batch_size)
    results: list[BatchResult] = []

    for index, batch in enumerate(batches, start=1):
        print(f"Batch {index}/{len(batches)}: {len(batch)} email(s)")
        result = process_batch(
            session,
            emails=batch,
            welcome_message=welcome_message,
            direct_add=direct_add,
            dry_run=args.dry_run,
            debug_screenshot=args.debug_screenshot,
        )
        results.append(result)
        print(f"  {result.status}: {result.detail}")
        time.sleep(args.delay)

    write_results(args.results, results)
    summary = {
        "batches": len(results),
        "added": sum(1 for item in results if item.status == "added"),
        "errors": sum(1 for item in results if item.status == "error"),
        "dry_run": sum(1 for item in results if item.status == "dry_run"),
    }
    print(json.dumps(summary, indent=2))
    print(f"Wrote {args.results}")
    session.run_global("session", "close", args.session)
    return 0 if summary["errors"] == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
