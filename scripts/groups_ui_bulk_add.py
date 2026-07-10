#!/usr/bin/env python3
"""
Bulk add members through the Google Groups web UI.

Uses the same flow as the Members > Add members screen so Google sends the
standard notification from Google Groups <noreply@groups.google.com>.

When Google shows reCAPTCHA, the script solves it with CapMonster Cloud.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

from capmonster_client import CapMonsterClient, CapMonsterError

EXTRACT_CAPTCHA_JS = """
() => {
  const result = { sitekey: null, enterprise: false, enterprisePayload: {} };

  document.querySelectorAll('.g-recaptcha, [data-sitekey]').forEach((div) => {
    if (div.dataset.sitekey) {
      result.sitekey = div.dataset.sitekey;
    }
    for (const [key, value] of Object.entries(div.dataset)) {
      if (key !== 'sitekey' && value) {
        result.enterprisePayload[key] = value;
      }
    }
  });

  const iframe = document.querySelector('iframe[src*="recaptcha"]');
  if (iframe && iframe.src) {
  const match = iframe.src.match(/[?&]k=([^&]+)/);
    if (match) {
      result.sitekey = decodeURIComponent(match[1]);
    }
    if (iframe.src.includes('/recaptcha/enterprise/')) {
      result.enterprise = true;
    }
  }

  const scripts = Array.from(document.querySelectorAll('script:not([src])'));
  const renderPattern = /grecaptcha(?:\\.enterprise)?\\.render\\([^,]+,\\s*\\{([\\s\\S]*?)\\}\\s*\\)/;
  for (const script of scripts) {
    const match = script.textContent.match(renderPattern);
    if (!match) continue;
    const body = match[1];
    const kvPattern = /(\\w+)\\s*:\\s*['"]([^'"]+)['"]/g;
    let kv;
    while ((kv = kvPattern.exec(body)) !== null) {
      const key = kv[1];
      const value = kv[2];
      if (key === 'sitekey') {
        result.sitekey = value;
      } else {
        result.enterprisePayload[key] = value;
      }
    }
    if (script.textContent.includes('grecaptcha.enterprise.render')) {
      result.enterprise = true;
    }
    break;
  }

  return result;
}
"""

INJECT_CAPTCHA_JS = """
(token) => {
  let callbackTriggered = false;

  document.querySelectorAll('[name="g-recaptcha-response"], textarea#g-recaptcha-response')
    .forEach((element) => {
      element.value = token;
      element.innerHTML = token;
    });

  if (window.___grecaptcha_cfg && window.___grecaptcha_cfg.clients) {
    const clients = window.___grecaptcha_cfg.clients;
    for (const clientId of Object.keys(clients)) {
      const client = clients[clientId];
      for (const key of Object.keys(client)) {
        const item = client[key];
        if (item && typeof item.callback === 'function') {
          item.callback(token);
          callbackTriggered = true;
        }
      }
    }
  }

  return callbackTriggered;
}
"""


@dataclass
class BatchResult:
    emails: list[str]
    status: str
    detail: str = ""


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


def wait_for_login(page: Page, members_url: str, timeout_seconds: int) -> None:
    page.goto(members_url, wait_until="networkidle", timeout=60000)
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        if "accounts.google.com" in page.url:
            page.wait_for_timeout(1000)
            continue
        if page.get_by_role("button", name=re.compile(r"^Add members$", re.I)).count() > 0:
            return
        page.wait_for_timeout(1000)
    raise SystemExit(
        "Google login was not completed in time. Re-run with --login-only, sign in, "
        "then run the bulk import again."
    )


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
  document.querySelectorAll('[data-gg-dialog]').forEach((el) => {
    el.removeAttribute('data-gg-dialog');
  });

  const isCandidate = (el) => {
    const text = el.innerText || '';
    if (!text.includes('Group members') || !text.includes('Welcome message')) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 200 && rect.height > 200;
  };

  let best = null;
  let bestArea = Number.POSITIVE_INFINITY;
  for (const el of document.querySelectorAll('[role="dialog"], div')) {
    if (!isCandidate(el)) continue;
    const rect = el.getBoundingClientRect();
    const area = rect.width * rect.height;
    if (area < bestArea) {
      bestArea = area;
      best = el;
    }
  }

  if (!best) return false;
  best.setAttribute('data-gg-dialog', 'add-members');
  return true;
}
"""


def dialog_is_visible(page: Page) -> bool:
    return bool(page.evaluate(DIALOG_VISIBLE_JS))


