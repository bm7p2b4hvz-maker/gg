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
    if (!text.includes('Group members')) return false;
    if (!text.includes('Welcome message') && !text.includes('Invitation message')) return false;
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
    if (!text.includes('Group members')) return false;
    if (!text.includes('Welcome message') && !text.includes('Invitation message')) return false;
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
        page.locator("div").filter(has_text="Group members").filter(has_text="Invitation message"),
    ]
    for candidate in candidates:
        if candidate.count() > 0 and candidate.first.is_visible():
            return candidate.first
    raise RuntimeError("Add members dialog is not open.")


MARK_FIELD_JS = """
({ labelText, index }) => {
  document.querySelectorAll('[data-gg-field]').forEach((el) => {
    el.removeAttribute('data-gg-field');
  });

  const root =
    document.querySelector('[data-gg-dialog="add-members"]') ||
    Array.from(document.querySelectorAll('[role="dialog"], div')).find((el) => {
      const text = el.innerText || '';
      return text.includes('Group members') &&
        (text.includes('Welcome message') || text.includes('Invitation message'));
    });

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
    return {
      ok: true,
      tag: field.tagName,
      count: editables.length,
      aria: field.getAttribute('aria-label') || '',
    };
  };

  for (const node of root.querySelectorAll('*')) {
    const text = (node.innerText || node.textContent || '').trim();
    if (text !== labelText) continue;
    let parent = node.parentElement;
    for (let depth = 0; depth < 8 && parent; depth += 1) {
      const field = parent.querySelector(
        'textarea, input:not([type="hidden"]):not([type="checkbox"]), [contenteditable="true"], [role="textbox"]'
      );
      if (field && editables.includes(field)) {
        return mark(field);
      }
      parent = parent.parentElement;
    }
  }

  for (const field of editables) {
    const aria = field.getAttribute('aria-label') || '';
    const placeholder = field.getAttribute('placeholder') || '';
    if (aria.includes(labelText) || placeholder.includes(labelText)) {
      return mark(field);
    }
  }

  if (typeof index === 'number' && editables[index]) {
    return mark(editables[index]);
  }

  return { ok: false, reason: 'field not found', count: editables.length };
}
"""

SIMULATE_PASTE_JS = """
({ labelText, text }) => {
  const field = document.querySelector(`[data-gg-field="${labelText}"]`);
  if (!field) return { ok: false, reason: 'marked field missing' };

  field.scrollIntoView({ block: 'center' });
  field.focus();
  field.click();

  if (field.tagName === 'TEXTAREA' || field.tagName === 'INPUT') {
    field.value = '';
  } else if (field.isContentEditable) {
    field.textContent = '';
  }

  const transfer = new DataTransfer();
  transfer.setData('text/plain', text);
  const pasteEvent = new ClipboardEvent('paste', {
    bubbles: true,
    cancelable: true,
    clipboardData: transfer,
  });
  field.dispatchEvent(pasteEvent);

  if (field.tagName === 'TEXTAREA' || field.tagName === 'INPUT') {
    if (!field.value) field.value = text;
  } else if (field.isContentEditable && !(field.textContent || '').trim()) {
    field.textContent = text;
  }

  field.dispatchEvent(
    new InputEvent('input', {
      bubbles: true,
      cancelable: true,
      inputType: 'insertFromPaste',
      data: text,
    })
  );
  field.dispatchEvent(new Event('change', { bubbles: true }));
  // Do not blur here — commit_member_input focuses and presses Enter/Tab next.

  const current = (field.value || field.textContent || field.innerText || '').trim();
  return {
    ok: current.length > 0,
    length: current.length,
    preview: current.slice(0, 60),
  };
}
"""

READ_FIELD_JS = """
(labelText) => {
  const field = document.querySelector(`[data-gg-field="${labelText}"]`);
  if (!field) return '';
  return (field.value || field.textContent || field.innerText || '').trim();
}
"""


def _clipboard_origin(page: Page) -> str:
    match = re.match(r"(https?://[^/]+)", page.url)
    return match.group(1) if match else "https://groups.google.com"


