"""Private interactive controls for Update Departments."""

from __future__ import annotations

import io
from contextlib import closing
from pathlib import Path

import discord
from discord import ui

from bot.checks import can_manage, require_staff
from bot.config import Settings
from bot.departments_service import (
    SCOPE_LABELS,
    DepartmentPreviewResult,
    authorize_operator,
    build_department_preview,
    cancel_department_plan,
    confirm_department_plan,
    rollback_department_plan,
)
from bot.policy.live import Live
from bot.policy.model import GUILD, ROLES, TECH, Refused
from bot.views.access import failure

NO_PINGS = discord.AllowedMentions.none()


def _reaction_toggle_label(enabled: bool) -> str:
    return "Announcement reactions: ON" if enabled else "Announcement reactions: OFF"


async def _verify_member_and_operator(
    i: discord.Interaction, settings: Settings, actor: int, *, need_live: bool = True
) -> Live | bool:
    if not i.guild or str(i.guild.id) != GUILD or i.user.id != actor:
        send = i.followup.send if i.response.is_done() else i.response.send_message
        await send("هذه المعاينة لصاحبها فقط.", ephemeral=True, allowed_mentions=NO_PINGS)
        return False
    if not settings.enable_policy:
        send = i.followup.send if i.response.is_done() else i.response.send_message
        await send(
            "سياسة الوصول معطلة؛ تحديث الأقسام غير متاح.",
            ephemeral=True,
            allowed_mentions=NO_PINGS,
        )
        return False
    if not await require_staff(i, settings.staff_role_ids):
        return False
    if isinstance(i.user, discord.Member) and any(str(r.id) == ROLES[TECH] for r in i.user.roles):
        send = i.followup.send if i.response.is_done() else i.response.send_message
        await send(
            "التقارير الخاصة وتحديث الأقسام غير متاح لمسؤول ديسكورد.",
            ephemeral=True,
            allowed_mentions=NO_PINGS,
        )
        return False
    return Live(i.client, i.guild) if need_live else True


async def _recheck_live_staff(i: discord.Interaction, settings: Settings, live: Live) -> None:
    member = await i.guild.fetch_member(i.user.id)
    if not can_manage(member, settings.staff_role_ids):
        raise Refused("تغيرت صلاحيات الطاقم.")
    if any(str(r.id) == ROLES[TECH] for r in member.roles):
        raise Refused("التقارير الخاصة وتحديث الأقسام غير متاح لمسؤول ديسكورد.")
    state = await live.read()
    authorize_operator(state, str(i.user.id), settings.president_id)


def _attach_report(text: str, filename: str, filesize_limit: int) -> discord.File | None:
    data = text.encode("utf-8")
    if len(data) > filesize_limit:
        return None
    return discord.File(io.BytesIO(data), filename=filename)


class DepartmentRollbackView(ui.View):
    def __init__(
        self,
        settings: Settings,
        actor: int,
        plan_id: str,
        *,
        root: Path | None = None,
    ) -> None:
        super().__init__(timeout=900)
        self.settings = settings
        self.actor = actor
        self.plan_id = plan_id
        self.root = root
        self._busy = False
        self._done = False
        self.rollback_button = ui.Button(
            label="تراجع مشروط",
            style=discord.ButtonStyle.danger,
        )
        self.rollback_button.callback = self.rollback
        self.add_item(self.rollback_button)

    async def rollback(self, i: discord.Interaction) -> None:
        live = await _verify_member_and_operator(i, self.settings, self.actor)
        if not isinstance(live, Live):
            return
        if self._busy or self._done:
            await i.response.send_message(
                "تم تنفيذ هذا الطلب أو يجري تنفيذه الآن.", ephemeral=True, allowed_mentions=NO_PINGS
            )
            return
        self._busy = True
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            await _recheck_live_staff(i, self.settings, live)
            result = await rollback_department_plan(
                live, self.settings, str(i.user.id), self.plan_id, root=self.root
            )
            self._done = True
            self.rollback_button.disabled = True
            attachment = _attach_report(
                result.report_text, "gdg-departments-rollback.txt", i.filesize_limit
            )
            if attachment is not None:
                with closing(attachment) as report_file:
                    await i.followup.send(
                        result.message,
                        file=report_file,
                        ephemeral=True,
                        allowed_mentions=NO_PINGS,
                    )
            else:
                await i.followup.send(result.message, ephemeral=True, allowed_mentions=NO_PINGS)
        except Exception as exc:
            await failure(i, exc)
        finally:
            self._busy = False