def wait_for_add_members_dialog(page: Page, timeout_ms: int = 20000) -> None:
    deadline = time.time() + (timeout_ms / 1000)
    while time.time() < deadline:
        if dialog_is_visible(page):
            page.wait_for_timeout(400)
            return
        page.wait_for_timeout(250)
    raise RuntimeError("Add members dialog did not open after clicking the button.")


def close_add_members_dialog_if_open(page: Page) -> None:
    if not dialog_is_visible(page):
        return
    try:
        dialog = get_add_members_dialog(page)
        cancel = dialog.get_by_role("button", name=re.compile(r"^Cancel$", re.I))
        if cancel.count() > 0 and cancel.first.is_visible():
            cancel.first.click(timeout=3000)
        else:
            page.keyboard.press("Escape")
    except RuntimeError:
        page.keyboard.press("Escape")
    page.wait_for_timeout(500)


def click_page_add_members_button(page: Page) -> None:
    selectors = [
        page.locator('[role="main"]').get_by_role("button", name=re.compile(r"^Add members$", re.I)),
        page.get_by_role("button", name=re.compile(r"^Add members$", re.I)),
    ]
    for selector in selectors:
        count = selector.count()
        for index in range(count):
            button = selector.nth(index)
            try:
                if button.is_visible() and button.is_enabled():
                    button.click(timeout=5000)
                    return
            except PlaywrightTimeoutError:
                continue
    raise RuntimeError("Could not find the page-level Add members button.")


def open_add_members_dialog(page: Page) -> None:
    close_add_members_dialog_if_open(page)
    page.wait_for_timeout(300)
    click_page_add_members_button(page)
    wait_for_add_members_dialog(page)


def get_add_members_dialog(page: Page):
    """Locate the Add members overlay (Google uses varying dialog markup)."""
    if page.evaluate(MARK_DIALOG_JS):
        marked = page.locator('[data-gg-dialog="add-members"]')
        if marked.count() > 0 and marked.first.is_visible():
            return marked.first

    candidates = [
        page.get_by_role("dialog").filter(has_text="Group members"),
        page.locator('[role="dialog"]').filter(has_text="Group members"),
        page.locator("div").filter(has_text="Group members").filter(has_text="Welcome message"),
    ]
    for candidate in candidates:
        if candidate.count() > 0 and candidate.first.is_visible():
            return candidate.first
    raise RuntimeError("Add members dialog is not open.")


FILL_FIELD_JS = """
({ labelText, value, index }) => {
  const isDialog = (el) => {
    const text = el.innerText || '';
    return text.includes('Group members') && text.includes('Welcome message');
  };

  let root =
    document.querySelector('[data-gg-dialog="add-members"]') ||
    document.querySelector('[role="dialog"]');

  if (!root || !isDialog(root)) {
    let best = null;
    let bestArea = Number.POSITIVE_INFINITY;
    for (const el of document.querySelectorAll('div, [role="dialog"]')) {
      if (!isDialog(el)) continue;
      const rect = el.getBoundingClientRect();
      if (rect.width < 200 || rect.height < 200) continue;
      const area = rect.width * rect.height;
      if (area < bestArea) {
        bestArea = area;
        best = el;
      }
    }
    root = best;
  }
  if (!root) return { ok: false, reason: 'dialog not found' };

  const setValue = (field) => {
    field.focus();
    if (field.tagName === 'TEXTAREA' || field.tagName === 'INPUT') {
      field.value = value;
    } else if (field.isContentEditable) {
      field.textContent = value;
    } else {
      return false;
    }
    field.dispatchEvent(new InputEvent('input', { bubbles: true, data: value }));
    field.dispatchEvent(new Event('change', { bubbles: true }));
    field.dispatchEvent(new Event('blur', { bubbles: true }));
    return true;
  };

  const fields = Array.from(
    root.querySelectorAll('textarea, input[type="text"], input[type="email"], [contenteditable="true"]')
  );

  if (typeof index === 'number' && fields[index] && setValue(fields[index])) {
    return { ok: true, method: 'index' };
  }

  for (const field of fields) {
    const aria = field.getAttribute('aria-label') || '';
    const placeholder = field.getAttribute('placeholder') || '';
    if (aria.includes(labelText) || placeholder.includes(labelText)) {
      if (setValue(field)) return { ok: true, method: 'aria' };
    }
  }

  const labels = Array.from(root.querySelectorAll('label, span, div'));
  for (const label of labels) {
    const text = (label.innerText || label.textContent || '').trim();
    if (text !== labelText) continue;
    let container = label.parentElement;
    for (let depth = 0; depth < 4 && container; depth += 1) {
      const field = container.querySelector(
        'textarea, input[type="text"], input[type="email"], [contenteditable="true"]'
      );
      if (field && setValue(field)) {
        return { ok: true, method: 'label' };
      }
      container = container.parentElement;
    }
  }

  return { ok: false, reason: `field not found for ${labelText}`, fieldCount: fields.length };
}
"""


