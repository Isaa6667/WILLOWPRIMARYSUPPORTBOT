"""Runs tickets from start to finish against a simulated Discord server."""

import asyncio
from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import discord
import pytest

from modmail import panel as support_panel
from modmail.bot import COGS, ModmailBot
from modmail.config import ConfigError, load_config
from modmail.database import Database
from modmail.service import TicketError

ROOT = Path(__file__).resolve().parent.parent
GUILD, SUPPORT, LOG, TICKET = 10, 20, 30, 40
MESSAGE_IDS = count(1000)


def forbidden():
    return discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), {"code": 50007, "message": "no"})


def text_of(call):
    return call.kwargs["embed"].description or ""


@asynccontextmanager
async def running_bot(kind="modmail"):
    config = load_config(ROOT / "presets/general.yaml")
    object.__setattr__(config, "mode", kind)
    bot = ModmailBot(config, Database(":memory:"), GUILD)
    await bot.db.connect()
    bot.loop = asyncio.get_running_loop()
    bot.settings = {"support_role_id": SUPPORT, "category_id": 5, "log_channel_id": LOG}
    bot.is_configured = True
    role = MagicMock(id=SUPPORT, mention="<@&20>")
    guild = MagicMock(id=GUILD, filesize_limit=10_000_000, unavailable=False)
    guild.get_role.side_effect = lambda i: role if i == SUPPORT else None
    channel = MagicMock(id=TICKET, send=AsyncMock(return_value=MagicMock(id=99)), delete=AsyncMock(), edit=AsyncMock())
    channel.get_partial_message.return_value.edit = AsyncMock()
    logs = MagicMock(id=LOG, send=AsyncMock())
    guild.create_text_channel = AsyncMock(return_value=channel)
    channels = {TICKET: channel, LOG: logs, 5: MagicMock(channels=[])}
    user = MagicMock(id=1, bot=False, send=AsyncMock())
    user.name = "sam"
    user.display_avatar.url = "https://example.com/a.png"
    staff = MagicMock(spec=discord.Member, id=2, display_name="Alex", bot=False)
    staff.guild, staff.roles = guild, [role]
    staff.guild_permissions = discord.Permissions.none()
    staff.display_avatar = user.display_avatar
    bot.get_channel = lambda i: channels.get(i)
    bot.get_user = lambda i: user
    with patch.object(ModmailBot, "guild", PropertyMock(return_value=guild)), \
            patch.object(ModmailBot, "user", PropertyMock(return_value=MagicMock(id=3, mention="<@3>"))):
        try:
            yield SimpleNamespace(bot=bot, service=bot.service, db=bot.db, user=user, staff=staff,
                                  channel=channel, logs=logs, guild=guild, channels=channels)
        finally:
            await bot.db.close()


def dm(user, text):
    return MagicMock(id=next(MESSAGE_IDS), author=user, content=text, attachments=[], stickers=[], message_snapshots=[],
                     guild=None, type=discord.MessageType.default, reply=AsyncMock())


def test_full_ticket():
    async def run():
        async with running_bot() as x:
            department = x.bot.config.department("sales")
            ticket = await x.service.open_ticket(x.user, department, messages=[dm(x.user, "First message")])
            overwrites = x.guild.create_text_channel.call_args.kwargs["overwrites"]
            assert overwrites[x.guild.default_role].view_channel is False
            assert "First message" in [text_of(c) for c in x.channel.send.call_args_list]
            with pytest.raises(TicketError):
                await x.service.open_ticket(x.user, department)

            assert await x.service.relay_customer(dm(x.user, "More detail"))
            await x.service.note(ticket, x.staff, "Private remark")
            await x.service.reply(ticket, x.staff, "Hello Sam")
            object.__setattr__(x.bot.config.tickets, "show_staff_names", False)
            await x.service.reply(ticket, x.staff, "Second")
            assert x.user.send.call_args.kwargs["embed"].author.name == "Sales Team"
            assert not any("Private" in text_of(c) for c in x.user.send.call_args_list)

            await x.service.claim(ticket, x.staff)
            await x.service.transfer(await x.db.get_ticket(ticket.id), x.bot.config.department("billing"), x.staff)
            ticket = await x.db.get_ticket(ticket.id)
            assert (ticket.department, ticket.assignee_id) == ("billing", None)

            await x.service.close(ticket, "Alex", "Done")
            x.channel.delete.assert_awaited_once()
            assert [f.filename for f in x.logs.send.call_args.kwargs["files"]] == ["transcript-sam.txt", "staff-notes-sam.txt"]
            assert len(x.user.send.call_args.kwargs["view"].children) == 5
            assert not await x.service.relay_customer(dm(x.user, "New"))
    asyncio.run(run())


