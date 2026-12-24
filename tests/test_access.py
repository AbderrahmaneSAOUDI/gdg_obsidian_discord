from __future__ import annotations

import asyncio
import os
import unittest
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from bot.config import Settings, load_settings
from bot.policy.__main__ import read_inventory, totals
from bot.policy.commands import Management
from bot.policy.execution import approve, exclusive, execute, load, save
from bot.policy.live import Live
from bot.policy.membership import decision
from bot.policy.model import (
    ADMIN,
    CATEGORIES,
    CORE,
    EXCESS,
    EXPECTED,
    GUILD,
    HISTORY,
    HR,
    NEW,
    READ,
    ROLES,
    ROOM,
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
from bot.policy.plan import Step, preview, transition
from bot.policy.rules import BIN, HR_TEAM, MANAGERS, POLYGON, TEAMS, TICKETS

OWNER = "100"
BOT = "101"
STAFF = "102"
HUMAN = "103"


def person(*names: str) -> Person:
    return Person(tuple(ROLES[n] for n in names))


def example() -> State:
    roles = {i: Role(n, 1, 0, n == "Ticket Tool") for n, i in ROLES.items()}
    roles[GUILD] = Role("@everyone", 0, VIEW | VOICE | WRITE | bits("stream", "add_reactions"))
    roles[ROLES["ADMIN"]] = Role("ADMIN", 8, ADMIN)
    roles["999"] = Role("Service", 10, ADMIN, True)
    roles[ROLES[TECH]] = Role(TECH, 4, EXCESS)
    members = {
        OWNER: Person(),
        BOT: Person(("999",), True),
        STAFF: person(HR, CORE),
        HUMAN: person("MEMBER"),
        "104": person(TECH, "Relations"),
        "105": Person((ROLES["Ticket Tool"], "999"), True),
        "106": person("President", CORE),
        "107": person("ADMIN"),
        "108": person(CORE),
    }
    channels = deepcopy(EXPECTED)
    for c in channels.values():
        c.rules = {GUILD: (0, VIEW)}
    return State(GUILD, OWNER, BOT, roles, members, channels)


def find(parent: str, suffix: str) -> str:
    return next(
        cid for cid, c in EXPECTED.items() if c.parent == parent and c.name.endswith(suffix)
    )


def simulated(s: State, name: str) -> State:
    p = preview(s, name)
    assert not p.blockers, p.blockers
    end = deepcopy(s)
    for step in p.steps:
        transition(end, step, "500")
    again = preview(end, name)
    assert not again.steps and not again.blockers, (again.steps, again.blockers)
    return end


def test_reference_inventory() -> None:
    filename = os.environ.get("GDG_TEST_EXPORT")
    if not filename:
        pytest.skip("Optional local anonymous-count regression. Set GDG_TEST_EXPORT.")
    s = read_inventory(Path(filename))
    assert [row[:2] for row in totals(s).values()] == [(0, 0), (0, 0), (6, 6), (1, 8), (7, 1)]
    e = simulated(s, "departments")
    for row, count in zip(totals(e).values(), (4, 8, 6, 8, 7), strict=True):
        assert row == (count,) * 6
    ann = find(CATEGORIES["ADMIN PANEL"], "announcements")

    def count_core(state: State) -> int:
        return sum(
            bool(state.effective(state.channels[ann], m, u) & VIEW)
            for u, m in state.members.items()
            if ROLES[CORE] in m.roles
        )

    assert count_core(s) == 4
    assert count_core(simulated(s, "governance")) == 11
    for scope in (
        "pilot",
        "remaining",
        "polygon",
        "archive-polygon",
        "community",
        "technical-role",
        "bin",
    ):
        simulated(s, scope)


def test_independent_permission_order() -> None:
    s = example()
    c = Channel(
        "x",
        "text",
        rules={
            GUILD: (0, VIEW | SEND),
            ROLES[TECH]: (0, VIEW | SEND),
            ROLES["Relations"]: (VIEW | SEND | HISTORY, 0),
        },
    )
    m = person(TECH, "Relations")
    assert s.effective(c, m) & (READ | SEND) == READ | SEND
    c.rules["u:110"] = (0, SEND | THREAD)
    assert s.effective(c, m, "110") & WRITE == WRITE & ~(SEND | THREAD)
    assert s.effective(c, m, "110") & READ == READ
    c.rules["u:110"] = (0, VIEW)
    assert s.effective(c, m, "110") == 0
    assert s.effective(c, person("ADMIN"), "110") & SEND
    assert s.effective(c, Person(), OWNER) & SEND
    assert s.effective(c, replace(m, timed_out=True)) == READ


@pytest.mark.parametrize("team", TEAMS)
def test_roles_and_restricted_children_during_every_step(team: str) -> None:
    s = example()
    cat = CATEGORIES[team.upper() + " TEAM"]
    chat = find(cat, "chat")
    ann = find(cat, "announcements")
    advisor = find(cat, "advisor")
    voice = find(cat, "room")
    staff = f"{team} Co-Manager"
    expert = "Logistic Advisor" if team == "Logistics" else f"{team} Advisor"
    p = preview(s, "departments")
    assert not p.blockers
    for step in p.steps:
        transition(s, step)
        assert not s.effective(s.channels[ann], person(team)) & WRITE
        assert not s.effective(s.channels[advisor], person(team)) & VIEW
    for member in (
        person(team),
        person(expert),
        person(expert, team),
        person(staff, CORE),
        person(TECH, team),
    ):
        assert (
            s.effective(s.channels[chat], member) & (READ | SEND | THREAD) == READ | SEND | THREAD
        )
        assert s.effective(s.channels[voice], member) & VOICE == VOICE
        assert s.effective(s.channels[ann], member) & READ == READ
        if ROLES[staff] in member.roles:
            assert s.effective(s.channels[ann], member) & SEND
        else:
            assert not s.effective(s.channels[ann], member) & WRITE
        if ROLES[expert] in member.roles or ROLES[staff] in member.roles:
            assert s.effective(s.channels[advisor], member) & (READ | SEND) == READ | SEND
    for member in (person(CORE), person(HR, CORE), person("ALUMNI"), person(NEW)):
        assert all(
            not s.effective(s.channels[i], member) & VIEW for i in (chat, ann, voice, advisor)
        )
    assert not s.effective(s.channels[advisor], person(TECH, "Relations")) & VIEW
    assert not s.effective(s.channels[voice], person(TECH)) & (VOICE | bits("stream"))
    assert not s.effective(s.channels[chat], person(TECH)) & WRITE
    for other in TEAMS:
        if team != other:
            assert not s.effective(s.channels[chat], person(other)) & VIEW
    assert not preview(s, "departments").steps


def test_wrong_logistics_grant_unrelated_bits_and_overrides() -> None:
    s = example()
    cat = CATEGORIES["RELATIONS TEAM"]
    cid = find(cat, "chat")
    extra = 1 << 60
    for i in (cid, cat, find(cat, "room")):
        s.channels[i].rules[ROLES["Logistics"]] = (VIEW | SEND | extra, 0)
    s.channels[cid].rules[ROLES["Relations"]] = (extra, 0)
    end = simulated(s, "pilot")
    for i in (cid, cat, find(cat, "room")):
        assert not end.effective(end.channels[i], person("Logistics")) & VIEW
        assert end.channels[i].rules[ROLES["Logistics"]][0] & extra
    assert end.channels[cid].rules[ROLES["Relations"]][0] & extra
    s.channels[cid].rules["u:" + HUMAN] = (VIEW, 0)
    assert preview(s, "pilot").blockers
    s.members["104"] = person(TECH, "Relations Advisor")
    assert preview(s, "pilot").blockers


def test_governance_and_private_room() -> None:
    s = example()
    protected = find(CATEGORIES["ADMIN PANEL"], "commands")
    s.channels[protected].rules["u:" + HUMAN] = (VIEW, 0)
    e = simulated(s, "governance")
    assert e.channels[protected] == s.channels[protected]
    chat = e.channels[find(HR_TEAM, "discord・chat")]
    for member in (person(HR, CORE), person(TECH)):
        assert e.effective(chat, member) & (READ | SEND) == READ | SEND
        assert e.effective(e.channels["500"], member) & VOICE == VOICE
    assert not e.effective(chat, person(CORE)) & VIEW
    assert not e.effective(e.channels[find(HR_TEAM, "hr・core・team")], person(TECH)) & VIEW
    assert not e.effective(e.channels["500"], person(CORE)) & VIEW
    e.channels["501"] = Channel(ROOM, "voice", HR_TEAM)
    assert preview(e, "governance").blockers


def test_community_and_tickets() -> None:
    s = example()
    s.channels["777"] = Channel(
        "private",
        "text",
        TICKETS,
        {GUILD: (0, VIEW), "u:" + HUMAN: (READ | SEND, 0), ROLES[CORE]: (READ | SEND, 0)},
    )
    e = simulated(s, "community")
    assert e.channels["777"] == s.channels["777"]
    assert e.effective(e.channels["777"], Person(), HUMAN) & SEND
    assert not e.effective(e.channels["777"], person(TECH)) & VIEW
    log = e.channels[find(TICKETS, "log")]
    assert not e.effective(log, person(CORE)) & (WRITE | bits("add_reactions"))
    assert e.effective(log, person(CORE)) & READ == READ
    assert not e.effective(log, person(TECH)) & VIEW
    assert e.effective(log, e.members["105"]) & SEND
    assert e.effective(e.channels[find(TICKETS, "ticket")], person(NEW)) & READ == READ
    login = next(c for c in e.channels.values() if c.name.endswith("log・in"))
    assert e.effective(login, person(NEW)) & VIEW
    assert not e.effective(login, person(NEW)) & HISTORY
    for who in ("MEMBER", "ALUMNI"):
        for group in ("GENERAL", "STUDY", "EXTRAS"):
            assert e.effective(e.channels[CATEGORIES[group]], person(who)) & READ == READ
        assert (
            not e.effective(e.channels[find(CATEGORIES["EXTRAS"], "knowledge")], person(who))
            & WRITE
        )


def test_activity_and_archive() -> None:
    s = example()
    e = simulated(s, "polygon")
    manager = "THEE POLYGON Manager"
    work = e.channels[find(POLYGON, "general")]
    coord = e.channels[find(MANAGERS, "polygon")]
    for who in (person(TECH), person(CORE)):
        assert e.effective(work, who) & READ == READ
        assert not e.effective(work, who) & WRITE
    for who in (person(manager), person(CORE, manager), person("THEE POLYGON", "⛰️")):
        assert e.effective(work, who) & SEND
    assert e.effective(coord, person(manager)) & SEND
    assert not e.effective(coord, person("⛰️")) & VIEW
    assert not e.effective(e.channels[find(MANAGERS, "dev")], person(manager)) & VIEW
    work.rules["u:" + HUMAN] = (VIEW, 0)
    archived = simulated(e, "archive-polygon")
    assert archived.members == s.members
    assert archived.channels[MANAGERS] == s.channels[MANAGERS]
    assert not archived.channels[POLYGON].name.startswith("╭-➤")
    for cid in (POLYGON, find(POLYGON, "general"), find(MANAGERS, "polygon")):
        assert not archived.effective(archived.channels[cid], person(CORE, manager), HUMAN) & VIEW
    e.channels[MANAGERS].rules[ROLES[manager]] = (VIEW, 0)
    assert preview(e, "archive-polygon").blockers
    for key in ("drawing", "5arja"):
        assert preview(e, key).blockers and not preview(e, key).steps


def test_bin_isolated_and_technical_role_separate() -> None:
    s = example()
    cid = find(BIN, "montage")
    s.channels[cid].rules[ROLES["Media Co-Manager"]] = (VIEW | SEND, 0)
    e = simulated(s, "bin")
    assert not e.effective(e.channels[cid], person("Media Co-Manager")) & VIEW
    assert s.roles == e.roles
    t = simulated(s, "technical-role")
    assert not t.roles[ROLES[TECH]].permissions & EXCESS
    assert t.channels == s.channels


def test_individual_hr_decisions() -> None:
    s = example()
    s.members[HUMAN] = Person()
    assert decision(s, BOT, HUMAN, "join") == ([NEW], [])
    s.members[HUMAN] = person(NEW)
    assert decision(s, BOT, HUMAN, "join") == ([], [])
    assert decision(s, STAFF, HUMAN, "verify") == (["MEMBER"], [NEW])
    with pytest.raises(Refused):
        decision(s, "104", HUMAN, "verify")
    s.members[HUMAN] = person("MEMBER", TECH)
    assert decision(s, STAFF, HUMAN, "primary", "Dev") == (["Dev"], [])
    s.members[HUMAN] = person("MEMBER", "Dev")
    assert decision(s, STAFF, HUMAN, "second", "Media", "9") == (["Media"], [])
    assert decision(s, STAFF, HUMAN, "transfer", "Media", "9", "Dev") == (["Media"], ["Dev"])
    for action, target in [("second", "Media"), ("primary", "Media"), ("transfer", "ADMIN")]:
        with pytest.raises(Refused):
            decision(s, STAFF, HUMAN, action, target)
    s.members[HUMAN] = person("MEMBER", CORE)
    with pytest.raises(Refused):
        decision(s, STAFF, HUMAN, "primary", "Dev")


class FakeLive:
    def __init__(self, s: State) -> None:
        self.state = s
        self.writes: list[Step] = []
        self.fail: int | None = None
        self.reads = 0

    async def read(self) -> State:
        self.reads += 1
        return deepcopy(self.state)

    async def write(self, step: Step, reason: str) -> str | None:
        assert "GDG" in reason
        if len(self.writes) == self.fail:
            raise discord.RateLimited(0.01)
        self.writes.append(step)
        transition(self.state, step, "500")
        return "500" if step.kind == "create" else None


class ExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name)
        self.s = example()
        self.live = FakeLive(self.s)
        self.plan = preview(self.s, "governance")
        self.pid = save(self.root, self.s, self.plan, OWNER)

    async def test_apply_restart_backup_room_rollback(self) -> None:
        await execute(self.root, self.live, self.pid, OWNER, None)
        assert self.live.state.channels["500"].name == ROOM
        backup = self.root / f"{self.pid}.backup.json"
        assert backup.stat().st_mode & 0o777 == 0o600
        assert load(backup)["guild"] == GUILD
        assert not preview(self.live.state, "governance").steps
        with pytest.raises(Refused):
            await execute(self.root, self.live, self.pid, OWNER, None)
        await execute(self.root, self.live, self.pid, OWNER, None, rollback=True)
        assert self.s.channels["500"].rules == {GUILD: (0, VIEW)}
        retry = preview(self.s, "governance")
        assert not [t for t in retry.steps if t.kind == "create"]
        assert not retry.blockers
        del self.s.channels["500"]
        assert self.s == example()

    async def test_partial_failure_reverse_and_resume(self) -> None:
        initial = deepcopy(self.s)
        self.live.fail = 3
        with patch("bot.policy.live.asyncio.sleep", new_callable=AsyncMock) as wait:
            result = await execute(self.root, self.live, self.pid, OWNER, None)
        assert "توقفت" in result and len(self.live.writes) == 3
        assert self.live.reads >= 5
        wait.assert_awaited_once_with(0.01)
        self.live.fail = 4
        result = await execute(self.root, self.live, self.pid, OWNER, None, rollback=True)
        assert "توقفت" in result
        assert self.live.writes[-1] == self.live.writes[2].reverse()
        self.live.fail = None
        await execute(self.root, self.live, self.pid, OWNER, None, rollback=True)
        assert self.s == initial

    async def test_changed_state_and_later_writer(self) -> None:
        self.s.members["444"] = person(CORE)
        with pytest.raises(Refused):
            await execute(self.root, self.live, self.pid, OWNER, None)
        assert not self.live.writes
        del self.s.members["444"]
        with pytest.raises(Refused):
            await execute(self.root, self.live, self.pid, OWNER, None)
        pid = save(self.root, self.s, self.plan, OWNER)
        await execute(self.root, self.live, pid, OWNER, None)
        self.s.channels["500"].rules["u:" + HUMAN] = (VIEW, 0)
        with pytest.raises(Refused):
            await execute(self.root, self.live, pid, OWNER, None, rollback=True)
        assert self.s.channels["500"].rules["u:" + HUMAN] == (VIEW, 0)

    async def test_expiry_tamper_lock(self) -> None:
        async with exclusive(self.root):
            with pytest.raises(Refused):
                await execute(self.root, self.live, self.pid, OWNER, None)
        with patch("bot.policy.execution.time.time", return_value=1e12), pytest.raises(Refused):
            await execute(self.root, self.live, self.pid, OWNER, None)
        path = self.root / f"{self.pid}.json"
        path.write_text(path.read_text().replace("governance", "departments"))
        with pytest.raises(Refused):
            await execute(self.root, self.live, self.pid, OWNER, None)
        assert not self.live.writes

    async def test_approvals_and_no_role_based_execution(self) -> None:
        p = preview(self.s, "polygon", maintenance=True)
        pid = save(self.root, self.s, p, "104")
        for actor in ("104", STAFF, "106"):
            with pytest.raises(Refused):
                await execute(self.root, self.live, pid, actor, None)
        with pytest.raises(Refused):
            await approve(self.root, self.live, pid, "104", HR)
        await approve(self.root, self.live, pid, STAFF, HR)
        with pytest.raises(Refused):
            await execute(self.root, self.live, pid, OWNER, None)
        assert not self.live.writes
        await approve(self.root, self.live, pid, "108", CORE)
        await execute(self.root, self.live, pid, "106", 106)
        assert self.live.writes

    async def test_read_commands_never_write_discord(self) -> None:
        group = Management(Settings("dummy", enable_policy=True))
        i = MagicMock(spec=discord.Interaction)
        i.user = MagicMock(spec=discord.Member)
        i.user.id = int(OWNER)
        i.user.guild_permissions = discord.Permissions.all()
        i.guild = MagicMock(spec=discord.Guild)
        i.guild.id = int(GUILD)
        i.guild.fetch_member.return_value = i.user
        i.user._roles = []
        i.followup.send = AsyncMock()
        i.response.defer = AsyncMock()
        i.response.send_message = AsyncMock()
        i.filesize_limit = 10**6
        with (
            patch("bot.policy.commands.Live", return_value=self.live),
            patch("bot.policy.commands.private_dir", return_value=self.root),
        ):
            assert await group.interaction_check(i)
            await group.review(i)
            await group.review(i, "pilot")
            await group.review(i, pid=self.pid)
            assert not self.live.writes
            assert i.followup.send.await_count == 3
            assert all(a.kwargs["ephemeral"] for a in i.followup.send.await_args_list)
            i.user.id = 104
            with pytest.raises(Refused):
                await group.review(i)
            await group.review(i, "pilot")
            assert "file" not in i.followup.send.await_args.kwargs
            i.guild.id = 1
            assert not await group.interaction_check(i)
            i.guild = None
            assert not await group.interaction_check(i)

    async def test_invalid_context_bot_and_incomplete_data(self) -> None:
        client = MagicMock(spec=discord.Client)
        guild = MagicMock(spec=discord.Guild)
        guild.id = 1
        with pytest.raises(Refused):
            Live(client, guild)
        guild.id = int(GUILD)
        client.user.bot = True
        client.intents.members = False
        with pytest.raises(Refused):
            await Live(client, guild).read()
        self.s.roles["999"] = Role("Service", 1, 0, True)
        assert preview(self.s, "pilot").blockers
        assert preview(self.s, "technical-role").blockers
        self.s.guild = "10"
        with pytest.raises(Refused):
            preview(self.s, "pilot")


