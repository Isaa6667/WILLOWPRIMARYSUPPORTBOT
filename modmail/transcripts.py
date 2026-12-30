"""Renders a ticket as plain text, which Discord can show without a download."""

from __future__ import annotations

from datetime import datetime, timezone
from textwrap import indent

from .config import Brand
from .database import StoredMessage, Ticket

LABELS = {"customer": "Member", "staff": "Staff", "note": "Internal note", "system": "System"}
LINE = "-" * 48


def _stamp(value: int | None) -> str:
    if value is None:
        return "Not recorded"
    return datetime.fromtimestamp(value, timezone.utc).strftime("%d %b %Y, %H:%M UTC")


def render(
    ticket: Ticket, messages: list[StoredMessage], brand: Brand, department: str, *, internal: bool
) -> str:
    """The member copy (internal=False) leaves out notes and real staff names."""
    details = [("Member", ticket.user_name), ("Department", department)]
    if ticket.subject:
        details.append(("Subject", ticket.subject))
    details += [("Opened", _stamp(ticket.created_at)), ("Closed", _stamp(ticket.closed_at))]
    if internal:
        details += [
            ("Member ID", str(ticket.user_id)), ("Priority", ticket.priority.title()),
            ("Assigned to", ticket.assignee_name or "Unassigned"),
            ("Closed by", ticket.closed_by or "Not recorded"),
            ("Reason", " ".join((ticket.close_reason or "Not specified").split())),
        ]
    lines = [brand.company_name, "Conversation transcript", LINE]
    lines += [f"{name + ':':<13}{value}" for name, value in details]
    lines += [LINE, ""]

    shown = [m for m in messages if internal or m.kind in ("customer", "staff")]
    for message in shown:
        name = message.author_name if internal else message.public_name
        who = "System" if message.kind == "system" else f"{name} ({LABELS[message.kind]})"
        lines.append(f"{who}  |  {_stamp(message.created_at)}")
        # Indented, so that nobody can type something that passes for another entry.
        if message.content:
            lines.append(indent("\n".join(message.content.splitlines()), "    ", lambda _: True))
        if message.attachments:
            lines.append(f"    Attachments: {', '.join(message.attachments)}")
        lines.append("")
    if not shown:
        lines += ["No messages were recorded.", ""]

    lines += [LINE, "Staff copy. Contains internal notes." if internal else "Member copy."]
    if brand.vendor_credit:
        lines.append(brand.vendor_credit)
    return "\n".join(lines) + "\n"
