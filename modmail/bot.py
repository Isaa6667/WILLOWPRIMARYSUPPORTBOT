"""The Discord client."""

from __future__ import annotations

import asyncio
import logging

import discord
from discord import app_commands
from discord.ext import commands

from . import panel, views
from .config import Brand, Config, ConfigError
from .database import Database
from .service import TicketService

log = logging.getLogger(__name__)

COGS = ("modmail.cogs.relay", "modmail.cogs.tickets")
PERMISSIONS = discord.Permissions(
    view_channel=True, send_messages=True, embed_links=True, attach_files=True,
    read_message_history=True, manage_channels=True, manage_roles=True, mention_everyone=True,
)

# Shown when a typed command is incomplete
EXAMPLES = {
    "reply": "reply Hello, how can we help?", "note": "note Spoke to them earlier",
    "assign": "assign @name", "transfer": "transfer {department}", "priority": "priority high",
    "contact": "contact @name {department} Meeting request", "history": "history @name",
    "status": "status operational none", "block": "block @name Reason", "unblock": "unblock @name",
    "tag send": "tag send greeting", "tag add": "tag add thanks Thank you for your message.",
}


class CommandTree(app_commands.CommandTree):
    async def on_error(self, interaction, error) -> None:
        await views.respond_error(interaction, error)


