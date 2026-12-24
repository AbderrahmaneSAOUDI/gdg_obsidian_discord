from __future__ import annotations

import os
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.__main__ import build_bot
from bot.config import Settings, load_settings
from bot.message_clear import (
    ChannelScan,
    ClearReport,
    ScannedMessage,
    ScanResult,
    build_markdown_export,
    delete_selected_messages,
    format_channel_description,
    format_channel_label,
    format_scan_summary,
    sanitize_filename,
    scan_user_messages,
    split_markdown_files,
)
from bot.policy.model import GUILD, ROLES, TECH
from bot.views import CLEAR_BUTTON_CUSTOM_ID, ControlPanel, MemberSelectView
from bot.views.clear_messages import (
    CHANNELS_PER_PAGE,
    ChannelCheckboxModal,
    ClearResultView,
)


def _make_async_iter(items: list[object]):
    async def _gen():
        for item in items:
            yield item

    return _gen()


def _make_member(
    *,
    user_id: int = 99,
    name: str = "staff_user",
    display_name: str = "Staff User",
    administrator: bool = False,
    manage_guild: bool = False,
    role_ids: tuple[int, ...] = (),
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.name = name
    member.display_name = display_name
    member.mention = f"<@{user_id}>"
    member.guild_permissions = discord.Permissions(
        administrator=administrator, manage_guild=manage_guild
    )
    member.roles = [SimpleNamespace(id=rid) for rid in role_ids]
    return member


def _make_interaction(
    *,
    user: MagicMock,
    guild: MagicMock | None = None,
    in_guild: bool = True,
    filesize_limit: int = 8 * 1024 * 1024,
) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    if in_guild:
        interaction.guild = guild or MagicMock(spec=discord.Guild)
        interaction.guild.id = int(GUILD)
        interaction.guild.name = "GDG Ghardaia"
    else:
        interaction.guild = None
    interaction.user = user
    interaction.filesize_limit = filesize_limit
    interaction.client = MagicMock()
    interaction.client.intents = discord.Intents.default()
    interaction.response = MagicMock()
    interaction.response.is_done.return_value = False
    interaction.response.send_message = AsyncMock()
    interaction.response.send_modal = AsyncMock()
    interaction.response.edit_message = AsyncMock()

    def _mark_done(*args: object, **kwargs: object) -> None:
        del args, kwargs
        interaction.response.is_done.return_value = True

    interaction.response.defer = AsyncMock(side_effect=_mark_done)
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


def _make_message(
    msg_id: int,
    author_id: int,
    content: str,
    created_at: datetime,
    *,
    edited_at: datetime | None = None,
    attachments: list[object] | None = None,
    embeds: list[object] | None = None,
    pinned: bool = False,
    reply_to_id: int | None = None,
) -> MagicMock:
    msg = MagicMock(spec=discord.Message)
    msg.id = msg_id
    msg.author = SimpleNamespace(id=author_id)
    msg.content = content
    msg.created_at = created_at
    msg.edited_at = edited_at
    msg.attachments = attachments or []
    msg.embeds = embeds or []
    msg.stickers = []
    msg.pinned = pinned
    msg.reference = SimpleNamespace(message_id=reply_to_id) if reply_to_id else None
    return msg


def _make_text_channel(
    channel_id: int,
    name: str,
    messages: list[MagicMock],
    *,
    category_id: int | None = None,
    view: bool = True,
    history: bool = True,
    manage_messages: bool = True,
) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.name = name
    channel.category_id = category_id
    perms = discord.Permissions(
        view_channel=view,
        read_message_history=history,
        manage_messages=manage_messages,
    )
    channel.permissions_for.return_value = perms
    channel.history.return_value = _make_async_iter(messages)
    partial_map: dict[int, AsyncMock] = {}

    def _get_partial(mid: int) -> AsyncMock:
        if mid not in partial_map:
            pm = AsyncMock()
            pm.id = mid
            partial_map[mid] = pm
        return partial_map[mid]

    channel.get_partial_message.side_effect = _get_partial
    channel.delete_messages = AsyncMock()
    return channel


class MessageExportConfigTests(unittest.TestCase):
    def test_enable_message_export_defaults_false_and_wires_intent(self) -> None:
        with patch.dict(os.environ, {"DISCORD_TOKEN": "tok"}, clear=True):
            settings = load_settings(load_env_file=False)
        self.assertFalse(settings.enable_message_export)
        bot = build_bot(settings)
        self.assertFalse(bot.intents.message_content)

    def test_enable_message_export_true_sets_intent(self) -> None:
        with patch.dict(
            os.environ,
            {"DISCORD_TOKEN": "tok", "ENABLE_MESSAGE_EXPORT": "true"},
            clear=True,
        ):
            settings = load_settings(load_env_file=False)
        self.assertTrue(settings.enable_message_export)
        bot = build_bot(settings)
        self.assertTrue(bot.intents.message_content)

    def test_invalid_enable_message_export_raises(self) -> None:
        with (
            patch.dict(
                os.environ,
                {"DISCORD_TOKEN": "tok", "ENABLE_MESSAGE_EXPORT": "maybe"},
                clear=True,
            ),
            self.assertRaises(ValueError),
        ):
            load_settings(load_env_file=False)


class MessageClearLogicTests(unittest.IsolatedAsyncioTestCase):
    def test_sanitize_filename(self) -> None:
        self.assertEqual(sanitize_filename("alice_dev", 123), "alice_dev.md")
        self.assertEqual(sanitize_filename("Alice Dev / Test!", 123), "Alice_Dev_Test.md")
        self.assertEqual(sanitize_filename("مرحبا 🎉", 456), "user-456.md")

    def test_option_labels_and_descriptions_stay_within_limit(self) -> None:
        long_name = "a" * 130
        scan = ChannelScan(
            channel=MagicMock(),
            channel_id=1,
            channel_name=long_name,
            category_name="c" * 120,
            is_thread=False,
            can_delete=True,
            messages=[
                ScannedMessage(1, 1, long_name, datetime.now(UTC), None, "hi"),
            ],
        )
        label = format_channel_label(scan)
        desc = format_channel_description(scan)
        self.assertLessEqual(len(label), 100)
        self.assertTrue(label.endswith(" (1)"))
        self.assertLessEqual(len(desc), 100)

    async def test_scan_counts_only_target_skips_unreadable_and_includes_threads(self) -> None:
        now = datetime.now(UTC)
        cat = MagicMock(spec=discord.CategoryChannel)
        cat.id = 50
        cat.name = "Dev"

        ch_general = _make_text_channel(
            10,
            "general",
            [
                _make_message(2, 777, "second", now),
                _make_message(1, 777, "first", now - timedelta(minutes=5)),
                _make_message(3, 888, "other user", now),
            ],
            category_id=50,
        )
        ch_readonly = _make_text_channel(
            11,
            "archive",
            [_make_message(4, 777, "old msg", now - timedelta(days=30))],
            manage_messages=False,
        )
        ch_hidden = _make_text_channel(12, "secret", [], view=False, history=False)

        thread = MagicMock(spec=discord.Thread)
        thread.id = 20
        thread.name = "bug-thread"
        thread.parent = ch_general
        thread.permissions_for.return_value = discord.Permissions(
            view_channel=True,
            read_message_history=True,
            manage_messages=True,
        )
        thread.history.return_value = _make_async_iter([_make_message(5, 777, "in thread", now)])

        guild = MagicMock(spec=discord.Guild)
        guild.id = int(GUILD)
        guild.name = "GDG Ghardaia"
        guild.me = _make_member(user_id=1)
        guild.fetch_channels = AsyncMock(return_value=[cat, ch_general, ch_readonly, ch_hidden])
        guild.active_threads = AsyncMock(return_value=[thread])

        target = _make_member(user_id=777, name="alice", display_name="Alice")
        result = await scan_user_messages(guild, target, message_content_enabled=True)

        self.assertEqual(result.total_messages, 4)
        self.assertEqual([c.channel_id for c in result.channels], [10, 11, 20])
        self.assertEqual([m.id for m in result.channels[0].messages], [1, 2])
        self.assertTrue(result.channels[0].can_delete)
        self.assertFalse(result.channels[1].can_delete)
        self.assertTrue(result.channels[2].is_thread)
        self.assertEqual(len(result.skipped_channels), 1)

    async def test_scan_handles_forbidden_active_threads(self) -> None:
        guild = MagicMock(spec=discord.Guild)
        guild.id = int(GUILD)
        guild.name = "GDG Ghardaia"
        guild.me = _make_member(user_id=1)
        guild.fetch_channels = AsyncMock(return_value=[])
        guild.active_threads = AsyncMock(side_effect=discord.Forbidden(MagicMock(), "denied"))

        result = await scan_user_messages(guild, _make_member(user_id=777))
        self.assertEqual(result.total_messages, 0)

    async def test_delete_selected_messages_bulk_single_fallback_and_errors(self) -> None:
        now = datetime.now(UTC)
        ch_bulk = _make_text_channel(10, "bulk-room", [])
        ch_fallback = _make_text_channel(11, "fallback-room", [])
        ch_fallback.delete_messages.side_effect = discord.HTTPException(MagicMock(), "err")
        ch_skip = _make_text_channel(12, "skip-room", [])
        ch_no_perm = _make_text_channel(13, "no-perm", [], manage_messages=False)

        # Make message 202 already deleted (NotFound) and 203 forbidden.
        not_found_pm = AsyncMock()
        not_found_pm.delete.side_effect = discord.NotFound(MagicMock(), "missing")
        forbidden_pm = AsyncMock()
        forbidden_pm.delete.side_effect = discord.Forbidden(MagicMock(), "denied")
        ok_pm = AsyncMock()

        def _fallback_partial(mid: int) -> AsyncMock:
            if mid == 202:
                return not_found_pm
            if mid == 203:
                return forbidden_pm
            return ok_pm

        ch_fallback.get_partial_message.side_effect = _fallback_partial

        scan = ScanResult(
            guild_id=int(GUILD),
            guild_name="GDG",
            target_id=777,
            target_name="alice",
            target_display_name="Alice",
            channels=[
                ChannelScan(
                    ch_bulk,
                    10,
                    "bulk-room",
                    None,
                    False,
                    True,
                    [
                        ScannedMessage(101, 10, "bulk-room", now - timedelta(hours=1), None, "r1"),
                        ScannedMessage(102, 10, "bulk-room", now - timedelta(hours=2), None, "r2"),
                        ScannedMessage(103, 10, "bulk-room", now - timedelta(days=20), None, "old"),
                    ],
                ),
                ChannelScan(
                    ch_fallback,
                    11,
                    "fallback-room",
                    None,
                    False,
                    True,
                    [
                        ScannedMessage(201, 11, "fallback-room", now, None, "ok"),
                        ScannedMessage(202, 11, "fallback-room", now, None, "gone"),
                        ScannedMessage(203, 11, "fallback-room", now, None, "nope"),
                    ],
                ),
                ChannelScan(
                    ch_skip,
                    12,
                    "skip-room",
                    None,
                    False,
                    True,
                    [ScannedMessage(301, 12, "skip-room", now, None, "keep")],
                ),
                ChannelScan(
                    ch_no_perm,
                    13,
                    "no-perm",
                    None,
                    False,
                    False,
                    [ScannedMessage(401, 13, "no-perm", now, None, "locked")],
                ),
            ],
        )

        report = await delete_selected_messages(scan, {10, 11, 13}, reason="audit test", now=now)

        ch_bulk.delete_messages.assert_awaited_once()
        ch_bulk.get_partial_message(103).delete.assert_awaited_once()
        ch_skip.delete_messages.assert_not_awaited()
        ch_no_perm.delete_messages.assert_not_awaited()
        self.assertEqual(report.deleted_count, 4)
        self.assertEqual(report.not_found_count, 1)
        self.assertEqual(report.failed_count, 1)
        self.assertEqual([m.id for m in report.deleted_by_channel[10]], [103, 102, 101])
        self.assertEqual([m.id for m in report.deleted_by_channel[11]], [201])

    def test_build_markdown_export_and_split(self) -> None:
        now = datetime(2026, 12, 24, 9, 30, 0, tzinfo=UTC)
        msg = ScannedMessage(
            id=555,
            channel_id=10,
            channel_name="general",
            created_at=now,
            edited_at=now + timedelta(minutes=1),
            content="Hello world\n# not a heading",
            attachments=(("pic.png", "https://example.com/pic.png", 1234),),
            embeds=("Title — Desc",),
            stickers=("wave",),
            reply_to_id=444,
            pinned=True,
        )
        scan = ScanResult(
            guild_id=int(GUILD),
            guild_name="GDG Ghardaia",
            target_id=777,
            target_name="alice",
            target_display_name="Alice",
            message_content_enabled=False,
        )
        report = ClearReport(
            deleted_by_channel={10: [msg]},
            channel_names={10: "general"},
            not_found_count=1,
            failed_count=2,
        )
        md = build_markdown_export(scan, report, actor_name="mod", actor_id=99, exported_at=now)
        self.assertIn("# Deleted Messages — Alice (@alice)", md)
        self.assertIn("ENABLE_MESSAGE_EXPORT", md)
        self.assertIn("## #general (`10`) — 1 message(s)", md)
        self.assertIn("(edited, pinned, reply to `444`)", md)
        self.assertIn("> Hello world\n> # not a heading", md)
        self.assertIn("- Attachment: [pic.png](https://example.com/pic.png) (1234 bytes)", md)
        self.assertIn("- Embed: Title — Desc", md)
        self.assertIn("- Sticker: wave", md)

        single = split_markdown_files("alice.md", md, 10000)
        self.assertEqual(len(single), 1)
        self.assertEqual(single[0][0], "alice.md")

        parts = split_markdown_files("alice.md", md, 300)
        self.assertGreater(len(parts), 1)
        self.assertTrue(parts[0][0].startswith("alice_part1.md"))
        self.assertEqual(b"".join(data for _, data in parts).decode("utf-8"), md)


class ClearMessagesViewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.settings = Settings(token="dummy", staff_role_ids=frozenset({42}))
        self.staff = _make_member(user_id=99, name="mod", role_ids=(42,))
        self.member = _make_member(user_id=100, name="regular", role_ids=(7,))
        self.tech = _make_member(
            user_id=101,
            name="tech",
            role_ids=(42, int(ROLES[TECH])),
        )

    async def test_control_panel_has_persistent_clear_button(self) -> None:
        panel = ControlPanel(self.settings)
        self.assertTrue(panel.is_persistent())
        self.assertIsNone(panel.timeout)
        button = next(b for b in panel.children if b.custom_id == CLEAR_BUTTON_CUSTOM_ID)
        self.assertLessEqual(len(button.custom_id), 100)

        interaction = _make_interaction(user=self.staff)
        await button.callback(interaction)
        sent = interaction.response.send_message.await_args
        self.assertTrue(sent.kwargs["ephemeral"])
        self.assertIsInstance(sent.kwargs["view"], MemberSelectView)

    async def test_non_staff_dm_and_tech_are_denied(self) -> None:
        view = MemberSelectView(self.settings)
        for user, in_guild in (
            (self.member, True),
            (self.staff, False),
            (self.tech, True),
        ):
            interaction = _make_interaction(user=user, in_guild=in_guild)
            allowed = await view.interaction_check(interaction)
            self.assertFalse(allowed)
            self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])

    async def test_full_single_page_checkbox_flow_exports_md(self) -> None:
        now = datetime.now(UTC)
        ch1 = _make_text_channel(10, "general", [])
        ch2 = _make_text_channel(20, "dev", [])
        scan = ScanResult(
            guild_id=int(GUILD),
            guild_name="GDG Ghardaia",
            target_id=777,
            target_name="alice",
            target_display_name="Alice",
            message_content_enabled=True,
            channels=[
                ChannelScan(
                    ch1,
                    10,
                    "general",
                    "Community",
                    False,
                    True,
                    [
                        ScannedMessage(1, 10, "general", now, None, "msg one"),
                        ScannedMessage(2, 10, "general", now, None, "msg two"),
                    ],
                ),
                ChannelScan(
                    ch2,
                    20,
                    "dev",
                    "Teams",
                    False,
                    True,
                    [ScannedMessage(3, 20, "dev", now, None, "keep me")],
                ),
            ],
        )

        # Step 1: Member selection runs scan and returns ClearResultView.
        member_view = MemberSelectView(self.settings)
        select_interaction = _make_interaction(user=self.staff)
        select_interaction.client.intents.message_content = True
        member_view.member_select._values = [_make_member(user_id=777, name="alice")]
        with patch("bot.views.clear_messages.scan_user_messages", new=AsyncMock(return_value=scan)):
            await member_view.on_select(select_interaction)

        select_interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        summary_call = select_interaction.followup.send.await_args
        self.assertTrue(summary_call.kwargs["ephemeral"])
        result_view: ClearResultView = summary_call.kwargs["view"]
        self.assertIsInstance(result_view, ClearResultView)
        self.assertIn("**#general**: 2 message(s)", summary_call.args[0])
        self.assertIn("**#dev**: 1 message(s)", summary_call.args[0])

        # Step 2: Open checkbox modal and verify CheckboxGroup options are unchecked.
        open_interaction = _make_interaction(user=self.staff)
        await result_view.open_checkboxes(open_interaction)
        modal: ChannelCheckboxModal = open_interaction.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, ChannelCheckboxModal)
        self.assertEqual(len(modal.groups), 1)
        options = modal.groups[0].options
        self.assertEqual([o.label for o in options], ["#general (2)", "#dev (1)"])
        self.assertTrue(all(o.default is False for o in options))

        # Step 3: Empty submit deletes nothing.
        empty_submit = _make_interaction(user=self.staff)
        modal.groups[0]._values = []
        await modal.on_submit(empty_submit)
        self.assertIn("No channels selected", empty_submit.response.send_message.await_args.args[0])
        ch1.delete_messages.assert_not_awaited()

        # Step 4: Check only #general, submit -> deletes #general and sends alice.md.
        submit_interaction = _make_interaction(user=self.staff)
        submit_interaction.guild.fetch_member = AsyncMock(return_value=self.staff)
        captured_files: list[tuple[str, str]] = []

        async def _capture_send(*args: object, **kwargs: object) -> None:
            del args
            for f in kwargs.get("files", ()):
                captured_files.append((f.filename, f.fp.getvalue().decode("utf-8")))

        submit_interaction.followup.send = AsyncMock(side_effect=_capture_send)
        modal.groups[0]._values = ["10"]
        await modal.on_submit(submit_interaction)

        ch1.delete_messages.assert_awaited_once()
        ch2.delete_messages.assert_not_awaited()
        sent = submit_interaction.followup.send.await_args
        self.assertTrue(sent.kwargs["ephemeral"])
        self.assertEqual(len(captured_files), 1)
        filename, exported_text = captured_files[0]
        self.assertEqual(filename, "alice.md")
        self.assertIn("msg one", exported_text)
        self.assertIn("msg two", exported_text)
        self.assertNotIn("keep me", exported_text)

    async def test_multi_page_selection_persists_across_pages(self) -> None:
        now = datetime.now(UTC)
        channels = [
            ChannelScan(
                _make_text_channel(i, f"ch-{i}", []),
                i,
                f"ch-{i}",
                None,
                False,
                True,
                [ScannedMessage(i * 10, i, f"ch-{i}", now, None, f"m{i}")],
            )
            for i in range(1, CHANNELS_PER_PAGE + 6)
        ]
        scan = ScanResult(
            guild_id=int(GUILD),
            guild_name="GDG",
            target_id=777,
            target_name="alice",
            target_display_name="Alice",
            channels=channels,
        )
        view = ClearResultView(self.settings, scan)
        self.assertEqual(view.total_pages, 2)

        modal_p1 = ChannelCheckboxModal(view, 0)
        self.assertEqual(len(modal_p1.groups), 5)
        modal_p1.groups[0]._values = ["1"]
        edit_i1 = _make_interaction(user=self.staff)
        await modal_p1.on_submit(edit_i1)
        self.assertEqual(view.selected_ids, {1})
        edit_i1.response.edit_message.assert_awaited_once()

        next_i = _make_interaction(user=self.staff)
        await view.next_page(next_i)
        self.assertEqual(view.page, 1)

        modal_p2 = ChannelCheckboxModal(view, 1)
        modal_p2.groups[0]._values = [str(CHANNELS_PER_PAGE + 1)]
        edit_i2 = _make_interaction(user=self.staff)
        await modal_p2.on_submit(edit_i2)
        self.assertEqual(view.selected_ids, {1, CHANNELS_PER_PAGE + 1})

        summary = format_scan_summary(
            scan,
            selected_ids=view.selected_ids,
            page=view.page,
            page_size=CHANNELS_PER_PAGE,
        )
        self.assertIn("Selected channels: **2**", summary)
        self.assertLessEqual(len(summary), 2000)

        cancel_i = _make_interaction(user=self.staff)
        await view.cancel(cancel_i)
        self.assertTrue(view.completed)
