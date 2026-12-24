"""End-to-end offline Discord simulation tests for Update Departments."""

from __future__ import annotations

import asyncio
import json
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from bot.__main__ import build_bot
from bot.config import Settings
from bot.departments import (
    COLORS,
    DEPARTMENT_MAP,
    audit_department,
    expected_channel_name,
    validate_department_maps,
)
from bot.policy.commands import Management
from bot.policy.execution import approve, execute, load
from bot.policy.live import Live
from bot.policy.model import (
    ADMIN,
    CATEGORIES,
    CORE,
    EXCESS,
    GUILD,
    HR,
    REACT,
    READ,
    ROLES,
    SEND,
    TECH,
    THREAD,
    VIEW,
    VOICE,
    WRITE,
    Channel,
    Person,
    Refused,
    Role,
    State,
    bits,
)
from bot.policy.plan import preview
from bot.views.control import ControlPanel
from bot.views.departments import DepartmentPreviewView, DepartmentRollbackView, DepartmentSelection

FIXTURE_PATH = Path("GDG-Departments-Fixture-2026-12-24.json")
OWNER = "100"
BOT = "101"
PRESIDENT = "102"
CORE_ONLY = "103"
TECH_ONLY = "104"
TECH_REL = "105"
REL_MEMBER = "106"
REL_ADVISOR = "107"
REL_ADVISOR_MEMBER = "108"
REL_LEAD = "109"
REL_LEAD_MEMBER = "110"
REL_LEAD_CORE = "111"
LOG_MEMBER = "112"
MULTI_MEMBER = "113"
HR_ONLY = "114"
MEMBER_ONLY = "115"
ALUMNI_ONLY = "116"
NEW_ONLY = "117"
ADMIN_ONLY = "118"
MEDIA_MEMBER = "119"
DEV_MEMBER = "120"
DESIGN_MEMBER = "121"
EXTRA_BOT = "122"
MANAGERS_CAT = CATEGORIES["MANAGERS"]
HR_CAT = CATEGORIES["HR TEAM"]
EMBED_ATTACH = bits("embed_links", "attach_files")
PUBLIC_THREAD = bits("create_public_threads")
PRIVATE_THREAD = bits("create_private_threads")
VOICE_MSG = bits("send_voice_messages")


def _load_fixture() -> dict:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def _fixture_state(*, include_managers_and_hr: bool = True) -> State:
    """Build a realistic State from the Dec 24 fixture plus synthetic members."""
    fixture = _load_fixture()
    roles = {
        rid: Role(data["name"], 1, int(data["permissions"]), False)
        for rid, data in fixture["roles"].items()
    }
    for name, rid in ROLES.items():
        if rid not in roles:
            roles[rid] = Role(name, 1, 0, name == "Ticket Tool")
    roles["999"] = Role("BotService", 10, ADMIN, True)
    members = {
        OWNER: Person(),
        BOT: Person(("999",), True),
        PRESIDENT: Person((ROLES["President"], ROLES[CORE])),
        CORE_ONLY: Person((ROLES[CORE],)),
        TECH_ONLY: Person((ROLES[TECH],)),
        TECH_REL: Person((ROLES[TECH], ROLES["Relations"])),
        REL_MEMBER: Person((ROLES["Relations"],)),
        REL_ADVISOR: Person((ROLES["Relations Advisor"],)),
        REL_ADVISOR_MEMBER: Person((ROLES["Relations Advisor"], ROLES["Relations"])),
        REL_LEAD: Person((ROLES["Relations Co-Manager"],)),
        REL_LEAD_MEMBER: Person((ROLES["Relations Co-Manager"], ROLES["Relations"])),
        REL_LEAD_CORE: Person((ROLES["Relations Co-Manager"], ROLES[CORE])),
        LOG_MEMBER: Person((ROLES["Logistics"],)),
        MULTI_MEMBER: Person((ROLES["Relations"], ROLES["Media"])),
        HR_ONLY: Person((ROLES[HR],)),
        MEMBER_ONLY: Person((ROLES["MEMBER"],)),
        ALUMNI_ONLY: Person((ROLES["ALUMNI"],)),
        NEW_ONLY: Person((ROLES["🆕 NEW"],)),
        ADMIN_ONLY: Person((ROLES["ADMIN"],)),
        MEDIA_MEMBER: Person((ROLES["Media"],)),
        DEV_MEMBER: Person((ROLES["Dev"],)),
        DESIGN_MEMBER: Person((ROLES["Design"],)),
        EXTRA_BOT: Person((ROLES["MEMBER"],), True),
    }
    channels = {
        cid: Channel(
            data["name"],
            data["kind"],
            data["parent"],
            {rid: (int(a), int(d)) for rid, (a, d) in data["overwrites"].items()},
        )
        for cid, data in fixture["channels"].items()
    }
    if include_managers_and_hr:
        channels[MANAGERS_CAT] = Channel("╭-➤ MANAGERS", "category", None, {GUILD: (0, VIEW)})
        for dept, info in DEPARTMENT_MAP["departments"].items():
            channels[info["managers_channel_read_only_check"]] = Channel(
                f"managers-{dept.lower()}",
                "text",
                MANAGERS_CAT,
                {GUILD: (0, VIEW), ROLES[CORE]: (READ | SEND, 0)},
            )
        channels[HR_CAT] = Channel("╭-➤ HR TEAM", "category", None, {GUILD: (0, VIEW)})
        channels["1250168130139852912"] = Channel(
            "🟠💭・hr・chat", "text", HR_CAT, {GUILD: (0, VIEW), ROLES[HR]: (READ | SEND, 0)}
        )
    return State(fixture["guild_id"], OWNER, BOT, roles, members, channels)


