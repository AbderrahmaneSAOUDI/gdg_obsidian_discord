"""Ephemeral staff workflow to scan, select channels via checkboxes, clear, and export."""

from __future__ import annotations

import asyncio
import io
import logging
from contextlib import closing
from typing import Any

import discord
from discord import ui

from bot.checks import can_manage, require_staff
from bot.config import Settings
from bot.message_clear import (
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

LOGGER = logging.getLogger(__name__)

CLEAR_BUTTON_CUSTOM_ID = "gdg:control:clear_messages"
MEMBER_SELECT_CUSTOM_ID = "gdg:clear:member"
SELECT_CHANNELS_CUSTOM_ID = "gdg:clear:select_channels"
PREV_PAGE_CUSTOM_ID = "gdg:clear:prev_page"
NEXT_PAGE_CUSTOM_ID = "gdg:clear:next_page"
EXECUTE_CUSTOM_ID = "gdg:clear:execute"
CANCEL_CUSTOM_ID = "gdg:clear:cancel"

OPTIONS_PER_GROUP = 10
GROUPS_PER_MODAL = 5
CHANNELS_PER_PAGE = OPTIONS_PER_GROUP * GROUPS_PER_MODAL
MAX_ATTACHMENTS_PER_MESSAGE = 10

CLEAR_LOCK = asyncio.Lock()
NO_PINGS = discord.AllowedMentions.none()


async def _send_ephemeral(
    interaction: discord.Interaction,
    text: str,
    *,
    view: ui.View | None = None,
) -> None:
    send = (
        interaction.followup.send
        if interaction.response.is_done()
        else (interaction.response.send_message)
    )
    if view is None:
        await send(text, ephemeral=True, allowed_mentions=NO_PINGS)
    else:
        await send(text, view=view, ephemeral=True, allowed_mentions=NO_PINGS)


async def _check_staff_access(interaction: discord.Interaction, settings: Settings) -> bool:
    if (
        not interaction.guild
        or str(interaction.guild.id) != GUILD
        or not isinstance(interaction.user, discord.Member)
    ):
        await _send_ephemeral(interaction, "Use this panel in the configured server.")
        return False
    if not await require_staff(interaction, settings.staff_role_ids):
        return False
    if any(str(role.id) == ROLES[TECH] for role in interaction.user.roles):
        await _send_ephemeral(interaction, "Private reports are restricted.")
        return False
    return True


async def _handle_error(interaction: discord.Interaction, error: Exception) -> None:
    if isinstance(error, discord.InteractionResponded) or (
        isinstance(error, discord.HTTPException) and error.code in {10062, 40060}
    ):
        LOGGER.warning("Clear-messages interaction expired or already acknowledged.")
        return
    LOGGER.error("Clear-messages action failed", exc_info=error)
    try:
        await _send_ephemeral(interaction, "Action failed. Check bot permissions and try again.")
    except (discord.HTTPException, discord.InteractionResponded):
        LOGGER.exception("Could not deliver clear-messages error reply")


class ChannelCheckboxModal(ui.Modal):
    """Modal presenting up to 50 channels per page as native CheckboxGroup controls."""

    def __init__(self, result_view: ClearResultView, page: int) -> None:
        super().__init__(
            title=f"Select channels ({page + 1}/{result_view.total_pages})",
            timeout=300,
        )
        self.result_view = result_view
        self.page = page
        self.groups: list[ui.CheckboxGroup[ChannelCheckboxModal]] = []
        self.page_channel_ids: set[int] = set()

        page_channels = result_view.page_channels(page)
        for group_index, start in enumerate(range(0, len(page_channels), OPTIONS_PER_GROUP)):
            chunk = page_channels[start : start + OPTIONS_PER_GROUP]
            options = [
                discord.CheckboxGroupOption(
                    label=format_channel_label(ch),
                    value=str(ch.channel_id),
                    description=format_channel_description(ch),
                    default=ch.channel_id in result_view.selected_ids,
                )
                for ch in chunk
            ]
            self.page_channel_ids.update(ch.channel_id for ch in chunk)
            group: ui.CheckboxGroup[ChannelCheckboxModal] = ui.CheckboxGroup(
                custom_id=f"gdg:clear:group:{page}:{group_index}",
                required=False,
                min_values=0,
                max_values=len(chunk),
                options=options,
            )
            range_start = page * CHANNELS_PER_PAGE + start + 1
            range_end = range_start + len(chunk) - 1
            self.add_item(ui.Label(text=f"Channels {range_start}-{range_end}", component=group))
            self.groups.append(group)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await _check_staff_access(interaction, self.result_view.settings):
            return
        if self.result_view.completed:
            await _send_ephemeral(interaction, "This clear session has already finished.")
            return

        picked = {int(value) for group in self.groups for value in group.values}
        self.result_view.selected_ids.difference_update(self.page_channel_ids)
        self.result_view.selected_ids.update(picked & self.page_channel_ids)

        if self.result_view.total_pages == 1:
            if not self.result_view.selected_ids:
                await _send_ephemeral(interaction, "No channels selected. Nothing was deleted.")
                return
            await self.result_view.execute_clear(interaction)
            return

        self.result_view.refresh_buttons()
        summary = format_scan_summary(
            self.result_view.scan,
            selected_ids=self.result_view.selected_ids,
            page=self.result_view.page,
            page_size=CHANNELS_PER_PAGE,
        )
        await interaction.response.edit_message(content=summary, view=self.result_view)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await _handle_error(interaction, error)


class ClearResultView(ui.View):
    """Ephemeral view showing scan counts and launching channel checkboxes."""

    def __init__(self, settings: Settings, scan: ScanResult) -> None:
        super().__init__(timeout=300)
        self.settings = settings
        self.scan = scan
        self.page = 0
        self.selected_ids: set[int] = set()
        self.completed = False
        self.refresh_buttons()

    @property
    def total_pages(self) -> int:
        count = len(self.scan.deletable_channels)
        return max(1, (count + CHANNELS_PER_PAGE - 1) // CHANNELS_PER_PAGE)

    def page_channels(self, page: int) -> list[Any]:
        start = page * CHANNELS_PER_PAGE
        return self.scan.deletable_channels[start : start + CHANNELS_PER_PAGE]

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _check_staff_access(interaction, self.settings)

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: ui.Item[Any],
    ) -> None:
        del item
        await _handle_error(interaction, error)

    def refresh_buttons(self) -> None:
        self.clear_items()
        deletable = self.scan.deletable_channels
        if deletable and not self.completed:
            label = (
                "Select channels"
                if self.total_pages == 1
                else f"Select channels ({self.page * CHANNELS_PER_PAGE + 1}"
                f"-{min((self.page + 1) * CHANNELS_PER_PAGE, len(deletable))})"
            )
            select_btn: ui.Button[ClearResultView] = ui.Button(
                label=label,
                style=discord.ButtonStyle.primary,
                custom_id=SELECT_CHANNELS_CUSTOM_ID,
            )
            select_btn.callback = self.open_checkboxes
            self.add_item(select_btn)

            if self.total_pages > 1:
                prev_btn: ui.Button[ClearResultView] = ui.Button(
                    label="Prev",
                    style=discord.ButtonStyle.secondary,
                    custom_id=PREV_PAGE_CUSTOM_ID,
                    disabled=self.page == 0,
                )
                prev_btn.callback = self.prev_page
                self.add_item(prev_btn)

                next_btn: ui.Button[ClearResultView] = ui.Button(
                    label="Next",
                    style=discord.ButtonStyle.secondary,
                    custom_id=NEXT_PAGE_CUSTOM_ID,
                    disabled=self.page >= self.total_pages - 1,
                )
                next_btn.callback = self.next_page
                self.add_item(next_btn)

                exec_btn: ui.Button[ClearResultView] = ui.Button(
                    label=f"Clear selected ({len(self.selected_ids)})",
                    style=discord.ButtonStyle.danger,
                    custom_id=EXECUTE_CUSTOM_ID,
                    disabled=not self.selected_ids,
                )
                exec_btn.callback = self.execute_clear
                self.add_item(exec_btn)

            cancel_btn: ui.Button[ClearResultView] = ui.Button(
                label="Cancel",
                style=discord.ButtonStyle.secondary,
                custom_id=CANCEL_CUSTOM_ID,
            )
            cancel_btn.callback = self.cancel
            self.add_item(cancel_btn)

    async def open_checkboxes(self, interaction: discord.Interaction) -> None:
        if self.completed:
            await _send_ephemeral(interaction, "This clear session has already finished.")
            return
        await interaction.response.send_modal(ChannelCheckboxModal(self, self.page))

    async def prev_page(self, interaction: discord.Interaction) -> None:
        if self.page > 0:
            self.page -= 1
        self.refresh_buttons()
        await interaction.response.edit_message(
            content=format_scan_summary(
                self.scan,
                selected_ids=self.selected_ids,
                page=self.page,
                page_size=CHANNELS_PER_PAGE,
            ),
            view=self,
        )

    async def next_page(self, interaction: discord.Interaction) -> None:
        if self.page < self.total_pages - 1:
            self.page += 1
        self.refresh_buttons()
        await interaction.response.edit_message(
            content=format_scan_summary(
                self.scan,
                selected_ids=self.selected_ids,
                page=self.page,
                page_size=CHANNELS_PER_PAGE,
            ),
            view=self,
        )

    async def cancel(self, interaction: discord.Interaction) -> None:
        self.completed = True
        self.stop()
        self.refresh_buttons()
        await interaction.response.edit_message(
            content="Cancelled. No messages were deleted.",
            view=self,
        )

    async def execute_clear(self, interaction: discord.Interaction) -> None:
        if self.completed:
            await _send_ephemeral(interaction, "This clear session has already finished.")
            return
        if not self.selected_ids:
            await _send_ephemeral(interaction, "No channels selected. Nothing was deleted.")
            return
        if CLEAR_LOCK.locked():
            await _send_ephemeral(
                interaction,
                "Another message scan or clear is running. Try again shortly.",
            )
            return

        async with CLEAR_LOCK:
            self.completed = True
            self.stop()
            await interaction.response.defer(ephemeral=True, thinking=True)
            selected = set(self.selected_ids)
            reason = f"Cleared by staff {interaction.user.id} for user {self.scan.target_id}"
            report = await delete_selected_messages(self.scan, selected, reason=reason)

            # Recheck staff membership before delivering the private Markdown export.
            assert interaction.guild is not None
            member = await interaction.guild.fetch_member(interaction.user.id)
            if not can_manage(member, self.settings.staff_role_ids) or any(
                str(role.id) == ROLES[TECH] for role in member.roles
            ):
                await _send_ephemeral(
                    interaction,
                    "Deletion finished, but staff access is required to download the export.",
                )
                return

            markdown = build_markdown_export(
                self.scan,
                report,
                actor_name=interaction.user.name,
                actor_id=interaction.user.id,
            )
            filename = sanitize_filename(self.scan.target_name, self.scan.target_id)
            parts = split_markdown_files(filename, markdown, interaction.filesize_limit)

            summary_lines = [
                f"Cleared **{report.deleted_count}** message(s) for "
                f"**{self.scan.target_display_name}** (`@{self.scan.target_name}`) "
                f"across **{len(report.deleted_by_channel)}** channel(s).",
            ]
            if report.not_found_count:
                summary_lines.append(f"Already removed: {report.not_found_count}.")
            if report.failed_count:
                summary_lines.append(f"Failed to delete: {report.failed_count}.")
            if report.errors:
                summary_lines.append("Notes: " + "; ".join(report.errors[:5]))
            summary_text = "\n".join(summary_lines)

            for batch_index in range(0, len(parts), MAX_ATTACHMENTS_PER_MESSAGE):
                batch = parts[batch_index : batch_index + MAX_ATTACHMENTS_PER_MESSAGE]
                buffers = [io.BytesIO(data) for _, data in batch]
                files = [
                    discord.File(buf, filename=name)
                    for (name, _), buf in zip(batch, buffers, strict=True)
                ]
                try:
                    await interaction.followup.send(
                        summary_text if batch_index == 0 else "Continued Markdown export:",
                        files=files,
                        ephemeral=True,
                        allowed_mentions=NO_PINGS,
                    )
                finally:
                    for file_obj in files:
                        with closing(file_obj):
                            pass

            LOGGER.info(
                "Cleared %s messages (%s failed, %s missing) for user %s in guild %s by staff %s",
                report.deleted_count,
                report.failed_count,
                report.not_found_count,
                self.scan.target_id,
                self.scan.guild_id,
                interaction.user.id,
            )


class MemberSelectView(ui.View):
    """Ephemeral dropdown asking staff which member's messages to scan and clear."""

    def __init__(self, settings: Settings) -> None:
        super().__init__(timeout=120)
        self.settings = settings
        self.member_select: ui.UserSelect[MemberSelectView] = ui.UserSelect(
            placeholder="Choose a member to clear...",
            min_values=1,
            max_values=1,
            custom_id=MEMBER_SELECT_CUSTOM_ID,
        )
        self.member_select.callback = self.on_select
        self.add_item(self.member_select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _check_staff_access(interaction, self.settings)

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: ui.Item[Any],
    ) -> None:
        del item
        await _handle_error(interaction, error)

    async def on_select(self, interaction: discord.Interaction) -> None:
        if CLEAR_LOCK.locked():
            await _send_ephemeral(
                interaction,
                "Another message scan or clear is running. Try again shortly.",
            )
            return

        target = self.member_select.values[0]
        assert interaction.guild is not None
        message_content_enabled = bool(
            getattr(getattr(interaction.client, "intents", None), "message_content", False)
        )
        async with CLEAR_LOCK:
            await interaction.response.defer(ephemeral=True, thinking=True)
            scan = await scan_user_messages(
                interaction.guild,
                target,
                message_content_enabled=message_content_enabled,
            )

        result_view = ClearResultView(self.settings, scan)
        summary = format_scan_summary(
            scan,
            selected_ids=result_view.selected_ids,
            page=result_view.page,
            page_size=CHANNELS_PER_PAGE,
        )
        await _send_ephemeral(
            interaction,
            summary,
            view=result_view if scan.deletable_channels else None,
        )