def mark_dialog_field(page: Page, *, label: str, index: int | None = None) -> dict:
    get_add_members_dialog(page)
    return page.evaluate(MARK_FIELD_JS, {"labelText": label, "index": index})


def get_marked_field(page: Page, label: str):
    locator = page.locator(f'[data-gg-field="{label}"]')
    if locator.count() == 0:
        raise RuntimeError(f"Could not find the '{label}' field in the Add members dialog.")
    return locator.first


def read_marked_field(page: Page, label: str) -> str:
    return page.evaluate(READ_FIELD_JS, label)


def field_contains_text(page: Page, label: str, text: str) -> bool:
    current = read_marked_field(page, label)
    if not current:
        return False
    first_line = text.splitlines()[0].strip()
    return first_line in current or current in text


MEMBERS_STATE_JS = """
(emails) => {
  const dialog =
    document.querySelector('[data-gg-dialog="add-members"]') ||
    Array.from(document.querySelectorAll('[role="dialog"], div')).find((el) => {
      const text = el.innerText || '';
      return text.includes('Group members') &&
        (text.includes('Welcome message') || text.includes('Invitation message'));
    });
  if (!dialog) return { open: false, committed: false, pasted: false };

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

  const fieldValue = field
    ? (field.value || field.textContent || field.innerText || '').trim()
    : '';

  const chipHints = Array.from(
    dialog.querySelectorAll(
      '[data-email], [data-chip], [data-value*="@"], [aria-label*="@"], [role="option"]'
    )
  ).filter((el) => {
    const rect = el.getBoundingClientRect();
    if (rect.width < 8 || rect.height < 8) return false;
    const hint = (
      el.getAttribute('aria-label') ||
      el.getAttribute('data-email') ||
      el.getAttribute('data-value') ||
      el.textContent ||
      ''
    ).trim();
    return hint.includes('@');
  });

  const removeButtons = Array.from(
    dialog.querySelectorAll(
      '[aria-label*="Remove"], [aria-label*="remove"], [aria-label*="Delete"]'
    )
  ).filter((el) => {
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  });

  const body = dialog.innerText || '';
  const foundInText = emails.filter((email) => body.toLowerCase().includes(email.toLowerCase()));
  const pastedInField = emails.some((email) =>
    fieldValue.toLowerCase().includes(email.toLowerCase())
  );

  const buttons = Array.from(dialog.querySelectorAll('button, [role="button"]')).filter((btn) => {
    const label = (btn.innerText || btn.textContent || '').trim();
    return label === 'Add members';
  });
  const submit = buttons[buttons.length - 1];
  const submitEnabled = Boolean(
    submit &&
      submit.getAttribute('aria-disabled') !== 'true' &&
      !submit.disabled
  );

  // Prefer remove-buttons / emails-in-body / enabled submit. Display-name chips
  // often omit '@', so do not require fieldValue to be empty.
  const chipCount = Math.max(chipHints.length, removeButtons.length);
  const committed =
    submitEnabled ||
    removeButtons.length > 0 ||
    chipHints.length > 0 ||
    foundInText.length >= Math.min(emails.length, 1);

  return {
    open: true,
    committed,
    pasted: pastedInField || committed || foundInText.length > 0,
    fieldValue: fieldValue.slice(0, 120),
    chipCount,
    foundInText: foundInText.length,
    submitEnabled,
  };
}
"""


def get_members_state(page: Page, emails: list[str]) -> dict:
    if not dialog_is_visible(page):
        return {"open": False, "committed": False, "pasted": False}
    return page.evaluate(MEMBERS_STATE_JS, emails)


def members_committed(page: Page, emails: list[str]) -> bool:
    state = get_members_state(page, emails)
    return bool(state.get("open")) and bool(state.get("committed"))


def members_pasted_in_dialog(page: Page, emails: list[str]) -> bool:
    state = get_members_state(page, emails)
    return bool(state.get("open")) and bool(state.get("pasted") or state.get("committed"))


def members_visible_in_dialog(page: Page, text: str) -> bool:
    emails = [line.strip() for line in text.splitlines() if line.strip()]
    if not emails:
        return False
    return members_committed(page, emails)


