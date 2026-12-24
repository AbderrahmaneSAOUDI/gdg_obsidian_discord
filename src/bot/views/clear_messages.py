"""Ephemeral staff workflow to scan, select channels via checkboxes, clear, and export."""

from __future__ import annotations

import asyncio
import io
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import closing
from typing import Any

import discord
from discord import ui

from bot.checks import can_manage, require_staff
from bot.config import Settings
from bot.message_clear import (
    ALL_FILTER_KEYS,
    MESSAGE_FILTERS,
    PROJECT_ROOT,
    DeleteProgress,
    ScanProgress,
    ScanResult,
    build_markdown_export,
    delete_selected_messages,
    format_channel_description,
    format_channel_label,
    format_duration,
    format_scan_summary,
    sanitize_filename,
    save_markdown_export,
    scan_user_messages,
    split_markdown_files,
)
from bot.policy.model import GUILD, ROLES, TECH

LOGGER = logging.getLogger(__name__)

CLEAR_BUTTON_CUSTOM_ID = "gdg:control:clear_messages"
MEMBER_SELECT_CUSTOM_ID = "gdg:clear:member"
SCOPE_SELECT_CUSTOM_ID = "gdg:clear:scope_channels"
SCAN_ALL_CUSTOM_ID = "gdg:clear:scan_all"
SCOPE_CANCEL_CUSTOM_ID = "gdg:clear:scope_cancel"
FILTER_BUTTON_CUSTOM_ID = "gdg:clear:filters"
SELECT_CHANNELS_CUSTOM_ID = "gdg:clear:select_channels"
PREV_PAGE_CUSTOM_ID = "gdg:clear:prev_page"
NEXT_PAGE_CUSTOM_ID = "gdg:clear:next_page"
EXECUTE_CUSTOM_ID = "gdg:clear:execute"
CANCEL_CUSTOM_ID = "gdg:clear:cancel"

OPTIONS_PER_GROUP = 10
GROUPS_PER_MODAL = 5
CHANNELS_PER_PAGE = OPTIONS_PER_GROUP * GROUPS_PER_MODAL
MAX_ATTACHMENTS_PER_MESSAGE = 10
PROGRESS_EDIT_INTERVAL = 3.0

CLEAR_LOCK = asyncio.Lock()
NO_PINGS = discord.AllowedMentions.none()


def _make_progress_updater(
    interaction: discord.Interaction,
    *,
    min_interval: float = PROGRESS_EDIT_INTERVAL,
) -> Callable[[str], Awaitable[None]]:
    last_edit = 0.0
    expired = False

    async def _update(text: str) -> None:
        nonlocal last_edit, expired
        if expired:
            return
        now = time.monotonic()
        if last_edit and (now - last_edit) < min_interval:
            return
        last_edit = now
        try:
            await interaction.edit_original_response(content=text, view=None)
        except discord.HTTPException as exc:
            if exc.code in {10062, 50027}:
                expired = True
                LOGGER.warning(
                    "Progress updates stopped because the interaction token expired (code=%s).",
                    exc.code,
                )
            else:
                LOGGER.debug("Skipping transient progress edit failure (code=%s).", exc.code)

    return _update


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
        isinstance(error, discord.HTTPException) and error.code in {10062, 40060, 50027}
    ):
        LOGGER.warning("Clear-messages interaction expired or already acknowledged.")
        return
    LOGGER.error("Clear-messages action failed", exc_info=error)
    try:
        await _send_ephemeral(interaction, "Action failed. Check bot permissions and try again.")
    except (discord.HTTPException, discord.InteractionResponded):
        LOGGER.exception("Could not deliver clear-messages error reply")


