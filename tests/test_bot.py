from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.__main__ import HI_PANEL_TEXT, build_bot
from bot.checks import is_staff, require_staff
from bot.config import Settings, load_settings
from bot.views import HI_BUTTON_CUSTOM_ID, HiView


def _make_member(
    *,
    administrator: bool = False,
    manage_guild: bool = False,
    role_ids: tuple[int, ...] = (),
) -> discord.Member:
    perms = discord.Permissions(administrator=administrator, manage_guild=manage_guild)
    mock_member = MagicMock(spec=discord.Member)
    mock_member.mention = "<@123>"
    mock_member.guild_permissions = perms
    mock_member.roles = [SimpleNamespace(id=rid) for rid in role_ids]
    return mock_member


def _make_interaction(
    *,
    user: object,
    in_guild: bool = True,
    response_done: bool = False,
) -> discord.Interaction:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = MagicMock(spec=discord.Guild) if in_guild else None
    interaction.user = user
    interaction.response = MagicMock()
    interaction.response.is_done.return_value = response_done
    interaction.response.send_message = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


class ConfigTests(unittest.TestCase):
    def test_missing_token_raises(self) -> None:
        with (
            patch.dict(os.environ, {}, clear=True),
            self.assertRaises(ValueError),
        ):
            load_settings(load_env_file=False)

    def test_valid_settings_parse_ids(self) -> None:
        env = {
            "DISCORD_TOKEN": "test-token",
            "GUILD_ID": "12345",
            "STAFF_ROLE_IDS": " 111, 222 , ,333 ",
            "WELCOME_CHANNEL_ID": "999",
        }
        with patch.dict(os.environ, env, clear=True):
            settings = load_settings(load_env_file=False)

        self.assertEqual(settings.token, "test-token")
        self.assertEqual(settings.guild_id, 12345)
        self.assertEqual(settings.staff_role_ids, frozenset({111, 222, 333}))
        self.assertEqual(settings.welcome_channel_id, 999)

    def test_invalid_welcome_channel_id_raises(self) -> None:
        with (
            patch.dict(
                os.environ,
                {"DISCORD_TOKEN": "tok", "WELCOME_CHANNEL_ID": "not-an-id"},
                clear=True,
            ),
            self.assertRaises(ValueError),
        ):
            load_settings(load_env_file=False)

    def test_invalid_guild_id_raises(self) -> None:
        with (
            patch.dict(os.environ, {"DISCORD_TOKEN": "tok", "GUILD_ID": "abc"}, clear=True),
            self.assertRaises(ValueError),
        ):
            load_settings(load_env_file=False)

    def test_non_positive_role_id_raises(self) -> None:
        with (
            patch.dict(os.environ, {"DISCORD_TOKEN": "tok", "STAFF_ROLE_IDS": "0"}, clear=True),
            self.assertRaises(ValueError),
        ):
            load_settings(load_env_file=False)


class StaffCheckTests(unittest.IsolatedAsyncioTestCase):
    def test_is_staff_outside_guild_is_false(self) -> None:
        interaction = _make_interaction(user=_make_member(administrator=True), in_guild=False)
        self.assertFalse(is_staff(interaction, frozenset()))

    def test_is_staff_allows_manage_guild_admin_or_role(self) -> None:
        staff_roles = frozenset({42})
        self.assertTrue(
            is_staff(_make_interaction(user=_make_member(administrator=True)), staff_roles)
        )
        self.assertTrue(
            is_staff(_make_interaction(user=_make_member(manage_guild=True)), staff_roles)
        )
        self.assertTrue(
            is_staff(_make_interaction(user=_make_member(role_ids=(7, 42))), staff_roles)
        )
        self.assertFalse(is_staff(_make_interaction(user=_make_member(role_ids=(7,))), staff_roles))

    async def test_require_staff_sends_ephemeral_denial(self) -> None:
        interaction = _make_interaction(user=_make_member(role_ids=(7,)))
        allowed = await require_staff(interaction, frozenset({42}))
        self.assertFalse(allowed)
        interaction.response.send_message.assert_awaited_once_with(
            "Only server staff can use this action.",
            ephemeral=True,
        )


class HiBotTests(unittest.IsolatedAsyncioTestCase):
    async def test_hi_view_is_persistent_and_greets_ephemerally(self) -> None:
        view = HiView()
        self.assertIsNone(view.timeout)
        self.assertTrue(view.is_persistent())
        self.assertEqual(len(view.children), 1)
        button = view.children[0]
        self.assertIsInstance(button, discord.ui.Button)
        self.assertEqual(button.custom_id, HI_BUTTON_CUSTOM_ID)

        interaction = _make_interaction(user=_make_member())
        await button.callback(interaction)
        interaction.response.send_message.assert_awaited_once_with(
            "Hi, <@123>! 👋 Welcome to GDG Ghardaia.",
            ephemeral=True,
        )

    async def test_build_bot_registers_hi_command_with_default_intents(self) -> None:
        bot = build_bot(Settings(token="test-token"))
        self.assertFalse(bot.intents.message_content)
        self.assertFalse(bot.intents.members)
        self.assertFalse(bot.intents.presences)
        commands = {cmd.name for cmd in bot.tree.get_commands()}
        self.assertEqual(commands, {"hi", "panel"})

    async def test_on_ready_posts_hi_once_to_welcome_channel(self) -> None:
        channel = MagicMock(spec=discord.TextChannel)
        channel.send = AsyncMock()
        bot = build_bot(Settings(token="test-token", welcome_channel_id=555))

        with (
            patch.object(bot, "get_channel", return_value=channel) as get_channel,
            patch.object(bot, "fetch_channel", new=AsyncMock()) as fetch_channel,
        ):
            await bot.on_ready()
            await bot.on_ready()

        get_channel.assert_called_once_with(555)
        fetch_channel.assert_not_awaited()
        channel.send.assert_awaited_once()
        args, kwargs = channel.send.call_args
        self.assertEqual(args[0], HI_PANEL_TEXT)
        self.assertIsInstance(kwargs["view"], HiView)

    async def test_on_ready_fetches_welcome_channel_when_not_cached(self) -> None:
        channel = MagicMock(spec=discord.TextChannel)
        channel.send = AsyncMock()
        bot = build_bot(Settings(token="test-token", welcome_channel_id=777))

        with (
            patch.object(bot, "get_channel", return_value=None),
            patch.object(bot, "fetch_channel", new=AsyncMock(return_value=channel)) as fetch,
        ):
            await bot.on_ready()

        fetch.assert_awaited_once_with(777)
        channel.send.assert_awaited_once()

    async def test_on_ready_skips_welcome_when_unset(self) -> None:
        bot = build_bot(Settings(token="test-token"))

        with (
            patch.object(bot, "get_channel") as get_channel,
            patch.object(bot, "fetch_channel", new=AsyncMock()) as fetch_channel,
        ):
            await bot.on_ready()

        get_channel.assert_not_called()
        fetch_channel.assert_not_awaited()

    async def test_on_ready_handles_forbidden_send(self) -> None:
        channel = MagicMock(spec=discord.TextChannel)
        forbidden = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Access")
        channel.send = AsyncMock(side_effect=forbidden)
        bot = build_bot(Settings(token="test-token", welcome_channel_id=888))

        with (
            patch.object(bot, "get_channel", return_value=channel),
            self.assertLogs("gdg_bot", level="ERROR") as logs,
        ):
            await bot.on_ready()

        self.assertTrue(any("WELCOME_CHANNEL_ID=888" in line for line in logs.output))