class DepartmentPreviewView(ui.View):
    def __init__(
        self,
        settings: Settings,
        actor: int,
        result: DepartmentPreviewResult,
        *,
        root: Path | None = None,
    ) -> None:
        super().__init__(timeout=900)
        self.settings = settings
        self.actor = actor
        self.result = result
        self.root = root
        self.page_index = 0
        self._busy = False
        self._finished = False

        self.prev_button = ui.Button(
            label="السابق", style=discord.ButtonStyle.secondary, row=0, disabled=True
        )
        self.prev_button.callback = self.prev_page
        self.add_item(self.prev_button)

        self.next_button = ui.Button(
            label="التالي",
            style=discord.ButtonStyle.secondary,
            row=0,
            disabled=len(result.pages) <= 1,
        )
        self.next_button.callback = self.next_page
        self.add_item(self.next_button)

        self.confirm_button: ui.Button[DepartmentPreviewView] | None = None
        self.cancel_button: ui.Button[DepartmentPreviewView] | None = None
        if result.can_confirm and result.plan_id:
            self.confirm_button = ui.Button(
                label="تأكيد تطبيق التغييرات",
                style=discord.ButtonStyle.danger,
                row=1,
            )
            self.confirm_button.callback = self.confirm
            self.add_item(self.confirm_button)

            self.cancel_button = ui.Button(
                label="إلغاء",
                style=discord.ButtonStyle.secondary,
                row=1,
            )
            self.cancel_button.callback = self.cancel
            self.add_item(self.cancel_button)

    def _disable_actions(self) -> None:
        if self.confirm_button is not None:
            self.confirm_button.disabled = True
        if self.cancel_button is not None:
            self.cancel_button.disabled = True

    def _page_text(self) -> str:
        total = len(self.result.pages)
        return f"صفحة {self.page_index + 1}/{total}\n{self.result.pages[self.page_index]}"

    async def _show_page(self, i: discord.Interaction, delta: int) -> None:
        if not await _verify_member_and_operator(i, self.settings, self.actor, need_live=False):
            return
        self.page_index = max(0, min(len(self.result.pages) - 1, self.page_index + delta))
        self.prev_button.disabled = self.page_index == 0
        self.next_button.disabled = self.page_index >= len(self.result.pages) - 1
        await i.response.send_message(self._page_text(), ephemeral=True, allowed_mentions=NO_PINGS)

    async def prev_page(self, i: discord.Interaction) -> None:
        await self._show_page(i, -1)

    async def next_page(self, i: discord.Interaction) -> None:
        await self._show_page(i, 1)

    async def confirm(self, i: discord.Interaction) -> None:
        live = await _verify_member_and_operator(i, self.settings, self.actor)
        if not isinstance(live, Live):
            return
        if self._busy or self._finished or not self.result.plan_id:
            await i.response.send_message(
                "هذه الخطة غير قابلة للتأكيد أو نُفذت/أُلغيت من قبل.",
                ephemeral=True,
                allowed_mentions=NO_PINGS,
            )
            return
        self._busy = True
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            await _recheck_live_staff(i, self.settings, live)
            execution = await confirm_department_plan(
                live, self.settings, str(i.user.id), self.result.plan_id, root=self.root
            )
            self._finished = True
            self._disable_actions()
            rollback_view = DepartmentRollbackView(
                self.settings, self.actor, self.result.plan_id, root=self.root
            )
            attachment = _attach_report(
                execution.report_text, "gdg-departments-result.txt", i.filesize_limit
            )
            if attachment is not None:
                with closing(attachment) as report_file:
                    await i.followup.send(
                        execution.message,
                        file=report_file,
                        view=rollback_view,
                        ephemeral=True,
                        allowed_mentions=NO_PINGS,
                    )
            else:
                await i.followup.send(
                    execution.message,
                    view=rollback_view,
                    ephemeral=True,
                    allowed_mentions=NO_PINGS,
                )
        except Exception as exc:
            await failure(i, exc)
        finally:
            self._busy = False

    async def cancel(self, i: discord.Interaction) -> None:
        live = await _verify_member_and_operator(i, self.settings, self.actor)
        if not isinstance(live, Live):
            return
        if self._busy or self._finished or not self.result.plan_id:
            await i.response.send_message(
                "هذه الخطة نُفذت أو أُلغيت من قبل.", ephemeral=True, allowed_mentions=NO_PINGS
            )
            return
        self._busy = True
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            await _recheck_live_staff(i, self.settings, live)
            message = await cancel_department_plan(
                live, self.settings, str(i.user.id), self.result.plan_id, root=self.root
            )
            self._finished = True
            self._disable_actions()
            await i.followup.send(message, ephemeral=True, allowed_mentions=NO_PINGS)
        except Exception as exc:
            await failure(i, exc)
        finally:
            self._busy = False


