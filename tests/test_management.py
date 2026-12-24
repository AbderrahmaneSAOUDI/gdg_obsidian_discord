from __future__ import annotations

import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.__main__ import build_bot
from bot.config import Settings, load_settings
from bot.policy.model import GUILD
from bot.views.control import ControlPanel, Directory, NameModal
from bot.workspaces import Preset, Problem, Request, access, preview


def make_role(id_: int) -> discord.Role:
    group = MagicMock(spec=discord.Role)
    group.id = id_
    group.managed = False
    group.mention = f"<@&{id_}>"
    group.is_default.return_value = id_ == 1
    return group


def make_channel(kind: type, id_: int, name: str, parent: int | None = None) -> MagicMock:
    channel = MagicMock(spec=kind)
    channel.id = id_
    channel.category_id = parent
    channel.name = name
    channel.mention = f"<#{id_}>"
    channel.overwrites = {}
    channel.permissions_for.return_value = discord.Permissions.all()
    return channel


class ManagementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        with patch.dict(
            os.environ,
            dict(
                DISCORD_TOKEN="dummy",
                DEV_ROLE_ID="2",
                MEDIA_ROLE_ID="3",
                STAFF_ROLE_IDS="4",
                MEMBER_ROLE_ID="5",
            ),
            clear=True,
        ):
            self.settings = load_settings(load_env_file=False)
        self.roles = {n: make_role(n) for n in range(1, 6)}
        self.guild = MagicMock(spec=discord.Guild)
        self.guild.id = int(GUILD)
        self.guild.default_role = self.roles[1]
        self.guild.get_role.side_effect = self.roles.get
        self.guild.me = MagicMock(spec=discord.Member)
        self.guild.me.id = 10
        self.guild.me.guild_permissions = discord.Permissions.all()
        self.guild.fetch_channels.return_value = []
        self.guild.create_category.return_value.mention = "<#20>"
        self.guild.create_text_channel.return_value.mention = "<#21>"
        self.guild.create_voice_channel.return_value.mention = "<#22>"
        self.workspace = Request("workspace", preset=Preset.DEPARTMENT, teams=("Dev",))
        self.i = MagicMock(spec=discord.Interaction)
        self.i.guild = self.guild
        self.i.user = MagicMock(spec=discord.Member)
        self.i.user.id = 99
        self.i.user.roles = []
        self.i.user.guild_permissions = discord.Permissions.none()
        self.i.response.is_done.return_value = False
        self.i.response.send_message = AsyncMock()
        self.i.response.defer = AsyncMock()
        self.i.followup.send = AsyncMock()

    def test_invalid_config(self) -> None:
        for value in ("-1", "oops", "4"):
            with (
                patch.dict(
                    os.environ,
                    {"DISCORD_TOKEN": "dummy", "DEV_ROLE_ID": value, "STAFF_ROLE_IDS": "4"},
                    clear=True,
                ),
                self.assertRaises(ValueError),
            ):
                load_settings(load_env_file=False)

    async def test_panels_and_gate(self) -> None:
        bot = build_bot(self.settings)
        await bot.setup_hook()
        ids = [b.custom_id for v in bot.persistent_views for b in v.children]
        for view in (ControlPanel(self.settings), Directory(self.settings)):
            self.assertTrue(view.is_persistent())
            self.assertIsNone(view.timeout)
            for item in view.children:
                self.assertIn(item.custom_id, ids)
                self.assertLessEqual(len(item.custom_id), 100)
        for action in ("departments", "categories", "channels", "permissions"):
            self.assertNotIn(f"gdg:control:{action}", ids)
        self.assertIn("gdg:directory:dev", ids)
        panel = ControlPanel(self.settings)
        self.assertFalse(await panel.interaction_check(self.i))

    async def test_department_button_disabled_policy_is_private_and_read_only(self) -> None:
        self.i.user.roles = [self.roles[4]]
        panel = ControlPanel(self.settings)
        button = next(item for item in panel.children if item.custom_id == "gdg:departments:update")
        await button.callback(self.i)
        self.assertIn("معطلة", self.i.response.send_message.await_args.args[0])
        self.assertTrue(self.i.response.send_message.await_args.kwargs["ephemeral"])
        self.guild.fetch_channels.assert_not_called()
        self.assertTrue(self.i.response.send_message.await_args.kwargs["ephemeral"])
        self.i.user.roles = [self.roles[4]]
        self.assertTrue(await panel.interaction_check(self.i))
        self.i.guild = None
        self.assertFalse(await panel.interaction_check(self.i))

    async def test_modal_rechecks_staff(self) -> None:
        modal = NameModal(self.settings, Request("category"))
        await modal.on_submit(self.i)
        self.i.response.send_message.assert_awaited_once()
        self.guild.fetch_channels.assert_not_called()

    async def test_directory_filters_links(self) -> None:
        cat = make_channel(discord.CategoryChannel, 11, "Dev")
        cat.channels = [make_channel(discord.TextChannel, n, "test", 11) for n in (12, 13)]
        cat.channels[1].permissions_for.return_value = discord.Permissions.none()
        self.guild.categories = [cat]
        directory = Directory(self.settings)
        await directory.children[-1].callback(self.i)
        sent = self.i.response.send_message.await_args
        self.assertTrue(sent.kwargs["ephemeral"])
        self.assertIn("<#12>", sent.args[0])
        self.assertNotIn("<#13>", sent.args[0])

    def test_all_presets(self) -> None:
        for preset, teams, expected in (
            (Preset.EVERYONE, (), set()),
            (Preset.MEMBERS, (), {5}),
            (Preset.STAFF, (), set()),
            (Preset.DEPARTMENT, ("Dev",), {2}),
            (Preset.ANNOUNCEMENT, ("Dev",), {2}),
            (Preset.COLLABORATION, ("Dev", "Media"), {2, 3}),
        ):
            rules = access(
                self.guild, self.settings, Request("category", preset=preset, teams=teams)
            )
            self.assertEqual({t.id for t in rules}, expected | {1, 4, 10})
            self.assertEqual(rules[self.roles[1]].view_channel, preset == Preset.EVERYONE)
            self.assertTrue(rules[self.roles[4]].send_messages)
            for rid in expected:
                self.assertEqual(
                    rules[self.roles[rid]].send_messages, preset != Preset.ANNOUNCEMENT
                )
        with self.assertRaises(Problem):
            access(self.guild, Settings(""), self.workspace)

    async def test_workspace_partial_retry(self) -> None:
        plan = await preview(self.guild, self.settings, self.workspace)
        self.assertEqual(len(plan.create), 6)
        self.guild.create_category.assert_not_called()
        cat = make_channel(discord.CategoryChannel, 11, "Dev")
        cat.overwrites = plan.rules
        self.guild.create_category.return_value = cat
        ann = make_channel(discord.TextChannel, 12, "announcements", 11)
        ann.overwrites = plan.announcements
        self.guild.create_text_channel.side_effect = [ann, discord.Forbidden(MagicMock(), "denied")]
        self.assertFalse(hasattr(plan, "apply"))
        self.assertFalse(ann.overwrites[self.roles[2]].send_messages)
        self.guild.fetch_channels.return_value = [cat, ann]
        retry = await preview(self.guild, self.settings, self.workspace)
        self.assertEqual(len(retry.create), 4)
        self.assertIn("unsynced", retry.summary)
        self.guild.create_text_channel.side_effect = None
        self.guild.create_category.assert_not_awaited()
        self.guild.create_voice_channel.assert_not_awaited()
        cat.overwrites = {}
        with self.assertRaises(Problem):
            await preview(self.guild, self.settings, self.workspace)

    async def test_category_permissions_and_duplicates(self) -> None:
        cat = make_channel(discord.CategoryChannel, 11, "Dev")
        child = make_channel(discord.TextChannel, 12, "general", 11)
        self.guild.fetch_channels.return_value = [cat, child]
        for req in (Request("category", "dev"), Request("text", "GENERAL", 11)):
            with self.assertRaises(Problem):
                await preview(self.guild, self.settings, req)
        plan = await preview(self.guild, self.settings, Request("permissions", target=11))
        self.assertIn("synced, affected", plan.summary)
        self.assertFalse(hasattr(plan, "apply"))
        cat.edit.assert_not_awaited()
        child.edit.assert_not_called()
        cat.permissions_for.return_value = discord.Permissions.none()
        with self.assertRaises(Problem):
            await preview(self.guild, self.settings, Request("voice", "meeting", 11))

    async def test_staff_button_flow_and_cancel(self) -> None:
        self.i.user.roles = [self.roles[4]]
        self.guild.categories = []
        panel = ControlPanel(self.settings)
        self.assertTrue(await panel.interaction_check(self.i))
        directory = Directory(self.settings, staff=True)
        self.assertTrue(await directory.interaction_check(self.i))
        await directory.children[-1].callback(self.i)
        menu = self.i.response.send_message.await_args.kwargs["view"]
        self.assertTrue(await menu.interaction_check(self.i))
        self.i.response.is_done.return_value = True
        await menu.children[0].callback(self.i)
        self.i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.assertIn("preview only", self.i.followup.send.await_args.args[0])
        self.assertNotIn("view", self.i.followup.send.await_args.kwargs)
        self.guild.create_category.assert_not_called()