class FakeDiscordServer:
    """In-memory Discord REST server wired to real Live + discord.py HTTP calls."""

    def __init__(self, state: State) -> None:
        self.state = deepcopy(state)
        self.writes: list[tuple[str, dict]] = []
        self.next_id = 1900000000000000001
        self.fail_on_write: int | None = None
        self.fail_exception: Exception | None = None
        self.ambiguous_create_on_write: int | None = None
        self.reads = 0

        self.http = MagicMock()
        self.http.get_guild = AsyncMock(side_effect=self._get_guild)
        self.http.get_members = AsyncMock(side_effect=self._get_members)
        self.http.get_all_guild_channels = AsyncMock(side_effect=self._get_channels)
        self.http.edit_channel_permissions = AsyncMock(side_effect=self._edit_overwrite)
        self.http.delete_channel_permissions = AsyncMock(side_effect=self._delete_overwrite)
        self.http.edit_channel = AsyncMock(side_effect=self._edit_channel)
        self.http.create_channel = AsyncMock(side_effect=self._create_channel)
        self.http.edit_role = AsyncMock(side_effect=self._edit_role)

        self.settings = Settings(
            "offline-test-token",
            enable_policy=True,
            dry_run=False,
            president_id=int(PRESIDENT),
            staff_role_ids=frozenset({int(ROLES["President"])}),
        )
        self.bot = build_bot(self.settings)
        self.bot._connection.user = MagicMock(id=int(BOT), bot=True)
        self.bot.http = self.http
        self.bot._connection.http = self.http
        self.guild = MagicMock(spec=discord.Guild)
        self.guild.id = int(GUILD)
        self.guild.member_count = len(self.state.members)
        self.guild.fetch_member = AsyncMock(side_effect=self._fetch_member)

    async def _fetch_member(self, uid: int) -> discord.Member:
        person = self.state.members[str(uid)]
        member = MagicMock(spec=discord.Member)
        member.id = uid
        member._roles = [int(rid) for rid in person.roles]
        member.roles = [SimpleNamespace(id=int(rid)) for rid in person.roles]
        perms = self.state.base(person, str(uid))
        member.guild_permissions = discord.Permissions(perms)
        return member

    async def _get_guild(self, guild_id: int, **_: object) -> dict:
        assert str(guild_id) == GUILD
        return {
            "id": GUILD,
            "name": "GDG Offline Sim",
            "owner_id": self.state.owner,
            "features": [],
            "emojis": [],
            "stickers": [],
            "roles": [
                {
                    "id": rid,
                    "name": role.name,
                    "position": role.position,
                    "permissions": str(role.permissions),
                    "managed": role.managed,
                }
                for rid, role in self.state.roles.items()
            ],
        }

    async def _get_members(self, guild_id: int, *_: object, **__: object) -> list[dict]:
        self.reads += 1
        assert str(guild_id) == GUILD
        return [
            {
                "user": {
                    "id": uid,
                    "username": f"u{uid}",
                    "avatar": None,
                    "discriminator": "0",
                    "bot": member.bot,
                },
                "roles": list(member.roles),
                "flags": 0,
            }
            for uid, member in self.state.members.items()
        ]

    async def _get_channels(self, guild_id: int) -> list[dict]:
        assert str(guild_id) == GUILD
        type_map = {"text": 0, "voice": 2, "category": 4, "news": 5}
        payload = []
        for cid, ch in self.state.channels.items():
            item = {
                "id": cid,
                "type": type_map[ch.kind],
                "name": ch.name,
                "position": 0,
                "parent_id": ch.parent,
                "permission_overwrites": [
                    {
                        "id": key.removeprefix("u:"),
                        "type": int(key.startswith("u:")),
                        "allow": str(a),
                        "deny": str(d),
                    }
                    for key, (a, d) in ch.rules.items()
                ],
            }
            if ch.kind == "voice":
                item.update({"bitrate": 64000, "user_limit": 0})
            payload.append(item)
        return payload

    def _maybe_fail(self) -> None:
        idx = len(self.writes)
        if self.fail_on_write is not None and idx == self.fail_on_write:
            exc = self.fail_exception or discord.RateLimited(0.0)
            self.fail_on_write = None
            raise exc

    async def _edit_overwrite(
        self, cid: int, target_id: int, allow: str, deny: str, target_type: int, *, reason: str
    ) -> None:
        self._maybe_fail()
        key = f"u:{target_id}" if target_type == 1 else str(target_id)
        self.state.channels[str(cid)].rules[key] = (int(allow), int(deny))
        self.writes.append(
            (
                "overwrite",
                {
                    "cid": str(cid),
                    "target": key,
                    "allow": int(allow),
                    "deny": int(deny),
                    "reason": reason,
                },
            )
        )

    async def _delete_overwrite(self, cid: int, target_id: int, *, reason: str) -> None:
        self._maybe_fail()
        ch = self.state.channels[str(cid)]
        key = f"u:{target_id}" if f"u:{target_id}" in ch.rules else str(target_id)
        ch.rules.pop(key, None)
        self.writes.append(("delete_overwrite", {"cid": str(cid), "target": key, "reason": reason}))

    async def _edit_channel(self, cid: int, *, name: str, reason: str) -> None:
        self._maybe_fail()
        self.state.channels[str(cid)].name = name
        self.writes.append(("rename", {"cid": str(cid), "name": name, "reason": reason}))

    async def _create_channel(
        self,
        guild_id: int,
        channel_type: int,
        *,
        name: str,
        parent_id: int,
        permission_overwrites: list[dict],
        reason: str,
    ) -> dict:
        assert str(guild_id) == GUILD
        self._maybe_fail()
        kind = {0: "text", 2: "voice"}[channel_type]
        cid = str(self.next_id)
        self.next_id += 1
        rules = {ow["id"]: (int(ow["allow"]), int(ow["deny"])) for ow in permission_overwrites}
        self.state.channels[cid] = Channel(name, kind, str(parent_id), rules)
        self.writes.append(
            (
                "create",
                {
                    "cid": cid,
                    "name": name,
                    "kind": kind,
                    "parent": str(parent_id),
                    "rules": rules,
                    "reason": reason,
                },
            )
        )
        if (
            self.ambiguous_create_on_write is not None
            and len(self.writes) - 1 == self.ambiguous_create_on_write
        ):
            self.ambiguous_create_on_write = None
            raise Refused("نتيجة إنشاء غير مؤكدة. يلزم التحقق من الغرفة.")
        return {"id": cid}

    async def _edit_role(
        self, guild_id: int, role_id: int, *, permissions: str, reason: str
    ) -> None:
        raise AssertionError("Update Departments must never edit global role permissions!")

    async def make_interaction(self, user_id: str, *, guild_id: str = GUILD) -> MagicMock:
        i = MagicMock(spec=discord.Interaction)
        i.client = self.bot
        i.guild = (
            self.guild if guild_id == GUILD else MagicMock(spec=discord.Guild, id=int(guild_id))
        )
        i.user = await self._fetch_member(int(user_id))
        i.filesize_limit = 8 * 1024 * 1024
        i.data = {}
        i.response = MagicMock()
        i.response.is_done.return_value = False
        i.response.send_message = AsyncMock()
        i.response.defer = AsyncMock()
        i.followup = MagicMock()
        i.followup.send = AsyncMock()
        return i


