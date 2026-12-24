from __future__ import annotations

import io
import os
import tempfile
import unittest
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zipfile import ZipFile

import discord

from bot.__main__ import build_bot
from bot.config import Settings, load_settings
from bot.inventory import export_inventory, save_inventory
from bot.policy.model import GUILD
from bot.views import ControlPanel


class InventoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.guild = MagicMock(spec=discord.Guild)
        self.guild.id = int(GUILD)
        self.guild.owner_id = 555
        self.guild.name = "GDG"
        role = MagicMock(spec=discord.Role)
        role.id = 111
        role.name = "Dev"
        role.permissions = discord.Permissions(manage_channels=True)
        role.position = 2
        role.managed = False
        self.guild.fetch_roles.return_value = [role]
        cat = MagicMock(spec=discord.CategoryChannel)
        cat.id = 1
        cat.category_id = None
        cat.name = "Development"
        cat.position = 0
        cat.type = discord.ChannelType.category
        cat.overwrites = {role: discord.PermissionOverwrite(view_channel=True)}
        text = MagicMock(spec=discord.TextChannel)
        text.id = 2
        text.category_id = 1
        text.name = "general"
        text.type = discord.ChannelType.text
        text.position = 1
        text.overwrites = {
            discord.Object(id=1234567890123456789, type=discord.User): discord.PermissionOverwrite(
                send_messages=False
            )
        }
        self.guild.fetch_channels.return_value = [cat, text]
        self.member = SimpleNamespace(
            id=1234567890123456789,
            display_name="=1+2",
            name="testuser",
            roles=[role],
            bot=False,
            joined_at=None,
            guild_permissions=discord.Permissions(manage_guild=True),
        )
        self.guild.fetch_members.return_value.__aiter__.return_value = [self.member]

    async def test_full_workbook(self) -> None:
        data, status = await export_inventory(self.guild, True)
        self.guild.fetch_members.assert_called_once_with(limit=None)
        self.assertIn("Members including bots: 1", status)
        with ZipFile(io.BytesIO(data)) as book:
            self.assertIsNone(book.testzip())
            for name in (
                "Roles",
                "Members",
                "Categories",
                "Channels",
                "Permissions",
                "Role assignments",
                "Overview",
            ):
                self.assertIn(name, book.read("xl/workbook.xml").decode())
            strings = book.read("xl/sharedStrings.xml").decode()
            for value in (
                "=1+2",
                "testuser",
                "1234567890123456789",
                "Development",
                "general",
                "Dev",
                "manage_channels",
                "view_channel",
                "send_messages",
            ):
                self.assertIn(value, strings)
            self.assertNotIn(b"<f>", book.read("xl/worksheets/sheet2.xml"))
            self.assertNotIn("Unresolved", strings)

    async def test_disabled_or_failed_fetch_never_uses_cached_members(self) -> None:
        async def failed(*, limit: int | None) -> AsyncIterator[SimpleNamespace]:
            yield self.member
            raise discord.ClientException("incomplete")

        data, status = await export_inventory(self.guild, False)
        self.guild.fetch_members.assert_not_called()
        self.assertIn("omitted", status)
        self.guild.fetch_members = failed
        with self.assertLogs("bot.inventory", level="ERROR"):
            data, status = await export_inventory(self.guild, True)
        self.assertIn("failed", status)
        with ZipFile(io.BytesIO(data)) as book:
            self.assertNotIn(b"testuser", book.read("xl/sharedStrings.xml"))

    async def test_private_attachment_and_revocation(self) -> None:
        i = MagicMock(spec=discord.Interaction)
        i.guild = self.guild
        i.user = MagicMock(spec=discord.Member)
        i.user.guild_permissions = discord.Permissions(manage_guild=True)
        i.user.roles = []
        i.response.defer = AsyncMock()
        i.response.is_done.return_value = True
        i.followup.send = AsyncMock()
        i.filesize_limit = 1000000
        panel = ControlPanel(Settings("dummy"))
        self.assertTrue(await panel.interaction_check(i))
        button = next(b for b in panel.children if b.custom_id == "gdg:control:export")
        self.guild.fetch_member.return_value = self.member
        with patch(
            "bot.views.control.save_inventory", return_value=Path("server_exports/test.xlsx")
        ):
            await button.callback(i)
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        sent = i.followup.send.await_args.kwargs
        self.assertTrue(sent["ephemeral"])
        self.assertEqual(sent["file"].filename, f"gdg-{GUILD}.xlsx")
        self.member.guild_permissions = discord.Permissions.none()
        await button.callback(i)
        self.assertNotIn("file", i.followup.send.await_args.kwargs)
        i.filesize_limit = 1
        self.member.guild_permissions = discord.Permissions(manage_guild=True)
        with patch(
            "bot.views.control.save_inventory", return_value=Path("server_exports/test.xlsx")
        ):
            await button.callback(i)
        self.assertIn("upload limit", i.followup.send.await_args.args[0])

    def test_saved_workbooks_are_private_and_do_not_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "exports"
            first = save_inventory(b"first", 123, directory)
            second = save_inventory(b"second", 123, directory)
            self.assertNotEqual(first, second)
            self.assertEqual(first.read_bytes(), b"first")
            self.assertEqual(second.read_bytes(), b"second")
            self.assertEqual(first.stat().st_mode & 0o777, 0o600)

    def test_member_intent_opt_in(self) -> None:
        with patch.dict(
            os.environ, {"DISCORD_TOKEN": "dummy", "ENABLE_MEMBER_EXPORT": "true"}, clear=True
        ):
            bot = build_bot(load_settings(load_env_file=False))
            self.assertTrue(bot.intents.members)
            self.assertFalse(bot.intents.message_content)
            self.assertFalse(bot.intents.presences)
            os.environ["ENABLE_MEMBER_EXPORT"] = "sometimes"
            with self.assertRaises(ValueError):
                load_settings(load_env_file=False)

    async def test_unknown_channel_keeps_other_channels_and_overrides(self) -> None:
        from bot.channels import UnknownChannel, fetch_channels

        self.guild.fetch_channels.side_effect = discord.InvalidData("Unknown channel")
        self.guild.get_role.return_value = None
        raw = AsyncMock(
            return_value=[
                {"id": "200", "type": 4, "name": "Development", "position": 0},
                {
                    "id": "201",
                    "type": 20,
                    "name": "special",
                    "parent_id": "200",
                    "position": 1,
                    "permission_overwrites": [
                        {"id": "123", "type": 0, "allow": "0", "deny": "1024"}
                    ],
                },
            ]
        )
        self.guild._state = SimpleNamespace(http=SimpleNamespace(get_all_guild_channels=raw))
        with self.assertLogs("bot.channels", level="WARNING"):
            category, unknown = await fetch_channels(self.guild)
        self.assertIsInstance(category, discord.CategoryChannel)
        self.assertIsInstance(unknown, UnknownChannel)
        self.assertEqual(unknown.category_id, category.id)
        self.assertEqual(unknown.type, "Unknown (20)")
        self.assertFalse(next(iter(unknown.overwrites.values())).view_channel)
        with self.assertLogs("bot.channels", level="WARNING"):
            data, _ = await export_inventory(self.guild, False)
        with ZipFile(io.BytesIO(data)) as book:
            strings = book.read("xl/sharedStrings.xml")
            for value in (b"Unknown (20)", b"special", b"view_channel", b"Development"):
                self.assertIn(value, strings)

    async def test_export_lost_acknowledgement_does_not_retry_or_build(self) -> None:
        panel = ControlPanel(Settings("dummy"))
        i = MagicMock(spec=discord.Interaction)
        i.guild = self.guild
        i.user = MagicMock(spec=discord.Member)
        i.user.guild_permissions = discord.Permissions(manage_guild=True)
        i.user.roles = []
        i.response.is_done.return_value = False
        i.response.send_message = AsyncMock()
        i.followup.send = AsyncMock()
        button = next(b for b in panel.children if b.custom_id == "gdg:control:export")
        for code in (10062, 40060):
            error = discord.HTTPException(
                MagicMock(status=400), {"code": code, "message": "failed"}
            )
            i.response.defer = AsyncMock(side_effect=error)
            with self.assertLogs("bot.views.control", level="WARNING"):
                await panel._scheduled_task(button, i)
            i.response.defer.assert_awaited_once()
            i.response.send_message.assert_not_awaited()
            i.followup.send.assert_not_awaited()
            self.guild.fetch_roles.assert_not_awaited()

    async def test_stalled_export_returns_private_timeout_and_releases_lock(self) -> None:
        import asyncio

        from bot.views.control import EXPORT_LOCK

        panel = ControlPanel(Settings("dummy"))
        i = MagicMock(spec=discord.Interaction)
        i.guild = self.guild
        i.user = MagicMock(spec=discord.Member)
        i.user.guild_permissions = discord.Permissions(manage_guild=True)
        i.user.roles = []
        i.response.defer = AsyncMock()
        i.response.is_done.return_value = True
        i.followup.send = AsyncMock()

        async def stalled(*args: object) -> tuple[bytes, str]:
            await asyncio.Event().wait()
            return b"", ""

        with (
            patch("bot.views.control.export_inventory", stalled),
            patch("bot.views.control.EXPORT_TIMEOUT_SECONDS", 0.01),
            self.assertLogs("bot.views.control", level="INFO") as logs,
        ):
            await panel.export(i)
        self.assertIn("timed out", i.followup.send.await_args.args[0])
        self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])
        self.assertFalse(EXPORT_LOCK.locked())
        self.assertTrue(any("[EXPORT] Inventory timed out" in line for line in logs.output))

    async def test_incomplete_roster_and_exact_masks(self) -> None:
        self.guild.member_count = 2
        channel = self.guild.fetch_channels.return_value[1]
        mask = 1 << 60
        channel._overwrites = [
            SimpleNamespace(is_role=lambda: False, id=self.member.id, allow=mask, deny=2048)
        ]
        with self.assertLogs("bot.inventory", level="ERROR"):
            data, status = await export_inventory(self.guild, True)
        assert "omitted" in status
        with ZipFile(io.BytesIO(data)) as book:
            strings = book.read("xl/sharedStrings.xml").decode()
            assert str(mask) in strings
            assert "testuser" not in strings