def test_undelivered_reply_is_reported_and_not_recorded():
    async def run():
        async with running_bot() as x:
            ticket = await x.service.open_ticket(x.user, x.bot.config.department("sales"))
            x.user.send.side_effect = forbidden()
            with pytest.raises(TicketError, match="Not delivered"):
                await x.service.reply(ticket, x.staff, "Hello")
            assert not any(m.kind == "staff" for m in await x.db.messages(ticket.id))
    asyncio.run(run())


def test_closed_direct_messages_leave_nothing_behind():
    async def run():
        async with running_bot() as x:
            x.user.send.side_effect = forbidden()
            with pytest.raises(TicketError, match="allow direct messages"):
                await x.service.open_ticket(x.user, x.bot.config.department("sales"))
            x.channel.delete.assert_awaited_once()
            assert await x.db.open_ticket_for_user(1) is None
    asyncio.run(run())


def test_channel_is_kept_if_the_transcript_cannot_be_saved():
    async def run():
        async with running_bot() as x:
            ticket = await x.service.open_ticket(x.user, x.bot.config.department("sales"))
            del x.channels[LOG]
            await x.service.close(ticket, "Alex", "")
            x.channel.delete.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize("typing, text, delivered", [
    (True, "// internal chat", False), (True, "Hello", True), (False, "Hello", False),
])
def test_staff_channel_messages(typing, text, delivered):
    async def run():
        async with running_bot() as x:
            object.__setattr__(x.bot.config.tickets, "type_to_reply", typing)
            await x.service.open_ticket(x.user, x.bot.config.department("sales"))
            x.user.send.reset_mock()
            with patch("discord.ext.tasks.Loop.start"):
                await x.bot.load_extension("modmail.cogs.relay")
            message = dm(x.staff, text)
            message.guild, message.channel = x.guild, x.channel
            await x.bot.get_cog("Relay").on_message(message)
            assert x.user.send.called is delivered
    asyncio.run(run())


def test_quick_messages_get_one_prompt():
    async def run():
        async with running_bot() as x:
            with patch("discord.ext.tasks.Loop.start"):
                await x.bot.load_extension("modmail.cogs.relay")
            messages = [dm(x.user, "Hello"), dm(x.user, "Are you there?")]
            for message in messages:
                await x.bot.get_cog("Relay").on_message(message)
            assert [m.reply.await_count for m in messages] == [1, 0]
    asyncio.run(run())


def test_inactivity_warns_then_closes():
    async def run():
        async with running_bot() as x:
            with patch("discord.ext.tasks.Loop.start"):
                await x.bot.load_extension("modmail.cogs.relay")
            relay = x.bot.get_cog("Relay")
            ticket = await x.service.open_ticket(x.user, x.bot.config.department("sales"))
            await x.service.reply(ticket, x.staff, "Any update?")
            old = 1_000_000
            await x.db.update_ticket(ticket.id, last_customer_at=old, last_staff_at=old + 1)
            await relay._check(await x.db.get_ticket(ticket.id))
            ticket = await x.db.get_ticket(ticket.id)
            assert ticket.warned_at and ticket.status == "open"
            await x.db.update_ticket(ticket.id, warned_at=old + 2)
            await relay._check(await x.db.get_ticket(ticket.id))
            assert (await x.db.get_ticket(ticket.id)).status == "closed"
    asyncio.run(run())


