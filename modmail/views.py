"""Buttons, menus and forms. Views with fixed IDs keep working after a restart."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import re
from typing import TYPE_CHECKING

import discord
from discord import ui

if TYPE_CHECKING:
    from .bot import ModmailBot

log = logging.getLogger(__name__)


async def respond_error(interaction: discord.Interaction, error: Exception) -> None:
    from .service import TicketError

    error = getattr(error, "original", error)
    if isinstance(error, TicketError):
        text = str(error)
    else:
        log.error("Interaction failed", exc_info=error)
        text = "Something went wrong. The error has been recorded."
    embed = discord.Embed(description=text, color=0x9B2C2C)
    try:
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)
    except discord.HTTPException:
        pass  # The interaction expired or its channel was deleted


class BaseView(ui.View):
    def __init__(self, bot: ModmailBot, timeout: float | None = None):
        super().__init__(timeout=timeout)
        self.bot = bot

    async def on_error(self, interaction, error, item) -> None:
        await respond_error(interaction, error)


class BaseModal(ui.Modal):
    def __init__(self, bot: ModmailBot, title: str):
        super().__init__(title=title, timeout=1800)
        self.bot = bot

    async def on_error(self, interaction, error) -> None:
        await respond_error(interaction, error)


# Staff

class TextModal(BaseModal):
    """A multi-line form for replies and internal notes."""

    content = ui.TextInput(label="Message", style=discord.TextStyle.paragraph, max_length=4000)

    def __init__(self, bot: ModmailBot, internal: bool):
        super().__init__(bot, "Internal note" if internal else "Reply to customer")
        self.internal = internal

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        ticket = await self.bot.service.staff_ticket(interaction)
        if self.internal:
            await self.bot.service.note(ticket, interaction.user, self.content.value)
        else:
            await self.bot.service.reply(ticket, interaction.user, self.content.value)
        await interaction.delete_original_response()


class CloseModal(BaseModal):
    """Collects a reason and doubles as the confirmation step."""

    reason = ui.TextInput(
        label="Reason", style=discord.TextStyle.paragraph, max_length=500, required=False,
        placeholder="Optional",
    )

    def __init__(self, bot: ModmailBot, customer: bool = False):
        super().__init__(bot, "Close enquiry")
        self.customer = customer

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        service = self.bot.service
        if self.customer:
            ticket = await customer_ticket(self.bot, interaction)
            name = f"{interaction.user.name} (customer)"
        else:
            ticket = await service.staff_ticket(interaction)
            name = interaction.user.display_name
        await service.close(ticket, name, self.reason.value)
        try:
            await interaction.followup.send("The enquiry has been closed.", ephemeral=True)
        except discord.HTTPException:
            pass  # The ticket channel no longer exists


class TicketControls(BaseView):
    @ui.button(label="Reply", style=discord.ButtonStyle.primary, custom_id="ticket:reply")
    async def reply(self, interaction: discord.Interaction, _) -> None:
        await self.bot.service.staff_ticket(interaction)
        await interaction.response.send_modal(TextModal(self.bot, internal=False))

    @ui.button(label="Internal note", style=discord.ButtonStyle.secondary, custom_id="ticket:note")
    async def note(self, interaction: discord.Interaction, _) -> None:
        await self.bot.service.staff_ticket(interaction)
        await interaction.response.send_modal(TextModal(self.bot, internal=True))

    @ui.button(label="Claim", style=discord.ButtonStyle.secondary, custom_id="ticket:claim")
    async def claim(self, interaction: discord.Interaction, _) -> None:
        ticket = await self.bot.service.staff_ticket(interaction)
        await interaction.response.defer()
        await self.bot.service.claim(ticket, interaction.user)

    @ui.button(label="Close", style=discord.ButtonStyle.danger, custom_id="ticket:close")
    async def close(self, interaction: discord.Interaction, _) -> None:
        await self.bot.service.staff_ticket(interaction)
        await interaction.response.send_modal(CloseModal(self.bot))


class SharedControls(BaseView):
    """For ticket channels that the customer can also use."""

    @ui.button(label="Claim", style=discord.ButtonStyle.secondary, custom_id="shared:claim")
    async def claim(self, interaction: discord.Interaction, _) -> None:
        ticket = await self.bot.service.staff_ticket(interaction)
        await interaction.response.defer()
        await self.bot.service.claim(ticket, interaction.user)

    @ui.button(label="Close", style=discord.ButtonStyle.danger, custom_id="shared:close")
    async def close(self, interaction: discord.Interaction, _) -> None:
        ticket = await self.bot.db.open_ticket_for_channel(interaction.channel_id)
        customer = bool(ticket) and ticket.user_id == interaction.user.id
        if not (customer and self.bot.config.tickets.customer_can_close):
            await self.bot.service.staff_ticket(interaction)
            customer = False
        await interaction.response.send_modal(CloseModal(self.bot, customer=customer))


# Customers

async def customer_ticket(bot: ModmailBot, interaction: discord.Interaction):
    from .service import TicketError

    ticket = await bot.db.open_ticket_for_user(interaction.user.id)
    if ticket is None:
        raise TicketError("You do not have an open enquiry.")
    return ticket


class CustomerControls(BaseView):
    @ui.button(label="Close enquiry", style=discord.ButtonStyle.secondary, custom_id="customer:close")
    async def close(self, interaction: discord.Interaction, _) -> None:
        await customer_ticket(self.bot, interaction)
        await interaction.response.send_modal(CloseModal(self.bot, customer=True))


class DepartmentSelect(ui.Select):
    def __init__(self, bot: ModmailBot, custom_id: str):
        super().__init__(
            custom_id=custom_id, placeholder="Select a department",
            options=[
                discord.SelectOption(label=d.name, value=d.key, description=d.description or None)
                for d in bot.config.departments
            ],
        )


class DirectSelect(DepartmentSelect):
    """Shown in direct messages when the customer has no open enquiry."""

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = self.view.bot
        await interaction.response.defer()
        department = bot.config.department(self.values[0])
        # Include everything sent in the past day that is not part of an earlier enquiry.
        start = discord.utils.utcnow() - timedelta(days=1)
        if previous := await bot.db.user_tickets(interaction.user.id, 1):
            if previous[0].closed_at:
                start = max(start, datetime.fromtimestamp(previous[0].closed_at, timezone.utc))
        messages = [
            message async for message in interaction.channel.history(after=start, limit=100, oldest_first=True)
            if message.author.id == interaction.user.id
        ]
        await bot.service.open_ticket(interaction.user, department, messages=messages)
        await interaction.edit_original_response(
            embed=bot.service.embed(f"Department selected: {department.name}"), view=None
        )


class DirectView(BaseView):
    def __init__(self, bot: ModmailBot):
        super().__init__(bot)
        self.add_item(DirectSelect(bot, "direct:department"))


class EnquiryModal(BaseModal):
    subject = ui.TextInput(label="Subject", max_length=100)
    details = ui.TextInput(label="How can we help?", style=discord.TextStyle.paragraph, max_length=2000)

    def __init__(self, bot: ModmailBot, department):
        super().__init__(bot, "New enquiry")
        self.department = department

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        ticket = await self.bot.service.open_ticket(
            interaction.user, self.department, self.subject.value, details=self.details.value
        )
        await interaction.followup.send(embed=self.bot.service.embed(
            f"Your enquiry has been submitted. Your reference is {ticket.reference}. "
            f"Please continue in <#{ticket.channel_id}>."
        ), ephemeral=True)


class PanelSelect(DepartmentSelect):
    async def callback(self, interaction: discord.Interaction) -> None:
        bot = self.view.bot
        await interaction.response.send_modal(EnquiryModal(bot, bot.config.department(self.values[0])))


class PanelView(BaseView):
    """The public contact button used in tickets mode."""

    def __init__(self, bot: ModmailBot):
        super().__init__(bot)
        self.open.label = bot.config.panel.button

    @ui.button(label="Open a ticket", style=discord.ButtonStyle.primary, custom_id="panel:open")
    async def open(self, interaction: discord.Interaction, _) -> None:
        view = BaseView(self.bot, timeout=300)
        view.add_item(PanelSelect(self.bot, "panel:department"))
        await interaction.response.send_message(
            embed=self.bot.service.embed("Please select a department."), view=view, ephemeral=True
        )


class RatingButton(ui.DynamicItem[ui.Button], template=r"rating:(?P<ticket>\d+):(?P<score>[1-5])"):
    def __init__(self, ticket_id: int, score: int):
        super().__init__(ui.Button(
            label=str(score), style=discord.ButtonStyle.secondary, custom_id=f"rating:{ticket_id}:{score}"
        ))
        self.ticket_id, self.score = ticket_id, score

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(int(match["ticket"]), int(match["score"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: ModmailBot = interaction.client
        saved = await bot.db.rate_ticket(self.ticket_id, interaction.user.id, self.score)
        text = "Thank you for your feedback." if saved else "Feedback has already been recorded."
        await interaction.response.edit_message(embed=bot.service.embed(text), view=None)
        if saved:
            ticket = await bot.db.get_ticket(self.ticket_id)
            await bot.service.log(bot.service.embed(
                f"{ticket.user_name} rated the service {self.score} out of 5.",
                title=f"{ticket.reference} feedback",
            ))


def rating_view(ticket_id: int) -> ui.View:
    view = ui.View(timeout=None)
    for score in range(1, 6):
        view.add_item(RatingButton(ticket_id, score))
    return view
