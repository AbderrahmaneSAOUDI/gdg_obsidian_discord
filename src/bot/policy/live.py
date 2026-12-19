"""The only Discord adapter for access plans. Read from REST rather than the role cache."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import aiohttp
import discord

from bot.channels import fetch_channels
from bot.policy.model import (
    ACCESS,
    EXPECTED,
    GUILD,
    ROOM,
    Channel,
    Person,
    Refused,
    Role,
    State,
)
from bot.policy.plan import Step
from bot.policy.rules import HR_TEAM, ROOM_RULES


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

    async def read(self) -> State:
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
        if len(people) != len(members) or self.guild.member_count != len(members):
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
        # Independently check the model on fresh discord.py objects, never stale guild.me.
        me = next(m for m in people if str(m.id) == state.bot)
        for c in channels:
            cid = str(c.id)
            if cid in EXPECTED and isinstance(c, (discord.TextChannel, discord.VoiceChannel)):
                raw = c.permissions_for(me)
                expected = state.effective(data[cid], members[state.bot], state.bot)
                if (raw.value & ACCESS if raw.view_channel else 0) != expected & ACCESS:
                    raise Refused(f"تباين في حساب صلاحيات البوت | {cid}")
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


async def write_once(live: Live, step: Step, reason: str) -> str | None:
    # discord.py handles bucket/global retries. If a 429 escapes, wait and stop for revalidation.
    try:
        return await live.write(step, reason)
    except discord.RateLimited as exc:
        await asyncio.sleep(exc.retry_after)
        raise Refused("حد الطلبات. توقفت الخطة للمراجعة.") from exc
    except discord.HTTPException as exc:
        if exc.status == 429:
            await asyncio.sleep(float(exc.response.headers.get("Retry-After", "0")))
            raise Refused("حد الطلبات. توقفت الخطة للمراجعة.") from exc
        raise