def test_unknown_child_or_renamed_target_stops_scope() -> None:
    s = example()
    cid = CATEGORIES["RELATIONS TEAM"]
    s.channels["888"] = Channel("unknown", "text", cid, deepcopy(s.channels[cid].rules))
    assert preview(s, "pilot").blockers
    del s.channels["888"]
    s.channels[cid].name = "other"
    assert preview(s, "pilot").blockers
    assert not preview(s, "remaining").blockers


def test_new_automation_must_be_explicit() -> None:
    with patch.dict(
        os.environ,
        {"DISCORD_TOKEN": "dummy", "ENABLE_ACCESS_POLICY": "true", "ENABLE_NEW_ROLE": "true"},
        clear=True,
    ):
        with pytest.raises(ValueError):
            load_settings(load_env_file=False)
        os.environ["EXTERNAL_AUTOROLE_DISABLED"] = "true"
        assert load_settings(load_env_file=False).enable_new_role


class DiscordAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_rest_snapshot_and_permission_parity(self) -> None:
        from bot.__main__ import build_bot

        bot = build_bot(Settings("offline", enable_policy=True))
        data = simulated(example(), "pilot")
        cat = CATEGORIES["RELATIONS TEAM"]
        ids = [cat, find(cat, "room"), find(cat, "chat")]
        guild = {
            "id": GUILD,
            "name": "offline",
            "owner_id": OWNER,
            "features": [],
            "emojis": [],
            "stickers": [],
            "roles": [
                {
                    "id": i,
                    "name": r.name,
                    "position": r.position,
                    "permissions": str(r.permissions),
                    "managed": r.managed,
                }
                for i, r in data.roles.items()
            ],
        }
        members = [
            {
                "user": {
                    "id": i,
                    "username": "test",
                    "avatar": None,
                    "discriminator": "0",
                    "bot": m.bot,
                },
                "roles": list(m.roles),
                "flags": 0,
            }
            for i, m in data.members.items()
        ]
        data.channels[ids[-1]].rules["u:104"] = (0, SEND)
        channels = [
            {
                "id": cid,
                "type": {"text": 0, "voice": 2, "category": 4}[c.kind],
                "name": c.name,
                "position": 0,
                "parent_id": c.parent,
                "bitrate": 64000,
                "user_limit": 0,
                "permission_overwrites": [
                    {
                        "id": key.removeprefix("u:"),
                        "type": int(key.startswith("u:")),
                        "allow": str(a),
                        "deny": str(d),
                    }
                    for key, (a, d) in c.rules.items()
                ],
            }
            for cid, c in data.channels.items()
            if cid in ids
        ]
        gateway = MagicMock(spec=discord.Guild)
        gateway.id = int(GUILD)
        gateway.member_count = len(members)
        bot._connection.user = MagicMock(id=int(BOT), bot=True)
        with (
            patch.object(bot.http, "get_guild", AsyncMock(return_value=guild)),
            patch.object(bot.http, "get_members", AsyncMock(return_value=members)),
            patch.object(bot.http, "get_all_guild_channels", AsyncMock(return_value=channels)),
        ):
            live = Live(bot, gateway)
            result = await live.read()
            fresh = await bot.fetch_guild(int(GUILD))
            for c in await fresh.fetch_channels():
                if c.type == discord.ChannelType.category:
                    continue
                async for m in fresh.fetch_members(limit=None):
                    uid = str(m.id)
                    actual = result.effective(result.channels[str(c.id)], result.members[uid], uid)
                    library = c.permissions_for(m)
                    for flag in (
                        "view_channel",
                        "read_message_history",
                        "send_messages",
                        "send_messages_in_threads",
                        "connect",
                        "speak",
                        "stream",
                    ):
                        assert bool(actual & bits(flag)) == (
                            library.view_channel and getattr(library, flag)
                        )
            gateway.member_count += 1
            with pytest.raises(Refused):
                await live.read()
            gateway.member_count -= 1
            del channels[0]["permission_overwrites"]
            with pytest.raises(discord.InvalidData):
                await live.read()

    async def test_room_payload_private_and_no_replay_on_ambiguous_post(self) -> None:
        from bot.policy.live import prevent_duplicate_creation

        client = MagicMock(spec=discord.Client)
        client.user.bot = True
        client.http = MagicMock()
        client.http.create_channel = AsyncMock(return_value={"id": "500"})
        guild = MagicMock(spec=discord.Guild)
        guild.id = int(GUILD)
        live = Live(client, guild)
        p = preview(example(), "governance")
        await live.write(p.steps[-1], "test")
        args = client.http.create_channel.await_args.kwargs
        assert args["parent_id"] == int(HR_TEAM)
        rules = {row["id"]: row for row in args["permission_overwrites"]}
        assert rules.keys() == {GUILD, ROLES[HR], ROLES[TECH]}
        assert int(rules[GUILD]["deny"]) & VIEW
        request = MagicMock(method="POST")
        request.url.path = f"/api/v10/guilds/{GUILD}/channels"
        request.response.status = 502
        trace = prevent_duplicate_creation()
        with pytest.raises(Refused):
            await trace.on_request_end[0](None, None, request)
        request.response.status = 429
        await trace.on_request_end[0](None, None, request)

    async def test_discord_cannot_download_export(self) -> None:
        from bot.views.control import ControlPanel

        i = MagicMock(spec=discord.Interaction)
        i.guild.id = int(GUILD)
        i.user = MagicMock(spec=discord.Member)
        i.user.guild_permissions = discord.Permissions(manage_guild=True)
        i.user.roles = [discord.Object(int(ROLES[TECH]))]
        i.response.is_done.return_value = False
        i.response.send_message = AsyncMock()
        await ControlPanel(Settings("dummy")).export(i)
        i.guild.fetch_roles.assert_not_called()
        assert i.response.send_message.await_args.kwargs["ephemeral"]