def test_staff_access():
    async def run():
        async with running_bot() as x:
            assert x.service.is_staff(x.staff)
            x.staff.roles = []
            assert not x.service.is_staff(x.staff)
            assert not x.service.is_staff(x.user)
    asyncio.run(run())


def test_commands_are_valid():
    async def run():
        async with running_bot() as x:
            with patch("discord.ext.tasks.Loop.start"):
                for cog in COGS:
                    await x.bot.load_extension(cog)
            names = {c.to_dict(x.bot.tree)["name"] for c in x.bot.tree.get_commands()}
            assert {"reply", "note", "close", "transfer", "tag", "history", "status"} <= names
            assert not {"setup", "panel", "branding", "report", "guide", "saved"} & names
            tag = x.bot.tree.get_command("tag")
            assert {c.name for c in tag.commands} == {"send", "list", "add"}
    asyncio.run(run())


def test_ticket_channel_mode():
    async def run():
        async with running_bot(kind="tickets") as x:
            with patch("discord.ext.tasks.Loop.start"):
                await x.bot.load_extension("modmail.cogs.relay")
            relay = x.bot.get_cog("Relay")
            x.guild.get_member.return_value = x.user
            ticket = await x.service.open_ticket(
                x.user, x.bot.config.department("sales"), "Quote", details="Please help"
            )
            assert x.guild.create_text_channel.call_args.kwargs["overwrites"][x.user].view_channel
            assert "<@1>" in x.channel.send.call_args_list[0].kwargs["content"]
            assert not x.user.send.called

            for author, text in ((x.staff, "Staff here"), (x.user, "Thanks")):
                message = dm(author, text)
                message.guild, message.channel = x.guild, x.channel
                author.display_name = "Alex" if author is x.staff else "Sam"
                await relay.on_message(message)
            kinds = [m.kind for m in await x.db.messages(ticket.id)]
            assert kinds == ["system", "customer", "staff", "customer"]

            await x.service.note(ticket, x.staff, "Private remark")
            await x.service.set_priority(ticket, "urgent", x.staff)
            await x.db.update_ticket(ticket.id, first_response_at=None, created_at=1_000_000)
            with patch("modmail.config.BusinessHours.is_open", return_value=True):
                await relay._check(await x.db.get_ticket(ticket.id))
            seen = " ".join(text_of(c) for c in x.channel.send.call_args_list)
            logged = " ".join(text_of(c) for c in x.logs.send.call_args_list)
            for private in ("Private remark", "first response target"):
                assert private not in seen and private in logged
            assert "urgent" not in seen

            await x.service.transfer(ticket, x.bot.config.department("billing"), x.staff)
            assert x.user in x.channel.edit.call_args.kwargs["overwrites"]

            message = dm(x.user, "Hello")
            await relay.on_message(message)
            assert "Please reply there" in text_of(message.reply.call_args)

            await x.service.close(await x.db.get_ticket(ticket.id), "Alex", "Done")
            x.channel.delete.assert_awaited_once()
    asyncio.run(run())


def test_open_modmail_ticket_stays_private_after_switching_mode():
    async def run():
        async with running_bot() as x:
            ticket = await x.service.open_ticket(x.user, x.bot.config.department("sales"))
            object.__setattr__(x.bot.config, "mode", "tickets")
            await x.service.transfer(ticket, x.bot.config.department("billing"), x.staff)
            assert x.user not in x.channel.edit.call_args.kwargs["overwrites"]
            assert await x.service.relay_customer(dm(x.user, "Still here"))
    asyncio.run(run())