def fill_labeled_field(page: Page, *, label: str, value: str, index: int | None = None) -> None:
    if not value:
        return

    dialog = get_add_members_dialog(page)
    dialog.wait_for(state="visible", timeout=10000)

    result = page.evaluate(FILL_FIELD_JS, {"labelText": label, "value": value, "index": index})
    if result.get("ok"):
        page.wait_for_timeout(500)
        return

    playwright_candidates = [
        dialog.get_by_role("textbox", name=re.compile(re.escape(label), re.I)),
        dialog.get_by_label(re.compile(re.escape(label), re.I)),
    ]
    if index is not None:
        playwright_candidates.append(dialog.locator("textarea").nth(index))

    for candidate in playwright_candidates:
        try:
            if candidate.count() == 0:
                continue
            target = candidate.first
            target.click(timeout=3000)
            target.fill(value)
            page.wait_for_timeout(500)
            return
        except PlaywrightTimeoutError:
            continue

    raise RuntimeError(
        f"Could not find the '{label}' field in the Add members dialog "
        f"(fields detected: {result.get('fieldCount', 'unknown')})."
    )


def fill_member_emails(page: Page, emails: list[str]) -> None:
    email_blob = "\n".join(emails)
    try:
        fill_labeled_field(page, label="Group members", value=email_blob, index=0)
    except RuntimeError:
        dialog = get_add_members_dialog(page)
        textarea = dialog.locator("textarea").first
        textarea.click(timeout=5000)
        textarea.press("Control+a")
        textarea.type(email_blob, delay=20)
        page.wait_for_timeout(500)


def fill_welcome_message(page: Page, welcome_message: str) -> None:
    fill_labeled_field(page, label="Welcome message", value=welcome_message, index=3)


def set_direct_add_members(page: Page, enabled: bool) -> None:
    dialog = get_add_members_dialog(page)
    toggle = dialog.get_by_role(
        "checkbox",
        name=re.compile(r"Directly add members", re.I),
    )
    if toggle.count() == 0:
        return
    checkbox = toggle.first
    checked = checkbox.is_checked()
    if checked != enabled:
        checkbox.click()


def wait_for_submit_enabled(page: Page) -> None:
    dialog = get_add_members_dialog(page)
    submit = dialog.get_by_role("button", name=re.compile(r"^Add members$", re.I))
    deadline = time.time() + 15
    while time.time() < deadline:
        if submit.count() > 0 and submit.last.is_enabled():
            return
        page.wait_for_timeout(300)
    raise RuntimeError("Add members button stayed disabled after filling emails.")


def extract_captcha_metadata(page: Page) -> dict:
    return page.evaluate(EXTRACT_CAPTCHA_JS)


def solve_and_inject_captcha(page: Page, capmonster: CapMonsterClient) -> None:
    metadata = extract_captcha_metadata(page)
    sitekey = metadata.get("sitekey")
    if not sitekey:
        page.wait_for_timeout(1500)
        metadata = extract_captcha_metadata(page)
        sitekey = metadata.get("sitekey")

    if not sitekey:
        raise CapMonsterError("Could not find a reCAPTCHA sitekey on the page.")

    token = capmonster.solve_recaptcha(
        website_url=page.url,
        website_key=sitekey,
        enterprise=bool(metadata.get("enterprise")),
        enterprise_payload=metadata.get("enterprisePayload") or None,
        user_agent=page.evaluate("() => navigator.userAgent"),
    )
    page.evaluate(INJECT_CAPTCHA_JS, token)


def submit_add_members(page: Page) -> None:
    dialog = get_add_members_dialog(page)
    wait_for_submit_enabled(page)
    submit = dialog.get_by_role("button", name=re.compile(r"^Add members$", re.I))
    submit.last.click(timeout=10000)
    page.wait_for_timeout(2000)


def wait_for_submission_result(page: Page, timeout_ms: int = 30000) -> str:
    deadline = time.time() + (timeout_ms / 1000)
    while time.time() < deadline:
        if not dialog_is_visible(page):
            return "submitted"

        try:
            dialog = get_add_members_dialog(page)
            content = dialog.inner_text().lower()
        except RuntimeError:
            return "submitted"

        if "captcha" in content or "robot" in content or "recaptcha" in content:
            return "captcha_required"
        if "added" in content or "invited" in content or "sent" in content:
            return "submitted"
        page.wait_for_timeout(1000)
    return "timeout"