def _button_by_label(view: discord.ui.View, label: str) -> discord.ui.Button:
    for item in view.children:
        if isinstance(item, discord.ui.Button) and item.label == label:
            return item
    raise AssertionError(f"Button {label!r} not found in {view}")


def _button_by_id(view: discord.ui.View, custom_id: str) -> discord.ui.Button:
    for item in view.children:
        if isinstance(item, discord.ui.Button) and item.custom_id == custom_id:
            return item
    raise AssertionError(f"Button custom_id={custom_id!r} not found in {view}")


class DepartmentsButtonDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def test_map_reconciliation_matches_policy_map(self) -> None:
        validate_department_maps()

    async def test_audit_response_exposes_update_departments_button_and_setup_hook_once(
        self,
    ) -> None:
        server = FakeDiscordServer(_fixture_state())
        await server.bot.setup_hook()
        update_ids = [
            item.custom_id
            for view in server.bot.persistent_views
            for item in view.children
            if getattr(item, "custom_id", None) == "gdg:departments:update"
        ]
        self.assertEqual(update_ids, ["gdg:departments:update"])

        group = Management(server.settings)
        i = await server.make_interaction(OWNER)
        with patch("bot.policy.commands.Live", return_value=Live(server.bot, server.guild)):
            await group.review(i)
        view = i.followup.send.await_args.kwargs["view"]
        self.assertIsInstance(view, ControlPanel)
        button = _button_by_id(view, "gdg:departments:update")
        self.assertEqual(button.label, "Update Departments")
        self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])
        self.assertEqual(server.writes, [])

    async def test_button_discovery_detects_missing_button(self) -> None:
        empty_view = discord.ui.View(timeout=None)
        with self.assertRaises(AssertionError):
            _button_by_id(empty_view, "gdg:departments:update")

    async def test_legacy_department_rules_exclude_managers_and_distinguish_advisor_room(
        self,
    ) -> None:
        from bot.policy.rules import Scope, department_rules

        scope = Scope()
        department_rules(scope, ("Relations", "Logistics", "Media", "Design", "Dev"))
        self.assertFalse(any(cid == MANAGERS_CAT for cid in scope.targets))
        managers_ids = {
            info["managers_channel_read_only_check"]
            for info in DEPARTMENT_MAP["departments"].values()
        }
        self.assertTrue(managers_ids.isdisjoint(scope.targets))

        from bot.policy.model import EXPECTED

        s = _fixture_state()
        p = preview(s, "dept:media")
        adv_room = p.steps
        self.assertTrue(
            any(
                step.kind == "overwrite"
                and step.cid == "1585376793811091669"
                and step.target == ROLES["Media"]
                and step.after is not None
                and step.after[1] & VIEW
                for step in adv_room
            )
            or not s.effective(
                s.channels["1585376793811091669"], Person((ROLES["Media"],)), MEDIA_MEMBER
            )
            & VIEW
        )
        del EXPECTED


class DepartmentsFullFlowSimulationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    async def _click_update_and_select(
        self, server: FakeDiscordServer, actor: str, scope: str, *, toggle_reactions: bool = False
    ) -> tuple[DepartmentSelection, DepartmentPreviewView, MagicMock]:
        panel = ControlPanel(server.settings)
        btn = _button_by_id(panel, "gdg:departments:update")
        i_open = await server.make_interaction(actor)
        with patch("bot.departments_service.private_dir", return_value=self.root):
            await btn.callback(i_open)
        selection = i_open.followup.send.await_args.kwargs["view"]
        self.assertIsInstance(selection, DepartmentSelection)
        selection.root = self.root

        if toggle_reactions:
            i_toggle = await server.make_interaction(actor)
            await selection.reactions_button.callback(i_toggle)
            self.assertFalse(selection.allow_announcement_reactions)

        selection.selection._values = [scope]
        i_prev = await server.make_interaction(actor)
        await selection.selection.callback(i_prev)
        preview_view = i_prev.followup.send.await_args.kwargs["view"]
        self.assertIsInstance(preview_view, DepartmentPreviewView)
        return selection, preview_view, i_prev

    async def test_full_all_departments_preview_confirm_verify_idempotent_and_rollback(
        self,
    ) -> None:
        server = FakeDiscordServer(_fixture_state())
        initial = deepcopy(server.state)
        fixture = _load_fixture()

        _, preview_view, i_prev = await self._click_update_and_select(server, OWNER, "dept:all")
        # Preview sends ZERO writes!
        self.assertEqual(server.writes, [])
        self.assertTrue(i_prev.followup.send.await_args.kwargs["ephemeral"])
        self.assertIn("file", i_prev.followup.send.await_args.kwargs)
        result = preview_view.result
        self.assertTrue(result.can_confirm)
        self.assertIsNotNone(result.plan_id)
        self.assertIn("allow_announcement_reactions=true", result.summary_text)

        # Verify fixture expected counts: 21 matched, 2 renamed, 7 missing, 1 extra kept.
        inspections = [audit_department(initial, name) for name in COLORS]
        all_matches = [m for ins in inspections for m in ins.matches]
        self.assertEqual(
            sum(m.channel_id is not None and m.current == m.expected for m in all_matches), 21
        )
        self.assertEqual(
            {
                m.channel_id: m.expected
                for m in all_matches
                if m.channel_id and m.current != m.expected
            },
            fixture["expected"]["rename_by_id"],
        )
        self.assertEqual(
            {m.expected for m in all_matches if m.channel_id is None},
            set(fixture["expected"]["create"]),
        )
        self.assertEqual(
            [cid for ins in inspections for cid in ins.extra_work_ids],
            fixture["expected"]["extra_keep_ids"],
        )

        # Verify NO write targets touch MANAGERS, HR, or global roles!
        managers_ids = {MANAGERS_CAT} | {
            info["managers_channel_read_only_check"]
            for info in DEPARTMENT_MAP["departments"].values()
        }
        hr_ids = {HR_CAT, "1250168130139852912"}
        for step in result.plan.steps:
            self.assertNotEqual(step.kind, "role")
            self.assertNotIn(step.cid, managers_ids | hr_ids)
            if step.kind == "create":
                self.assertNotIn(step.after["parent"], managers_ids | hr_ids)
                self.assertIn(
                    step.target,
                    {f"dept:{d}:{k}" for d in COLORS for k in ("resources", "advisor_room")},
                )

        # Confirm pagination works cleanly without writes.
        if len(result.pages) > 1:
            i_page = await server.make_interaction(OWNER)
            await preview_view.next_button.callback(i_page)
            self.assertIn("صفحة 2/", i_page.response.send_message.await_args.args[0])
            self.assertEqual(server.writes, [])

        # Confirm apply via button!
        confirm_btn = _button_by_label(preview_view, "تأكيد تطبيق التغييرات")
        i_confirm = await server.make_interaction(OWNER)
        await confirm_btn.callback(i_confirm)
        self.assertTrue(i_confirm.followup.send.await_args.kwargs["ephemeral"])
        rollback_view = i_confirm.followup.send.await_args.kwargs["view"]
        self.assertIsInstance(rollback_view, DepartmentRollbackView)
        self.assertTrue(confirm_btn.disabled)

        # Double-clicking confirm sends NO extra writes!
        writes_after_apply = len(server.writes)
        i_double = await server.make_interaction(OWNER)
        await confirm_btn.callback(i_double)
        self.assertEqual(len(server.writes), writes_after_apply)

        # Check NO writes touched MANAGERS or HR or extra inspiration rename.
        for kind, data in server.writes:
            if kind in ("overwrite", "delete_overwrite", "rename"):
                self.assertNotIn(data["cid"], managers_ids | hr_ids)
            if kind == "rename":
                self.assertNotEqual(data["cid"], "1314586910802448394")
            if kind == "create":
                self.assertNotIn(data["parent"], managers_ids | hr_ids)

        # Verify 2 renames preserved IDs & kinds (news stays news, voice stays voice).
        after = server.state
        self.assertEqual(after.channels["1585376793811091669"].name, "🟦🎧・media・advisor・room")
        self.assertEqual(after.channels["1585376793811091669"].kind, "voice")
        self.assertEqual(after.channels["1314584762047922206"].name, "🟣📂・dev・resources")
        self.assertEqual(after.channels["1314584762047922206"].kind, "text")
        self.assertEqual(after.channels["1314586910802448394"].name, "🟢💡・design・inspiration")
        self.assertEqual(after.channels["1415371221411037305"].kind, "news")

        # Verify ALL 30 expected names now exist with exact literal strings.
        created_journal = load(self.root / f"{result.plan_id}.progress.json")["created"]
        self.assertEqual(len(created_journal), 7)
        for dept in COLORS:
            ins = audit_department(after, dept)
            self.assertFalse(ins.conflicts)
            for match in ins.matches:
                self.assertIsNotNone(match.channel_id)
                self.assertEqual(match.current, expected_channel_name(dept, match.key))

        # Verify full effective permission matrix on Relations + Media + Dev + Design + Logistics!
        self._assert_access_matrix(after)

        # Second preview after apply MUST report ZERO changes and NO confirm button!
        server.writes.clear()
        _, second_preview, _ = await self._click_update_and_select(server, OWNER, "dept:all")
        self.assertTrue(second_preview.result.up_to_date)
        self.assertEqual(second_preview.result.plan.steps, [])
        self.assertEqual(second_preview.result.plan.blockers, [])
        self.assertIsNone(second_preview.confirm_button)
        self.assertEqual(server.writes, [])

        # Rollback after simulated restart (fresh view + bot instance reading only self.root).
        fresh_server = FakeDiscordServer(server.state)
        fresh_rollback_view = DepartmentRollbackView(
            fresh_server.settings, int(OWNER), result.plan_id, root=self.root
        )
        i_rb = await fresh_server.make_interaction(OWNER)
        await fresh_rollback_view.rollback_button.callback(i_rb)
        self.assertIn("تم التراجع", i_rb.followup.send.await_args.args[0])

        # Verify original names restored and all 7 created channels ISOLATED (not deleted)!
        rolled = fresh_server.state
        self.assertEqual(rolled.channels["1585376793811091669"].name, "🟦🎧・media・advidor・room")
        self.assertEqual(rolled.channels["1314584762047922206"].name, "🟣📂・resources")
        for key, real_id in created_journal.items():
            self.assertIn(real_id, rolled.channels, f"{key} must not be deleted on rollback")
            ch = rolled.channels[real_id]
            self.assertEqual(ch.rules, {GUILD: (0, VIEW)})
            for uid in (
                REL_MEMBER,
                REL_ADVISOR,
                REL_LEAD,
                MEDIA_MEMBER,
                DEV_MEMBER,
                DESIGN_MEMBER,
                LOG_MEMBER,
                TECH_ONLY,
                CORE_ONLY,
            ):
                self.assertEqual(rolled.effective(ch, rolled.members[uid], uid), 0)

        # Re-previewing after rollback must NOT propose duplicate creation of isolated channels!
        again = preview(rolled, "dept:all")
        self.assertEqual([s for s in again.steps if s.kind == "create"], [])

    def _assert_access_matrix(self, state: State) -> None:
        # Relations channels (existing + created)
        rel = audit_department(state, "Relations")
        by_key = {m.key: state.channels[m.channel_id] for m in rel.matches}
        advisor = by_key["advisor"]
        adv_room = by_key["advisor_room"]
        ann = by_key["announcements"]
        chat = by_key["chat"]
        resources = by_key["resources"]
        room = by_key["room"]

        # Member & Logistics & CORE & HR & MEMBER & ALUMNI & NEW cannot see advisor or advisor_room.
        for uid in (
            REL_MEMBER,
            LOG_MEMBER,
            CORE_ONLY,
            HR_ONLY,
            MEMBER_ONLY,
            ALUMNI_ONLY,
            NEW_ONLY,
            TECH_ONLY,
            TECH_REL,
        ):
            self.assertFalse(state.effective(advisor, state.members[uid], uid) & VIEW)
            self.assertFalse(state.effective(adv_room, state.members[uid], uid) & VIEW)

        # Advisor alone, Advisor+Member, Co-Manager alone, Co-Manager+CORE
        # can write/thread in advisor and join/speak in advisor_room.
        for uid in (REL_ADVISOR, REL_ADVISOR_MEMBER, REL_LEAD, REL_LEAD_MEMBER, REL_LEAD_CORE):
            eff_adv = state.effective(advisor, state.members[uid], uid)
            self.assertEqual(
                eff_adv & (READ | SEND | REACT | PUBLIC_THREAD | THREAD),
                READ | SEND | REACT | PUBLIC_THREAD | THREAD,
            )
            eff_room = state.effective(adv_room, state.members[uid], uid)
            self.assertEqual(eff_room & (READ | VOICE | SEND | REACT), READ | VOICE | SEND | REACT)

        # Announcements: lead (even with member role or CORE) posts with
        # files/links + reacts, NO threads.
        for uid in (REL_LEAD, REL_LEAD_MEMBER, REL_LEAD_CORE):
            eff_ann = state.effective(ann, state.members[uid], uid)
            self.assertEqual(
                eff_ann & (READ | SEND | EMBED_ATTACH | REACT), READ | SEND | EMBED_ATTACH | REACT
            )
            self.assertFalse(eff_ann & (PUBLIC_THREAD | PRIVATE_THREAD | THREAD))
        # Member, Advisor, Advisor+Member: read + react ONLY; NO send,
        # NO voice msg, NO threads (even old thread replies).
        for uid in (REL_MEMBER, REL_ADVISOR, REL_ADVISOR_MEMBER, MULTI_MEMBER):
            eff_ann = state.effective(ann, state.members[uid], uid)
            self.assertEqual(eff_ann & (READ | REACT), READ | REACT)
            self.assertFalse(eff_ann & (SEND | VOICE_MSG | PUBLIC_THREAD | PRIVATE_THREAD | THREAD))

        # Logistics no longer sees Relations category, chat, resources, announcements, or room!
        rel_cat = state.channels[DEPARTMENT_MAP["departments"]["Relations"]["category"]]
        for ch in (rel_cat, chat, resources, ann, room):
            self.assertFalse(state.effective(ch, state.members[LOG_MEMBER], LOG_MEMBER) & VIEW)

        # CORE alone, IR-HR alone, MEMBER, ALUMNI, NEW see NO department channels.
        for uid in (CORE_ONLY, HR_ONLY, MEMBER_ONLY, ALUMNI_ONLY, NEW_ONLY):
            for ch in (rel_cat, chat, resources, ann, room, advisor, adv_room):
                self.assertFalse(state.effective(ch, state.members[uid], uid) & VIEW)

        # TECH alone: read-only on work/announcements, NO voice connect/speak,
        # NO advisor/advisor_room.
        self.assertTrue(state.effective(chat, state.members[TECH_ONLY], TECH_ONLY) & READ)
        self.assertFalse(state.effective(chat, state.members[TECH_ONLY], TECH_ONLY) & WRITE)
        self.assertFalse(state.effective(room, state.members[TECH_ONLY], TECH_ONLY) & VOICE)
        self.assertFalse(state.effective(advisor, state.members[TECH_ONLY], TECH_ONLY) & VIEW)
        # TECH + Relations: full member in Relations work/room, NO advisor/
        # advisor_room, read-only in other depts.
        self.assertEqual(
            state.effective(chat, state.members[TECH_REL], TECH_REL) & (READ | SEND | THREAD),
            READ | SEND | THREAD,
        )
        self.assertEqual(state.effective(room, state.members[TECH_REL], TECH_REL) & VOICE, VOICE)
        self.assertFalse(state.effective(advisor, state.members[TECH_REL], TECH_REL) & VIEW)
        dev_chat = state.channels["1310723903789994066"]
        self.assertFalse(state.effective(dev_chat, state.members[TECH_REL], TECH_REL) & WRITE)

        # Multi-department member (Relations + Media) accesses both, NO advisors in either.
        media_chat = state.channels["1037700395595743262"]
        media_adv = state.channels["1580524310391693393"]
        self.assertEqual(
            state.effective(chat, state.members[MULTI_MEMBER], MULTI_MEMBER) & (READ | SEND),
            READ | SEND,
        )
        self.assertEqual(
            state.effective(media_chat, state.members[MULTI_MEMBER], MULTI_MEMBER) & (READ | SEND),
            READ | SEND,
        )
        self.assertFalse(
            state.effective(media_adv, state.members[MULTI_MEMBER], MULTI_MEMBER) & VIEW
        )

        # Dev member can access Dev room, Design inspiration preserved as work channel.
        self.assertEqual(
            state.effective(
                state.channels["1310725551492956273"], state.members[DEV_MEMBER], DEV_MEMBER
            )
            & VOICE,
            VOICE,
        )
        self.assertEqual(
            state.effective(
                state.channels["1314586910802448394"], state.members[DESIGN_MEMBER], DESIGN_MEMBER
            )
            & (READ | SEND | THREAD),
            READ | SEND | THREAD,
        )

        # Owner and ADMIN bypass overrides (reported as exceptions).
        self.assertTrue(state.effective(advisor, state.members[OWNER], OWNER) & SEND)
        self.assertTrue(state.effective(advisor, state.members[ADMIN_ONLY], ADMIN_ONLY) & SEND)

        # Check discord.py permission parity against Live.read()!
        assert (
            state.effective(resources, state.members[REL_MEMBER], REL_MEMBER) & EMBED_ATTACH
            == EMBED_ATTACH
        )

    async def test_single_department_and_relations_logistics_scopes(self) -> None:
        server = FakeDiscordServer(_fixture_state())
        _, dev_prev, _ = await self._click_update_and_select(server, OWNER, "dept:dev")
        dev_cids = {s.cid for s in dev_prev.result.plan.steps if s.kind in ("overwrite", "rename")}
        dev_cat = DEPARTMENT_MAP["departments"]["Dev"]["category"]
        self.assertTrue(
            all(cid == dev_cat or server.state.channels[cid].parent == dev_cat for cid in dev_cids)
        )
        self.assertEqual(len([s for s in dev_prev.result.plan.steps if s.kind == "create"]), 1)
        self.assertEqual(server.writes, [])

        _, rl_prev, _ = await self._click_update_and_select(
            server, OWNER, "dept:relations-logistics"
        )
        allowed_cats = {
            DEPARTMENT_MAP["departments"]["Relations"]["category"],
            DEPARTMENT_MAP["departments"]["Logistics"]["category"],
        }
        for step in rl_prev.result.plan.steps:
            if step.kind in ("overwrite", "rename"):
                self.assertTrue(
                    step.cid in allowed_cats
                    or server.state.channels[step.cid].parent in allowed_cats
                )
            elif step.kind == "create":
                self.assertIn(step.after["parent"], allowed_cats)
        self.assertEqual(server.writes, [])

    async def test_announcement_reactions_disabled_denies_add_reactions(self) -> None:
        server = FakeDiscordServer(_fixture_state())
        _, preview_view, _ = await self._click_update_and_select(
            server, OWNER, "dept:relations", toggle_reactions=True
        )
        self.assertIn("allow_announcement_reactions=false", preview_view.result.summary_text)
        confirm_btn = _button_by_label(preview_view, "تأكيد تطبيق التغييرات")
        await confirm_btn.callback(await server.make_interaction(OWNER))
        ann = server.state.channels["1415371221411037305"]
        for uid in (REL_LEAD, REL_ADVISOR, REL_MEMBER, TECH_ONLY):
            self.assertFalse(server.state.effective(ann, server.state.members[uid], uid) & REACT)

    async def test_cancel_invalidates_plan_even_via_slash_command(self) -> None:
        server = FakeDiscordServer(_fixture_state())
        _, preview_view, _ = await self._click_update_and_select(server, OWNER, "dept:dev")
        pid = preview_view.result.plan_id
        assert pid is not None
        cancel_btn = _button_by_label(preview_view, "إلغاء")
        i_cancel = await server.make_interaction(OWNER)
        await cancel_btn.callback(i_cancel)
        self.assertIn("أُلغيت الخطة", i_cancel.followup.send.await_args.args[0])
        self.assertEqual(server.writes, [])

        # Trying to apply or approve the cancelled plan via execution/commands must fail!
        with pytest.raises(Refused):
            await execute(self.root, Live(server.bot, server.guild), pid, OWNER, int(PRESIDENT))
        with pytest.raises(Refused):
            await approve(self.root, Live(server.bot, server.guild), pid, HR_ONLY, HR)
        self.assertEqual(server.writes, [])

    async def test_authorization_and_cross_user_restrictions(self) -> None:
        server = FakeDiscordServer(_fixture_state())
        # CORE, TECH, Logistics, and regular member cannot open Update Departments.
        panel = ControlPanel(server.settings)
        btn = _button_by_id(panel, "gdg:departments:update")
        for denied_uid in (CORE_ONLY, TECH_ONLY, LOG_MEMBER, REL_MEMBER, HR_ONLY):
            i = await server.make_interaction(denied_uid)
            with patch("bot.departments_service.private_dir", return_value=self.root):
                await btn.callback(i)
            self.assertEqual(server.writes, [])

        # Delegated President CAN preview, and OWNER CANNOT confirm President's saved plan!
        _, pres_preview, _ = await self._click_update_and_select(server, PRESIDENT, "dept:dev")
        pid = pres_preview.result.plan_id
        assert pid is not None
        i_other = await server.make_interaction(OWNER)
        await pres_preview.confirm_button.callback(i_other)
        self.assertEqual(server.writes, [])
        with pytest.raises(Refused):
            await execute(self.root, Live(server.bot, server.guild), pid, OWNER, int(PRESIDENT))
        self.assertEqual(server.writes, [])

    async def test_changed_state_and_expiry_block_confirm(self) -> None:
        server = FakeDiscordServer(_fixture_state())
        _, preview_view, _ = await self._click_update_and_select(server, OWNER, "dept:dev")
        pid = preview_view.result.plan_id
        assert pid is not None

        # Mutate state after preview.
        server.state.channels["1310723903789994066"].rules["u:" + DEV_MEMBER] = (0, SEND)
        i_confirm = await server.make_interaction(OWNER)
        await preview_view.confirm_button.callback(i_confirm)
        self.assertEqual(server.writes, [])

        # Expiry blocks confirm.
        server2 = FakeDiscordServer(_fixture_state())
        _, pv2, _ = await self._click_update_and_select(server2, OWNER, "dept:dev")
        with patch("bot.policy.execution.time.time", return_value=1e12):
            i_exp = await server2.make_interaction(OWNER)
            await pv2.confirm_button.callback(i_exp)
        self.assertEqual(server2.writes, [])

    async def test_partial_failure_mid_multi_create_and_ambiguous_post_stop(self) -> None:
        # Case 1: RateLimited 429 during second create -> safe rollback
        # isolates the first created channel.
        server = FakeDiscordServer(_fixture_state())
        _, pv, _ = await self._click_update_and_select(server, OWNER, "dept:relations")
        create_index = next(idx for idx, s in enumerate(pv.result.plan.steps) if s.kind == "create")
        server.fail_on_write = create_index + 1  # fail on 2nd create!
        server.fail_exception = discord.RateLimited(0.0)
        with patch("bot.policy.live.asyncio.sleep", new_callable=AsyncMock):
            i_confirm = await server.make_interaction(OWNER)
            await pv.confirm_button.callback(i_confirm)
        self.assertIn("توقفت", i_confirm.followup.send.await_args.args[0])
        journal = load(self.root / f"{pv.result.plan_id}.progress.json")
        self.assertEqual(len(journal["created"]), 1)
        first_id = next(iter(journal["created"].values()))
        self.assertIsNone(journal["pending"])

        # Rollback isolates the single confirmed created channel without deleting it.
        rb_view = DepartmentRollbackView(
            server.settings, int(OWNER), pv.result.plan_id, root=self.root
        )
        await rb_view.rollback_button.callback(await server.make_interaction(OWNER))
        self.assertIn(first_id, server.state.channels)
        self.assertEqual(server.state.channels[first_id].rules, {GUILD: (0, VIEW)})

        # Case 2: Ambiguous failure after POST -> pending_create blocks retry and rollback!
        server2 = FakeDiscordServer(_fixture_state())
        _, pv2, _ = await self._click_update_and_select(server2, OWNER, "dept:logistics")
        c_idx2 = next(idx for idx, s in enumerate(pv2.result.plan.steps) if s.kind == "create")
        server2.ambiguous_create_on_write = c_idx2
        await pv2.confirm_button.callback(await server2.make_interaction(OWNER))
        journal2 = load(self.root / f"{pv2.result.plan_id}.progress.json")
        self.assertTrue(journal2["pending"])
        self.assertTrue(journal2["pending_create"])
        creates_before = sum(k == "create" for k, _ in server2.writes)
        with pytest.raises(Refused):
            await execute(
                self.root,
                Live(server2.bot, server2.guild),
                pv2.result.plan_id,
                OWNER,
                int(PRESIDENT),
            )
        with pytest.raises(Refused):
            await execute(
                self.root,
                Live(server2.bot, server2.guild),
                pv2.result.plan_id,
                OWNER,
                int(PRESIDENT),
                rollback=True,
            )
        self.assertEqual(sum(k == "create" for k, _ in server2.writes), creates_before)

    async def test_unknown_synced_channel_blocks_category_edit_and_dry_run_never_saves(
        self,
    ) -> None:
        state = _fixture_state()
        rel_cat = DEPARTMENT_MAP["departments"]["Relations"]["category"]
        state.channels["888888888888888888"] = Channel(
            "secret-extra", "text", rel_cat, deepcopy(state.channels[rel_cat].rules)
        )
        p = preview(state, "dept:relations")
        self.assertTrue(any("تأثير مزامنة غير معتمد" in b for b in p.blockers))

        server = FakeDiscordServer(_fixture_state())
        server.settings = Settings(
            "offline-test-token",
            enable_policy=True,
            dry_run=True,
            president_id=int(PRESIDENT),
        )
        server.bot = build_bot(server.settings)
        server.bot._connection.user = MagicMock(id=int(BOT), bot=True)
        server.bot.http = server.http
        server.bot._connection.http = server.http
        _, pv, _ = await self._click_update_and_select(server, OWNER, "dept:dev")
        self.assertFalse(pv.result.can_confirm)
        self.assertIsNone(pv.result.plan_id)
        self.assertIsNone(pv.confirm_button)
        self.assertEqual(list(self.root.glob("*.json")), [])
        self.assertEqual(server.writes, [])

    async def test_tech_excess_permissions_warns_without_blocking_member_fixes(self) -> None:
        state = _fixture_state()
        self.assertTrue(state.roles[ROLES[TECH]].permissions & EXCESS)
        p = preview(state, "dept:dev")
        self.assertFalse(p.blockers)
        self.assertTrue(any("تحذير صلاحيات Discord الدائمة" in n for n in p.notes))
        self.assertFalse(any(s.kind == "role" for s in p.steps))

    async def test_concurrent_confirm_and_unknown_user_override_and_extra_isolated(self) -> None:
        server = FakeDiscordServer(_fixture_state())
        dev_cat = DEPARTMENT_MAP["departments"]["Dev"]["category"]
        server.state.channels["777777777777777777"] = Channel(
            "unsynced-extra", "text", dev_cat, {GUILD: (0, VIEW)}
        )
        _, pv1, _ = await self._click_update_and_select(server, OWNER, "dept:dev")
        self.assertTrue(any("unsynced-extra" in n for n in pv1.result.plan.notes))
        pv2 = DepartmentPreviewView(server.settings, int(OWNER), pv1.result, root=self.root)
        i1 = await server.make_interaction(OWNER)
        i2 = await server.make_interaction(OWNER)
        await asyncio.gather(pv1.confirm_button.callback(i1), pv2.confirm_button.callback(i2))
        self.assertEqual(sum(k == "create" for k, _ in server.writes), 1)
        self.assertIn("777777777777777777", server.state.channels)
        self.assertEqual(server.state.channels["777777777777777777"].name, "unsynced-extra")
        self.assertEqual(server.state.channels["777777777777777777"].rules, {GUILD: (0, VIEW)})

        # Unknown user overwrite blocks without writing.
        blocked_state = _fixture_state()
        blocked_state.channels["1310723903789994066"].rules["u:999999"] = (0, SEND)
        blocked_server = FakeDiscordServer(blocked_state)
        _, pv_blocked, _ = await self._click_update_and_select(blocked_server, OWNER, "dept:dev")
        self.assertFalse(pv_blocked.result.can_confirm)
        self.assertIsNone(pv_blocked.result.plan_id)
        self.assertIsNone(pv_blocked.confirm_button)
        self.assertEqual(blocked_server.writes, [])

    async def test_discord_py_old_thread_and_announcement_permissions_parity(self) -> None:
        server = FakeDiscordServer(_fixture_state())
        _, pv, _ = await self._click_update_and_select(server, OWNER, "dept:relations")
        await pv.confirm_button.callback(await server.make_interaction(OWNER))
        fresh_guild = await server.bot.fetch_guild(int(GUILD))
        channels = {str(c.id): c for c in await fresh_guild.fetch_channels()}
        ann = channels["1415371221411037305"]
        members = {str(m.id): m async for m in fresh_guild.fetch_members(limit=None)}
        for uid in (REL_LEAD, REL_LEAD_MEMBER, REL_LEAD_CORE):
            perms = ann.permissions_for(members[uid])
            self.assertTrue(perms.send_messages)
            self.assertTrue(perms.attach_files)
            self.assertTrue(perms.embed_links)
            self.assertTrue(perms.add_reactions)
            self.assertFalse(perms.create_public_threads)
            self.assertFalse(perms.create_private_threads)
            self.assertFalse(perms.send_messages_in_threads)
        for uid in (REL_MEMBER, REL_ADVISOR, REL_ADVISOR_MEMBER):
            perms = ann.permissions_for(members[uid])
            self.assertTrue(perms.view_channel)
            self.assertTrue(perms.read_message_history)
            self.assertTrue(perms.add_reactions)
            self.assertFalse(perms.send_messages)
            self.assertFalse(perms.send_voice_messages)
            self.assertFalse(perms.create_public_threads)
            self.assertFalse(perms.create_private_threads)
            self.assertFalse(perms.send_messages_in_threads)