def test_community_keeps_an_additional_read_only_channel() -> None:
    s = example()
    cid = find(CATEGORIES["GENERAL"], "opportunities")
    s.channels[cid].rules[ROLES["MEMBER"]] = (READ, WRITE)
    e = simulated(s, "community")
    for role in ("MEMBER", "ALUMNI"):
        access = e.effective(e.channels[cid], person(role))
        assert access & READ == READ and not access & WRITE


def test_activity_cannot_inherit_another_managers_channel() -> None:
    s = example()
    cid = find(MANAGERS, "dev")
    s.channels[cid].rules[ROLES["THEE POLYGON Manager"]] = (READ | SEND, 0)
    assert preview(s, "polygon").blockers


def test_new_delegation_config_and_no_token_repr() -> None:
    with patch.dict(
        os.environ, {"DISCORD_TOKEN": "dummy-private", "DELEGATED_PRESIDENT_ID": "no"}, clear=True
    ):
        with pytest.raises(ValueError):
            load_settings(load_env_file=False)
        os.environ["DELEGATED_PRESIDENT_ID"] = "106"
        settings = load_settings(load_env_file=False)
        assert settings.president_id == 106 and "dummy-private" not in repr(settings)


def test_keep_live_poll_and_question_thread_rights() -> None:
    s = example()
    member = ROLES["MEMBER"]
    before = {}
    for suffix in ("polls", "question"):
        cid = find(CATEGORIES["GENERAL"], suffix)
        s.channels[cid].rules[member] = (
            READ | THREAD | bits("create_public_threads"),
            SEND | bits("send_voice_messages"),
        )
        before[cid] = s.for_role(s.channels[cid], member)
    end = simulated(s, "community")
    for cid, expected in before.items():
        for name in ("MEMBER", "ALUMNI"):
            perms = end.for_role(end.channels[cid], ROLES[name])
            assert perms & WRITE == expected & WRITE
            assert perms & THREAD and not perms & SEND
        assert not end.for_role(end.channels[cid], GUILD) & VIEW


