#!/usr/bin/env python3
"""Bulk add members to Google Groups and send welcome emails."""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from dataclasses import dataclass
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Iterable

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

SCOPES = [
    "https://www.googleapis.com/auth/admin.directory.group.member",
    "https://www.googleapis.com/auth/gmail.send",
]

DEFAULT_WELCOME_SUBJECT = "Welcome to {{group_name}}"


@dataclass
class MemberRow:
    email: str
    group: str
    role: str = "MEMBER"


@dataclass
class Result:
    email: str
    group: str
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


def get_credentials():
    key_file = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE")
    delegated_user = os.environ.get("GOOGLE_DELEGATED_ADMIN_EMAIL")
    if not key_file or not delegated_user:
        raise SystemExit(
            "Set GOOGLE_SERVICE_ACCOUNT_FILE and GOOGLE_DELEGATED_ADMIN_EMAIL "
            "in your environment or config/.env file."
        )

    credentials = service_account.Credentials.from_service_account_file(
        key_file, scopes=SCOPES
    )
    return credentials.with_subject(delegated_user)


def build_services(credentials):
    admin = build("admin", "directory_v1", credentials=credentials, cache_discovery=False)
    gmail = build("gmail", "v1", credentials=credentials, cache_discovery=False)
    return admin, gmail


def read_members_csv(path: Path, default_group: str | None) -> list[MemberRow]:
    rows: list[MemberRow] = []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        required = {"email"}
        if not required.issubset({h.strip().lower() for h in reader.fieldnames or []}):
            raise SystemExit("CSV must include an 'email' column.")

        normalized_fields = {name.strip().lower(): name for name in reader.fieldnames or []}
        for index, raw in enumerate(reader, start=2):
            email = (raw.get(normalized_fields["email"]) or "").strip()
            if not email:
                continue
            group = (raw.get(normalized_fields.get("group", ""), "") or "").strip()
            role = (raw.get(normalized_fields.get("role", ""), "") or "MEMBER").strip().upper()
            if not group:
                group = default_group or ""
            if not group:
                raise SystemExit(f"Row {index}: missing group and no --group default provided.")
            if role not in {"MEMBER", "MANAGER", "OWNER"}:
                raise SystemExit(f"Row {index}: role must be MEMBER, MANAGER, or OWNER.")
            rows.append(MemberRow(email=email, group=group, role=role))
    return rows


def member_exists(admin, group: str, email: str) -> bool:
    try:
        admin.members().get(groupKey=group, memberKey=email).execute()
        return True
    except HttpError as error:
        if error.resp.status == 404:
            return False
        raise


def add_member(admin, member: MemberRow, dry_run: bool) -> Result:
    if dry_run:
        return Result(member.email, member.group, "dry_run", "Would add member")

    if member_exists(admin, member.group, member.email):
        return Result(member.email, member.group, "skipped", "Already a member")

    body = {"email": member.email, "role": member.role, "type": "USER"}
    admin.members().insert(groupKey=member.group, body=body).execute()
    return Result(member.email, member.group, "added", "Member inserted")


def render_template(template: str, context: dict[str, str]) -> str:
    rendered = template
    for key, value in context.items():
        rendered = rendered.replace(f"{{{{{key}}}}}", value)
    return rendered


def load_welcome_template(path: Path | None) -> tuple[str, str]:
    subject = os.environ.get("WELCOME_SUBJECT", DEFAULT_WELCOME_SUBJECT)
    if path and path.exists():
        content = path.read_text(encoding="utf-8")
        return subject, content

    default_path = Path(__file__).resolve().parent.parent / "templates" / "welcome_email.html"
    if default_path.exists():
        return subject, default_path.read_text(encoding="utf-8")

    return subject, (
        "<p>Hi,</p>"
        "<p>You have been added to <strong>{{group_name}}</strong>.</p>"
        "<p>Welcome aboard!</p>"
    )


