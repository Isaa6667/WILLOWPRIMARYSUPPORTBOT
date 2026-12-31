"""Ticket lifecycle: opening, relaying, transferring and closing."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import io
import logging
import re
import time
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

import discord
from discord.ext import commands

from . import transcripts, views
from .config import Department, fill
from .database import Ticket

if TYPE_CHECKING:
    from .bot import ModmailBot

log = logging.getLogger(__name__)

DM_FILE_LIMIT = 10 * 1024 * 1024
CATEGORY_CHANNEL_LIMIT = 50
# Matches the topics written by _create_channel, including those from earlier versions
TICKET_TOPIC = re.compile(r"(?:^|\| )([^|]+?) \| (?:Member|Customer) (\d+)$")


class TicketError(commands.CommandError):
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
                "member": ticket.user_name, "customer": ticket.user_name,
                "department": self.bot.config.department(ticket.department).name,
            }
        return fill(template, **values, **extra)

    def header(self, ticket: Ticket, history: int) -> discord.Embed:
        if ticket.shared:  # The member reads this one, so it holds no internal details
            embed = self.embed(self._welcome(ticket), title=ticket.subject or "Enquiry received")
            embed.add_field(name="Department", value=self.bot.config.department(ticket.department).name)
            if self.bot.config.tickets.show_staff_names:
                embed.add_field(name="Assigned to", value=ticket.assignee_name or "Awaiting assignment")
            return embed
        embed = self.embed(title=ticket.user_name)
        embed.description = ticket.subject or None
        embed.add_field(name="Member", value=f"<@{ticket.user_id}>\n{ticket.user_id}")
        embed.add_field(name="Department", value=self.bot.config.department(ticket.department).name)
        embed.add_field(name="Priority", value=ticket.priority.title())
        embed.add_field(name="Assigned to", value=ticket.assignee_name or "Unassigned")
        embed.add_field(name="Opened", value=f"<t:{ticket.created_at}:f>")
        embed.add_field(name="Previous enquiries", value=str(history))
        options = self.bot.config.tickets
        if options.type_to_reply:
            guide = (
                "Type in this channel to reply. Your messages are sent to the member.\n"
                f"Start a message with {options.internal_prefix} or use Internal note to keep it between staff."
            )
        else:
            guide = (
                f"Use {options.command_prefix}reply or /reply to answer the member.\n"
                "Other messages in this channel stay between staff."
            )
        embed.add_field(name="How to respond", value=guide, inline=False)
        return embed

    async def refresh_header(self, ticket_id: int) -> None:
        ticket = await self.db.get_ticket(ticket_id)
        channel = self.bot.get_channel(ticket.channel_id or 0)
        if not channel or not ticket.header_id:
            return
        history = len(await self.db.user_tickets(ticket.user_id, 100)) - 1
        try:
            controls = views.SharedControls if ticket.shared else views.TicketControls
            await channel.get_partial_message(ticket.header_id).edit(
                embed=self.header(ticket, history), view=controls(self.bot)
            )
        except discord.HTTPException:
            log.warning("Could not update the header of %s", ticket.log_name)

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

    async def log(self, embed: discord.Embed, files: Sequence[discord.File] = ()) -> bool:
        channel = self.bot.get_channel(self.bot.settings.get("log_channel_id", 0))
        if channel is None:
            return False
        try:
            await channel.send(embed=embed, files=list(files))
            return True
        except discord.HTTPException:
            log.exception("Could not write to the log channel")
            return False

    # Access

    def staff_roles(self, department: Department) -> list[discord.Role]:
        ids = {self.bot.settings.get("support_role_id"), *department.role_ids}
        return [role for i in ids if i and (role := self.bot.guild.get_role(i))]

    def ping_text(self, department: Department) -> str:
        """Mentions for the roles that are notified about this department's tickets."""
        chosen = department.ping_role_ids
        return " ".join(r.mention for r in self.staff_roles(department) if not chosen or r.id in chosen)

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

    async def staff_ticket(self, channel_id: int, user: discord.abc.User) -> Ticket:
        ticket = await self.db.open_ticket_for_channel(channel_id)
        if ticket is None:
            raise TicketError("This can only be used in an open ticket channel.")
        if not self.is_staff(user, self.bot.config.department(ticket.department)):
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
                    "This member is blocked. Use /unblock first." if opened_by
                    else self.text(self.bot.config.messages.blocked)
                )
            if existing := await self.db.open_ticket_for_user(user.id):
                raise TicketError(
                    "There is already an open enquiry. "
                    + (f"See <#{existing.channel_id}>." if opened_by or existing.shared else "Send a direct message to add to it.")
                )
            wait = self.bot.config.tickets.reopen_wait_minutes * 60
            if wait and not opened_by and (previous := await self.db.user_tickets(user.id, 1)):
                allowed_at = previous[0].created_at + wait
                if time.time() < allowed_at:
                    raise TicketError(f"You opened an enquiry recently. You can open another one <t:{allowed_at}:R>.")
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
                mentions = self.ping_text(department)
                if ticket.shared:
                    mentions = f"<@{user.id}> {mentions}".strip()
                controls = views.SharedControls if ticket.shared else views.TicketControls
                header = await channel.send(
                    content=mentions or None,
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
                        "The member does not accept direct messages." if opened_by else
                        "We could not send you a direct message. Please allow direct messages "
                        "from this server in your privacy settings and try again."
                    ) from None
                log.exception("Could not open a ticket")
                raise TicketError("Your enquiry could not be opened. Please try again shortly.") from error
            ticket = await self.db.get_ticket(ticket.id)
            origin = f"Opened by {opened_by.display_name}" if opened_by else "Opened by the member"
            await self.db.add_message(ticket.id, "system", self.bot.user.id, "System", f"{origin} in {department.name}.")
            if details:
                await self._post_customer(ticket, user, details, [])
            for message in messages:
                await self._relay_customer(ticket, message)
            return ticket

    def _category(self, department: Department) -> discord.CategoryChannel | None:
        """The department's own category, or the main one if it has none."""
        category = self.bot.get_channel(department.category_id) if department.category_id else None
        category = category or self.bot.get_channel(self.bot.settings.get("category_id", 0))
        if category and len(category.channels) >= CATEGORY_CHANNEL_LIMIT:
            return None  # Discord's limit; the channel stays private either way
        return category

    async def _create_channel(
        self, ticket: Ticket, department: Department, user: discord.abc.User
    ) -> discord.TextChannel:
        name = re.sub(r"[^a-z0-9-]+", "-", ticket.user_name.lower()).strip("-") or "member"
        return await self.bot.guild.create_text_channel(
            name, category=self._category(department), 
            overwrites=self._overwrites(department, user if ticket.shared else None),
            topic=department.name
            + ("" if ticket.shared else f" | Member {ticket.user_id}"),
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
                                    "Reply here to respond.", ticket)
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
                # While starting up or during an outage, every channel looks missing.
                if not self.bot.is_configured or self.bot.guild is None or self.bot.guild.unavailable:
                    raise TicketError("Our support service is temporarily unavailable. Please send your message again shortly.")
                await self._close(ticket, "System", "The ticket channel was deleted.")
                return False
            await self._relay_customer(ticket, message)
            return True

    async def _relay_customer(self, ticket: Ticket, message: discord.Message) -> None:
        if await self.db.is_recorded(message.id):
            return  # Already passed on while catching up after a restart
        await self._post_customer(
            ticket, message.author, message_text(message), await download(message.attachments), message.id
        )

    async def _post_customer(
        self, ticket: Ticket, user: discord.abc.User, content: str, files: list[Attachment],
        source_id: int | None = None,
    ) -> None:
        channel = self.bot.get_channel(ticket.channel_id)
        embed = discord.Embed(description=content or None, color=0x5B6472, timestamp=discord.utils.utcnow())
        embed.set_author(name=user.name, icon_url=user.display_avatar.url)
        embed.set_footer(text="Member")
        copy = await self._send(channel, embed, files, self.bot.guild.filesize_limit)
        await self.db.add_message(
            ticket.id, "customer", user.id, user.name, content, [f.name for f in files],
            source_id=source_id, copy_id=copy.id,
        )

    async def message_deleted(self, message_id: int) -> bool:
        """Mark a deleted message for staff. Return False if it is not from an open ticket."""
        found = await self.db.mark_deleted(message_id)
        if found is None:
            return False
        ticket, copy_id = found
        channel = self.bot.get_channel(ticket.channel_id or 0)
        if copy_id and channel:
            try:
                copy = await channel.fetch_message(copy_id)
                embed = copy.embeds[0]
                embed.title = "Original message deleted"
                embed.color = 0x9B2C2C
                await copy.edit(embed=embed)
            except (discord.HTTPException, IndexError):
                log.warning("Could not mark a deleted message in %s", ticket.log_name)
        return True

    async def reply(
        self, ticket: Ticket, author: discord.Member, content: str,
        attachments: Sequence[discord.Attachment] = (), *, echo: bool = True,
    ) -> None:
        """Send a staff reply. Nothing is recorded unless the member received it."""
        files = await download(attachments)
        if not content and not files:
            raise TicketError("There is nothing to send.")
        async with self.lock(ticket.user_id):
            ticket = await self.db.get_ticket(ticket.id)
            if ticket is None or ticket.status != "open":
                raise TicketError("This ticket has been closed.")
            department = self.bot.config.department(ticket.department).name
            named = self.bot.config.tickets.show_staff_names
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
                    "Not delivered. The member has blocked the bot, disabled direct messages or left the server."
                ) from None
            except discord.HTTPException as error:
                log.warning("Reply on %s failed: %s", ticket.log_name, error)
                raise TicketError("Not delivered. Discord returned an error, please try again.") from error
            await self.db.add_message(
                ticket.id, "staff", author.id, author.display_name, content, [f.name for f in files], public_name
            )
            if echo and channel and not ticket.shared:
                copy = embed.copy()
                copy.set_author(name=author.display_name, icon_url=author.display_avatar.url)
                copy.set_footer(text="Sent to member" if named else f"Sent to member as {public_name}")
                try:
                    await self._send(channel, copy, files, self.bot.guild.filesize_limit)
                except discord.HTTPException:
                    log.exception("Reply delivered but not shown in %s", ticket.log_name)

    async def note(self, ticket: Ticket, author: discord.Member, content: str) -> None:
        embed = discord.Embed(description=content, color=0xB7791F, timestamp=discord.utils.utcnow())
        embed.set_author(name=author.display_name, icon_url=author.display_avatar.url)
        embed.set_footer(text="Internal note, not visible to the member")
        if ticket.shared:  # The member can read the channel, so notes go to the log
            embed.title = f"Note on {ticket.user_name}'s ticket"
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

    # Restarting

    async def resume(self) -> None:
        """Pick up open tickets after a restart or an update. Safe to repeat."""
        await self._recover_tickets()
        for ticket in await self.db.open_tickets():
            try:
                await self.refresh_header(ticket.id)
                if not ticket.shared:
                    await self._catch_up(ticket)
            except Exception:
                log.exception("Could not resume %s", ticket.log_name)

    async def _catch_up(self, ticket: Ticket) -> None:
        """Pass on direct messages that arrived while the bot was offline."""
        user = self.bot.get_user(ticket.user_id) or await self.bot.fetch_user(ticket.user_id)
        async with self.lock(user.id):
            ticket = await self.db.get_ticket(ticket.id)
            if ticket.status != "open" or self.bot.get_channel(ticket.channel_id or 0) is None:
                return
            if last := await self.db.last_source_id(ticket.id):
                after = discord.Object(last)
            else:
                after = datetime.fromtimestamp(ticket.last_customer_at + 1, timezone.utc)
            missed = [
                m async for m in user.history(after=after, limit=200, oldest_first=True)
                if m.author.id == user.id and m.type in (discord.MessageType.default, discord.MessageType.reply)
            ]
            for message in missed:
                await self._relay_customer(ticket, message)

    async def _recover_tickets(self) -> None:
        """Rebuild tickets whose channels exist but whose records were lost with the database."""
        guild = self.bot.guild
        for channel in guild.text_channels:
            if channel.permissions_for(guild.default_role).view_channel or await self.db.is_known_channel(channel.id):
                continue
            topic = channel.topic or ""
            if match := TICKET_TOPIC.search(topic):
                mode, name, user_id = "modmail", match[1], int(match[2])
            else:
                members = [m for m in channel.overwrites if isinstance(m, discord.Member) and not m.bot]
                if len(members) != 1 or topic not in [d.name for d in self.bot.config.departments]:
                    continue
                mode, name, user_id = "tickets", topic, members[0].id
            try:
                await self._recover(channel, mode, name, user_id)
            except Exception:
                log.exception("Could not recover the ticket in #%s", channel.name)

    async def _recover(self, channel: discord.TextChannel, mode: str, name: str, user_id: int) -> None:
        user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
        async with self.lock(user_id):
            if await self.db.open_ticket_for_user(user_id) or await self.db.is_known_channel(channel.id):
                return
            # An unknown department keeps its name, and only administrators can manage it.
            key = next((d.key for d in self.bot.config.departments if d.name == name), name)
            opened = int(channel.created_at.timestamp())
            ticket = await self.db.create_ticket(user_id, user.name, key, "", mode)
            await self.db.update_ticket(
                ticket.id, channel_id=channel.id, created_at=opened, last_customer_at=opened, target_alerted=1
            )
            header_id = None
            async for message in channel.history(limit=1000, oldest_first=True):
                if header_id is None and message.author.id == self.bot.user.id and message.components:
                    header_id = message.id
                    continue
                if entry := self._read_entry(message, mode, user_id, key):
                    kind, author, content, public_name = entry
                    await self.db.add_message(
                        ticket.id, kind, message.author.id, author, content, [a.filename for a in message.attachments],
                        public_name, created_at=int(message.created_at.timestamp()),
                        source_id=message.id if mode == "tickets" else None,
                    )
            await self.db.update_ticket(ticket.id, header_id=header_id)
            log.warning("Recovered the ticket in #%s, because the database had no record of it.", channel.name)

    def _read_entry(
        self, message: discord.Message, mode: str, user_id: int, department: str
    ) -> tuple[str, str, str, str | None] | None:
        """Work out what a message in a ticket channel was: kind, author, text and public name."""
        if message.author.id == self.bot.user.id:
            if not message.embeds:
                return None
            embed = message.embeds[0]
            author, text, footer = embed.author.name or "Unknown", embed.description or "", embed.footer.text or ""
            if footer in ("Member", "Customer"):
                # The member withdrew a deleted message, so it must stay out of the shared transcript.
                return ("note" if embed.title else "customer"), author, text, None
            if footer.startswith("Sent to "):
                return "staff", author, text, footer.partition(" as ")[2] or None
            if footer.startswith("Internal note"):
                return "note", author, text, None
            if mode == "tickets" and embed.author.name:
                return "staff", author, text, None
            return None
        if message.author.bot or self.bot.is_command(message):
            return None
        text, name = message_text(message), message.author.display_name
        if not text and not message.attachments:
            return None
        if mode == "modmail":
            return "note", name, text, None
        staff = message.author.id != user_id and self.is_staff(message.author, self.bot.config.department(department))
        return ("staff" if staff else "customer"), name, text, None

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
        if mentions := self.ping_text(department):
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

        def document(name: str, text: str) -> discord.File:
            return discord.File(io.BytesIO(text.encode()), f"{name}-{ticket.user_name}.txt")

        details = ticket, messages, self.bot.brand, department
        transcript, notes = transcripts.render(*details), transcripts.render_notes(*details)

        closed = self.embed(self.text(self.bot.config.messages.closed, ticket), title="Enquiry closed")
        try:
            user = self.bot.get_user(ticket.user_id) or await self.bot.fetch_user(ticket.user_id)
            extras = {"file": document("transcript", transcript)} if options.send_transcript_to_customer else {}
            await user.send(embed=closed, **extras)
            if options.ask_for_rating and ticket.first_response_at:
                await user.send(
                    embed=self.embed(self.text(self.bot.config.messages.rating, ticket)),
                    view=views.rating_view(ticket.id),
                )
        except discord.HTTPException:
            log.info("Member could not be told that %s closed", ticket.log_name)

        entry = self.embed(title="Enquiry closed")
        entry.add_field(name="Member", value=f"{ticket.user_name}\n{ticket.user_id}")
        entry.add_field(name="Department", value=department)
        entry.add_field(name="Assigned to", value=ticket.assignee_name or "Unassigned")
        entry.add_field(name="Closed by", value=closed_by)
        entry.add_field(name="Reason", value=shorten(reason or "Not specified", 1024), inline=False)
        files = [document("transcript", transcript)]
        if notes:
            files.append(document("staff-notes", notes))
        archived = await self.log(entry, files)

        channel = self.bot.get_channel(ticket.channel_id or 0)
        if channel is None:
            return
        try:
            if archived:
                await channel.delete(reason="Ticket closed")
            else:
                await channel.send(embed=self.embed(
                    "This ticket is closed, but the transcript could not be saved to the log channel. "
                    "The channel has been kept so that nothing is lost."
                ))
        except discord.HTTPException:
            log.exception("Could not finish closing %s", ticket.log_name)