def test_governance_preserves_existing_publishers_and_thread_replies() -> None:
    s = example()
    cid = find(HR_TEAM, "admin・hr")
    s.channels[cid].rules[ROLES[CORE]] = (VIEW, SEND)
    before = s.effective(s.channels[cid], s.members[STAFF], STAFF)
    end = simulated(s, "governance")
    after = end.effective(end.channels[cid], end.members[STAFF], STAFF)
    assert before & WRITE == after & WRITE
    assert after & THREAD and not after & SEND
    assert not end.for_role(end.channels[cid], ROLES[HR]) & WRITE


def test_equal_counts_disclose_history_transfer_and_category_sync() -> None:
    from bot.policy.plan import Plan, impact

    s = example()
    cid = find(CATEGORIES["RELATIONS TEAM"], "chat")
    s.channels[cid].rules["u:" + HUMAN] = (READ, 0)
    end = deepcopy(s)
    end.channels[cid].rules["u:" + STAFF] = end.channels[cid].rules.pop("u:" + HUMAN)
    p = Plan("pilot", s.fingerprint(), [])
    impact(s, end, cid, p)
    assert "سجل قديم متاح لـ 1 جدد، فقده 1" in p.impact[0]
    assert "(+1 / -1)" in p.impact[0]


def test_bin_does_not_clean_unrelated_grants() -> None:
    s = example()
    cid = find(BIN, "montage")
    s.channels[cid].rules[ROLES["Dev"]] = (VIEW, 0)
    p = preview(s, "bin")
    assert p.blockers
    assert all(t.target != ROLES["Dev"] for t in p.steps)


