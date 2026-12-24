from __future__ import annotations

import logging
import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import discord

from bot.__main__ import build_bot
from bot.config import Settings
from bot.logging_utils import ColorFormatter, colorize_tag, should_use_color
from bot.policy.model import GUILD


class ColorLoggingTests(unittest.TestCase):
    def test_should_use_color_respects_no_color_and_force_color(self) -> None:
        tty = MagicMock()
        tty.isatty.return_value = True
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(should_use_color(tty))
        with patch.dict(os.environ, {"NO_COLOR": "1"}, clear=True):
            self.assertFalse(should_use_color(tty))
        non_tty = MagicMock()
        non_tty.isatty.return_value = False
        with patch.dict(os.environ, {"FORCE_COLOR": "1"}, clear=True):
            self.assertTrue(should_use_color(non_tty))

    def test_formatter_colors_and_plain_mode(self) -> None:
        record = logging.LogRecord(
            name="gdg_bot",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="[JOIN] @alice (1) joined GDG",
            args=(),
            exc_info=None,
        )
        colored = ColorFormatter(use_color=True).format(record)
        plain = ColorFormatter(use_color=False).format(record)
        self.assertIn("\x1b[", colored)
        self.assertIn("[JOIN]", colored)
        self.assertNotIn("\x1b[", plain)
        self.assertIn("[JOIN] @alice (1) joined GDG", plain)
        self.assertEqual(colorize_tag("no tag here"), "no tag here")
        scan_msg = "[SCAN] [1/5] #general: checked 500 msg(s) (found 0 here, 0 total)"
        colored_scan = colorize_tag(scan_msg)
        self.assertIn("\x1b[92m(found 0 here, 0 total)\x1b[0m", colored_scan)
        self.assertIn("msg(s)", colored_scan)
        clear_msg = (
            "[CLEAR] [1/2] #general: deleted msg id=1 (channel 1/2 | 50.0% | left=1 | eta=1s)"
        )
        self.assertIn(
            "\x1b[92m(channel 1/2 | 50.0% | left=1 | eta=1s)\x1b[0m",
            colorize_tag(clear_msg),
        )
        self.assertIn("\x1b[92m(123)\x1b[0m", colorize_tag("user (123)"))
        self.assertIn("\x1b[92m[EXPORT]\x1b[0m", colorize_tag("[EXPORT] Building workbook"))


class ServerEventLoggingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.bot = build_bot(Settings(token="dummy"))

    async def test_logs_guild_events_and_ignores_other_guilds(self) -> None:
        guild = SimpleNamespace(id=int(GUILD), name="GDG")
        other_guild = SimpleNamespace(id=123, name="Other")
        ch = SimpleNamespace(id=10, name="general")

        with (
            patch.object(self.bot, "get_channel", return_value=ch),
            self.assertLogs("gdg_bot", level="INFO") as logs,
        ):
            msg = SimpleNamespace(
                id=55,
                guild=guild,
                channel=ch,
                author=SimpleNamespace(id=7, name="alice"),
                content="secret message body",
                attachments=[],
            )
            await self.bot.on_message(msg)
            await self.bot.on_message(SimpleNamespace(**{**msg.__dict__, "guild": other_guild}))

            await self.bot.on_raw_message_delete(
                SimpleNamespace(guild_id=int(GUILD), channel_id=10, message_id=55)
            )
            await self.bot.on_raw_bulk_message_delete(
                SimpleNamespace(guild_id=int(GUILD), channel_id=10, message_ids={1, 2, 3})
            )
            await self.bot.on_member_remove(SimpleNamespace(guild=guild, name="alice", id=7))
            await self.bot.on_member_update(
                SimpleNamespace(
                    guild=guild,
                    name="alice",
                    id=7,
                    nick=None,
                    roles=[SimpleNamespace(id=1, name="@everyone")],
                ),
                SimpleNamespace(
                    guild=guild,
                    name="alice",
                    id=7,
                    nick="Ali",
                    roles=[
                        SimpleNamespace(id=1, name="@everyone"),
                        SimpleNamespace(id=2, name="Dev"),
                    ],
                ),
            )
            await self.bot.on_voice_state_update(
                SimpleNamespace(guild=guild, name="alice"),
                SimpleNamespace(channel=None),
                SimpleNamespace(channel=SimpleNamespace(name="lounge")),
            )
            await self.bot.on_interaction(
                SimpleNamespace(
                    guild=guild,
                    channel_id=10,
                    user=SimpleNamespace(id=7, name="alice"),
                    data={"custom_id": "gdg:control:clear_messages"},
                    type=discord.InteractionType.component,
                )
            )

        output = "\n".join(logs.output)
        self.assertNotIn("secret message body", output)
        self.assertNotIn("Other", output)
        self.assertIn("[MESSAGE] #general @alice (7)", output)
        self.assertIn("[DELETE] #general message id=55", output)
        self.assertIn("[BULK DELETE] #general deleted 3 message(s)", output)
        self.assertIn("[LEAVE] @alice (7) left GDG", output)
        self.assertIn("+roles: Dev", output)
        self.assertIn("[VOICE] @alice joined #lounge", output)
        self.assertIn("[INTERACTION] gdg:control:clear_messages", output)
