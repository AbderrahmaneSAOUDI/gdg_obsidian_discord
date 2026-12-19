"""All responses are ephemeral. Only the executor may turn a preview into writes."""

from __future__ import annotations

import asyncio
import io
import logging
import time
from contextlib import closing
from pathlib import Path
from typing import Literal

import discord
from discord import app_commands

from bot.checks import can_manage, require_staff
from bot.config import Settings
from bot.policy.execution import (
    approve,
    execute,
    load,
    lookup,
    private_dir,
    save,
)
from bot.policy.live import Live
from bot.policy.membership import change
from bot.policy.model import GUILD, HR, ROLES, TECH, Refused
from bot.policy.plan import preview
from bot.policy.report import map_audit, report
from bot.policy.rules import SCOPES, TEAMS
from bot.views.control import ControlPanel

LOGGER = logging.getLogger(__name__)
SCOPE_CHOICES = [app_commands.Choice(name=n, value=n) for n in SCOPES]
TEAM_CHOICES = [app_commands.Choice(name=n, value=n) for n in TEAMS]


async def verify_status(root: Path, pid: str, current: str) -> str:
    path = root / f"{pid}.progress.json"
    if not await asyncio.to_thread(path.exists):
        return "لم يجر التنفيذ."
    record = await asyncio.to_thread(load, path)
    match = "مطابق" if record["expected"] == current else "تغيّرت الحالة"
    return (
        f"{match} | تم {record.get('done', 0)} وتراجع {record.get('undone', 0)} "
        f"| غرفة {record.get('room', '—')} | خطوة معلقة {record.get('pending') or '—'}"
    )