def test_activity_cannot_bind_department_or_shared_role() -> None:
    from bot.policy.model import MAP

    s = example()
    for override in ({"manager": "Dev"}, {"coordination": [find(MANAGERS, "relations")]}):
        with patch.dict(MAP["activities"]["polygon"], override):
            for scope in ("polygon", "archive-polygon"):
                result = preview(s, scope)
                assert result.blockers and not result.steps


def test_dry_run_defaults_and_explicit_flag() -> None:
    with patch.dict(os.environ, {"DISCORD_TOKEN": "test"}, clear=True):
        for value in ("", "true", "   "):
            os.environ["POLICY_DRY_RUN"] = value
            assert load_settings(load_env_file=False).dry_run
        os.environ["POLICY_DRY_RUN"] = "no"
        with pytest.raises(ValueError):
            load_settings(load_env_file=False)
        os.environ["POLICY_DRY_RUN"] = "false"
        assert not load_settings(load_env_file=False).dry_run


class PreviewSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_guard_rejects_other_routes(self) -> None:
        from types import SimpleNamespace

        from yarl import URL

        from bot.policy.live import guard_read

        url = URL(f"https://discord.com/api/v10/guilds/{GUILD}/channels")
        await guard_read(None, None, SimpleNamespace(method="GET", url=url))
        for method, target in (
            ("POST", url),
            ("DELETE", url),
            ("PATCH", url),
            ("PUT", url),
            ("GET", url.with_host("example.com")),
            ("GET", url / "messages"),
            ("GET", URL("https://discord.com/api/v10/guilds/123")),
        ):
            with pytest.raises(Refused):
                await guard_read(None, None, SimpleNamespace(method=method, url=target))

    async def test_rest_preview_stops_if_two_snapshots_differ(self) -> None:
        from bot.policy.live import read_only_snapshot

        s = example()
        changed = deepcopy(s)
        changed.members[HUMAN] = person("Dev")
        with (
            patch("bot.policy.live.load_settings", return_value=Settings("dummy")),
            patch("bot.policy.live.discord.Client") as client,
            patch("bot.policy.live.Live") as live,
        ):
            bot = client.return_value.__aenter__.return_value
            live.return_value.read = AsyncMock(side_effect=[s, changed])
            with pytest.raises(Refused):
                await read_only_snapshot()
            bot.connect.assert_not_awaited()
            live.return_value.write.assert_not_called()

    async def test_default_mode_no_registration_approval_membership_join_or_execution(self) -> None:
        from bot.__main__ import build_bot, register

        settings = Settings("dummy", enable_policy=True, enable_new_role=True)
        group = Management(settings)
        bot = build_bot(settings)
        with (
            patch("bot.__main__.change") as join,
            patch.object(bot, "login") as login,
            patch("bot.policy.commands.execute") as execute_plan,
            patch("bot.policy.commands.approve") as approve_plan,
            patch("bot.policy.commands.change") as membership,
        ):
            with pytest.raises(ValueError):
                await register(bot)
            await bot.on_member_join(MagicMock(bot=False))
            for rollback in (False, True):
                with pytest.raises(Refused):
                    await group.run_plan(MagicMock(), "a" * 32, rollback)
            with pytest.raises(Refused):
                await group.record_approval(MagicMock(), "a" * 32, HR)
            with pytest.raises(Refused):
                await group.membership.callback(group, MagicMock(), MagicMock(), "verify", True)
            for action in (join, login, execute_plan, approve_plan, membership):
                action.assert_not_awaited()

    async def test_access_button_and_private_preview_no_plan_saved(self) -> None:
        from bot.__main__ import build_bot
        from bot.views import AccessMenu, ControlPanel

        settings = Settings("dummy", enable_policy=True)
        bot = build_bot(settings)
        await bot.setup_hook()
        panel = next(v for v in bot.persistent_views if isinstance(v, ControlPanel))
        assert panel.timeout is None and panel.is_persistent()
        button = next(b for b in panel.children if b.custom_id == "gdg:control:access")
        i = MagicMock(spec=discord.Interaction)
        i.guild = MagicMock(spec=discord.Guild)
        i.guild.id = int(GUILD)
        i.user = MagicMock(spec=discord.Member)
        i.user.id = int(OWNER)
        i.user._roles = []
        i.guild.fetch_member.return_value = i.user
        i.user.guild_permissions = discord.Permissions.none()
        i.client = bot
        i.filesize_limit = 10**6
        i.response.is_done.return_value = False
        i.response.send_message = AsyncMock()
        i.response.defer = AsyncMock()
        i.followup.send = AsyncMock()
        await button.callback(i)
        assert i.response.send_message.await_args.kwargs["ephemeral"]
        assert "view" not in i.response.send_message.await_args.kwargs
        i.user.guild_permissions = discord.Permissions.all()
        await button.callback(i)
        menu = i.response.send_message.await_args.kwargs["view"]
        assert isinstance(menu, AccessMenu)
        assert len(menu.children) == 3
        menu.scope._values = ["pilot"]
        live = FakeLive(example())
        with (
            patch("bot.policy.commands.Live", return_value=live),
            patch("bot.policy.commands.save") as save_plan,
        ):
            await menu.scope.callback(i)
            assert i.followup.send.await_args.kwargs["ephemeral"]
            assert "file" in i.followup.send.await_args.kwargs
            assert not live.writes
            save_plan.assert_not_called()
        i.user.guild_permissions = discord.Permissions.none()
        assert not await menu.interaction_check(i)

    async def test_uncertain_write_cannot_be_replayed_or_rolled_back(self) -> None:
        s = example()
        live = FakeLive(s)
        with TemporaryDirectory() as home:
            root = Path(home)
            pid = save(root, s, preview(s, "pilot"), OWNER)
            with (
                patch.object(live, "write", side_effect=[None]),
                self.assertLogs("bot.policy.execution", level="ERROR"),
            ):
                result = await execute(root, live, pid, OWNER, None)
            assert "توقفت" in result
            log = load(root / f"{pid}.progress.json")
            assert log["done"] == 0 and log["pending"]
            for rollback in (True, False):
                with pytest.raises(Refused):
                    await execute(root, live, pid, OWNER, None, rollback=rollback)
            assert not live.writes

    async def test_membership_modal_requires_staff_and_hr_again_at_submission(self) -> None:
        from bot.views.access import AccessMenu, MembershipModal

        group = Management(Settings("dummy", enable_policy=True, dry_run=False))
        menu = AccessMenu(group)
        i = MagicMock(spec=discord.Interaction)
        i.guild = MagicMock(spec=discord.Guild, id=int(GUILD))
        i.user = MagicMock(spec=discord.Member)
        i.user.id = int(STAFF)
        i.user._roles = [int(ROLES[HR])]
        i.user.guild_permissions = discord.Permissions(manage_guild=True)
        i.response.send_modal = AsyncMock()
        i.response.defer = AsyncMock()
        i.guild.fetch_member.return_value = i.user
        await menu.membership(i)
        modal = i.response.send_modal.await_args.args[0]
        assert isinstance(modal, MembershipModal)
        assert len(modal.to_dict()["components"]) == 5
        modal.member._values = [MagicMock(id=int(HUMAN))]
        modal.action._values = ["verify"]
        i.user._roles = []
        with patch("bot.policy.commands.change") as update, pytest.raises(Refused):
            await modal.on_submit(i)
        update.assert_not_awaited()

    async def test_live_command_review_unknown_inventory_does_not_fall_back(self) -> None:
        from bot.policy.__main__ import main

        with (
            TemporaryDirectory() as folder,
            patch("bot.policy.live.read_only_snapshot", side_effect=Refused("unknown")),
            patch("bot.policy.__main__.read_inventory", return_value=example()),
            patch(
                "sys.argv",
                ["bot.policy", "--live", "inventory.xlsx", "--private-report", folder + "/p"],
            ),
            patch("sys.stderr"),
            pytest.raises(SystemExit),
        ):
            await asyncio.to_thread(main)