def test_startup_installs_once_and_panel_follows_mode():
    async def run():
        async with running_bot(kind="tickets") as x:
            object.__setattr__(x.bot.config.server, "support_role_id", SUPPORT)
            object.__setattr__(x.bot.config.server, "panel_channel_id", 50)
            x.bot.settings, x.bot.is_configured = {}, False
            x.guild.get_role(SUPPORT).is_default.return_value = False
            x.guild.me.guild_permissions = discord.Permissions.all()
            category = MagicMock(spec=discord.CategoryChannel, id=5, text_channels=[])
            x.guild.categories = []
            logs, panel = MagicMock(spec=discord.TextChannel, id=LOG), MagicMock(spec=discord.TextChannel, id=50)
            logs.permissions_for.side_effect = lambda who: (
                discord.Permissions.all() if who is x.guild.me else discord.Permissions.none()
            )
            panel.permissions_for.return_value = discord.Permissions.all()
            panel.send = AsyncMock(return_value=MagicMock(id=77))
            posted = panel.get_partial_message.return_value
            posted.edit, posted.delete = AsyncMock(), AsyncMock()
            x.guild.get_channel.side_effect = {5: category, LOG: logs, 50: panel}.get
            x.guild.create_category = AsyncMock(return_value=category)
            x.guild.create_text_channel = AsyncMock(return_value=logs)
            with patch.object(x.bot.tree, "sync", AsyncMock()), patch.object(x.bot.tree, "copy_global_to"):
                await x.bot.install()
                assert x.bot.is_configured
                await x.bot.install()
                assert x.guild.create_category.await_count == x.guild.create_text_channel.await_count == 1
                assert panel.send.await_count == posted.edit.await_count == 1
                assert panel.send.call_args.kwargs["view"] is not None
                object.__setattr__(x.bot.config, "mode", "modmail")
                assert await x.bot.set_status({"service": "maintenance", "delays": "major", "updated": 1})
                shown = posted.edit.call_args.kwargs
                assert shown["view"] is None and "<@3>" in shown["embeds"][0].description
                assert "`Maintenance`" in shown["embeds"][1].description
                object.__setattr__(x.bot.config.server, "panel_channel_id", 0)
                await x.bot.install()
                posted.delete.assert_awaited_once()

                object.__setattr__(x.bot.config.server, "panel_channel_id", 50)
                panel.permissions_for.return_value = discord.Permissions(view_channel=True)
                await x.bot.install()
                assert not x.bot.is_configured
                object.__setattr__(x.bot.config.server, "panel_channel_id", 0)

                logs.permissions_for.side_effect = lambda who: discord.Permissions.all()
                await x.bot.install()
                assert not x.bot.is_configured
    asyncio.run(run())


@pytest.mark.parametrize("path", [ROOT / "config.yaml", *(ROOT / "presets").glob("*.yaml")], ids=lambda p: p.name)
@pytest.mark.parametrize("kind", ["modmail", "tickets"])
def test_support_message_fits_discord_limits(path, kind):
    async def run():
        async with running_bot(kind=kind) as x:
            x.bot.config = load_config(path)
            object.__setattr__(x.bot.config, "mode", kind)
            x.bot.settings["status"] = {"service_note": "x" * 200, "delays_note": "x" * 200, "updated": 1}
            embeds, files = support_panel.build(x.bot)
            assert len(embeds) <= 10 and sum(map(len, embeds)) <= 6000
            used = {e.image.url.removeprefix("attachment://") for e in embeds if e.image}
            assert used == {f.filename for f in files}
    asyncio.run(run())


def test_departments_use_their_own_category():
    async def run():
        async with running_bot() as x:
            sales, billing = x.bot.config.department("sales"), x.bot.config.department("billing")
            object.__setattr__(sales, "category_id", 6)
            x.channels[6] = MagicMock(channels=[])
            ticket = await x.service.open_ticket(x.user, sales)
            assert x.guild.create_text_channel.call_args.kwargs["category"] is x.channels[6]
            await x.service.transfer(ticket, billing, x.staff)
            assert x.channel.edit.call_args.kwargs["category"] is x.channels[5]
    asyncio.run(run())


