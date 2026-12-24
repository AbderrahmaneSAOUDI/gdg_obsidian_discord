from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.__main__ import build_bot
from bot.checks import is_staff, require_staff
from bot.config import Settings, load_settings
from bot.policy.model import GUILD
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
    if in_guild:
        interaction.guild.id = int(GUILD)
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
            "GUILD_ID": GUILD,
            "STAFF_ROLE_IDS": " 111, 222 , ,333 ",
            "WELCOME_CHANNEL_ID": "999",
        }
        with patch.dict(os.environ, env, clear=True):
            settings = load_settings(load_env_file=False)

        self.assertEqual(settings.token, "test-token")
        self.assertEqual(settings.guild_id, int(GUILD))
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

    async def test_button_only_client_with_default_intents(self) -> None:
        bot = build_bot(Settings(token="test-token"))
        self.assertFalse(bot.intents.message_content)
        self.assertFalse(bot.intents.members)
        self.assertFalse(bot.intents.presences)
        self.assertFalse(hasattr(bot, "tree"))
        self.assertFalse(hasattr(bot, "process_commands"))

    async def test_ready_and_setup_are_read_only_without_welcome_channel(self) -> None:
        bot = build_bot(
            Settings(
                "dummy",
                enable_policy=True,
                staff_channel_id=12,
                directory_channel_id=13,
                welcome_channel_id=None,
            )
        )
        with patch.object(bot, "http") as http:
            await bot.setup_hook()
            await bot.on_ready()
            await bot.on_ready()
        self.assertEqual(http.mock_calls, [])
        self.assertEqual(len(bot.persistent_views), 3)
        self.assertFalse(bot.tree.get_commands())
        (group,) = bot.tree.get_commands(guild=discord.Object(int(GUILD)))
        self.assertTrue(group.guild_only)
        self.assertTrue(group.default_permissions.manage_guild)
        self.assertEqual(
            {c.name for c in group.commands},
            {"audit", "plan", "apply", "verify", "approve", "rollback", "membership"},
        )

    async def test_on_ready_posts_control_panel_once_to_welcome_channel(self) -> None:
        from bot.views import ControlPanel

        bot = build_bot(Settings("dummy", welcome_channel_id=14))
        channel = MagicMock(spec=discord.TextChannel)
        channel.guild = MagicMock(spec=discord.Guild)
        channel.guild.id = int(GUILD)
        channel.send = AsyncMock()

        with patch.object(bot, "get_channel", return_value=channel):
            await bot.on_ready()
            await bot.on_ready()

        channel.send.assert_awaited_once()
        kwargs = channel.send.await_args.kwargs
        self.assertIsInstance(kwargs["view"], ControlPanel)

    async def test_on_ready_rejects_welcome_channel_in_other_guild(self) -> None:
        bot = build_bot(Settings("dummy", welcome_channel_id=14))
        channel = MagicMock(spec=discord.TextChannel)
        channel.guild = MagicMock(spec=discord.Guild)
        channel.guild.id = 999
        channel.send = AsyncMock()

        with (
            patch.object(bot, "get_channel", return_value=channel),
            self.assertLogs("gdg_bot", level="WARNING"),
        ):
            await bot.on_ready()

        channel.send.assert_not_awaited()

    def test_reject_other_guild(self) -> None:
        with (
            patch.dict(os.environ, {"DISCORD_TOKEN": "test", "GUILD_ID": "1"}, clear=True),
            self.assertRaises(ValueError),
        ):
            load_settings(load_env_file=False)


class SingleInstanceTests(unittest.TestCase):
    def test_second_start_exits_before_login_and_restart_releases_lock(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from bot.__main__ import main

        with (
            TemporaryDirectory() as home,
            patch("bot.__main__.Path.home", return_value=Path(home)),
            patch("bot.__main__.load_settings", return_value=Settings("dummy")),
            patch("bot.__main__.build_bot") as build,
        ):

            def second_start(*args: object, **kwargs: object) -> None:
                with (
                    self.assertLogs("gdg_bot", level="ERROR"),
                    self.assertRaises(SystemExit) as error,
                ):
                    main()
                self.assertEqual(error.exception.code, 1)

            build.return_value.run.side_effect = second_start
            main()
            build.assert_called_once()
            build.return_value.run.side_effect = None
            main()
            self.assertEqual(build.call_count, 2)
