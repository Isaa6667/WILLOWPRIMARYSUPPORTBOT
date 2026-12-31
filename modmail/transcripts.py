"""Renders a ticket as plain text, which Discord can show without a download."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
from textwrap import indent

from .config import Brand
from .database import StoredMessage, Ticket

LABELS = {"customer": "Member", "staff": "Staff", "note": "Internal note", "system": "System"}
LINE = "-" * 48
DELETED = "[Original message deleted]"


def _stamp(value: int | None) -> str:
    if value is None:
        return "Not recorded"
    return datetime.fromtimestamp(value, timezone.utc).strftime("%d %b %Y, %H:%M UTC")


def _document(
    title: str, ticket: Ticket, brand: Brand, department: str, entries: Iterable[tuple[str, StoredMessage, str]]
) -> str:
    details = [("Member", ticket.user_name), ("Department", department)]
    if ticket.subject:
        details.append(("Subject", ticket.subject))
    details += [("Opened", _stamp(ticket.created_at)), ("Closed", _stamp(ticket.closed_at))]
    lines = [brand.company_name, title, LINE]
    lines += [f"{name + ':':<13}{value}" for name, value in details]
    lines += [LINE, ""]
    for who, message, body in entries:
        lines.append(f"{who}  |  {_stamp(message.created_at)}")
        # Indented, so that nobody can type something that passes for another entry.
        if body:
            lines.append(indent("\n".join(body.splitlines()), "    ", lambda _: True))
        lines.append("")
    lines.append(LINE)
    if brand.vendor_credit:
        lines.append(brand.vendor_credit)
    return "\n".join(lines) + "\n"


def _body(message: StoredMessage) -> str:
    parts = [message.content]
    if message.attachments:
        parts.append(f"Attachments: {', '.join(message.attachments)}")
    return "\n".join(p for p in parts if p)


def render(ticket: Ticket, messages: list[StoredMessage], brand: Brand, department: str) -> str:
    """The transcript. Staff and the member receive the same one, so it holds nothing internal."""
    entries = [
        (f"{m.public_name} ({LABELS[m.kind]})", m, DELETED if m.deleted else _body(m))
        for m in messages if m.kind in ("customer", "staff")
    ]
    return _document("Conversation transcript", ticket, brand, department, entries)


def render_notes(ticket: Ticket, messages: list[StoredMessage], brand: Brand, department: str) -> str | None:
    """What the transcript leaves out, for staff only. None if there is nothing worth keeping."""
    hidden = [
        m for m in messages
        if m.kind in ("note", "system") or m.deleted or m.author_name != m.public_name
    ]
    if all(m.kind == "system" for m in hidden):
        return None
    entries = []
    for m in hidden:
        who = "System" if m.kind == "system" else f"{m.author_name} ({LABELS[m.kind]})"
        if m.kind == "staff" and m.author_name != m.public_name:
            who += f", sent as {m.public_name}"
        entries.append((who, m, f"{DELETED}\n{_body(m)}" if m.deleted else _body(m)))
    return _document("Staff notes. Not sent to the member.", ticket, brand, department, entries)