def test_departments_stay_separate_without_a_support_role():
    async def run():
        async with running_bot() as x:
            config = x.bot.config
            with pytest.raises(ConfigError, match="No staff role"):
                config.check_ready()
            for number, department in enumerate(config.departments, 100):
                object.__setattr__(department, "role_ids", (number,))
            config.check_ready()

            roles = {n: MagicMock(id=n, mention=f"<@&{n}>") for n in range(100, 104)}
            for role in roles.values():
                role.is_default.return_value = False
            x.guild.get_role.side_effect = roles.get
            x.guild.me.guild_permissions = discord.Permissions.all()
            category, logs = MagicMock(spec=discord.CategoryChannel, id=5), MagicMock(spec=discord.TextChannel, id=LOG)
            logs.permissions_for.side_effect = lambda who: (
                discord.Permissions.all() if who is x.guild.me else discord.Permissions.none()
            )
            x.guild.get_channel.side_effect = {5: category, LOG: logs}.get
            with patch.object(x.bot.tree, "sync", AsyncMock()), patch.object(x.bot.tree, "copy_global_to"):
                await x.bot.install()
            assert x.bot.is_configured

            sales, billing = config.department("sales"), config.department("billing")
            x.staff.roles = [roles[sales.role_ids[0]]]
            assert x.service.is_staff(x.staff, sales) and not x.service.is_staff(x.staff, billing)
            await x.service.open_ticket(x.user, sales)
            overwrites = x.guild.create_text_channel.call_args.kwargs["overwrites"]
            assert roles[sales.role_ids[0]] in overwrites and roles[billing.role_ids[0]] not in overwrites

            roles[100].is_default.return_value = True
            with patch.object(x.bot.tree, "sync", AsyncMock()), patch.object(x.bot.tree, "copy_global_to"):
                await x.bot.install()
            assert not x.bot.is_configured
    asyncio.run(run())


def test_visible_text_never_says_customer():
    async def run():
        async with running_bot() as x:
            with patch("discord.ext.tasks.Loop.start"):
                for cog in COGS:
                    await x.bot.load_extension(cog)
            assert "customer" not in str([c.to_dict(x.bot.tree) for c in x.bot.tree.get_commands()]).lower()
            ticket = await x.service.open_ticket(x.user, x.bot.config.department("sales"), details="Hello")
            await x.service.reply(ticket, x.staff, "Hello")
            await x.service.note(ticket, x.staff, "Note")
            await x.service.close(ticket, "Alex", "Done")
            page = "".join(f.fp.read().decode() for f in x.logs.send.call_args.kwargs["files"])
            calls = [*x.channel.send.call_args_list, *x.logs.send.call_args_list, *x.user.send.call_args_list]
            shown = str([c.kwargs["embed"].to_dict() for c in calls]) + page
            assert "customer" not in shown.lower()
    asyncio.run(run())


@pytest.mark.parametrize("text, expected", [
    ("!note Private remark", "note"), ("!priority high", "priority"), ("!close All done", "closed"),
    ("!CLOSE", "closed"), ("!clsoe", "no command"), ("!priority huge", "Choose low, normal, high or urgent"), ("!note", "Example: `!note"),
    ("!Priority HIGH", "priority"), ("!block", "needs a member"), ("!status Fine None", "Choose operational"),
    ("!note " + "x" * 4001, "too long"), ("!TAG SEND greeting", "Alex"),
    ("!tag send greeting", "Alex"), ("!tag greeting", "Alex"), ("!tag nope", "no tag"), ("!reply Hello\nSam", "Hello\nSam"), ("!reply", "nothing to send"), ("!tag", "Tags"), ("!tags list", "Tags"), ("!tag remove greeting", "no tag"),
])
def test_typed_commands(text, expected):
    async def run():
        async with running_bot() as x:
            with patch("discord.ext.tasks.Loop.start"):
                for cog in COGS:
                    await x.bot.load_extension(cog)
            ticket = await x.service.open_ticket(x.user, x.bot.config.department("sales"))
            x.user.send.reset_mock()
            message = dm(x.staff, text)
            message.guild, message.channel = x.guild, x.channel
            with patch("discord.ext.commands.Context.send", AsyncMock()) as send, \
                    patch("discord.ext.commands.Context.reply", AsyncMock()) as reply:
                await x.bot.on_message(message)
                await x.bot.get_cog("Relay").on_message(message)
                await asyncio.sleep(0.05)  # Errors are reported in a separate task
            ticket = await x.db.get_ticket(ticket.id)
            kinds = [m.kind for m in await x.db.messages(ticket.id)]
            if expected == "closed":
                assert ticket.status == "closed" and ticket.close_reason in ("All done", "")
                return
            if expected in ("Alex", "Hello\nSam"):
                assert x.user.send.await_count == 1 and expected in text_of(x.user.send.call_args)
                assert kinds == ["system", "staff"]
                return
            assert not x.user.send.called
            if expected == "note":
                assert kinds == ["system", "note"]
            elif expected == "priority":
                assert ticket.priority == "high"
            else:
                shown = (reply.call_args or send.call_args).kwargs["embed"]
                assert expected in f"{shown.title} {shown.description}"
    asyncio.run(run())


