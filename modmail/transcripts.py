"""Renders a ticket as a self-contained, branded HTML document."""

from __future__ import annotations

from datetime import datetime, timezone
from html import escape

from .config import Brand
from .database import StoredMessage, Ticket

STYLE = """
body{margin:0;background:#f4f5f7;color:#1d2129;font:15px/1.55 "Segoe UI",Arial,sans-serif}
header{background:var(--brand);color:var(--on-brand);padding:32px 24px}
header div,main,footer{max-width:820px;margin:0 auto}
header img{max-height:48px;margin-bottom:12px}
h1{font-size:22px;margin:0}header p{margin:4px 0 0}
main{padding:24px}
dl{display:grid;grid-template-columns:max-content 1fr;gap:6px 20px;background:#fff;
border:1px solid #dfe2e7;padding:18px 20px;margin:0 0 24px}
dt{color:#5b6472}dd{margin:0;overflow-wrap:anywhere}
article{background:#fff;border:1px solid #dfe2e7;padding:14px 18px;margin-bottom:10px}
article.staff{border-left:4px solid var(--brand)}
article.note{background:#fff8e5}
article.system{background:transparent;border-style:dashed;color:#5b6472}
.meta{display:flex;flex-wrap:wrap;gap:4px 12px;font-size:13px;color:#5b6472;margin-bottom:4px}
.meta strong{color:#1d2129}
.body{white-space:pre-wrap;overflow-wrap:anywhere}
.files{font-size:13px;color:#5b6472;margin-top:8px}
footer{padding:0 24px 32px;font-size:13px;color:#5b6472}
"""
LABELS = {"customer": "Member", "staff": "Staff", "note": "Internal", "system": "System"}


def _stamp(value: int | None) -> str:
    if value is None:
        return "Not recorded"
    return datetime.fromtimestamp(value, timezone.utc).strftime("%d %B %Y, %H:%M UTC")


def render(
    ticket: Ticket, messages: list[StoredMessage], brand: Brand, department: str, *, internal: bool
) -> str:
    """The member copy (internal=False) leaves out notes and real staff names."""
    red, green, blue = brand.color >> 16, brand.color >> 8 & 255, brand.color & 255
    on_brand = "#1d2129" if red * 299 + green * 587 + blue * 114 > 150_000 else "#ffffff"

    details = [
        ("Reference", ticket.reference), ("Member", ticket.user_name), ("Department", department),
        ("Subject", ticket.subject or "Not specified"),
        ("Opened", _stamp(ticket.created_at)), ("Closed", _stamp(ticket.closed_at)),
    ]
    if internal:
        details += [
            ("Member ID", str(ticket.user_id)), ("Priority", ticket.priority.title()),
            ("Assigned to", ticket.assignee_name or "Unassigned"),
            ("Closed by", ticket.closed_by or "Not recorded"),
            ("Reason", ticket.close_reason or "Not specified"),
        ]
    rows = "".join(f"<dt>{escape(k)}</dt><dd>{escape(v)}</dd>" for k, v in details)

    articles = []
    for message in messages:
        if not internal and message.kind not in ("customer", "staff"):
            continue
        name = message.author_name if internal else message.public_name
        files = ""
        if message.attachments:
            files = f'<div class="files">Attachments: {escape(", ".join(message.attachments))}</div>'
        articles.append(
            f'<article class="{"member" if message.kind == "customer" else message.kind}"><div class="meta"><strong>{escape(name)}</strong>'
            f"<span>{LABELS[message.kind]}</span><span>{_stamp(message.created_at)}</span></div>"
            f'<div class="body">{escape(message.content)}</div>{files}</article>'
        )

    logo = f'<img src="{escape(brand.logo_url)}" alt="">' if brand.logo_url else ""
    scope = "Internal record. Contains staff notes." if internal else "Member copy."
    credit = f" {escape(brand.vendor_credit)}" if brand.vendor_credit else ""
    return (
        f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{ticket.reference} - {escape(brand.company_name)}</title>"
        f"<style>:root{{--brand:#{brand.color:06x};--on-brand:{on_brand}}}{STYLE}</style></head><body>"
        f"<header><div>{logo}<h1>{escape(brand.company_name)}</h1><p>Conversation transcript</p></div></header>"
        f"<main><dl>{rows}</dl>{''.join(articles) or '<p>No messages were recorded.</p>'}</main>"
        f"<footer>{scope}{credit}</footer></body></html>"
    )