class DepartmentSelection(ui.View):
    def __init__(
        self,
        settings: Settings,
        actor: int,
        *,
        allow_announcement_reactions: bool = True,
        root: Path | None = None,
    ) -> None:
        super().__init__(timeout=180)
        self.settings = settings
        self.actor = actor
        self.allow_announcement_reactions = allow_announcement_reactions
        self.root = root
        self.selection = ui.Select(
            placeholder="Choose departments",
            options=[
                discord.SelectOption(label=label, value=value) for value, label in SCOPE_LABELS
            ],
        )
        self.selection.callback = self.preview
        self.add_item(self.selection)

        self.reactions_button = ui.Button(
            label=_reaction_toggle_label(self.allow_announcement_reactions),
            style=discord.ButtonStyle.secondary,
            row=1,
        )
        self.reactions_button.callback = self.toggle_reactions
        self.add_item(self.reactions_button)

    async def toggle_reactions(self, i: discord.Interaction) -> None:
        if not await _verify_member_and_operator(i, self.settings, self.actor, need_live=False):
            return
        self.allow_announcement_reactions = not self.allow_announcement_reactions
        self.reactions_button.label = _reaction_toggle_label(self.allow_announcement_reactions)
        note = (
            "تفاعلات الإعلانات مفعّلة (`allow_announcement_reactions=true`)."
            if self.allow_announcement_reactions
            else (
                "تفاعلات الإعلانات معطّلة (`allow_announcement_reactions=false`). "
                "ملاحظة: قد يتيح ديسكورد استخدام تفاعل موجود مسبقًا."
            )
        )
        await i.response.send_message(note, ephemeral=True, allowed_mentions=NO_PINGS)

    async def preview(self, i: discord.Interaction) -> None:
        live = await _verify_member_and_operator(i, self.settings, self.actor)
        if not isinstance(live, Live):
            return
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            await _recheck_live_staff(i, self.settings, live)
            result = await build_department_preview(
                live,
                self.settings,
                str(i.user.id),
                self.selection.values[0],
                allow_announcement_reactions=self.allow_announcement_reactions,
                root=self.root,
            )
            preview_view = DepartmentPreviewView(self.settings, self.actor, result, root=self.root)
            message_text = result.summary_text
            if len(message_text) > 1950:
                message_text = message_text[:1950]
            attachment = _attach_report(
                result.report_text, "gdg-departments-preview.txt", i.filesize_limit
            )
            if attachment is not None:
                with closing(attachment) as report_file:
                    await i.followup.send(
                        message_text,
                        file=report_file,
                        view=preview_view,
                        ephemeral=True,
                        allowed_mentions=NO_PINGS,
                    )
            else:
                await i.followup.send(
                    message_text,
                    view=preview_view,
                    ephemeral=True,
                    allowed_mentions=NO_PINGS,
                )
        except Exception as exc:
            await failure(i, exc)


async def open_departments(i: discord.Interaction, settings: Settings) -> None:
    if not i.guild or str(i.guild.id) != GUILD:
        await i.response.send_message(
            "الخادم غير معتمد.", ephemeral=True, allowed_mentions=NO_PINGS
        )
        return
    if not await require_staff(i, settings.staff_role_ids):
        return
    if isinstance(i.user, discord.Member) and any(str(r.id) == ROLES[TECH] for r in i.user.roles):
        await i.response.send_message(
            "التقارير الخاصة وتحديث الأقسام غير متاح لمسؤول ديسكورد.",
            ephemeral=True,
            allowed_mentions=NO_PINGS,
        )
        return
    if not settings.enable_policy:
        await i.response.send_message(
            "سياسة الوصول معطلة؛ تحديث الأقسام غير متاح.",
            ephemeral=True,
            allowed_mentions=NO_PINGS,
        )
        return
    await i.response.defer(ephemeral=True, thinking=True)
    try:
        live = Live(i.client, i.guild)
        await _recheck_live_staff(i, settings, live)
        mode_note = (
            "وضع المعاينة فقط (التطبيق معطل)."
            if settings.dry_run
            else "اختر النطاق لإنشاء معاينة خاصة قبل التأكيد."
        )
        await i.followup.send(
            mode_note,
            view=DepartmentSelection(settings, i.user.id),
            ephemeral=True,
            allowed_mentions=NO_PINGS,
        )
    except Exception as exc:
        await failure(i, exc)