def test_typed_commands_protect_private_details():
    async def run():
        async with running_bot(kind="tickets") as x:
            with patch("discord.ext.tasks.Loop.start"):
                for cog in COGS:
                    await x.bot.load_extension(cog)
            ticket = await x.service.open_ticket(x.user, x.bot.config.department("sales"))
            message = dm(x.staff, "!priority urgent")
            message.guild, message.channel = x.guild, x.channel
            with patch("discord.ext.commands.Context.reply", AsyncMock()) as reply:
                await x.bot.on_message(message)
                await asyncio.sleep(0.05)
            assert "Use /priority" in text_of(reply.call_args)
            assert (await x.db.get_ticket(ticket.id)).priority == "normal"

            message.content, x.staff.roles = "!close", []
            assert not x.bot.is_command(message)
    asyncio.run(run())


def test_no_reference_numbers_are_shown():
    for path in (ROOT / "modmail").rglob("*.py"):
        assert "REF-" not in path.read_text(encoding="utf-8")
    for path in [ROOT / "config.yaml", *(ROOT / "presets").glob("*.yaml")]:
        assert "{ticket}" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("name, options, expected", [
    ("note", {"message": "Private remark"}, "note"), ("reply", {"message": "Hello Sam"}, "sent"), ("priority", {"level": "high"}, "priority"),
    ("close", {}, "modal"), ("close", {"reason": "Done"}, "closed"), ("transfer", {"department": "nope"}, "Unknown department"),
])
def test_slash_commands(name, options, expected):
    async def run():
        async with running_bot() as x:
            with patch("discord.ext.tasks.Loop.start"):
                for cog in COGS:
                    await x.bot.load_extension(cog)
            ticket = await x.service.open_ticket(x.user, x.bot.config.department("sales"))
            command = x.bot.tree.get_command(name)
            interaction = MagicMock(spec=discord.Interaction, client=x.bot, user=x.staff, guild=x.guild,
                                    channel=x.channel, channel_id=TICKET, command=command, extras={}, _baton=None,
                                    data={"id": 1, "name": name, "type": 1}, type=discord.InteractionType.application_command,
                                    id=1, message=None, _cs_command=command, command_failed=False)
            interaction.is_expired.return_value = False
            interaction.response = MagicMock(defer=AsyncMock(), send_message=AsyncMock(), send_modal=AsyncMock())
            interaction.response.is_done.return_value = False
            interaction.delete_original_response = AsyncMock()
            interaction.followup = MagicMock(send=AsyncMock())
            namespace = discord.app_commands.Namespace(interaction, {}, [])
            namespace.__dict__.update(options)
            interaction.namespace = namespace
            await command._invoke_with_namespace(interaction, namespace)
            await asyncio.sleep(0.05)
            ticket = await x.db.get_ticket(ticket.id)
            if expected == "modal":
                interaction.response.send_modal.assert_awaited_once()
            elif expected == "closed":
                assert ticket.status == "closed"
            elif expected == "note":
                assert [m.kind for m in await x.db.messages(ticket.id)] == ["system", "note"]
            elif expected == "sent":
                assert text_of(x.user.send.call_args) == "Hello Sam"
            elif expected == "priority":
                assert ticket.priority == "high"
            else:
                assert expected in text_of(interaction.response.send_message.call_args)
    asyncio.run(run())