def send_welcome_email(
    gmail,
    *,
    to_email: str,
    group_email: str,
    from_email: str,
    subject_template: str,
    body_template: str,
    dry_run: bool,
) -> None:
    context = {
        "email": to_email,
        "group": group_email,
        "group_name": group_email,
        "member_email": to_email,
    }
    subject = render_template(subject_template, context)
    html_body = render_template(body_template, context)
    text_body = (
        f"You have been added to {group_email}.\n\n"
        "Welcome aboard!"
    )

    if dry_run:
        return

    message = MIMEMultipart("alternative")
    message["To"] = to_email
    message["From"] = from_email
    message["Subject"] = subject
    message.attach(MIMEText(text_body, "plain", "utf-8"))
    message.attach(MIMEText(html_body, "html", "utf-8"))

    raw = {"raw": _encode_message(message)}
    gmail.users().messages().send(userId="me", body=raw).execute()


def _encode_message(message: MIMEMultipart) -> str:
    import base64

    return base64.urlsafe_b64encode(message.as_bytes()).decode("utf-8")


def write_results(path: Path, results: Iterable[Result]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=["email", "group", "status", "detail"])
        writer.writeheader()
        for result in results:
            writer.writerow(
                {
                    "email": result.email,
                    "group": result.group,
                    "status": result.status,
                    "detail": result.detail,
                }
            )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_file", type=Path, help="CSV with email[,group][,role] columns")
    parser.add_argument(
        "--group",
        help="Default group email when the CSV row does not include a group column",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=Path("config/.env"),
        help="Optional dotenv-style config file",
    )
    parser.add_argument(
        "--welcome-template",
        type=Path,
        default=Path("templates/welcome_email.html"),
        help="HTML template for the welcome email",
    )
    parser.add_argument(
        "--results",
        type=Path,
        default=Path("results.csv"),
        help="Where to write the run summary CSV",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.2,
        help="Seconds to wait between API calls to reduce rate-limit errors",
    )
    parser.add_argument(
        "--skip-welcome",
        action="store_true",
        help="Add members without sending welcome emails",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate input and print actions without calling Google APIs",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    load_env_file(args.env_file)

    members = read_members_csv(args.csv_file, args.group)
    if not members:
        print("No members found in CSV.", file=sys.stderr)
        return 1

    subject_template, body_template = load_welcome_template(args.welcome_template)
    from_email = os.environ.get("WELCOME_FROM_EMAIL") or os.environ.get(
        "GOOGLE_DELEGATED_ADMIN_EMAIL", ""
    )

    credentials = None if args.dry_run else get_credentials()
    admin, gmail = (None, None) if args.dry_run else build_services(credentials)

    results: list[Result] = []
    for member in members:
        try:
            result = add_member(admin, member, args.dry_run)
            results.append(result)

            should_welcome = (
                not args.skip_welcome
                and result.status in {"added", "dry_run"}
            )
            if should_welcome:
                send_welcome_email(
                    gmail,
                    to_email=member.email,
                    group_email=member.group,
                    from_email=from_email,
                    subject_template=subject_template,
                    body_template=body_template,
                    dry_run=args.dry_run,
                )
                if result.status == "added":
                    result.detail = "Member inserted and welcome email sent"

            print(f"{result.status:8} {member.email} -> {member.group}")
        except HttpError as error:
            detail = error.error_details if hasattr(error, "error_details") else str(error)
            results.append(Result(member.email, member.group, "error", str(detail)))
            print(f"error    {member.email} -> {member.group}: {detail}", file=sys.stderr)
        except Exception as error:  # noqa: BLE001 - surface row-level failures
            results.append(Result(member.email, member.group, "error", str(error)))
            print(f"error    {member.email} -> {member.group}: {error}", file=sys.stderr)

        time.sleep(args.delay)

    write_results(args.results, results)
    summary = {
        "total": len(results),
        "added": sum(1 for r in results if r.status == "added"),
        "skipped": sum(1 for r in results if r.status == "skipped"),
        "errors": sum(1 for r in results if r.status == "error"),
        "dry_run": sum(1 for r in results if r.status == "dry_run"),
    }
    print(json.dumps(summary, indent=2))
    print(f"Wrote {args.results}")
    return 0 if summary["errors"] == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
