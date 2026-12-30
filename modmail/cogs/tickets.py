"""Staff commands. Each works as a slash command and as a typed chat command."""

from __future__ import annotations

import time
from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands

from .. import views
from ..config import ConfigError
from ..service import TicketError, shorten

Text = commands.Range[str, 1, 4000]
# These reveal details that the member must not see in a channel they can read.
SLASH_ONLY_IN_SHARED = {"note", "history", "priority"}


class Tickets(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.service = bot.service

    async def cog_check(self, ctx: commands.Context) -> bool:
        if not self.service.is_staff(ctx.author):
            raise TicketError("This command is for support staff.")
        if ctx.interaction is None:
            name = ctx.command.qualified_name
            ticket = await self.bot.db.open_ticket_for_channel(ctx.channel.id)
            if ticket and ticket.shared and name in SLASH_ONLY_IN_SHARED:
                raise TicketError(f"Use /{name} in this channel, because the member can read it.")
            if name == "history" and not ticket and ctx.channel.id != self.bot.settings.get("log_channel_id"):
                raise TicketError("Use /history here. The typed version only works in ticket channels and the log channel.")
        return True

    async def _start(self, ctx: commands.Context):
        """Find the ticket for this channel, then acknowledge a slash command."""
        ticket = await self.service.staff_ticket(ctx.channel.id, ctx.author)
        await ctx.defer(ephemeral=True)
        return ticket

    async def _done(self, ctx: commands.Context, text: str | None = None) -> None:
        """Finish a command. Without text, the result is already visible in the channel."""
        if text:
            await ctx.send(text, ephemeral=True)
        elif ctx.interaction:
            await ctx.interaction.delete_original_response()

    async def _replies(self) -> dict[str, str]:
        return self.bot.config.saved_replies | await self.bot.db.saved_replies()

    async def department_choices(self, _, current: str) -> list[app_commands.Choice[str]]:
        return [
            app_commands.Choice(name=d.name, value=d.key)
            for d in self.bot.config.departments if current.lower() in d.name.lower()
        ][:25]

    async def reply_choices(self, _, current: str) -> list[app_commands.Choice[str]]:
        return [
            app_commands.Choice(name=n, value=n)
            for n in sorted(await self._replies()) if current.lower() in n
        ][:25]

    def _department(self, key: str):
        for department in self.bot.config.departments:
            if key.lower() in (department.key.lower(), department.name.lower()):
                return department
        options = ", ".join(d.key for d in self.bot.config.departments)
        raise TicketError(f"Unknown department. Choose from: {options}")

    @commands.hybrid_command(description="Add an internal note that the member cannot see")
    async def note(self, ctx: commands.Context, *, message: Text) -> None:
        ticket = await self._start(ctx)
        await self.service.note(ticket, ctx.author, message)
        await self._done(ctx, (
            "Note saved to the staff transcript and log channel. The member cannot see it." if ticket.shared else None
        ))

    @commands.hybrid_command(description="Assign this ticket to yourself or a colleague")
    async def assign(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        ticket = await self._start(ctx)
        member = member or ctx.author
        if not self.service.is_staff(member, self.bot.config.department(ticket.department)):
            raise TicketError(f"{member.display_name} does not have access to this department.")
        await self.service.claim(ticket, member)
        await self._done(ctx)

    @commands.hybrid_command(description="Move this ticket to another department")
    @app_commands.autocomplete(department=department_choices)
    async def transfer(self, ctx: commands.Context, *, department: str) -> None:
        target = self._department(department)
        await self.service.transfer(await self._start(ctx), target, ctx.author)
        await self._done(ctx)

    @commands.hybrid_command(description="Set the priority of this ticket")
    async def priority(self, ctx: commands.Context, level: Literal["low", "normal", "high", "urgent"]) -> None:
        ticket = await self._start(ctx)
        await self.service.set_priority(ticket, level, ctx.author)
        await self._done(ctx, f"Priority set to {level}." if ticket.shared else None)

    @commands.hybrid_command(description="Close this ticket and archive the transcript")
    async def close(self, ctx: commands.Context, *, reason: commands.Range[str, 1, 500] | None = None) -> None:
        ticket = await self.service.staff_ticket(ctx.channel.id, ctx.author)
        if ctx.interaction and not reason:
            await ctx.interaction.response.send_modal(views.CloseModal(self.bot))
            return
        await ctx.defer(ephemeral=True)
        await self.service.close(ticket, ctx.author.display_name, shorten(reason or "", 500))

    @commands.hybrid_command(description="Start a conversation with a member")
    @app_commands.autocomplete(department=department_choices)
    async def contact(
        self, ctx: commands.Context, member: discord.Member, department: str, *, subject: commands.Range[str, 1, 100]
    ) -> None:
        if member.bot:
            raise TicketError("Bots cannot be contacted.")
        target = self._department(department)
        if not self.service.is_staff(ctx.author, target):
            raise TicketError("You do not have access to this department's tickets.")
        await ctx.defer(ephemeral=True)
        ticket = await self.service.open_ticket(member, target, subject, opened_by=ctx.author)
        await self._done(ctx, f"Opened <#{ticket.channel_id}>.")

    @commands.hybrid_command(description="Show a member's previous enquiries")
    async def history(self, ctx: commands.Context, member: discord.User) -> None:
        # A typed command is answered in the channel, so show only what its readers may see.
        current = None if ctx.interaction else await self.bot.db.open_ticket_for_channel(ctx.channel.id)
        lines = []
        for ticket in await self.bot.db.user_tickets(member.id):
            department = self.bot.config.department(ticket.department)
            if not self.service.is_staff(ctx.author, department):
                continue
            if current and ticket.department != current.department:
                continue
            rating = f", rated {ticket.rating}/5" if ticket.rating else ""
            lines.append(
                f"**{department.name}** {ticket.status}, <t:{ticket.created_at}:d>{rating}\n"
                f"{ticket.subject or 'No subject'}"
            )
        await ctx.send(embed=self.service.embed(
            "\n\n".join(lines) or "No previous enquiries.", title=f"Enquiries from {member.name}"
        ), ephemeral=True)

    @commands.hybrid_command(description="Update the public support status")
    @app_commands.describe(
        service="Whether support is working", delays="How busy support is",
        service_note="Replaces the standard line under the bot status",
        delays_note="Replaces the standard line under support delays",
    )
    async def status(
        self, ctx: commands.Context,
        service: Literal["operational", "degraded", "maintenance", "outage"],
        delays: Literal["none", "minor", "major"],
        service_note: commands.Range[str, 1, 200] | None = None,
        delays_note: commands.Range[str, 1, 200] | None = None,
    ) -> None:
        await ctx.defer(ephemeral=True)
        try:
            shown = await self.bot.set_status({
                "service": service, "delays": delays, "service_note": shorten(service_note or "", 200),
                "delays_note": shorten(delays_note or "", 200), "updated": int(time.time()),
            })
        except (ConfigError, discord.HTTPException) as error:
            raise TicketError("The status was saved, but the support message could not be updated.") from error
        await self._done(ctx, (
            "The support status has been updated." if shown
            else "The status was saved, but no support message has been set up to show it."
        ))

    @commands.hybrid_command(description="Stop a member from opening tickets")
    async def block(
        self, ctx: commands.Context, member: discord.User, *, reason: commands.Range[str, 1, 500]
    ) -> None:
        if self.service.is_staff(self.bot.guild.get_member(member.id) or member):
            raise TicketError("Staff cannot be blocked.")
        await self.bot.db.block(member.id, reason, ctx.author.display_name)
        await self._done(ctx, f"{member.name} has been blocked.")
        await self.service.log(self.service.embed(
            f"{member.name} ({member.id}) was blocked by {ctx.author.display_name}.\nReason: {reason}",
            title="Member blocked",
        ))

    @commands.hybrid_command(description="Allow a blocked member to open tickets again")
    async def unblock(self, ctx: commands.Context, member: discord.User) -> None:
        if not await self.bot.db.unblock(member.id):
            raise TicketError(f"{member.name} is not blocked.")
        await self._done(ctx, f"{member.name} has been unblocked.")
        await self.service.log(self.service.embed(
            f"{member.name} ({member.id}) was unblocked by {ctx.author.display_name}.", title="Member unblocked",
        ))

    @commands.hybrid_group(description="Saved replies", invoke_without_command=True)
    async def saved(self, ctx: commands.Context) -> None:
        await self._show_replies(ctx)

    async def _show_replies(self, ctx: commands.Context) -> None:
        lines = [f"**{n}**\n{shorten(t, 150)}" for n, t in sorted((await self._replies()).items())]
        await ctx.send(embed=self.service.embed(
            shorten("\n\n".join(lines), 4000) or "No saved replies.", title="Saved replies"
        ), ephemeral=True)

    @saved.command(name="send", description="Send a saved reply to the member")
    @app_commands.autocomplete(name=reply_choices)
    async def saved_send(self, ctx: commands.Context, *, name: str) -> None:
        text = (await self._replies()).get(name.lower())
        if text is None:
            raise TicketError("There is no saved reply with that name.")
        ticket = await self._start(ctx)
        named = self.bot.config.tickets.show_staff_names
        staff = ctx.author.display_name if named else "the support team"
        await self.service.reply(ticket, ctx.author, shorten(self.service.text(text, ticket, staff=staff), 4000))
        await self._done(ctx)

    @saved.command(name="list", description="Show all saved replies")
    async def saved_list(self, ctx: commands.Context) -> None:
        await self._show_replies(ctx)

    @saved.command(name="add", description="Create or replace a saved reply")
    @app_commands.describe(text="May include {company} {member} {department} {staff}")
    async def saved_add(self, ctx: commands.Context, name: commands.Range[str, 1, 50], *, text: Text) -> None:
        await self.bot.db.save_reply(name.lower(), text)
        await self._done(ctx, f"Saved reply '{name.lower()}' has been stored.")

    @saved.command(name="remove", description="Delete a saved reply")
    @app_commands.autocomplete(name=reply_choices)
    async def saved_remove(self, ctx: commands.Context, *, name: str) -> None:
        if not await self.bot.db.delete_reply(name.lower()):
            if name.lower() in self.bot.config.saved_replies:
                raise TicketError("This is a standard reply and cannot be removed. Use /saved add with the same name to replace its text.")
            raise TicketError("There is no saved reply with that name.")
        await self._done(ctx, f"Saved reply '{name.lower()}' has been removed.")


async def setup(bot) -> None:
    await bot.add_cog(Tickets(bot))
