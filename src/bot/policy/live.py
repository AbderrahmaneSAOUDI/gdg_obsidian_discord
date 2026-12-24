"""The only Discord adapter for access plans. Read from REST rather than the role cache."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import aiohttp
import discord

from bot.channels import fetch_channels
from bot.config import load_settings
from bot.departments import DEPARTMENT_CATEGORY_IDS
from bot.policy.model import (
    ACCESS,
    EXPECTED,
    GUILD,
    REACT,
    ROOM,
    Channel,
    Person,
    Refused,
    Role,
    State,
    bits,
)
from bot.policy.plan import Step
from bot.policy.rules import HR_TEAM, ROOM_RULES

DEPT_CHECK_ACCESS = ACCESS | REACT | bits("embed_links", "attach_files")


class RateLimitStop(Refused):
    """A rejected request which did not change Discord."""


async def guard_read(
    session: aiohttp.ClientSession,
    context: SimpleNamespace,
    request: aiohttp.TraceRequestStartParams,
) -> None:
    """Only the bot identity and fixed guild inventory endpoints may be queried."""
    url = request.url
    path = url.path.split("/", 3)[-1]
    if (
        request.method != "GET"
        or str(url.origin()) != "https://discord.com"
        or path
        not in {
            "users/@me",
            "oauth2/applications/@me",
            f"guilds/{GUILD}",
            f"guilds/{GUILD}/channels",
            f"guilds/{GUILD}/members",
        }
    ):
        raise Refused("طلب خارج نطاق القراءة.")


async def read_only_snapshot() -> State:
    """REST only. No gateway, startup hooks, plan storage or command registration."""
    trace = aiohttp.TraceConfig()
    trace.on_request_start.append(guard_read)
    intents = discord.Intents.none()
    intents.members = True
    settings = load_settings()
    async with discord.Client(intents=intents, http_trace=trace) as client:
        await client.login(settings.token)
        guild = await client.fetch_guild(int(GUILD), with_counts=True)
        live = Live(client, guild)
        first = await live.read(rest_only=True)
        second = await live.read(rest_only=True)
        if first != second:
            raise Refused("تغيّرت الحالة بين القراءتين. أعد التدقيق.")
        return second


def prevent_duplicate_creation() -> aiohttp.TraceConfig:
    """Stop discord.py replaying a non-idempotent POST after an ambiguous 5xx/reset."""
    trace = aiohttp.TraceConfig()

    async def guard(
        session: aiohttp.ClientSession,
        context: SimpleNamespace,
        request: aiohttp.TraceRequestEndParams | aiohttp.TraceRequestExceptionParams,
    ) -> None:
        if (
            request.method == "POST"
            and request.url.path.endswith(f"/guilds/{GUILD}/channels")
            and (not hasattr(request, "response") or request.response.status >= 500)
        ):
            raise Refused("نتيجة إنشاء غير مؤكدة. يلزم التحقق من الغرفة.")

    trace.on_request_end.append(guard)
    trace.on_request_exception.append(guard)
    return trace


class Live:
    def __init__(self, client: discord.Client, guild: discord.Guild) -> None:
        if str(guild.id) != GUILD or not client.user or not client.user.bot:
            raise Refused("الخادم أو حساب البوت غير معتمد.")
        self.client = client
        self.guild = guild

    async def read(self, *, rest_only: bool = False) -> State:
        if not self.client.intents.members:
            raise Refused("تعذر التحقق من العضويات. يلزم تفعيل Server Members Intent.")
        fresh = await self.client.fetch_guild(int(GUILD))
        if str(fresh.id) != GUILD or fresh.unavailable:
            raise Refused("تعذر قراءة الخادم.")
        roles = {
            str(r.id): Role(r.name, r.position, r.permissions.value, r.managed) for r in fresh.roles
        }
        channels = await fetch_channels(fresh, strict=True)
        people = [m async for m in fresh.fetch_members(limit=None)]
        members = {
            str(m.id): Person(tuple(sorted(map(str, m._roles))), m.bot, m.is_timed_out())
            for m in people
        }
        # A REST guild only exposes approximate counts. Never substitute that
        # estimate for the gateway member count on an executable plan.
        count = self.guild.approximate_member_count if rest_only else self.guild.member_count
        if len(people) != len(members) or count != len(members):
            raise Refused("قائمة الأعضاء ناقصة أو تغيّرت. أعد التدقيق.")
        data = {}
        for c in channels:
            # Keep raw masks including flags added after this discord.py release.
            rules = {}
            for ow in c._overwrites:
                key = str(ow.id) if ow.is_role() else f"u:{ow.id}"
                if key in rules or not (ow.is_role() or ow.is_member()):
                    raise Refused("قاعدة صلاحيات غير معروفة.")
                rules[key] = (ow.allow, ow.deny)
            data[str(c.id)] = Channel(
                c.name, str(c.type), str(c.category_id) if c.category_id else None, rules
            )
        state = State(GUILD, str(fresh.owner_id), str(self.client.user.id), roles, members, data)
        state.validate()
        # Compare real role combinations and individual overrides to discord.py.
        await asyncio.to_thread(check_permissions, state, people, channels)
        return state

    async def write(self, step: Step, reason: str) -> str | None:
        http = self.client.http
        cid = int(step.cid)
        if step.kind == "overwrite":
            uid = int(step.target.removeprefix("u:"))
            if step.after is None:
                await http.delete_channel_permissions(cid, uid, reason=reason)
            else:
                a, d = step.after
                await http.edit_channel_permissions(
                    cid,
                    uid,
                    str(a),
                    str(d),
                    1 if step.target.startswith("u:") else 0,
                    reason=reason,
                )
        elif step.kind == "rename":
            await http.edit_channel(cid, name=step.after, reason=reason)
        elif step.kind == "role":
            await http.edit_role(
                int(GUILD), int(step.target), permissions=str(step.after), reason=reason
            )
        elif step.kind == "create":
            if step.target:
                spec = step.after
                kind_code = {"text": 0, "voice": 2}[spec["kind"]]
                rules = [
                    {"type": 0, "id": rid, "allow": str(a), "deny": str(d)}
                    for rid, (a, d) in spec["rules"].items()
                ]
                room = await http.create_channel(
                    int(GUILD),
                    kind_code,
                    name=spec["name"],
                    parent_id=int(spec["parent"]),
                    permission_overwrites=rules,
                    reason=reason,
                )
                return str(room["id"])
            rules = [
                {"type": 0, "id": rid, "allow": str(a), "deny": str(d)}
                for rid, (a, d) in ROOM_RULES.items()
            ]
            room = await http.create_channel(
                int(GUILD),
                2,
                name=ROOM,
                parent_id=int(HR_TEAM),
                permission_overwrites=rules,
                reason=reason,
            )
            return str(room["id"])
        else:
            raise Refused("نوع خطوة غير معتمد.")
        return None


def check_permissions(
    state: State, people: list[discord.Member], channels: list[discord.abc.GuildChannel]
) -> None:
    for c in channels:
        cid = str(c.id)
        in_dept = c.category_id is not None and str(c.category_id) in DEPARTMENT_CATEGORY_IDS
        if (cid not in EXPECTED and not in_dept) or not isinstance(
            c, (discord.TextChannel, discord.VoiceChannel)
        ):
            continue
        mask = DEPT_CHECK_ACCESS if in_dept else ACCESS
        for member in people:
            uid = str(member.id)
            raw = c.permissions_for(member)
            expected = state.effective(state.channels[cid], state.members[uid], uid)
            if (raw.value & mask if raw.view_channel else 0) != expected & mask:
                raise Refused(f"تباين في حساب الصلاحيات | {cid}")


async def write_once(live: Live, step: Step, reason: str) -> str | None:
    # discord.py handles bucket/global retries. If a 429 escapes, wait and stop for revalidation.
    try:
        return await live.write(step, reason)
    except discord.RateLimited as exc:
        await asyncio.sleep(exc.retry_after)
        raise RateLimitStop("حد الطلبات. توقفت الخطة للمراجعة.") from exc
    except discord.HTTPException as exc:
        if exc.status == 429:
            raw_retry = exc.response.headers.get("Retry-After", "0")
            try:
                delay = max(0.0, float(raw_retry))
            except (TypeError, ValueError):
                delay = 0.0
            await asyncio.sleep(delay)
            raise RateLimitStop("حد الطلبات. توقفت الخطة للمراجعة.") from exc
        raise