@pytest.mark.parametrize("starting, unavailable", [(True, False), (False, True)])
def test_outage_does_not_close_tickets(starting, unavailable):
    async def run():
        async with running_bot() as x:
            with patch("discord.ext.tasks.Loop.start"):
                await x.bot.load_extension("modmail.cogs.relay")
            ticket = await x.service.open_ticket(x.user, x.bot.config.department("sales"))
            del x.channels[TICKET]
            x.bot.is_configured, x.guild.unavailable = not starting, unavailable
            message = dm(x.user, "Hello")
            await x.bot.get_cog("Relay").on_message(message)
            assert (await x.db.get_ticket(ticket.id)).status == "open"
            assert "temporarily unavailable" in text_of(message.reply.call_args)

            x.bot.is_configured, x.guild.unavailable = True, False
            await x.bot.get_cog("Relay").on_message(dm(x.user, "Hello"))
            assert (await x.db.get_ticket(ticket.id)).status == "closed"
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["modmail", "tickets"])
def test_deleted_messages_are_marked(kind):
    async def run():
        async with running_bot(kind=kind) as x:
            with patch("discord.ext.tasks.Loop.start"):
                await x.bot.load_extension("modmail.cogs.relay")
            relay, x.user.display_name = x.bot.get_cog("Relay"), "Sam"
            ticket = await x.service.open_ticket(x.user, x.bot.config.department("sales"))
            messages = [dm(x.user, "Keep this"), dm(x.user, "Remove this")]
            for message in messages:
                if kind == "tickets":
                    message.guild, message.channel = x.guild, x.channel
                await relay.on_message(message)
            copy = MagicMock(embeds=[discord.Embed(description="Remove this")], edit=AsyncMock())
            x.channel.fetch_message = AsyncMock(return_value=copy)
            guild_id = GUILD if kind == "tickets" else None
            await relay.on_raw_message_delete(MagicMock(message_id=messages[1].id, guild_id=guild_id))
            if kind == "modmail":
                embed = copy.edit.call_args.kwargs["embed"]
                assert (embed.title, embed.description) == ("Original message deleted", "Remove this")

            x.user.send.reset_mock()
            await x.service.close(ticket, "Alex", "")
            staff, notes = (f.fp.read().decode() for f in x.logs.send.call_args.kwargs["files"])
            member = x.user.send.call_args_list[0].kwargs["file"].fp.read().decode()
            assert staff == member and member.count("Original message deleted") == 1
            assert "Remove this" in notes and "Remove this" not in member and "Keep this" in member
    asyncio.run(run())


def test_wait_between_tickets():
    async def run():
        async with running_bot() as x:
            department = x.bot.config.department("sales")
            ticket = await x.service.open_ticket(x.user, department)
            with pytest.raises(TicketError, match="already an open"):
                await x.service.open_ticket(x.user, x.bot.config.department("billing"))
            await x.service.close(ticket, "Alex", "")
            with pytest.raises(TicketError, match="recently"):
                await x.service.open_ticket(x.user, department)
            # Staff can still make contact, and the wait ends by itself.
            second = await x.service.open_ticket(x.user, department, opened_by=x.staff)
            await x.service.close(second, "Alex", "")
            await x.db.update_ticket(second.id, created_at=second.created_at - 601)
            assert await x.service.open_ticket(x.user, department)
    asyncio.run(run())


def test_only_chosen_roles_are_pinged():
    async def run():
        async with running_bot() as x:
            sales = x.bot.config.department("sales")
            object.__setattr__(sales, "role_ids", (100, 101))
            roles = {n: MagicMock(id=n, mention=f"<@&{n}>") for n in (100, 101)}
            x.guild.get_role.side_effect = roles.get
            assert set(x.service.ping_text(sales).split()) == {"<@&100>", "<@&101>"}
            object.__setattr__(sales, "ping_role_ids", (101,))
            await x.service.open_ticket(x.user, sales)
            assert x.channel.send.call_args_list[0].kwargs["content"] == "<@&101>"
            overwrites = x.guild.create_text_channel.call_args.kwargs["overwrites"]
            assert roles[100] in overwrites  # Not pinged, but still has access

            object.__setattr__(sales, "ping_role_ids", (999,))
            with pytest.raises(ConfigError, match="ping_role_ids"):
                x.bot.config.check_ready()
    asyncio.run(run())


