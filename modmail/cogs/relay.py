"""Message relay and scheduled checks."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import time

import discord
from discord.ext import commands, tasks

from .. import views
from ..service import TicketError, message_text, shorten

log = logging.getLogger(__name__)
PROMPT_COOLDOWN = 300


class Relay(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.service = bot.service
        self._prompted: dict[int, float] = {}

    async def cog_load(self) -> None:
        self.maintenance.start()

    async def cog_unload(self) -> None:
        self.maintenance.cancel()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        if message.guild is None:
            await self._from_customer(message)
        elif message.guild.id == self.bot.guild_id:
            await self._from_channel(message)

    async def _from_customer(self, message: discord.Message) -> None:
        user = message.author
        try:
            if await self.bot.db.is_blocked(user.id):
                await self._prompt(message, self.bot.config.messages.blocked)
            elif await self.service.relay_customer(message):
                self._prompted.pop(user.id, None)
            elif (ticket := await self.bot.db.open_ticket_for_user(user.id)) and ticket.shared:
                await self._prompt(message, f"Your enquiry is open in <#{ticket.channel_id}>. Please reply there.")
            elif not self.bot.is_configured:
                await self._prompt(message, "This service is not available yet. Please try again later.")
            elif self.bot.config.mode == "tickets":
                panel = self.bot.config.server.panel_channel_id
                await self._prompt(message, f"To contact {{company}}, please open a ticket in <#{panel}>.")
            else:
                await self._prompt(message, self.bot.config.messages.greeting, views.DirectView(self.bot))
        except TicketError as error:
            await message.reply(embed=self.service.embed(str(error)))
        except discord.HTTPException:
            log.exception("Could not process a member message")
            try:
                await message.reply(embed=self.service.embed(
                    "Your message could not be delivered to our team. Please send it again shortly."
                ))
            except discord.HTTPException:
                pass

    async def _prompt(self, message: discord.Message, text: str, view: discord.ui.View | None = None) -> None:
        """Answer once per cooldown, so several quick messages get one prompt."""
        now = time.monotonic()
        if now - self._prompted.get(message.author.id, -PROMPT_COOLDOWN) < PROMPT_COOLDOWN:
            return
        self._prompted[message.author.id] = now
        embed = self.service.embed(self.service.text(text), title=self.bot.brand.company_name)
        if self.bot.brand.logo_url:
            embed.set_thumbnail(url=self.bot.brand.logo_url)
        await message.reply(embed=embed, view=view)

    async def _from_channel(self, message: discord.Message) -> None:
        ticket = await self.bot.db.open_ticket_for_channel(message.channel.id)
        if ticket is None:
            return
        options, text = self.bot.config.tickets, message_text(message)
        names = [a.filename for a in message.attachments]
        if self.bot.is_command(message):
            return  # Handled as a command, and never sent to the member
        if ticket.shared:
            # Both sides already see the message here, so it only needs recording.
            department = self.bot.config.department(ticket.department)
            staff = message.author.id != ticket.user_id and self.service.is_staff(message.author, department)
            await self.bot.db.add_message(
                ticket.id, "staff" if staff else "customer", message.author.id, message.author.display_name, text, names,
                source_id=message.id,
            )
            return
        if not options.type_to_reply or text.startswith(options.internal_prefix):
            text = text.removeprefix(options.internal_prefix).strip()
            await self.bot.db.add_message(
                ticket.id, "note", message.author.id, message.author.display_name, text, names
            )
            return
        try:
            if not self.service.is_staff(message.author, self.bot.config.department(ticket.department)):
                raise TicketError("Not delivered. You do not have access to this department's tickets.")
            await self.service.reply(ticket, message.author, text, message.attachments, echo=False)
        except TicketError as error:
            await message.reply(embed=discord.Embed(description=str(error), color=0x9B2C2C))

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if after.guild or after.author.bot or before.content == after.content:
            return
        ticket = await self.bot.db.open_ticket_for_user(after.author.id)
        if ticket and not ticket.shared:
            await self.service.event(
                ticket, "The member edited a message.\n\n"
                f"Before: {shorten(before.content, 1900)}\n\nAfter: {shorten(after.content, 1900)}"
            )

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        if payload.guild_id not in (None, self.bot.guild_id):
            return
        if not await self.service.message_deleted(payload.message_id) and payload.guild_id is None:
            await asyncio.sleep(3)  # It may have been deleted while still being passed to staff
            await self.service.message_deleted(payload.message_id)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        if member.guild.id == self.bot.guild_id:
            if ticket := await self.bot.db.open_ticket_for_user(member.id):
                await self.service.event(ticket, "The member has left the server. Replies may not be delivered.")

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        if ticket := await self.bot.db.open_ticket_for_channel(channel.id):
            await self._close(ticket, "The ticket channel was deleted.")

    async def _close(self, ticket, reason: str) -> None:
        try:
            await self.service.close(ticket, "System", reason)
        except TicketError:
            pass  # Closed by someone else in the meantime

    @tasks.loop(minutes=1)
    async def maintenance(self) -> None:
        if not self.bot.is_configured or self.bot.guild is None or self.bot.guild.unavailable:
            return
        for ticket in await self.bot.db.open_tickets():
            try:
                await self._check(ticket)
            except Exception:
                log.exception("Scheduled check failed for %s", ticket.log_name)

    @maintenance.before_loop
    async def before_maintenance(self) -> None:
        await self.bot.wait_until_ready()

    async def _check(self, ticket) -> None:
        now, options = int(time.time()), self.bot.config.tickets
        channel = self.bot.get_channel(ticket.channel_id or 0)
        if channel is None:
            if now - ticket.created_at > 120:  # Allow time for a new ticket to finish opening
                await self._close(ticket, "The ticket channel was deleted.")
            return

        target = options.first_response_target_minutes
        if target and not ticket.first_response_at and not ticket.target_alerted:
            current = datetime.fromtimestamp(now, timezone.utc)
            waited = self.bot.config.hours.elapsed(
                datetime.fromtimestamp(ticket.created_at, timezone.utc), current
            )
            if waited.total_seconds() >= target * 60 and self.bot.config.hours.is_open(current):
                await self.bot.db.update_ticket(ticket.id, target_alerted=1)
                # Customers can read a shared channel, so those alerts go to the log.
                target_channel = channel
                if ticket.shared:
                    target_channel = self.bot.get_channel(self.bot.settings["log_channel_id"])
                    if target_channel is None:
                        return
                await target_channel.send(
                    self.service.ping_text(self.bot.config.department(ticket.department)) or None,
                    embed=self.service.embed(f"The enquiry in <#{channel.id}> has passed the {target} minute first response target."),
                    allowed_mentions=discord.AllowedMentions(roles=True),
                )

        # Only the member's silence counts; tickets awaiting staff stay open.
        if not options.inactivity_warning_hours or not ticket.last_staff_at:
            return
        if ticket.last_customer_at > ticket.last_staff_at:
            return
        if ticket.warned_at:
            hours = options.inactivity_close_hours
            if hours and now - ticket.warned_at >= hours * 3600:
                await self._close(ticket, "Closed automatically after no response from the member.")
        elif now - ticket.last_staff_at >= options.inactivity_warning_hours * 3600:
            await self.bot.db.update_ticket(ticket.id, warned_at=now)
            try:
                reminder = self.service.embed(
                    self.service.text(self.bot.config.messages.inactivity_warning, ticket)
                )
                if ticket.shared:
                    await channel.send(
                        f"<@{ticket.user_id}>", embed=reminder, allowed_mentions=discord.AllowedMentions(users=True)
                    )
                else:
                    user = self.bot.get_user(ticket.user_id) or await self.bot.fetch_user(ticket.user_id)
                    await user.send(embed=reminder)
                await self.service.event(ticket, "An inactivity reminder was sent to the member.")
            except discord.Forbidden:
                await self.service.event(ticket, "An inactivity reminder could not be delivered.")


async def setup(bot) -> None:
    await bot.add_cog(Relay(bot))
