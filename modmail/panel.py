"""Builds the public support message with its live status."""

from __future__ import annotations

import io
import struct
from typing import TYPE_CHECKING
import zlib

import discord

from .config import ROOT

if TYPE_CHECKING:
    from .bot import ModmailBot

SERVICE = {
    "operational": ("Operational", "No issues reported"),
    "degraded": ("Limited Service", "Some features may not work as expected"),
    "maintenance": ("Maintenance", "Planned work is in progress"),
    "outage": ("Unavailable", "We are working to restore the service"),
}
DELAYS = {
    "none": ("None", "Support is not busy"),
    "minor": ("Minor", "Replies may take slightly longer than usual"),
    "major": ("Major", "Replies will take longer than usual"),
}


def divider(color: int, width: int = 1200, height: int = 12) -> bytes:
    """A plain coloured bar as a PNG."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    row = b"\0" + color.to_bytes(3, "big") * width
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(row * height)) + chunk(b"IEND", b"")
    )


def build(bot: ModmailBot) -> tuple[list[discord.Embed], list[discord.File]]:
    panel, hours, service = bot.config.panel, bot.config.hours, bot.service
    status = bot.settings.get("status") or {}

    def section(title: str, text: str) -> discord.Embed:
        return discord.Embed(
            title=service.text(title), description=service.text(text, bot=bot.user.mention), color=bot.brand.color
        )

    description = panel.tickets_description if bot.config.mode == "tickets" else panel.modmail_description
    intro = section(panel.title, description)
    if bot.brand.logo_url:
        intro.set_thumbnail(url=bot.brand.logo_url)

    state, state_note = SERVICE[status.get("service", "operational")]
    delay, delay_note = DELAYS[status.get("delays", "none")]
    current = section(panel.status_title, "")
    current.description = (
        f"**Bot Status**\n`{state}`\n{status.get('service_note') or state_note}\n\n"
        f"**Support Delays**\n`{delay}`\n{status.get('delays_note') or delay_note}"
    )
    if hours.enabled:
        current.description += f"\n\n**Business Hours**\n{hours.summary()}"
    if updated := status.get("updated"):
        current.description += f"\n\nLast updated <t:{updated}:R>"

    embeds = [intro, current, *(section(s.title, s.text) for s in panel.sections)]
    files = []

    def attach(name: str, data: bytes) -> str:
        files.append(discord.File(io.BytesIO(data), name))
        return f"attachment://{name}"

    if panel.divider:
        line = attach("divider.png", divider(bot.brand.color))
        for embed in embeds[1:]:
            embed.set_image(url=line)
    if panel.banner:
        path = ROOT / panel.banner
        intro.set_image(url=attach(f"banner{path.suffix.lower()}", path.read_bytes()))
    if panel.footer_banner:
        path = ROOT / panel.footer_banner
        embeds[-1].set_image(url=attach(f"footer{path.suffix.lower()}", path.read_bytes()))
    return embeds, files