@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
class Management(app_commands.Group, name="gdg", description="Private GDG access reviews"):
    def __init__(self, settings: Settings) -> None:
        super().__init__()
        self.settings = settings

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if (
            not interaction.guild
            or str(interaction.guild.id) != GUILD
            or not self.settings.enable_policy
        ):
            await interaction.response.send_message("الخادم أو الإعداد غير معتمد.", ephemeral=True)
            return False
        if not await require_staff(interaction, self.settings.staff_role_ids):
            return False
        await interaction.response.defer(ephemeral=True, thinking=True)
        member = await interaction.guild.fetch_member(interaction.user.id)
        if not can_manage(member, self.settings.staff_role_ids):
            await interaction.followup.send("تغيرت الصلاحيات.", ephemeral=True)
            return False
        return True

    async def on_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        cause = getattr(error, "original", error)
        if isinstance(cause, app_commands.CheckFailure):
            return
        if isinstance(cause, Refused):
            message = str(cause)
        else:
            LOGGER.error("GDG command failed", exc_info=error)
            message = "تعذر التحقق. راجع الأذونات وقائمة الأعضاء وسجل البوت."
        send = (
            interaction.followup.send
            if interaction.response.is_done()
            else interaction.response.send_message
        )
        await send(message, ephemeral=True)

    async def review(
        self,
        i: discord.Interaction,
        scope: str | None = None,
        *,
        pid: str | None = None,
        maintenance: bool = False,
    ) -> None:
        root = private_dir()
        actor = str(i.user.id)
        s = await Live(i.client, i.guild).read()
        technical = ROLES[TECH] in s.members[actor].roles
        if s.members[actor].bot:
            raise Refused("حساب غير مخوّل.")
        if technical and (pid or not scope):
            raise Refused("التقارير الخاصة غير متاحة لمسؤول ديسكورد.")
        header = "معاينة خاصة فقط"
        if pid:
            record = await asyncio.to_thread(lookup, root, pid)
            scope = record["plan"]["name"]
            maintenance = HR in record["plan"]["approvals"]
            header = await verify_status(root, pid, s.fingerprint())
            if time.time() > record["expires"] or record["plan"]["base"] != s.fingerprint():
                header += " | المعاينة الأصلية منتهية أو مختلفة. التقرير التالي للحالة الحالية."
            else:
                header += f" | {pid} | {record['plan']['approvals']}"
        files = [] if scope else [await asyncio.to_thread(map_audit, s)]
        for name in (
            [scope]
            if scope
            else [
                n
                for n in SCOPES
                if not n.startswith("archive-") and n not in ("pilot", "remaining")
            ]
        ):
            p = await asyncio.to_thread(preview, s, name, maintenance or technical)
            if scope and not pid and p.steps and not p.blockers:
                plan_id = await asyncio.to_thread(save, root, s, p, actor)
                header = f"معاينة صالحة 15 دقيقة | `{plan_id}` | موافقات {p.approvals}"
            if not technical:
                files.append(report(s, p))
        member = await i.guild.fetch_member(i.user.id)
        if not can_manage(member, self.settings.staff_role_ids):
            raise Refused("تغيرت الصلاحيات.")
        if technical:
            await i.followup.send(header + " | يتطلب طلب الصيانة موافقة IR-HR.", ephemeral=True)
            return
        if int(ROLES[TECH]) in member._roles:
            raise Refused("التقارير الخاصة غير متاحة.")
        data = "\n\n".join(files).encode()
        if len(data) > i.filesize_limit:
            raise Refused("التقرير كبير. اختر نطاقًا واحدًا.")
        with closing(discord.File(io.BytesIO(data), filename="gdg-private.txt")) as attachment:
            await i.followup.send(
                header,
                file=attachment,
                ephemeral=True,
                view=ControlPanel(self.settings),
                allowed_mentions=discord.AllowedMentions.none(),
            )

    @app_commands.command(description="تدقيق خاص دون تعديل")
    async def audit(self, interaction: discord.Interaction) -> None:
        await self.review(interaction)

    @app_commands.command(description="معاينة نطاق وحفظ فرق محدد")
    @app_commands.choices(scope=SCOPE_CHOICES)
    async def plan(
        self, interaction: discord.Interaction, scope: str, maintenance: bool = False
    ) -> None:
        await self.review(interaction, scope, maintenance=maintenance)

    @app_commands.command(description="قراءة حالة الخطة وإعادة فحص نطاقها")
    async def verify(self, interaction: discord.Interaction, plan_id: str) -> None:
        await self.review(interaction, pid=plan_id)

    @app_commands.command(
        name="approve", description="اعتماد صيانة أو نشاط، وللأرشفة إقرار حفظ التسليمات والإغلاق"
    )
    async def record(
        self, interaction: discord.Interaction, plan_id: str, role: Literal["IR-HR", "CORE"]
    ) -> None:
        await approve(
            private_dir(),
            Live(interaction.client, interaction.guild),
            plan_id,
            str(interaction.user.id),
            role,
        )
        await interaction.followup.send("سُجلت الموافقة.", ephemeral=True)

    async def run_plan(self, i: discord.Interaction, pid: str, rollback: bool) -> None:
        result = await execute(
            private_dir(),
            Live(i.client, i.guild),
            pid,
            str(i.user.id),
            self.settings.president_id,
            rollback=rollback,
        )
        await i.followup.send(result, ephemeral=True)

    @app_commands.command(description="اعتماد وتنفيذ الخطة المحددة للمالك أو الرئيس المفوض")
    async def apply(self, interaction: discord.Interaction, plan_id: str) -> None:
        await self.run_plan(interaction, plan_id, False)

    @app_commands.command(description="التراجع المشروط عن الخطوات المؤكدة")
    async def rollback(self, interaction: discord.Interaction, plan_id: str) -> None:
        await self.run_plan(interaction, plan_id, True)

    @app_commands.command(
        description="قرار فردي للموارد البشرية بعد التحقق اليدوي من الاستمارة أو التذكرة"
    )
    @app_commands.choices(team=TEAM_CHOICES, previous=TEAM_CHOICES)
    async def membership(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        action: Literal["verify", "primary", "second", "transfer"],
        confirmed: bool,
        team: str | None = None,
        ticket: str | None = None,
        previous: str | None = None,
    ) -> None:
        if not confirmed or int(ROLES[HR]) not in interaction.user._roles:
            raise Refused("يلزم تأكيد الموارد البشرية.")
        message = await change(
            Live(interaction.client, interaction.guild),
            str(interaction.user.id),
            str(member.id),
            action,
            team,
            ticket,
            previous,
        )
        await interaction.followup.send(message, ephemeral=True)
