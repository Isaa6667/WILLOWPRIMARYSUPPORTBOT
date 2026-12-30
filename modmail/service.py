"""Ticket lifecycle: opening, relaying, transferring and closing."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import io
import logging
import re
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

import discord

from . import transcripts, views
from .config import Department, fill
from .database import Ticket

if TYPE_CHECKING:
    from .bot import ModmailBot

log = logging.getLogger(__name__)

DM_FILE_LIMIT = 10 * 1024 * 1024
CATEGORY_CHANNEL_LIMIT = 50


class TicketError(Exception):
    """A problem to explain to the person who triggered the action."""


@dataclass
class Attachment:
    name: str
    url: str
    data: bytes | None  # None when the file could not be downloaded


async def download(attachments: Sequence[discord.Attachment]) -> list[Attachment]:
    result = []
    for item in attachments:
        data = None
        if item.size <= 100 * 1024 * 1024:
            try:
                data = await item.read()
            except discord.HTTPException:
                log.warning("Could not download attachment %s", item.id)
        result.append(Attachment(item.filename, item.url, data))
    return result


def message_text(message: discord.Message) -> str:
    """The readable content of a message, including forwards and stickers."""
    parts = [message.content]
    parts += [f"[Forwarded message]\n{s.content}" for s in message.message_snapshots]
    parts += [f"[Sticker: {s.name}]" for s in message.stickers]
    return "\n".join(p for p in parts if p)


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


class TicketService:
    def __init__(self, bot: ModmailBot):
        self.bot = bot
        self.db = bot.db
        self._locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()

    def lock(self, user_id: int) -> asyncio.Lock:
        """Serialises work per customer so messages stay in order."""
        lock = self._locks.get(user_id)
        if lock is None:
            lock = self._locks[user_id] = asyncio.Lock()
        return lock

    # Presentation

    def embed(self, description: str = "", *, title: str | None = None) -> discord.Embed:
        brand = self.bot.brand
        embed = discord.Embed(title=title, description=description, color=brand.color)
        embed.set_footer(text=brand.company_name, icon_url=brand.logo_url or None)
        return embed

    def text(self, template: str, ticket: Ticket | None = None, **extra: object) -> str:
        now = datetime.now(timezone.utc)
        opening = self.bot.config.hours.next_open(now)
        values = {
            "company": self.bot.brand.company_name,
            "hours": self.bot.config.hours.summary(),
            "next_open": discord.utils.format_dt(opening, "F") if opening else "on our next working day",
        }
        if ticket:
            values |= {
                "customer": ticket.user_name, "ticket": ticket.reference,
                "department": self.bot.config.department(ticket.department).name,
            }
        return fill(template, **values, **extra)

    def header(self, ticket: Ticket, history: int) -> discord.Embed:
        if ticket.shared:  # The customer reads this one, so it holds no internal details
            embed = self.embed(self._welcome(ticket), title=ticket.subject or ticket.reference)
            embed.add_field(name="Reference", value=ticket.reference)
            embed.add_field(name="Department", value=self.bot.config.department(ticket.department).name)
            if self.bot.config.tickets.show_staff_names:
                embed.add_field(name="Assigned to", value=ticket.assignee_name or "Awaiting assignment")
            return embed
        embed = self.embed(title=f"{ticket.reference}  |  {ticket.user_name}")
        embed.description = ticket.subject or None
        embed.add_field(name="Customer", value=f"<@{ticket.user_id}>\n{ticket.user_id}")
        embed.add_field(name="Department", value=self.bot.config.department(ticket.department).name)
        embed.add_field(name="Priority", value=ticket.priority.title())
        embed.add_field(name="Assigned to", value=ticket.assignee_name or "Unassigned")
        embed.add_field(name="Opened", value=f"<t:{ticket.created_at}:f>")
        embed.add_field(name="Previous enquiries", value=str(history))
        if self.bot.config.tickets.reply_mode == "auto":
            guide = f"Messages here are sent to the customer. Start with {self.bot.config.tickets.internal_prefix} to keep one internal."
        else:
            guide = "Messages here are internal. Use the Reply button or /reply to answer the customer."
        embed.add_field(name="How to respond", value=guide, inline=False)
        return embed

    async def refresh_header(self, ticket_id: int) -> None:
        ticket = await self.db.get_ticket(ticket_id)
        channel = self.bot.get_channel(ticket.channel_id or 0)
        if not channel or not ticket.header_id:
            return
        history = len(await self.db.user_tickets(ticket.user_id, 100)) - 1
        try:
            await channel.get_partial_message(ticket.header_id).edit(embed=self.header(ticket, history))
        except discord.HTTPException:
            log.warning("Could not update the header of %s", ticket.reference)

    async def _send(
        self, target: discord.abc.Messageable, embed: discord.Embed,
        files: Sequence[Attachment] = (), limit: int = DM_FILE_LIMIT, **options,
    ) -> discord.Message:
        """Send with attachments, linking to any file that is too large to upload."""
        uploads, linked, total = [], [], 0
        for item in files:
            if item.data is not None and total + len(item.data) <= limit:
                total += len(item.data)
                uploads.append(item)
            else:
                linked.append(item)

        def with_links(items: Sequence[Attachment]) -> discord.Embed:
            copy = embed.copy()
            if items:
                links = "\n".join(f"[{discord.utils.escape_markdown(i.name)}]({i.url})" for i in items[:3])
                copy.add_field(name="Attachments", value=shorten(links, 1024), inline=False)
            return copy

        try:
            return await target.send(
                embed=with_links(linked),
                files=[discord.File(io.BytesIO(i.data), i.name) for i in uploads], **options,
            )
        except discord.HTTPException as error:
            if error.status != 413:
                raise
            return await target.send(embed=with_links(files), **options)

    async def log(self, embed: discord.Embed, file: discord.File | None = None) -> bool:
        channel = self.bot.get_channel(self.bot.settings.get("log_channel_id", 0))
        if channel is None:
            return False
        try:
            await channel.send(embed=embed, **({"file": file} if file else {}))
            return True
        except discord.HTTPException:
            log.exception("Could not write to the log channel")
            return False

    # Access

    def staff_roles(self, department: Department) -> list[discord.Role]:
        ids = {self.bot.settings.get("support_role_id"), *department.role_ids}
        return [role for i in ids if i and (role := self.bot.guild.get_role(i))]

    def is_staff(self, member: discord.abc.User, department: Department | None = None) -> bool:
        """Staff of one department, or of any department when none is given."""
        if not isinstance(member, discord.Member) or member.guild.id != self.bot.guild_id:
            return False
        if member.guild_permissions.administrator:
            return True
        ids = {self.bot.settings.get("support_role_id")}
        for item in [department] if department else self.bot.config.departments:
            ids.update(item.role_ids)
        return any(role.id in ids for role in member.roles)

    async def staff_ticket(self, interaction: discord.Interaction) -> Ticket:
        ticket = await self.db.open_ticket_for_channel(interaction.channel_id)
        if ticket is None:
            raise TicketError("This can only be used in an open ticket channel.")
        if not self.is_staff(interaction.user, self.bot.config.department(ticket.department)):
            raise TicketError("You do not have access to this department's tickets.")
        return ticket

    def _overwrites(self, department: Department, customer: discord.abc.Snowflake | None = None) -> dict:
        access = discord.PermissionOverwrite(
            view_channel=True, send_messages=True, read_message_history=True,
            attach_files=True, embed_links=True,
        )
        guild = self.bot.guild
        return {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: access,
            **{role: access for role in self.staff_roles(department)},
            **({customer: access} if customer else {}),
        }

    # Opening

    async def open_ticket(
        self, user: discord.abc.User, department: Department, subject: str = "", *,
        opened_by: discord.Member | None = None, messages: Sequence[discord.Message] = (), details: str = "",
    ) -> Ticket:
        async with self.lock(user.id):
            if not self.bot.is_configured:
                raise TicketError("This service is not available yet. Please try again later.")
            if await self.db.is_blocked(user.id):
                raise TicketError(
                    "This customer is blocked. Use /unblock first." if opened_by
                    else self.text(self.bot.config.messages.blocked)
                )
            if existing := await self.db.open_ticket_for_user(user.id):
                raise TicketError(
                    f"There is already an open enquiry, {existing.reference}. "
                    + (f"See <#{existing.channel_id}>." if opened_by or existing.shared else "Send a direct message to add to it.")
                )
            ticket = await self.db.create_ticket(
                user.id, user.name, department.key, subject, self.bot.config.mode
            )
            channel = None
            try:
                channel = await self._create_channel(ticket, department, user)
                await self.db.update_ticket(ticket.id, channel_id=channel.id)
                if not ticket.shared:
                    await self._acknowledge(ticket, user, opened_by)
                history = len(await self.db.user_tickets(user.id, 100)) - 1
                mentions = [r.mention for r in self.staff_roles(department)]
                if ticket.shared:
                    mentions.insert(0, f"<@{user.id}>")
                controls = views.SharedControls if ticket.shared else views.TicketControls
                header = await channel.send(
                    content=" ".join(mentions) or None,
                    embed=self.header(ticket, history), view=controls(self.bot),
                    allowed_mentions=discord.AllowedMentions(roles=True, users=True),
                )
                await self.db.update_ticket(ticket.id, header_id=header.id)
            except discord.HTTPException as error:
                await self.db.delete_ticket(ticket.id)
                if channel:
                    try:
                        await channel.delete(reason="Ticket could not be opened")
                    except discord.HTTPException:
                        log.warning("Could not remove channel %s", channel.id)
                if isinstance(error, discord.Forbidden) and error.code == 50007:
                    raise TicketError(
                        "The customer does not accept direct messages." if opened_by else
                        "We could not send you a direct message. Please allow direct messages "
                        "from this server in your privacy settings and try again."
                    ) from None
                log.exception("Could not open a ticket")
                raise TicketError("Your enquiry could not be opened. Please try again shortly.") from error
            ticket = await self.db.get_ticket(ticket.id)
            origin = f"Opened by {opened_by.display_name}" if opened_by else "Opened by the customer"
            await self.db.add_message(ticket.id, "system", self.bot.user.id, "System", f"{origin} in {department.name}.")
            if details:
                await self._post_customer(ticket, user, details, [])
            for message in messages:
                await self._relay_customer(ticket, message)
            return ticket

    def _category(self, department: Department) -> discord.CategoryChannel | None:
        """The department's own category, or the main one if it has none."""
        category = self.bot.get_channel(department.category_id) if department.category_id else None
        category = category or self.bot.get_channel(self.bot.settings["category_id"])
        if category and len(category.channels) >= CATEGORY_CHANNEL_LIMIT:
            return None  # Discord's limit; the channel stays private either way
        return category

    async def _create_channel(
        self, ticket: Ticket, department: Department, user: discord.abc.User
    ) -> discord.TextChannel:
        name = re.sub(r"[^a-z0-9-]+", "-", ticket.user_name.lower()).strip("-") or "customer"
        return await self.bot.guild.create_text_channel(
            f"{ticket.id:05d}-{name}", category=self._category(department), 
            overwrites=self._overwrites(department, user if ticket.shared else None),
            topic=f"{ticket.reference} | {department.name}"
            + ("" if ticket.shared else f" | Customer {ticket.user_id}"),
        )

    def _welcome(self, ticket: Ticket) -> str:
        text = self.text(self.bot.config.messages.acknowledged, ticket)
        opened = datetime.fromtimestamp(ticket.created_at, timezone.utc)
        if not self.bot.config.hours.is_open(opened):
            text += "\n\n" + self.text(self.bot.config.messages.out_of_hours, ticket)
        return text

    async def _acknowledge(self, ticket: Ticket, user: discord.abc.User, opened_by: discord.Member | None) -> None:
        config = self.bot.config
        if opened_by:
            description = self.text("The {department} team at {company} has opened a conversation with you. "
                                    "Your reference is {ticket}. Reply here to respond.", ticket)
        else:
            description = self._welcome(ticket)
        view = views.CustomerControls(self.bot) if config.tickets.customer_can_close else None
        await user.send(embed=self.embed(description, title=ticket.subject or "Enquiry received"), view=view)

    # Relaying

    async def relay_customer(self, message: discord.Message) -> bool:
        """Pass a direct message to the open ticket. Return False if there is none."""
        async with self.lock(message.author.id):
            ticket = await self.db.open_ticket_for_user(message.author.id)
            if ticket is None or ticket.shared:
                return False
            if self.bot.get_channel(ticket.channel_id or 0) is None:
                await self._close(ticket, "System", "The ticket channel was deleted.")
                return False
            await self._relay_customer(ticket, message)
            return True

    async def _relay_customer(self, ticket: Ticket, message: discord.Message) -> None:
        await self._post_customer(ticket, message.author, message_text(message), await download(message.attachments))

    async def _post_customer(
        self, ticket: Ticket, user: discord.abc.User, content: str, files: list[Attachment]
    ) -> None:
        channel = self.bot.get_channel(ticket.channel_id)
        embed = discord.Embed(description=content or None, color=0x5B6472, timestamp=discord.utils.utcnow())
        embed.set_author(name=user.name, icon_url=user.display_avatar.url)
        embed.set_footer(text="Customer")
        await self._send(channel, embed, files, self.bot.guild.filesize_limit)
        await self.db.add_message(ticket.id, "customer", user.id, user.name, content, [f.name for f in files])

    async def reply(
        self, ticket: Ticket, author: discord.Member, content: str,
        attachments: Sequence[discord.Attachment] = (), *, anonymous: bool = False, echo: bool = True,
    ) -> None:
        """Send a staff reply. Nothing is recorded unless the customer received it."""
        files = await download(attachments)
        if not content and not files:
            raise TicketError("There is nothing to send.")
        async with self.lock(ticket.user_id):
            ticket = await self.db.get_ticket(ticket.id)
            if ticket is None or ticket.status != "open":
                raise TicketError("This ticket has been closed.")
            department = self.bot.config.department(ticket.department).name
            named = self.bot.config.tickets.show_staff_names and not anonymous
            public_name = author.display_name if named else f"{department} Team"
            embed = self.embed(content)
            embed.timestamp = discord.utils.utcnow()
            if named:
                embed.set_author(name=public_name, icon_url=author.display_avatar.url)
                embed.set_footer(text=f"{self.bot.brand.company_name} | {department}")
            else:
                embed.set_author(name=public_name)
            channel = self.bot.get_channel(ticket.channel_id or 0)
            try:
                if ticket.shared:
                    if channel is None:
                        raise TicketError("The ticket channel no longer exists.")
                    await self._send(channel, embed, files, self.bot.guild.filesize_limit)
                else:
                    user = self.bot.get_user(ticket.user_id) or await self.bot.fetch_user(ticket.user_id)
                    await self._send(user, embed, files)
            except discord.Forbidden:
                if ticket.shared:
                    raise TicketError("Not delivered. The bot cannot post in this channel.") from None
                raise TicketError(
                    "Not delivered. The customer has blocked the bot, disabled direct messages or left the server."
                ) from None
            except discord.HTTPException as error:
                log.warning("Reply on %s failed: %s", ticket.reference, error)
                raise TicketError("Not delivered. Discord returned an error, please try again.") from error
            await self.db.add_message(
                ticket.id, "staff", author.id, author.display_name, content, [f.name for f in files], public_name
            )
            if echo and channel and not ticket.shared:
                copy = embed.copy()
                copy.set_author(name=author.display_name, icon_url=author.display_avatar.url)
                copy.set_footer(text="Sent to customer" if named else f"Sent to customer as {public_name}")
                try:
                    await self._send(channel, copy, files, self.bot.guild.filesize_limit)
                except discord.HTTPException:
                    log.exception("Reply delivered but not shown in %s", ticket.reference)

    async def note(self, ticket: Ticket, author: discord.Member, content: str) -> None:
        embed = discord.Embed(description=content, color=0xB7791F, timestamp=discord.utils.utcnow())
        embed.set_author(name=author.display_name, icon_url=author.display_avatar.url)
        embed.set_footer(text="Internal note, not visible to the customer")
        if ticket.shared:  # The customer can read the channel, so notes go to the log
            embed.title = f"{ticket.reference} note"
            await self.log(embed)
        else:
            await self.bot.get_channel(ticket.channel_id).send(embed=embed)
        await self.db.add_message(ticket.id, "note", author.id, author.display_name, content)

    async def event(self, ticket: Ticket, text: str, *, public: bool = False) -> None:
        """Record a change. Customers only see it in a shared channel if it is public."""
        await self.db.add_message(ticket.id, "system", self.bot.user.id, "System", text)
        if ticket.shared and not public:
            return
        if channel := self.bot.get_channel(ticket.channel_id or 0):
            await channel.send(embed=discord.Embed(description=text, color=0x5B6472))

    # Managing

    async def claim(self, ticket: Ticket, member: discord.Member) -> None:
        if ticket.assignee_id == member.id:
            raise TicketError("This ticket is already assigned to you.")
        await self.db.update_ticket(ticket.id, assignee_id=member.id, assignee_name=member.display_name)
        await self.event(ticket, f"Assigned to {member.display_name}.", public=self.bot.config.tickets.show_staff_names)
        await self.refresh_header(ticket.id)

    async def set_priority(self, ticket: Ticket, priority: str, member: discord.Member) -> None:
        await self.db.update_ticket(ticket.id, priority=priority)
        await self.event(ticket, f"Priority set to {priority} by {member.display_name}.")
        await self.refresh_header(ticket.id)

    async def transfer(self, ticket: Ticket, department: Department, member: discord.Member) -> None:
        if department.key == ticket.department:
            raise TicketError(f"This ticket is already with {department.name}.")
        channel = self.bot.get_channel(ticket.channel_id)
        customer = self.bot.guild.get_member(ticket.user_id) if ticket.shared else None
        await channel.edit(
            category=self._category(department), overwrites=self._overwrites(department, customer)
        )
        await self.db.update_ticket(
            ticket.id, department=department.key, assignee_id=None, assignee_name=None
        )
        await self.event(ticket, (
            f"Transferred to {department.name}." if ticket.shared
            else f"Transferred to {department.name} by {member.display_name}."
        ), public=True)
        if mentions := " ".join(r.mention for r in self.staff_roles(department)):
            await channel.send(mentions, allowed_mentions=discord.AllowedMentions(roles=True))
        await self.refresh_header(ticket.id)

    # Closing

    async def close(self, ticket: Ticket, closed_by: str, reason: str) -> None:
        async with self.lock(ticket.user_id):
            await self._close(ticket, closed_by, reason)

    async def _close(self, ticket: Ticket, closed_by: str, reason: str) -> None:
        if not await self.db.close_ticket(ticket.id, closed_by, reason):
            raise TicketError("This ticket is already closed.")
        ticket = await self.db.get_ticket(ticket.id)
        messages = await self.db.messages(ticket.id)
        department = self.bot.config.department(ticket.department).name
        options = self.bot.config.tickets

        def transcript(internal: bool) -> discord.File:
            page = transcripts.render(ticket, messages, self.bot.brand, department, internal=internal)
            return discord.File(io.BytesIO(page.encode()), f"{ticket.reference}.html")

        closed = self.embed(self.text(self.bot.config.messages.closed, ticket), title="Enquiry closed")
        try:
            user = self.bot.get_user(ticket.user_id) or await self.bot.fetch_user(ticket.user_id)
            extras = {"file": transcript(False)} if options.send_transcript_to_customer else {}
            await user.send(embed=closed, **extras)
            if options.ask_for_rating and ticket.first_response_at:
                await user.send(
                    embed=self.embed(self.text(self.bot.config.messages.rating, ticket)),
                    view=views.rating_view(ticket.id),
                )
        except discord.HTTPException:
            log.info("Customer could not be told that %s closed", ticket.reference)

        entry = self.embed(title=f"{ticket.reference} closed")
        entry.add_field(name="Customer", value=f"{ticket.user_name}\n{ticket.user_id}")
        entry.add_field(name="Department", value=department)
        entry.add_field(name="Assigned to", value=ticket.assignee_name or "Unassigned")
        entry.add_field(name="Closed by", value=closed_by)
        entry.add_field(name="Reason", value=shorten(reason or "Not specified", 1024), inline=False)
        archived = await self.log(entry, transcript(True))

        channel = self.bot.get_channel(ticket.channel_id or 0)
        if channel is None:
            return
        try:
            if archived:
                await channel.delete(reason=f"{ticket.reference} closed")
            else:
                await channel.send(embed=self.embed(
                    "This ticket is closed, but the transcript could not be saved to the log channel. "
                    "The channel has been kept so that nothing is lost."
                ))
        except discord.HTTPException:
            log.exception("Could not finish closing %s", ticket.reference)
