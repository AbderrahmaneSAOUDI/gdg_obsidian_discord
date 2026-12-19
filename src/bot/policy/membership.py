"""Individual role changes only. No bulk assignment or form scraping."""

from __future__ import annotations

import re

import discord

from bot.policy.execution import exclusive, private_dir
from bot.policy.live import Live
from bot.policy.model import ADMIN, CORE, EXCESS, HR, NEW, ROLES, TECH, Refused, State, bits
from bot.policy.rules import TEAMS


def decision(
    s: State,
    actor: str,
    uid: str,
    action: str,
    team: str | None = None,
    ticket: str | None = None,
    previous: str | None = None,
) -> tuple[list[str], list[str]]:
    if uid not in s.members or s.members[uid].bot or uid == s.owner:
        raise Refused("عضو غير صالح.")
    member = s.members[uid]
    for name in (NEW, "MEMBER", "ALUMNI", CORE, HR, TECH, *TEAMS):
        if ROLES[name] in member.roles and not s.has_role(uid, name):
            raise Refused("هوية رتبة غير مؤكدة.")
    if action == "join":
        if actor != s.bot:
            raise Refused("حدث انضمام غير صالح.")
        if any(ROLES[k] in member.roles for k in (NEW, "MEMBER", "ALUMNI", *TEAMS)):
            return [], []
        return [NEW], []
    if (
        actor not in s.members
        or s.members[actor].bot
        or actor == uid
        or not s.has_role(actor, HR)
        or ROLES[TECH] in s.members[actor].roles
    ):
        raise Refused("القرار للموارد البشرية فقط.")
    if action == "verify":
        if not any(s.has_role(uid, n) for n in (NEW, "ALUMNI")):
            raise Refused("يلزم تسجيل جديد أو عودة من الخريجين.")
        return (
            [] if s.has_role(uid, "MEMBER") else ["MEMBER"],
            [n for n in (NEW, "ALUMNI") if s.has_role(uid, n)],
        )
    if not s.has_role(uid, "MEMBER") or team not in TEAMS or s.has_role(uid, "ALUMNI"):
        raise Refused("تحقق من التسجيل والقسم.")
    if any(
        ROLES[n] in member.roles
        for n in (CORE, HR, "President", "V-President", *(f"{k} Co-Manager" for k in TEAMS))
    ):
        raise Refused("لا ينضم عضو المجلس كعضو قسم عادي.")
    current = [n for n in TEAMS if s.has_role(uid, n)]
    if team in current:
        raise Refused("القسم موجود.")
    if action == "primary" and not current:
        return [team], []
    if not re.fullmatch(r"[1-9][0-9]{0,19}", ticket or ""):
        raise Refused("يتطلب النقل أو القسم الثاني مرجع تذكرة معتمدة.")
    if action == "second" and len(current) == 1:
        return [team], []
    if action == "transfer" and previous in current:
        return [team], [previous]
    raise Refused("راجع عدد الأقسام ونوع الطلب.")


async def change(
    live: Live,
    actor: str,
    uid: str,
    action: str,
    team: str | None = None,
    ticket: str | None = None,
    previous: str | None = None,
) -> str:
    async with exclusive(private_dir(), wait=action == "join"):
        s = await live.read()
        add, remove = decision(s, actor, uid, action, team, ticket, previous)
        if not (add or remove):
            return "لم تتغير العضوية."
        bot = s.members[s.bot]
        top = max((s.roles[r].position for r in bot.roles), default=0)
        if (
            not s.base(bot) & bits("manage_roles")
            or s.base(s.members[uid], uid) & ADMIN
            or any(s.roles[i].position >= top for i in s.members[uid].roles)
        ):
            raise Refused("راجع صلاحيات البوت وترتيب الرتب.")
        for name in [*add, *remove]:
            role = s.roles.get(ROLES[name])
            if (
                not role
                or role.name != name
                or role.managed
                or role.position >= top
                or role.permissions & (ADMIN | EXCESS)
            ):
                raise Refused("رتبة غير آمنة أو غير قابلة للإدارة.")
        target = await live.guild.fetch_member(int(uid))
        if set(map(str, target._roles)) != set(s.members[uid].roles):
            raise Refused("تغيّرت عضوية الشخص.")
        reference = ticket if action in ("transfer", "second") else "-"
        reason = f"GDG IR-HR {actor} {action} ticket {reference}"
        completed = []
        try:
            order = [*add, *remove] if action == "verify" else [*remove, *add]
            for name in order:
                operation = target.add_roles if name in add else target.remove_roles
                await operation(discord.Object(int(ROLES[name])), reason=reason)
                completed.append(name)
        except discord.HTTPException as exc:
            raise Refused(f"توقف الإجراء. راجع العضوية. خطوات مكتملة {completed}") from exc
        after = await live.guild.fetch_member(int(uid))
        if any(int(ROLES[n]) not in after._roles for n in add) or any(
            int(ROLES[n]) in after._roles for n in remove
        ):
            raise Refused("تعذر تأكيد النتيجة. راجع العضوية.")
        return f"تم التحقق. أضيف {add} وأزيل {remove}."