class ModmailBot(commands.Bot):
    def __init__(self, config: Config, database: Database, guild_id: int):
        intents = discord.Intents.default()
        intents.members = True
        intents.message_content = True
        super().__init__(
            command_prefix=config.tickets.command_prefix, case_insensitive=True, help_command=None, intents=intents,
            tree_cls=CommandTree, allowed_mentions=discord.AllowedMentions.none(),
        )
        self.config = config
        self.db = database
        self.guild_id = guild_id
        self.settings: dict = {}
        self.service = TicketService(self)
        self.is_configured = False
        self._install_lock = asyncio.Lock()

    @property
    def guild(self) -> discord.Guild:
        return self.get_guild(self.guild_id)

    @property
    def brand(self) -> Brand:
        return self.config.brand

    async def save_setting(self, key: str, value) -> None:
        await self.db.set_setting(key, value)
        self.settings[key] = value

    async def setup_hook(self) -> None:
        await self.db.connect()
        self.settings = await self.db.settings()
        for cog in COGS:
            await self.load_extension(cog)
        for view in (
            views.TicketControls, views.SharedControls, views.CustomerControls, views.DirectView, views.PanelView
        ):
            self.add_view(view(self))
        self.add_dynamic_items(views.RatingButton)
        log.info("Invite link: %s", discord.utils.oauth_url(
            self.application_id, permissions=PERMISSIONS, scopes=("bot", "applications.commands")
        ))

    async def update_presence(self) -> None:
        status = self.brand.status
        await self.change_presence(activity=discord.CustomActivity(status) if status else None)

    async def on_ready(self) -> None:
        log.info("Signed in as %s", self.user)
        if self.guild is None:
            log.error("The bot is not in server %s. Use the invite link above to add it.", self.guild_id)
            return
        await self.update_presence()
        await self.install()

    async def on_guild_join(self, guild: discord.Guild) -> None:
        if guild.id == self.guild_id:
            await self.update_presence()
            await self.install()

    async def install(self) -> None:
        """Prepare the server. Safe to repeat, and runs on every start."""
        async with self._install_lock:
            try:
                await self._install()
            except ConfigError as error:
                self.is_configured = False
                log.error("Setup is incomplete: %s Correct this and restart.", error)
            except discord.HTTPException:
                self.is_configured = False
                log.exception("Setup is incomplete because Discord refused a request")
            else:
                await self.service.resume()

    async def _install(self) -> None:
        guild, server = self.guild, self.config.server
        role = guild.get_role(server.support_role_id) if server.support_role_id else None
        if server.support_role_id and (role is None or role.is_default()):
            raise ConfigError("server.support_role_id is not a staff role in this server.")
        if not guild.me.guild_permissions >= discord.Permissions(manage_channels=True, manage_roles=True):
            raise ConfigError("The bot needs the Manage Channels and Manage Roles permissions.")
        for department in self.config.departments:
            if department.category_id and not isinstance(
                guild.get_channel(department.category_id), discord.CategoryChannel
            ):
                raise ConfigError(f"The category_id for {department.name} is not a category in this server.")
            for role_id in department.role_ids:
                staff = guild.get_role(role_id)
                if staff is None or staff.is_default():
                    raise ConfigError(f"Role {role_id} for {department.name} is not a staff role in this server.")

        private = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, embed_links=True, attach_files=True,
                read_message_history=True,
            ),
        }
        if role:
            private[role] = discord.PermissionOverwrite(view_channel=True, read_message_history=True)
        category = self._existing("category_id", server.category_id, discord.CategoryChannel)
        needed = not server.log_channel_id or any(not d.category_id for d in self.config.departments)
        if category is None and needed:
            # Reuse one from an earlier installation whose records were lost.
            category = discord.utils.get(guild.categories, name="Support Tickets") \
                or await guild.create_category("Support Tickets", overwrites=private)
        if category:
            await self.save_setting("category_id", category.id)

        log_channel = self._existing("log_channel_id", server.log_channel_id, discord.TextChannel)
        if log_channel is None:
            log_channel = discord.utils.get(category.text_channels, name="support-log")
        if log_channel is None:
            log_channel = await guild.create_text_channel("support-log", category=category, overwrites=private)
        elif log_channel.permissions_for(guild.default_role).view_channel:
            raise ConfigError("The log channel is public. Transcripts are private, so choose a private channel.")
        await self.save_setting("log_channel_id", log_channel.id)
        if missing := self._missing(log_channel, "view_channel", "send_messages", "embed_links", "attach_files"):
            log.warning("Transcripts cannot be saved. In #%s, allow the bot: %s", log_channel.name, missing)
        for department in self.config.departments:
            own = guild.get_channel(department.category_id) if department.category_id else None
            if own and (missing := self._missing(own, "view_channel", "manage_channels")):
                log.warning("Tickets may not open for %s. In that category, allow the bot: %s", department.name, missing)

        self.settings["support_role_id"] = role.id if role else 0
        await self._update_panel()
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)
        self.is_configured = True
        log.info("Ready in %s, running in %s mode", guild.name, self.config.mode)

    def _missing(self, channel: discord.abc.GuildChannel, *names: str) -> str:
        """The permissions the bot lacks in a channel, as Discord names them."""
        granted = channel.permissions_for(self.guild.me)
        return ", ".join(n.replace("_", " ").title() for n in names if not getattr(granted, n))

    def _existing(self, key: str, configured: int, kind: type):
        """The configured channel, or the one created on an earlier start."""
        channel = self.guild.get_channel(configured or self.settings.get(key, 0))
        if configured and not isinstance(channel, kind):
            raise ConfigError(f"server.{key} was not found in this server or is the wrong type.")
        return channel if isinstance(channel, kind) else None

    async def _update_panel(self) -> None:
        """Post or refresh the support message, and remove it from a previous channel."""
        wanted = self.config.server.panel_channel_id
        old = self.settings.get("panel") or {}
        if old and old["channel"] != wanted:
            if channel := self.guild.get_channel(old["channel"]):
                try:
                    await channel.get_partial_message(old["message"]).delete()
                except discord.HTTPException:
                    log.warning("The previous support message could not be removed.")
            await self.save_setting("panel", {})
            old = {}
        if not wanted:
            return
        channel = self.guild.get_channel(wanted)
        if not isinstance(channel, discord.TextChannel):
            raise ConfigError("server.panel_channel_id is not a text channel in this server.")
        if missing := self._missing(channel, "view_channel", "send_messages", "embed_links", "attach_files"):
            raise ConfigError(f"The support message cannot be posted. In #{channel.name}, allow the bot: {missing}.")
        embeds, files = panel.build(self)
        view = views.PanelView(self) if self.config.mode == "tickets" else None
        if not old:
            # Reuse a message from an earlier installation whose records were lost.
            async for message in channel.history(limit=50):
                if message.author.id == self.user.id and message.embeds and message.embeds[0].title == embeds[0].title:
                    old = {"channel": channel.id, "message": message.id}
                    await self.save_setting("panel", old)
                    break
        if old:
            try:
                await channel.get_partial_message(old["message"]).edit(embeds=embeds, attachments=files, view=view)
                return
            except discord.NotFound:
                embeds, files = panel.build(self)  # Someone deleted it, so post a new one
        message = await channel.send(embeds=embeds, files=files, view=view)
        await self.save_setting("panel", {"channel": channel.id, "message": message.id})

    async def set_status(self, status: dict) -> bool:
        """Save the support status. Return False if there is no panel to show it on."""
        async with self._install_lock:
            await self.save_setting("status", status)
            await self._update_panel()
        return bool(self.config.server.panel_channel_id)

    async def on_message(self, message: discord.Message) -> None:
        """Run typed commands. The relay cog handles every other message."""
        if self.is_command(message):
            await self.process_commands(message)

    def is_command(self, message: discord.Message) -> bool:
        """Whether staff typed a command, including one that is misspelled."""
        prefix = self.config.tickets.command_prefix
        return (
            message.guild is not None and not message.author.bot
            and message.content.startswith(prefix) and message.content[len(prefix):][:1].isalpha()
            and self.service.is_staff(message.author)
        )

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if ctx.interaction:
            await views.respond_error(ctx.interaction, error)
            return
        prefix = self.config.tickets.command_prefix
        if isinstance(error, commands.CommandNotFound):
            # Elsewhere the message may be meant for another bot.
            ticket = await self.db.open_ticket_for_channel(ctx.channel.id)
            if ticket is None or ticket.shared:
                return
            names = ", ".join(sorted(prefix + c.name for c in self.commands))
            text = f"There is no command with that name, so nothing was sent to the member.\nCommands: {names}"
            embed = discord.Embed(description=text, color=0x9B2C2C)
        elif isinstance(error, commands.UserInputError):
            name = ctx.command.qualified_name
            example = EXAMPLES.get(name, name).replace("{department}", self.config.departments[0].key)
            if isinstance(error, commands.MissingRequiredArgument):
                text = f"That command needs a {error.param.name.replace('_', ' ')}."
            elif isinstance(error, (commands.MemberNotFound, commands.UserNotFound)):
                text = "That person could not be found. Mention them, or use their Discord ID."
            elif isinstance(error, commands.RangeError):
                text = f"That text is too long. The limit is {error.maximum} characters."
            else:
                text = "That command was not typed correctly."
            embed = discord.Embed(description=f"{text}\nExample: `{prefix}{example}`", color=0x9B2C2C)
        else:
            embed = views.error_embed(error)
        try:
            await ctx.reply(embed=embed)
        except discord.HTTPException:
            log.warning("Could not answer a typed command")

    async def close(self) -> None:
        await super().close()
        await self.db.close()
