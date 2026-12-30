"""Commands for support staff."""

from __future__ import annotations

import time
from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands

from .. import views
from ..config import ConfigError
from ..service import TicketError, shorten

Text = app_commands.Range[str, 1, 4000]


@app_commands.guild_only()
class Tickets(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.service = bot.service

    saved = app_commands.Group(name="saved", description="Saved replies", guild_only=True)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not self.service.is_staff(interaction.user):
            raise TicketError("This command is for support staff.")
        return True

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
        raise TicketError("Unknown department. Choose one from the list.")

    async def _send_reply(self, interaction, text, files=(), anonymous=False) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        ticket = await self.service.staff_ticket(interaction)
        await self.service.reply(ticket, interaction.user, text, files, anonymous=anonymous)
        await interaction.delete_original_response()

    @app_commands.command(description="Reply to the member")
    @app_commands.describe(message="Your reply", attachment="A file to include", anonymous="Sign as the department instead of your name")
    async def reply(
        self, interaction: discord.Interaction, message: Text,
        attachment: discord.Attachment | None = None, anonymous: bool = False,
    ) -> None:
        await self._send_reply(interaction, message, [attachment] if attachment else [], anonymous)

    @app_commands.command(description="Add an internal note that the member cannot see")
    async def note(self, interaction: discord.Interaction, message: Text) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        ticket = await self.service.staff_ticket(interaction)
        await self.service.note(ticket, interaction.user, message)
        if ticket.shared:
            await interaction.followup.send(
                "Note saved to the staff transcript and log channel. The member cannot see it.", ephemeral=True
            )
        else:
            await interaction.delete_original_response()

    @app_commands.command(description="Assign this ticket to yourself or a colleague")
    async def assign(self, interaction: discord.Interaction, member: discord.Member | None = None) -> None:
        ticket = await self.service.staff_ticket(interaction)
        member = member or interaction.user
        if not self.service.is_staff(member, self.bot.config.department(ticket.department)):
            raise TicketError(f"{member.display_name} does not have access to this department.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.service.claim(ticket, member)
        await interaction.delete_original_response()

    @app_commands.command(description="Move this ticket to another department")
    @app_commands.autocomplete(department=department_choices)
    async def transfer(self, interaction: discord.Interaction, department: str) -> None:
        ticket, target = await self.service.staff_ticket(interaction), self._department(department)
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.service.transfer(ticket, target, interaction.user)
        await interaction.followup.send(f"Transferred to {target.name}.", ephemeral=True)

    @app_commands.command(description="Set the priority of this ticket")
    async def priority(
        self, interaction: discord.Interaction, level: Literal["low", "normal", "high", "urgent"]
    ) -> None:
        ticket = await self.service.staff_ticket(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.service.set_priority(ticket, level, interaction.user)
        await interaction.followup.send(f"Priority set to {level}.", ephemeral=True)

    @app_commands.command(description="Close this ticket and archive the transcript")
    async def close(self, interaction: discord.Interaction) -> None:
        await self.service.staff_ticket(interaction)
        await interaction.response.send_modal(views.CloseModal(self.bot))

    @app_commands.command(description="Start a conversation with a member")
    @app_commands.autocomplete(department=department_choices)
    @app_commands.rename(customer="member")
    async def contact(
        self, interaction: discord.Interaction, customer: discord.Member, department: str,
        subject: app_commands.Range[str, 1, 100],
    ) -> None:
        if customer.bot:
            raise TicketError("Bots cannot be contacted.")
        target = self._department(department)
        if not self.service.is_staff(interaction.user, target):
            raise TicketError("You do not have access to this department's tickets.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        ticket = await self.service.open_ticket(customer, target, subject, opened_by=interaction.user)
        await interaction.followup.send(f"Opened {ticket.reference} in <#{ticket.channel_id}>.", ephemeral=True)

    @app_commands.command(description="Show a member's previous enquiries")
    @app_commands.rename(customer="member")
    async def history(self, interaction: discord.Interaction, customer: discord.User) -> None:
        lines = []
        for ticket in await self.bot.db.user_tickets(customer.id):
            department = self.bot.config.department(ticket.department)
            if not self.service.is_staff(interaction.user, department):
                continue
            rating = f", rated {ticket.rating}/5" if ticket.rating else ""
            lines.append(
                f"**{ticket.reference}** {department.name}, {ticket.status}, <t:{ticket.created_at}:d>{rating}\n"
                f"{ticket.subject or 'No subject'}"
            )
        await interaction.response.send_message(embed=self.service.embed(
            "\n\n".join(lines) or "No previous enquiries.", title=f"Enquiries from {customer.name}"
        ), ephemeral=True)

    @app_commands.command(description="Update the public support status")
    @app_commands.describe(
        service="Whether support is working", delays="How busy support is",
        service_note="Replaces the standard line under the bot status",
        delays_note="Replaces the standard line under support delays",
    )
    async def status(
        self, interaction: discord.Interaction,
        service: Literal["operational", "degraded", "maintenance", "outage"],
        delays: Literal["none", "minor", "major"],
        service_note: app_commands.Range[str, 1, 200] | None = None,
        delays_note: app_commands.Range[str, 1, 200] | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            shown = await self.bot.set_status({
                "service": service, "delays": delays, "service_note": service_note,
                "delays_note": delays_note, "updated": int(time.time()),
            })
        except (ConfigError, discord.HTTPException) as error:
            raise TicketError("The status was saved, but the support message could not be updated.") from error
        await interaction.followup.send(
            "The support status has been updated." if shown
            else "The status was saved, but no support message has been set up to show it.", ephemeral=True,
        )

    @app_commands.command(description="Stop a member from opening tickets")
    @app_commands.rename(customer="member")
    async def block(self, interaction: discord.Interaction, customer: discord.User, reason: app_commands.Range[str, 1, 500]) -> None:
        if self.service.is_staff(customer):
            raise TicketError("Staff cannot be blocked.")
        await self.bot.db.block(customer.id, reason, interaction.user.display_name)
        await interaction.response.send_message(f"{customer.name} has been blocked.", ephemeral=True)
        await self.service.log(self.service.embed(
            f"{customer.name} ({customer.id}) was blocked by {interaction.user.display_name}.\nReason: {reason}",
            title="Member blocked",
        ))

    @app_commands.command(description="Allow a blocked member to open tickets again")
    @app_commands.rename(customer="member")
    async def unblock(self, interaction: discord.Interaction, customer: discord.User) -> None:
        if not await self.bot.db.unblock(customer.id):
            raise TicketError(f"{customer.name} is not blocked.")
        await interaction.response.send_message(f"{customer.name} has been unblocked.", ephemeral=True)
        await self.service.log(self.service.embed(
            f"{customer.name} ({customer.id}) was unblocked by {interaction.user.display_name}.",
            title="Member unblocked",
        ))

    @saved.command(name="send", description="Send a saved reply to the member")
    @app_commands.autocomplete(name=reply_choices)
    async def saved_send(self, interaction: discord.Interaction, name: str) -> None:
        text = (await self._replies()).get(name.lower())
        if text is None:
            raise TicketError("There is no saved reply with that name.")
        ticket = await self.service.staff_ticket(interaction)
        named = self.bot.config.tickets.show_staff_names
        staff = interaction.user.display_name if named else "the support team"
        await self._send_reply(interaction, shorten(self.service.text(text, ticket, staff=staff), 4000))

    @saved.command(name="list", description="Show all saved replies")
    async def saved_list(self, interaction: discord.Interaction) -> None:
        lines = [f"**{n}**\n{shorten(t, 150)}" for n, t in sorted((await self._replies()).items())]
        await interaction.response.send_message(embed=self.service.embed(
            shorten("\n\n".join(lines), 4000) or "No saved replies.", title="Saved replies"
        ), ephemeral=True)

    @saved.command(name="add", description="Create or replace a saved reply")
    @app_commands.describe(text="May include {company} {member} {department} {ticket} {staff}")
    async def saved_add(self, interaction: discord.Interaction, name: app_commands.Range[str, 1, 50], text: Text) -> None:
        await self.bot.db.save_reply(name.lower(), text)
        await interaction.response.send_message(f"Saved reply '{name.lower()}' has been stored.", ephemeral=True)

    @saved.command(name="remove", description="Delete a saved reply")
    @app_commands.autocomplete(name=reply_choices)
    async def saved_remove(self, interaction: discord.Interaction, name: str) -> None:
        if not await self.bot.db.delete_reply(name.lower()):
            if name.lower() in self.bot.config.saved_replies:
                raise TicketError("This is a standard reply and cannot be removed. Use /saved add with the same name to replace its text.")
            raise TicketError("There is no saved reply with that name.")
        await interaction.response.send_message(f"Saved reply '{name.lower()}' has been removed.", ephemeral=True)


async def setup(bot) -> None:
    await bot.add_cog(Tickets(bot))