def paste_accepted(page: Page, *, label: str, text: str) -> bool:
    if label == "Group members":
        emails = [line.strip() for line in text.splitlines() if line.strip()]
        # Paste strategies only need evidence the addresses landed; chip commit is separate.
        return members_pasted_in_dialog(page, emails)
    return field_contains_text(page, label, text)


def commit_member_input(page: Page) -> None:
    """Commit pasted addresses into chips and move focus out of the members field."""
    # Prefer focusing the marked members field so Enter/Tab apply to it.
    try:
        field = page.locator('[data-gg-field="Group members"]')
        if field.count() > 0 and field.first.is_visible():
            field.first.click(timeout=2000)
    except PlaywrightTimeoutError:
        pass
    page.keyboard.press("Enter")
    page.wait_for_timeout(500)
    page.keyboard.press("Tab")
    page.wait_for_timeout(800)


def wait_for_members_committed(page: Page, emails: list[str], timeout_seconds: float = 25) -> None:
    deadline = time.time() + timeout_seconds
    last_state: dict = {}
    attempts = 0
    while time.time() < deadline:
        last_state = get_members_state(page, emails)
        if last_state.get("committed"):
            print(
                "  Member chips ready "
                f"(chips={last_state.get('chipCount')}, "
                f"submitEnabled={last_state.get('submitEnabled')})"
            )
            return
        if not last_state.get("open"):
            raise RuntimeError("Add members dialog closed while waiting for email chips.")
        attempts += 1
        if attempts % 3 == 1:
            commit_member_input(page)
        page.wait_for_timeout(400)
    raise RuntimeError(
        "Member emails were pasted but never committed to chips: "
        f"{last_state}"
    )


def paste_via_simulated_event(page: Page, *, label: str, text: str) -> bool:
    result = page.evaluate(SIMULATE_PASTE_JS, {"labelText": label, "text": text})
    page.wait_for_timeout(500)
    if label == "Group members":
        commit_member_input(page)
    return paste_accepted(page, label=label, text=text)


def paste_via_system_clipboard(page: Page, field, text: str, *, label: str) -> bool:
    origin = _clipboard_origin(page)
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=origin)

    wrote = page.evaluate(
        """async (value) => {
            try {
              await navigator.clipboard.writeText(value);
              return true;
            } catch (error) {
              return false;
            }
        }""",
        text,
    )
    if not wrote:
        return False

    field.scroll_into_view_if_needed(timeout=5000)
    field.click(timeout=5000)
    field.evaluate(
        """(el) => {
            el.focus();
            if (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') {
              el.select();
            }
        }"""
    )
    page.keyboard.press("Control+A")
    page.keyboard.press("Control+V")
    page.wait_for_timeout(500)
    if label == "Group members":
        commit_member_input(page)
    else:
        page.wait_for_timeout(500)
    return paste_accepted(page, label=label, text=text)


def paste_via_label_tab(page: Page, *, label: str, text: str) -> bool:
    dialog = get_add_members_dialog(page)
    origin = _clipboard_origin(page)
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=origin)
    page.evaluate(
        """async (value) => {
            await navigator.clipboard.writeText(value);
        }""",
        text,
    )

    label_locator = dialog.get_by_text(label, exact=True)
    if label_locator.count() == 0:
        return False

    label_locator.first.click(timeout=3000)
    page.keyboard.press("Tab")
    page.wait_for_timeout(200)
    page.keyboard.press("Control+A")
    page.keyboard.press("Control+V")
    page.wait_for_timeout(500)
    if label == "Group members":
        commit_member_input(page)
    return paste_accepted(page, label=label, text=text)