class History:
    """Stands in for channel.history, honouring the after argument."""

    def __init__(self, messages):
        self.messages = messages

    def __call__(self, *, after=None, limit=None, oldest_first=True):
        async def walk():
            for message in self.messages:
                if isinstance(after, datetime) and message.created_at <= after:
                    continue
                if isinstance(after, discord.Object) and message.id <= after.id:
                    continue
                yield message
        return walk()


def test_restart_keeps_open_tickets():
    async def run():
        async with running_bot() as x:
            first = dm(x.user, "Before the restart")
            ticket = await x.service.open_ticket(x.user, x.bot.config.department("sales"), messages=[first])
            missed = dm(x.user, "While offline")
            x.user.history = History([first, missed, dm(x.staff, "Not from the member")])
            x.guild.text_channels = [x.channel]
            x.channel.send.reset_mock()
            for _ in range(2):  # Discord can report ready more than once
                await x.service.resume()
            assert [text_of(c) for c in x.channel.send.call_args_list] == ["While offline"]
            view = x.channel.get_partial_message.return_value.edit.call_args.kwargs["view"]
            assert "Reply" not in [b.label for b in view.children] and len(view.children) == 3
            assert len(await x.db.open_tickets()) == 1

            # The live copy of a message already caught up on is not repeated.
            await x.service.relay_customer(missed)
            assert x.channel.send.await_count == 1
            await x.service.reply(ticket, x.staff, "Still working")
            assert text_of(x.user.send.call_args) == "Still working"
    asyncio.run(run())


@pytest.mark.parametrize("topic", ["Sales | Member 1", "Sales | Customer 1", "REF-00004 | Sales | Customer 1"])
def test_tickets_are_rebuilt_if_the_database_is_lost(topic):
    async def run():
        async with running_bot() as x:
            start = datetime.now(timezone.utc) - timedelta(hours=1)

            def posted(footer="", author="", text="", title=None, components=(), human=None):
                embed = discord.Embed(description=text, title=title)
                embed.set_footer(text=footer)
                if author:
                    embed.set_author(name=author)
                message = dm(human or MagicMock(id=3, bot=True), text if human else "")
                message.guild, message.embeds, message.components = x.guild, [] if human else [embed], components
                message.created_at = start + timedelta(minutes=message.id % 50)
                return message

            messages = [
                posted(title="sam", components=[1]), posted("Member", "sam", "I need help"),
                posted("Sent to member", "Alex", "Of course"),
                posted("Internal note, not visible to the member", "Alex", "Private remark"),
                posted("Member", "sam", "Withdrawn", title="Original message deleted"),
                posted(text="Staff chat", human=x.staff), posted(text="!close", human=x.staff),
            ]
            for number, message in enumerate(messages):
                message.created_at = start + timedelta(minutes=number)
            x.channel.topic, x.channel.created_at, x.channel.history = topic, start, History(messages)
            x.channel.permissions_for.return_value = discord.Permissions.none()
            public = MagicMock(topic="Sales | Member 1")
            public.permissions_for.return_value = discord.Permissions.all()
            x.guild.text_channels = [public, x.channel]
            offline = dm(x.user, "While offline")
            offline.created_at = datetime.now(timezone.utc)
            x.user.history = History([offline])

            await x.service.resume()
            await x.service.resume()
            (ticket,) = await x.db.open_tickets()
            assert (ticket.user_id, ticket.department, ticket.channel_id) == (1, "sales", TICKET)
            assert ticket.header_id == messages[0].id
            stored = [(m.kind, m.content) for m in await x.db.messages(ticket.id)]
            assert stored == [
                ("customer", "I need help"), ("staff", "Of course"), ("note", "Private remark"),
                ("note", "Withdrawn"), ("note", "Staff chat"), ("customer", "While offline"),
            ]
            await x.service.reply(ticket, x.staff, "Still working")
            await x.service.close(ticket, "Alex", "")
            await x.service.resume()
            assert await x.db.open_tickets() == []  # A closed ticket is not brought back
    asyncio.run(run())
