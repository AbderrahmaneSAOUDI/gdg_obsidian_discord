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
    if record.get("cancelled"):
        return "أُلغيت الخطة."
    match = "مطابق" if record["expected"] == current else "تغيّرت الحالة"
    created = record.get("created") or {}
    created_label = f"{len(created)} قناة" if created else str(record.get("room", "—"))
    pending = record.get("pending_create") or record.get("pending") or "—"
    return (
        f"{match} | تم {record.get('done', 0)} وتراجع {record.get('undone', 0)} "
        f"| مستحدث {created_label} | خطوة معلقة {pending}"
    )


@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
class Management(app_commands.Group, name="gdg", description="Private GDG access reviews"):
    def __init__(self, settings: Settings) -> None:
        super().__init__()
        self.settings = settings

    def require_writes(self) -> None:
        if self.settings.dry_run or not self.settings.enable_policy:
            raise Refused("وضع المعاينة فقط. التعديلات والاعتمادات معطلة.")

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
        if isinstance(cause, discord.InteractionResponded) or (
            isinstance(cause, discord.HTTPException) and cause.code in {10062, 40060, 50027}
        ):
            LOGGER.warning("GDG command interaction expired or already acknowledged.")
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
        try:
            await send(
                message,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.HTTPException, discord.InteractionResponded):
            LOGGER.exception("Could not deliver the private GDG command error")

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
        header = "معاينة خاصة فقط. لا تنفيذ ولا اعتماد."
        allow_reactions = True
        if pid:
            record = await asyncio.to_thread(lookup, root, pid)
            scope = record["plan"]["name"]
            maintenance = HR in record["plan"]["approvals"]
            allow_reactions = (
                record["plan"].get("options", {}).get("allow_announcement_reactions", True)
            )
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
            p = await asyncio.to_thread(
                preview,
                s,
                name,
                maintenance or technical,
                allow_announcement_reactions=allow_reactions,
            )
            if scope and not pid and p.steps and not p.blockers and not self.settings.dry_run:
                plan_id = await asyncio.to_thread(save, root, s, p, actor)
                header = f"معاينة صالحة 15 دقيقة | `{plan_id}` | موافقات {p.approvals}"
            if not technical:
                files.append(report(s, p))
        member = await i.guild.fetch_member(i.user.id)
        if not can_manage(member, self.settings.staff_role_ids):
            raise Refused("تغيرت الصلاحيات.")
        if technical:
            await i.followup.send(header + " | تتطلب الصيانة موافقة IR-HR.", ephemeral=True)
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
        await self.record_approval(interaction, plan_id, role)

    async def record_approval(
        self, interaction: discord.Interaction, plan_id: str, role: str
    ) -> None:
        self.require_writes()
        await approve(
            private_dir(),
            Live(interaction.client, interaction.guild),
            plan_id,
            str(interaction.user.id),
            role,
        )
        await interaction.followup.send("سُجلت الموافقة.", ephemeral=True)

    async def run_plan(self, i: discord.Interaction, pid: str, rollback: bool) -> None:
        self.require_writes()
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
        await self.manage_member(interaction, member.id, action, confirmed, team, ticket, previous)

    async def manage_member(
        self,
        interaction: discord.Interaction,
        member_id: int,
        action: str,
        confirmed: bool,
        team: str | None,
        ticket: str | None,
        previous: str | None,
    ) -> None:
        self.require_writes()
        if not confirmed or int(ROLES[HR]) not in interaction.user._roles:
            raise Refused("يلزم تأكيد الموارد البشرية.")
        message = await change(
            Live(interaction.client, interaction.guild),
            str(interaction.user.id),
            str(member_id),
            action,
            team,
            ticket,
            previous,
        )
        await interaction.followup.send(message, ephemeral=True)