def paste_into_field(page: Page, *, label: str, text: str, index: int | None = None) -> None:
    """Paste into a dialog field using the same strategies as manual copy/paste."""
    if label == "Group members" and members_visible_in_dialog(page, text):
        return

    if not dialog_is_visible(page):
        raise RuntimeError("Add members dialog closed before paste could complete.")

    mark_result = mark_dialog_field(page, label=label, index=index)
    if not mark_result.get("ok"):
        raise RuntimeError(
            f"Could not find the '{label}' field "
            f"(editable fields in dialog: {mark_result.get('count', 'unknown')})."
        )

    field = get_marked_field(page, label)

    if label == "Group members":
        strategies = [
            lambda: paste_via_system_clipboard(page, field, text, label=label),
            lambda: paste_via_simulated_event(page, label=label, text=text),
            lambda: paste_via_label_tab(page, label=label, text=text),
        ]
    else:
        strategies = [
            lambda: paste_via_simulated_event(page, label=label, text=text),
            lambda: paste_via_system_clipboard(page, field, text, label=label),
            lambda: paste_via_label_tab(page, label=label, text=text),
        ]

    for strategy in strategies:
        try:
            if not dialog_is_visible(page):
                if label == "Group members" and members_visible_in_dialog(page, text):
                    return
                raise RuntimeError("Add members dialog closed during paste.")

            if strategy():
                page.wait_for_timeout(400)
                return
        except PlaywrightTimeoutError:
            continue

    if label == "Group members" and members_visible_in_dialog(page, text):
        return

    preview = read_marked_field(page, label)
    raise RuntimeError(
        f"Paste into '{label}' failed. Field content after attempts: {preview!r}"
    )


def fill_labeled_field(page: Page, *, label: str, value: str, index: int | None = None) -> None:
    if not value:
        return

    get_add_members_dialog(page).wait_for(state="visible", timeout=10000)
    paste_into_field(page, label=label, text=value, index=index)


def fill_member_emails(page: Page, emails: list[str]) -> None:
    email_blob = "\n".join(emails)
    get_add_members_dialog(page).wait_for(state="visible", timeout=10000)

    if members_committed(page, emails):
        return

    paste_into_field(page, label="Group members", text=email_blob, index=0)
    wait_for_members_committed(page, emails)


SUBMIT_READY_JS = """
() => {
  const dialog =
    document.querySelector('[data-gg-dialog="add-members"]') ||
    Array.from(document.querySelectorAll('[role="dialog"], div')).find((el) => {
      const text = el.innerText || '';
      return text.includes('Group members') &&
        (text.includes('Welcome message') || text.includes('Invitation message'));
    });
  if (!dialog) return { ready: false, reason: 'no dialog' };

  const hasEmail = dialog.innerText.includes('@');
  const hasRemoveChip = Array.from(
    dialog.querySelectorAll('[aria-label*="Remove"], [aria-label*="remove"]')
  ).some((el) => {
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  });
  const buttons = Array.from(dialog.querySelectorAll('button, [role="button"]')).filter((btn) => {
    const label = (btn.innerText || btn.textContent || '').trim();
    return label === 'Add members';
  });
  const submit = buttons[buttons.length - 1];
  if (!submit) return { ready: false, reason: 'no submit button', hasEmail, hasRemoveChip };

  const ariaDisabled = submit.getAttribute('aria-disabled');
  const disabled = submit.disabled || ariaDisabled === 'true';
  const style = window.getComputedStyle(submit);
  const visible = style.display !== 'none' && style.visibility !== 'hidden';
  return {
    ready: (hasEmail || hasRemoveChip) && visible && !disabled,
    hasEmail,
    hasRemoveChip,
    disabled,
    visible,
    buttonCount: buttons.length,
  };
}
"""

CLICK_SUBMIT_JS = """
() => {
  const dialog =
    document.querySelector('[data-gg-dialog="add-members"]') ||
    Array.from(document.querySelectorAll('[role="dialog"], div')).find((el) => {
      const text = el.innerText || '';
      return text.includes('Group members') &&
        (text.includes('Welcome message') || text.includes('Invitation message'));
    });
  if (!dialog) return false;

  const buttons = Array.from(dialog.querySelectorAll('button, [role="button"]')).filter((btn) => {
    const label = (btn.innerText || btn.textContent || '').trim();
    return label === 'Add members';
  });
  const submit = buttons[buttons.length - 1];
  if (!submit) return false;
  submit.scrollIntoView({ block: 'center' });
  submit.click();
  return true;
}
"""


