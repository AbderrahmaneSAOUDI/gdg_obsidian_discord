"""Private, short-lived controls using the same authorization as the guild group."""

from __future__ import annotations

import logging
from functools import partial
from typing import TYPE_CHECKING

import discord
from discord import ui

from bot.checks import require_staff
from bot.policy.model import CORE, HR, ROLES, TECH, Refused
from bot.policy.rules import SCOPES, TEAMS

if TYPE_CHECKING:
    from bot.policy.commands import Management

LOGGER = logging.getLogger(__name__)


async def failure(i: discord.Interaction, error: Exception) -> None:
    if isinstance(error, discord.InteractionResponded) or (
        isinstance(error, discord.HTTPException) and error.code in {10062, 40060, 50027}
    ):
        LOGGER.warning("Access panel interaction expired or already acknowledged.")
        return
    if not isinstance(error, Refused):
        LOGGER.error("Access panel failed", exc_info=error)
    send = i.followup.send if i.response.is_done() else i.response.send_message
    try:
        await send(
            str(error) if isinstance(error, Refused) else "تعذر إكمال الطلب.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except (discord.HTTPException, discord.InteractionResponded):
        LOGGER.exception("Could not deliver the private access panel error")


class PlanModal(ui.Modal):
    plan_id = ui.TextInput(label="معرّف الخطة", min_length=32, max_length=32)

    def __init__(self, group: Management, action: str, title: str) -> None:
        super().__init__(title=title, timeout=120)
        self.group = group
        self.action = action

    async def on_submit(self, i: discord.Interaction) -> None:
        if not await self.group.interaction_check(i):
            return
        pid = self.plan_id.value
        if self.action == "verify":
            await self.group.review(i, pid=pid)
        elif self.action in (CORE, HR):
            await self.group.record_approval(i, pid, self.action)
        elif self.action in ("apply", "rollback"):
            await self.group.run_plan(i, pid, self.action == "rollback")

    async def on_error(self, i: discord.Interaction, error: Exception) -> None:
        await failure(i, error)


class MembershipModal(ui.Modal):
    def __init__(self, group: Management) -> None:
        super().__init__(title="تأكيد قرار فردي للموارد البشرية", timeout=120)
        self.group = group
        self.member = ui.UserSelect(required=True)
        self.action = ui.Select(
            options=[
                discord.SelectOption(label=label, value=value)
                for label, value in (
                    ("تحققت من استمارة التسجيل أو العودة", "verify"),
                    ("اعتمدت القسم الأساسي", "primary"),
                    ("اعتمدت تذكرة إضافة قسم ثانٍ", "second"),
                    ("اعتمدت تذكرة النقل", "transfer"),
                )
            ]
        )
        self.team, self.previous = (
            ui.Select(
                required=False, min_values=0, options=[discord.SelectOption(label=t) for t in TEAMS]
            )
            for _ in range(2)
        )
        self.ticket = ui.TextInput(required=False, max_length=20)
        for label, item in (
            ("العضو", self.member),
            ("أؤكد الإجراء التالي", self.action),
            ("القسم المطلوب عند التعيين", self.team),
            ("القسم السابق للنقل فقط", self.previous),
            ("رقم التذكرة للنقل أو القسم الثاني", self.ticket),
        ):
            self.add_item(ui.Label(text=label, component=item))

    async def on_submit(self, i: discord.Interaction) -> None:
        if not await self.group.interaction_check(i):
            return
        await self.group.manage_member(
            i,
            self.member.values[0].id,
            self.action.values[0],
            True,
            self.team.values[0] if self.team.values else None,
            self.ticket.value.strip() or None,
            self.previous.values[0] if self.previous.values else None,
        )

    async def on_error(self, i: discord.Interaction, error: Exception) -> None:
        await failure(i, error)


class AccessMenu(ui.View):
    def __init__(self, group: Management) -> None:
        super().__init__(timeout=180)
        self.group = group
        self.scope = ui.Select(
            placeholder="معاينة نطاق واحد",
            options=[discord.SelectOption(label=name) for name in SCOPES],
        )
        self.scope.callback = self.plan
        self.add_item(self.scope)
        actions = {"verify": "تحقق من خطة"}
        if not group.settings.dry_run:
            membership = ui.Button(label="قرار عضوية IR-HR", row=1)
            membership.callback = self.membership
            self.add_item(membership)
            actions.update(
                {
                    HR: "اعتماد صيانة IR-HR",
                    CORE: "اعتماد نشاط أو إغلاق وحفظ التسليمات",
                    "apply": "اعتماد وتنفيذ",
                    "rollback": "تراجع مشروط",
                }
            )
        for action, label in actions.items():
            button = ui.Button(
                label=label,
                row=2,
                style=discord.ButtonStyle.danger
                if action in ("apply", "rollback")
                else discord.ButtonStyle.secondary,
            )
            button.callback = partial(self.prompt, action=action, title=label)
            self.add_item(button)

    async def interaction_check(self, i: discord.Interaction) -> bool:
        return await require_staff(i, self.group.settings.staff_role_ids)

    async def membership(self, i: discord.Interaction) -> None:
        if not await self.interaction_check(i):
            return
        if int(ROLES[HR]) not in i.user._roles or int(ROLES[TECH]) in i.user._roles:
            raise Refused("القرار للموارد البشرية فقط.")
        await i.response.send_modal(MembershipModal(self.group))

    async def prompt(self, i: discord.Interaction, *, action: str, title: str) -> None:
        if await self.interaction_check(i):
            await i.response.send_modal(PlanModal(self.group, action, title))

    async def plan(self, i: discord.Interaction) -> None:
        if await self.group.interaction_check(i):
            await self.group.review(i, self.scope.values[0])

    @ui.button(label="تدقيق خاص", style=discord.ButtonStyle.primary, row=1)
    async def audit(self, i: discord.Interaction, button: ui.Button) -> None:
        if await self.group.interaction_check(i):
            await self.group.review(i)

    async def on_error(self, i: discord.Interaction, error: Exception, item: ui.Item) -> None:
        await failure(i, error)