def test_private_report_preserves_state_and_excludes_unmapped_ticket_names() -> None:
    from bot.policy.__main__ import private_report

    s = example()
    s.channels["700"] = Channel("sensitive-title", "text", TICKETS, {GUILD: (0, VIEW)})
    del s.channels[find(CATEGORIES["DEV TEAM"], "room")]
    original = s.fingerprint()
    data = private_report(s)
    assert "pilot | يحتاج تعديلًا" in data
    assert "remaining | تعذر التحقق" in data
    assert "sensitive-title" not in data
    assert "إعادة المعاينة بعد المحاكاة | فروق 0" in data
    assert original == s.fingerprint()


class ErrorHandlingRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_write_once_handles_malformed_retry_after(self) -> None:
        from bot.policy.live import RateLimitStop, write_once

        live = MagicMock(spec=Live)
        response = MagicMock(status=429, headers={"Retry-After": "not-a-number"})
        live.write = AsyncMock(side_effect=discord.HTTPException(response, "rate limited"))
        with (
            patch("bot.policy.live.asyncio.sleep", new_callable=AsyncMock) as sleep_mock,
            pytest.raises(RateLimitStop),
        ):
            await write_once(live, Step("rename", "1", "", "a", "b", "r"), "reason")
        sleep_mock.assert_awaited_once_with(0.0)

    async def test_access_and_command_error_handlers_ignore_expired_tokens(self) -> None:
        from bot.views.access import failure

        expired = discord.HTTPException(
            MagicMock(status=401), {"code": 50027, "message": "Invalid Webhook Token"}
        )
        i = MagicMock(spec=discord.Interaction)
        i.response.is_done.return_value = True
        i.followup.send = AsyncMock(side_effect=expired)
        i.response.send_message = AsyncMock(side_effect=expired)
        with self.assertLogs("bot.views.access", level="WARNING"):
            await failure(i, expired)
        i.followup.send.assert_not_awaited()

        group = Management(Settings("dummy", enable_policy=True))
        with self.assertLogs("bot.policy.commands", level="WARNING"):
            await group.on_error(i, expired)
        i.followup.send.assert_not_awaited()