def fill_welcome_message(page: Page, welcome_message: str) -> None:
    if not welcome_message:
        print("  Skipping welcome message (none configured).")
        return

    labels = ("Welcome message", "Invitation message")
    last_error: Exception | None = None
    for label in labels:
        try:
            # Welcome is usually the last large text area in the dialog.
            fill_labeled_field(page, label=label, value=welcome_message, index=1)
            print(f"  Filled '{label}'.")
            return
        except RuntimeError as error:
            last_error = error
            continue

    print(f"Warning: could not fill welcome message: {last_error}", file=sys.stderr)


def set_direct_add_members(page: Page, enabled: bool) -> None:
    dialog = get_add_members_dialog(page)
    toggle = dialog.get_by_role(
        "checkbox",
        name=re.compile(r"Directly add members", re.I),
    )
    if toggle.count() == 0:
        print("  Direct-add checkbox not found; continuing.")
        return
    checkbox = toggle.first
    try:
        checked = checkbox.is_checked()
        if checked != enabled:
            checkbox.click()
            page.wait_for_timeout(500)
            print(f"  Set 'Directly add members' to {enabled}.")
        else:
            print(f"  'Directly add members' already {enabled}.")
    except PlaywrightTimeoutError:
        return


def wait_for_submit_ready(page: Page) -> None:
    deadline = time.time() + 30
    last_state: dict = {}
    while time.time() < deadline:
        last_state = page.evaluate(SUBMIT_READY_JS)
        if last_state.get("ready"):
            print("  Add members button is enabled.")
            return
        # If chips are present but Material still reports disabled, keep waiting.
        page.wait_for_timeout(400)
    raise RuntimeError(
        "Add members button not ready after filling emails: "
        f"{last_state}"
    )


def click_dialog_submit_button(page: Page) -> None:
    wait_for_submit_ready(page)

    # Prefer a real Playwright click on the footer button.
    try:
        dialog = get_add_members_dialog(page)
        footer = dialog.locator("button").filter(has_text=re.compile(r"^Add members$", re.I))
        if footer.count() > 0:
            button = footer.last
            if button.is_visible():
                button.scroll_into_view_if_needed(timeout=5000)
                button.click(timeout=10000, force=True)
                page.wait_for_timeout(2000)
                return
    except (PlaywrightTimeoutError, RuntimeError):
        pass

    if page.evaluate(CLICK_SUBMIT_JS):
        page.wait_for_timeout(2000)
        return

    raise RuntimeError("Could not click the Add members submit button.")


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
    click_dialog_submit_button(page)


def wait_for_submission_result(page: Page, timeout_ms: int = 45000) -> str:
    deadline = time.time() + (timeout_ms / 1000)
    while time.time() < deadline:
        if page.locator('iframe[src*="recaptcha"]').count() > 0:
            return "captcha_required"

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
    debug_screenshot: Path | None = None,
) -> BatchResult:
    if dry_run:
        return BatchResult(emails, "dry_run", f"Would add {len(emails)} member(s)")

    try:
        open_add_members_dialog(page)
        print("  Filling member emails...")
        fill_member_emails(page, emails)

        if not dialog_is_visible(page):
            raise RuntimeError("Add members dialog closed after filling emails.")

        # Welcome message is only available when Directly add members is on.
        print("  Setting direct-add option...")
        set_direct_add_members(page, direct_add)

        print("  Filling welcome message...")
        fill_welcome_message(page, welcome_message)

        print("  Waiting for Add members button...")
        wait_for_submit_ready(page)
        print("  Clicking Add members...")
        submit_add_members(page)
        print("  Waiting for result...")
        result = wait_for_submission_result(page)

        if result == "captcha_required":
            print("  Solving captcha...")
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
        if debug_screenshot:
            page.screenshot(path=str(debug_screenshot), full_page=True)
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
    parser.add_argument(
        "--debug-screenshot",
        type=Path,
        default=None,
        help="Save a screenshot when a batch fails",
    )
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
        context.close()
        return 0 if summary["errors"] == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