def process_batch(
    page: Page,
    *,
    emails: list[str],
    welcome_message: str,
    direct_add: bool,
    capmonster: CapMonsterClient | None,
    dry_run: bool,
) -> BatchResult:
    if dry_run:
        return BatchResult(emails, "dry_run", f"Would add {len(emails)} member(s)")

    try:
        open_add_members_dialog(page)
        fill_member_emails(page, emails)
        fill_welcome_message(page, welcome_message)
        set_direct_add_members(page, direct_add)

        submit_add_members(page)
        result = wait_for_submission_result(page)

        if result == "captcha_required":
            if not capmonster:
                return BatchResult(emails, "error", "Captcha appeared but CAPMONSTER_API_KEY is not set")
            solve_and_inject_captcha(page, capmonster)
            submit_add_members(page)
            result = wait_for_submission_result(page)

        if result != "submitted":
            close_add_members_dialog_if_open(page)
            return BatchResult(emails, "error", f"Submission ended with status: {result}")

        close_add_members_dialog_if_open(page)
        return BatchResult(emails, "added", "Members submitted through Google Groups UI")
    except (CapMonsterError, PlaywrightTimeoutError, RuntimeError) as error:
        close_add_members_dialog_if_open(page)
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


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_file", nargs="?", type=Path, help="CSV file with an email column")
    parser.add_argument("--members-url", help="Google Groups members page URL")
    parser.add_argument("--env-file", type=Path, default=Path("config/.env"))
    parser.add_argument("--profile-dir", type=Path, default=Path(".browser-profile"))
    parser.add_argument("--welcome-message", default="", help="Optional welcome message shown in the UI")
    parser.add_argument("--batch-size", type=int, default=50, help="Emails per Add members submission")
    parser.add_argument("--delay", type=float, default=3.0, help="Pause between batches")
    parser.add_argument("--headless", action="store_true", help="Run browser headless")
    parser.add_argument("--login-only", action="store_true", help="Open browser for manual Google login")
    parser.add_argument(
        "--direct-add",
        action="store_true",
        default=None,
        help="Enable 'Directly add members' (default: on, use --no-direct-add to disable)",
    )
    parser.add_argument(
        "--no-direct-add",
        action="store_true",
        help="Send invites instead of directly adding members",
    )
    parser.add_argument("--results", type=Path, default=Path("ui-results.csv"))
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    load_env_file(args.env_file)

    members_url = args.members_url or os.environ.get("GOOGLE_GROUPS_MEMBERS_URL")
    if not members_url:
        raise SystemExit("Set GOOGLE_GROUPS_MEMBERS_URL or pass --members-url.")

    capmonster_key = os.environ.get("CAPMONSTER_API_KEY", "").strip()
    capmonster = CapMonsterClient(capmonster_key) if capmonster_key else None
    welcome_message = args.welcome_message or os.environ.get("WELCOME_MESSAGE", "")
    if args.no_direct_add:
        direct_add = False
    elif args.direct_add:
        direct_add = True
    else:
        direct_add = os.environ.get("DIRECT_ADD_MEMBERS", "true").lower() in {"1", "true", "yes"}

    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            user_data_dir=str(args.profile_dir),
            headless=args.headless,
            viewport={"width": 1440, "height": 960},
            locale="en-US",
        )
        page = context.pages[0] if context.pages else context.new_page()

        if args.login_only:
            page.goto(members_url, wait_until="domcontentloaded")
            print("Complete Google sign-in in the opened browser window.")
            print("When you can see the Members page and 'Add members' button, press Enter here.")
            input()
            context.close()
            return 0

        wait_for_login(page, members_url, timeout_seconds=120)

        if not args.csv_file:
            raise SystemExit("Provide a CSV file unless you are using --login-only.")

        emails = read_emails_csv(args.csv_file)
        if not emails:
            print("No emails found.", file=sys.stderr)
            return 1

        batches = chunk_emails(emails, args.batch_size)
        results: list[BatchResult] = []

        for index, batch in enumerate(batches, start=1):
            print(f"Batch {index}/{len(batches)}: {len(batch)} email(s)")
            result = process_batch(
                page,
                emails=batch,
                welcome_message=welcome_message,
                direct_add=direct_add,
                capmonster=capmonster,
                dry_run=args.dry_run,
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
        context.close()
        return 0 if summary["errors"] == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