class FilterCheckboxModal(ui.Modal):
    """Modal letting staff pick which message types to include with checkboxes."""

    def __init__(self, result_view: ClearResultView) -> None:
        super().__init__(title="Filter message types", timeout=300)
        self.result_view = result_view
        active = (
            ALL_FILTER_KEYS if result_view.active_filters is None else result_view.active_filters
        )
        options = [
            discord.CheckboxGroupOption(
                label=label,
                value=key,
                description=description,
                default=key in active,
            )
            for key, label, description in MESSAGE_FILTERS
        ]
        self.filter_group: ui.CheckboxGroup[FilterCheckboxModal] = ui.CheckboxGroup(
            custom_id="gdg:clear:filter_group",
            required=False,
            min_values=0,
            max_values=len(MESSAGE_FILTERS),
            options=options,
        )
        note = "Checked types are combined (OR)."
        if not result_view.scan.message_content_enabled:
            note += " Text/link filters need ENABLE_MESSAGE_EXPORT=true."
        self.add_item(
            ui.Label(
                text="Include message types",
                description=note[:100],
                component=self.filter_group,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await _check_staff_access(interaction, self.result_view.settings):
            return
        if self.result_view.completed:
            await _send_ephemeral(interaction, "This clear session has already finished.")
            return

        picked = frozenset(self.filter_group.values) & ALL_FILTER_KEYS
        if not picked:
            await _send_ephemeral(interaction, "Select at least one message type filter.")
            return

        self.result_view.active_filters = None if picked >= ALL_FILTER_KEYS else picked
        valid_ids = {
            ch.channel_id
            for ch, _ in self.result_view.scan.deletable_channels_for(
                self.result_view.active_filters
            )
        }
        self.result_view.selected_ids.intersection_update(valid_ids)
        if self.result_view.page >= self.result_view.total_pages:
            self.result_view.page = 0
        self.result_view.refresh_buttons()
        summary = format_scan_summary(
            self.result_view.scan,
            selected_ids=self.result_view.selected_ids,
            active_filters=self.result_view.active_filters,
            page=self.result_view.page,
            page_size=CHANNELS_PER_PAGE,
        )
        await interaction.response.edit_message(content=summary, view=self.result_view)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await _handle_error(interaction, error)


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
                    label=format_channel_label(ch, len(msgs)),
                    value=str(ch.channel_id),
                    description=format_channel_description(ch),
                    default=ch.channel_id in result_view.selected_ids,
                )
                for ch, msgs in chunk
            ]
            self.page_channel_ids.update(ch.channel_id for ch, _ in chunk)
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
            active_filters=self.result_view.active_filters,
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
        self.active_filters: frozenset[str] | None = None
        self.completed = False
        self.refresh_buttons()

    @property
    def total_pages(self) -> int:
        count = len(self.scan.deletable_channels_for(self.active_filters))
        return max(1, (count + CHANNELS_PER_PAGE - 1) // CHANNELS_PER_PAGE)

    def page_channels(self, page: int) -> list[Any]:
        start = page * CHANNELS_PER_PAGE
        return self.scan.deletable_channels_for(self.active_filters)[
            start : start + CHANNELS_PER_PAGE
        ]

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
        if self.completed or not self.scan.deletable_channels:
            return

        filter_btn: ui.Button[ClearResultView] = ui.Button(
            label="Filter messages",
            style=discord.ButtonStyle.secondary,
            custom_id=FILTER_BUTTON_CUSTOM_ID,
        )
        filter_btn.callback = self.open_filters
        self.add_item(filter_btn)

        deletable = self.scan.deletable_channels_for(self.active_filters)
        if deletable:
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

    async def open_filters(self, interaction: discord.Interaction) -> None:
        if self.completed:
            await _send_ephemeral(interaction, "This clear session has already finished.")
            return
        await interaction.response.send_modal(FilterCheckboxModal(self))

    async def open_checkboxes(self, interaction: discord.Interaction) -> None:
        if self.completed:
            await _send_ephemeral(interaction, "This clear session has already finished.")
            return
        if not self.scan.deletable_channels_for(self.active_filters):
            await _send_ephemeral(interaction, "No messages match the current filter.")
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
                active_filters=self.active_filters,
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
                active_filters=self.active_filters,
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
            await interaction.response.defer(ephemeral=True, thinking=True)
            self.completed = True
            self.stop()
            selected = set(self.selected_ids)
            reason = f"Cleared by staff {interaction.user.id} for user {self.scan.target_id}"
            update_progress = _make_progress_updater(interaction)

            async def _on_delete_progress(progress: DeleteProgress) -> None:
                done = progress.deleted_so_far + progress.not_found_so_far + progress.failed_so_far
                remaining = max(0, progress.planned_total - done)
                pct = (done / progress.planned_total * 100.0) if progress.planned_total else 100.0
                elapsed = format_duration(progress.elapsed_seconds)
                await update_progress(
                    f"🗑️ Deleting messages for **{self.scan.target_display_name}** "
                    f"(`@{self.scan.target_name}`)...\n"
                    f"Channel: **#{progress.channel_name}** "
                    f"({progress.done}/{progress.total} done)\n"
                    f"Progress: **{progress.deleted_so_far}/{progress.planned_total}** "
                    f"({pct:.1f}%, **{remaining}** left, elapsed {elapsed})\n"
                    f"Missing: {progress.not_found_so_far} • Failed: {progress.failed_so_far}"
                )

            report = await delete_selected_messages(
                self.scan,
                selected,
                active_filters=self.active_filters,
                reason=reason,
                on_progress=_on_delete_progress,
            )

            markdown = build_markdown_export(
                self.scan,
                report,
                actor_name=interaction.user.name,
                actor_id=interaction.user.id,
                active_filters=self.active_filters,
            )
            filename = sanitize_filename(self.scan.target_name, self.scan.target_id)
            saved_path: str | None = None
            try:
                written = await asyncio.to_thread(save_markdown_export, filename, markdown)
                try:
                    saved_path = str(written.relative_to(PROJECT_ROOT))
                except ValueError:
                    saved_path = str(written)
                LOGGER.info("[CLEAR] Saved export to %s", saved_path)
            except OSError:
                LOGGER.exception("Could not save Markdown export locally.")

            # Recheck staff membership before delivering the private Markdown export.
            assert interaction.guild is not None
            try:
                member = await interaction.guild.fetch_member(interaction.user.id)
            except discord.NotFound:
                await _send_ephemeral(
                    interaction,
                    "Deletion finished, but staff access is required to download the export.",
                )
                return
            if not can_manage(member, self.settings.staff_role_ids) or any(
                str(role.id) == ROLES[TECH] for role in member.roles
            ):
                await _send_ephemeral(
                    interaction,
                    "Deletion finished, but staff access is required to download the export.",
                )
                return

            parts = split_markdown_files(filename, markdown, interaction.filesize_limit)

            summary_lines = [
                f"Cleared **{report.deleted_count}** message(s) for "
                f"**{self.scan.target_display_name}** (`@{self.scan.target_name}`) "
                f"across **{len(report.deleted_by_channel)}** channel(s).",
            ]
            if saved_path is not None:
                summary_lines.append(f"Saved to project file: `{saved_path}`")
            else:
                summary_lines.append("Warning: could not save local copy (attached below).")
            if report.not_found_count:
                summary_lines.append(f"Already removed: {report.not_found_count}.")
            if report.failed_count:
                summary_lines.append(f"Failed to delete: {report.failed_count}.")
            if report.errors:
                summary_lines.append("Notes: " + "; ".join(report.errors[:5]))
            summary_text = "\n".join(summary_lines)
            if len(summary_text) > 2000:
                summary_text = summary_text[:1999] + "…"
            token_expired = False
            try:
                await interaction.edit_original_response(content=summary_text, view=None)
            except discord.HTTPException as exc:
                if exc.code in {10062, 50027}:
                    token_expired = True
                    LOGGER.warning(
                        "[CLEAR] Interaction token expired before sending export (saved_path=%s).",
                        saved_path,
                    )
                else:
                    LOGGER.debug("Could not update final clear progress message.")

            if not token_expired:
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
                    except discord.HTTPException as exc:
                        if exc.code == 50027:
                            LOGGER.warning(
                                "[CLEAR] Interaction token expired before sending export "
                                "(saved_path=%s).",
                                saved_path,
                            )
                            break
                        raise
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


class ScanScopeView(ui.View):
    """Ephemeral view letting staff choose channels/categories to scan or scan the whole server."""

    def __init__(self, settings: Settings, target: discord.abc.User) -> None:
        super().__init__(timeout=180)
        self.settings = settings
        self.target = target
        self.scope_select: ui.ChannelSelect[ScanScopeView] = ui.ChannelSelect(
            placeholder="Choose channels or categories to scan (max 25)...",
            min_values=1,
            max_values=25,
            channel_types=[
                discord.ChannelType.category,
                discord.ChannelType.text,
                discord.ChannelType.news,
                discord.ChannelType.voice,
                discord.ChannelType.stage_voice,
                discord.ChannelType.forum,
            ],
            custom_id=SCOPE_SELECT_CUSTOM_ID,
        )
        self.scope_select.callback = self.on_scope_select
        self.add_item(self.scope_select)

        scan_all_btn: ui.Button[ScanScopeView] = ui.Button(
            label="Scan entire server",
            style=discord.ButtonStyle.primary,
            custom_id=SCAN_ALL_CUSTOM_ID,
        )
        scan_all_btn.callback = self.scan_all
        self.add_item(scan_all_btn)

        cancel_btn: ui.Button[ScanScopeView] = ui.Button(
            label="Cancel",
            style=discord.ButtonStyle.secondary,
            custom_id=SCOPE_CANCEL_CUSTOM_ID,
        )
        cancel_btn.callback = self.cancel
        self.add_item(cancel_btn)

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

    async def _run_scan(
        self,
        interaction: discord.Interaction,
        *,
        include_channel_ids: set[int] | None = None,
        include_category_ids: set[int] | None = None,
    ) -> None:
        if CLEAR_LOCK.locked():
            await _send_ephemeral(
                interaction,
                "Another message scan or clear is running. Try again shortly.",
            )
            return

        assert interaction.guild is not None
        target = self.target
        message_content_enabled = bool(
            getattr(getattr(interaction.client, "intents", None), "message_content", False)
        )
        async with CLEAR_LOCK:
            await interaction.response.defer(ephemeral=True, thinking=True)
            self.stop()
            update_progress = _make_progress_updater(interaction)

            async def _on_scan_progress(progress: ScanProgress) -> None:
                await update_progress(
                    f"🔍 Scanning channels for **{getattr(target, 'display_name', target.name)}** "
                    f"(`@{target.name}`)...\n"
                    f"Channel: **#{progress.channel_name}** "
                    f"({progress.done}/{progress.total} done)\n"
                    f"Messages found so far: **{progress.found_so_far}** "
                    f"across **{progress.channels_with_matches}** channel(s) "
                    f"(checked {progress.checked_total} msgs)"
                )

            scan = await scan_user_messages(
                interaction.guild,
                target,
                message_content_enabled=message_content_enabled,
                include_channel_ids=include_channel_ids,
                include_category_ids=include_category_ids,
                on_progress=_on_scan_progress,
            )

        result_view = ClearResultView(self.settings, scan)
        summary = format_scan_summary(
            scan,
            selected_ids=result_view.selected_ids,
            page=result_view.page,
            page_size=CHANNELS_PER_PAGE,
        )
        view_to_send = result_view if scan.deletable_channels else None
        try:
            await interaction.edit_original_response(content=summary, view=view_to_send)
        except discord.HTTPException as exc:
            if exc.code in {10062, 50027}:
                LOGGER.warning(
                    "[SCAN] Interaction token expired before delivering scan summary (code=%s).",
                    exc.code,
                )
                return
            await _send_ephemeral(interaction, summary, view=view_to_send)

    async def on_scope_select(self, interaction: discord.Interaction) -> None:
        channel_ids: set[int] = set()
        category_ids: set[int] = set()
        for selected in self.scope_select.values:
            channel_type = getattr(selected, "type", None)
            if channel_type == discord.ChannelType.category:
                category_ids.add(selected.id)
            else:
                channel_ids.add(selected.id)
        await self._run_scan(
            interaction,
            include_channel_ids=channel_ids,
            include_category_ids=category_ids,
        )

    async def scan_all(self, interaction: discord.Interaction) -> None:
        await self._run_scan(interaction)

    async def cancel(self, interaction: discord.Interaction) -> None:
        self.stop()
        self.clear_items()
        await interaction.response.edit_message(
            content="Cancelled. No messages were scanned or deleted.",
            view=self,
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
        target = self.member_select.values[0]
        display_name = getattr(target, "display_name", target.name)
        scope_view = ScanScopeView(self.settings, target)
        await interaction.response.edit_message(
            content=(
                f"Selected **{display_name}** (`@{target.name}`, ID `{target.id}`).\n"
                "Choose specific channels or categories to scan, or scan the entire server."
            ),
            view=scope_view,
        )
