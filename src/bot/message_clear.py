"""Scan, selectively delete, and export a user's Discord messages to Markdown."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import discord

from bot.channels import fetch_channels

LOGGER = logging.getLogger(__name__)

# Slightly below Discord's 14-day bulk delete limit to absorb clock skew.
BULK_DELETE_MAX_AGE = timedelta(days=13, hours=23)
BULK_DELETE_BATCH_SIZE = 100
SINGLE_DELETE_DELAY = 0.25
BULK_DELETE_DELAY = 0.5
MAX_CONCURRENT_CHANNELS = 3
OPTION_MAX_LEN = 100
MESSAGE_CONTENT_MAX_LEN = 1850
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_-]+")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

MESSAGE_FILTERS: tuple[tuple[str, str, str], ...] = (
    ("text", "Text only", "Plain text with no attachments, links, embeds, or stickers"),
    ("attachment", "With attachment", "Messages containing uploaded files or images"),
    ("link", "With link", "Messages containing http:// or https:// URLs"),
    ("embed", "With embed", "Messages containing embeds or link previews"),
    ("sticker", "With sticker", "Messages containing stickers"),
    ("reply", "Replies", "Messages replying to another message"),
)
ALL_FILTER_KEYS: frozenset[str] = frozenset(key for key, _, _ in MESSAGE_FILTERS)
_FILTER_LABELS: dict[str, str] = {key: label for key, label, _ in MESSAGE_FILTERS}

PROGRESS_LOG_EVERY = 500
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_EXPORT_DIR = PROJECT_ROOT / ".gdg-private" / "deleted-messages"

type MessageableGuildChannel = (
    discord.TextChannel | discord.VoiceChannel | discord.StageChannel | discord.Thread
)


@dataclass(frozen=True, slots=True)
class ScanProgress:
    """Snapshot reported while scanning guild channels."""

    done: int
    total: int
    channel_name: str
    found_so_far: int
    channels_with_matches: int
    checked_total: int


@dataclass(frozen=True, slots=True)
class DeleteProgress:
    """Snapshot reported while deleting selected channels."""

    done: int
    total: int
    channel_name: str
    deleted_so_far: int
    planned_total: int
    not_found_so_far: int
    failed_so_far: int
    elapsed_seconds: float = 0.0


@dataclass(frozen=True, slots=True)
class ScannedMessage:
    """Lightweight snapshot of a message authored by the target user."""

    id: int
    channel_id: int
    channel_name: str
    created_at: datetime
    edited_at: datetime | None
    content: str
    attachments: tuple[tuple[str, str, int], ...] = ()
    embeds: tuple[str, ...] = ()
    stickers: tuple[str, ...] = ()
    reply_to_id: int | None = None
    pinned: bool = False


@dataclass(slots=True)
class ChannelScan:
    """Messages found for the target user inside a single guild channel or thread."""

    channel: Any
    channel_id: int
    channel_name: str
    category_name: str | None
    is_thread: bool
    can_delete: bool
    messages: list[ScannedMessage] = field(default_factory=list)


@dataclass(slots=True)
class ScanResult:
    """Server-wide message scan summary for a single target user."""

    guild_id: int
    guild_name: str
    target_id: int
    target_name: str
    target_display_name: str
    channels: list[ChannelScan] = field(default_factory=list)
    skipped_channels: list[str] = field(default_factory=list)
    message_content_enabled: bool = False

    @property
    def total_messages(self) -> int:
        return sum(len(ch.messages) for ch in self.channels)

    @property
    def deletable_channels(self) -> list[ChannelScan]:
        return [ch for ch in self.channels if ch.can_delete]

    def matching_channels(
        self, active_filters: frozenset[str] | None = None
    ) -> list[tuple[ChannelScan, list[ScannedMessage]]]:
        matched: list[tuple[ChannelScan, list[ScannedMessage]]] = []
        for ch in self.channels:
            msgs = filtered_messages(ch, active_filters)
            if msgs:
                matched.append((ch, msgs))
        matched.sort(
            key=lambda item: (-len(item[1]), item[0].channel_name.lower(), item[0].channel_id)
        )
        return matched

    def deletable_channels_for(
        self, active_filters: frozenset[str] | None = None
    ) -> list[tuple[ChannelScan, list[ScannedMessage]]]:
        return [(ch, msgs) for ch, msgs in self.matching_channels(active_filters) if ch.can_delete]


@dataclass(slots=True)
class ClearReport:
    """Result of deleting messages across the user-selected channels."""

    deleted_by_channel: dict[int, list[ScannedMessage]] = field(default_factory=dict)
    channel_names: dict[int, str] = field(default_factory=dict)
    failed_count: int = 0
    not_found_count: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def deleted_count(self) -> int:
        return sum(len(msgs) for msgs in self.deleted_by_channel.values())


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _truncate(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 1] + "…"


def format_duration(seconds: float) -> str:
    """Format seconds into a compact human-readable duration."""
    total = max(0, round(seconds))
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, mins = divmod(minutes, 60)
    return f"{hours}h{mins:02d}m"


def _format_eta(processed: int, total: int, elapsed: float) -> str:
    if processed <= 0 or elapsed <= 0 or processed >= total:
        return "0s" if processed >= total else "—"
    rate = processed / elapsed
    return format_duration((total - processed) / rate)


def sanitize_filename(name: str, user_id: int) -> str:
    """Build a safe ASCII Markdown filename based on the user's Discord name."""
    cleaned = _SAFE_NAME_RE.sub("_", name).strip("_-")
    if not cleaned:
        return f"user-{user_id}.md"
    return f"{cleaned[:80]}.md"


def message_matches_filters(msg: ScannedMessage, active_filters: frozenset[str] | None) -> bool:
    """Return True if a message matches at least one checked filter (or no filter is set)."""
    if active_filters is None or active_filters >= ALL_FILTER_KEYS:
        return True
    has_link = bool(_URL_RE.search(msg.content))
    has_media = bool(msg.attachments or msg.embeds or msg.stickers or has_link)
    if "text" in active_filters and bool(msg.content.strip()) and not has_media:
        return True
    if "attachment" in active_filters and msg.attachments:
        return True
    if "link" in active_filters and has_link:
        return True
    if "embed" in active_filters and msg.embeds:
        return True
    if "sticker" in active_filters and msg.stickers:
        return True
    return "reply" in active_filters and msg.reply_to_id is not None


def filtered_messages(
    ch: ChannelScan, active_filters: frozenset[str] | None = None
) -> list[ScannedMessage]:
    """Return messages in a channel matching active_filters."""
    if active_filters is None or active_filters >= ALL_FILTER_KEYS:
        return list(ch.messages)
    return [msg for msg in ch.messages if message_matches_filters(msg, active_filters)]


def format_filter_summary(active_filters: frozenset[str] | None) -> str:
    """Return a concise human-readable label for the currently active message filters."""
    if active_filters is None or active_filters >= ALL_FILTER_KEYS:
        return "All messages"
    labels = [_FILTER_LABELS[key] for key, _, _ in MESSAGE_FILTERS if key in active_filters]
    return ", ".join(labels) if labels else "None"


def format_channel_label(scan: ChannelScan, count: int | None = None) -> str:
    """Format a CheckboxGroupOption label showing channel name and message count."""
    suffix = f" ({len(scan.messages) if count is None else count})"
    prefix = f"#{scan.channel_name}"
    available = OPTION_MAX_LEN - len(suffix)
    if len(prefix) > available:
        prefix = prefix[: max(1, available - 1)] + "…"
    return f"{prefix}{suffix}"


def format_channel_description(scan: ChannelScan) -> str:
    """Format a CheckboxGroupOption description with category or thread context."""
    if scan.is_thread:
        text = scan.category_name or "Thread"
    elif scan.category_name:
        text = f"Category: {scan.category_name}"
    else:
        text = "Uncategorized"
    return _truncate(text, OPTION_MAX_LEN)


def _snapshot_message(msg: discord.Message, channel_id: int, channel_name: str) -> ScannedMessage:
    attachments = tuple(
        (
            getattr(att, "filename", "file"),
            getattr(att, "url", ""),
            int(getattr(att, "size", 0) or 0),
        )
        for att in (getattr(msg, "attachments", None) or ())
    )
    embed_summaries: list[str] = []
    for emb in getattr(msg, "embeds", None) or ():
        parts = [
            p
            for p in (
                getattr(emb, "title", None),
                getattr(emb, "description", None),
                getattr(emb, "url", None),
            )
            if p
        ]
        if parts:
            embed_summaries.append(" — ".join(str(p).replace("\n", " ") for p in parts))
    stickers = tuple(
        str(getattr(st, "name", "sticker")) for st in (getattr(msg, "stickers", None) or ())
    )
    ref = getattr(msg, "reference", None)
    reply_to_id = getattr(ref, "message_id", None) if ref is not None else None
    edited_raw = getattr(msg, "edited_at", None)
    return ScannedMessage(
        id=int(msg.id),
        channel_id=channel_id,
        channel_name=channel_name,
        created_at=_ensure_utc(msg.created_at),
        edited_at=_ensure_utc(edited_raw) if edited_raw is not None else None,
        content=str(getattr(msg, "content", "") or ""),
        attachments=attachments,
        embeds=tuple(embed_summaries),
        stickers=stickers,
        reply_to_id=int(reply_to_id) if isinstance(reply_to_id, int) else None,
        pinned=bool(getattr(msg, "pinned", False)),
    )


async def scan_user_messages(
    guild: discord.Guild,
    target: discord.abc.User,
    *,
    message_content_enabled: bool = False,
    include_channel_ids: set[int] | None = None,
    include_category_ids: set[int] | None = None,
    max_concurrency: int = MAX_CONCURRENT_CHANNELS,
    on_progress: Callable[[ScanProgress], Awaitable[None]] | None = None,
) -> ScanResult:
    """Scan accessible channels and active threads (optionally scoped) for target's messages."""
    display_name = getattr(target, "display_name", target.name)
    result = ScanResult(
        guild_id=int(guild.id),
        guild_name=guild.name,
        target_id=int(target.id),
        target_name=target.name,
        target_display_name=display_name,
        message_content_enabled=message_content_enabled,
    )

    scoped = include_channel_ids is not None or include_category_ids is not None
    wanted_channels = include_channel_ids or set()
    wanted_categories = include_category_ids or set()

    all_channels = await fetch_channels(guild)
    categories = {c.id: c.name for c in all_channels if isinstance(c, discord.CategoryChannel)}

    targets: list[tuple[Any, str | None, bool]] = []
    seen_ids: set[int] = set()
    matched_parent_ids: set[int] = set(wanted_channels)
    for ch in all_channels:
        in_scope = (
            not scoped
            or ch.id in wanted_channels
            or (ch.category_id is not None and ch.category_id in wanted_categories)
        )
        if not in_scope:
            continue
        if isinstance(ch, discord.ForumChannel):
            matched_parent_ids.add(ch.id)
            continue
        if isinstance(ch, (discord.TextChannel, discord.VoiceChannel, discord.StageChannel)):
            matched_parent_ids.add(ch.id)
            if ch.id in seen_ids:
                continue
            seen_ids.add(ch.id)
            targets.append((ch, categories.get(ch.category_id), False))

    try:
        active_threads = await guild.active_threads()
    except (discord.HTTPException, AttributeError):
        active_threads = []
    for thread in active_threads:
        if thread.id in seen_ids:
            continue
        parent = getattr(thread, "parent", None)
        parent_id = getattr(thread, "parent_id", None)
        if parent_id is None and parent is not None:
            parent_id = getattr(parent, "id", None)
        if scoped and thread.id not in wanted_channels and parent_id not in matched_parent_ids:
            continue
        seen_ids.add(thread.id)
        parent_label = f"Thread in #{parent.name}" if parent is not None else "Thread"
        targets.append((thread, parent_label, True))

    me = guild.me
    total_targets = len(targets)
    found_so_far = 0
    checked_total = 0
    channels_done = 0
    active_matched_ids: set[int] = set()
    started_at = time.monotonic()
    workers = max(1, min(max_concurrency, total_targets or 1))
    semaphore = asyncio.Semaphore(workers)
    LOGGER.info(
        "[SCAN] Scan started for user %s (@%s) across %s channel(s)/thread(s) in guild %s "
        "(workers=%s)",
        target.id,
        target.name,
        total_targets,
        guild.id,
        workers,
    )

    async def _scan_one(index: int, ch: Any, category_name: str | None, is_thread: bool) -> None:
        nonlocal found_so_far, checked_total, channels_done
        async with semaphore:
            if on_progress is not None:
                await on_progress(
                    ScanProgress(
                        done=channels_done,
                        total=total_targets,
                        channel_name=ch.name,
                        found_so_far=found_so_far,
                        channels_with_matches=len(active_matched_ids),
                        checked_total=checked_total,
                    )
                )
            if me is not None:
                perms = ch.permissions_for(me)
                if not (perms.view_channel and perms.read_message_history):
                    result.skipped_channels.append(f"#{ch.name} (missing read/history permission)")
                    channels_done += 1
                    LOGGER.info(
                        "[SCAN] [%s/%s] skipped #%s (missing read/history permission)",
                        index,
                        total_targets,
                        ch.name,
                    )
                    return
                can_delete = bool(perms.manage_messages)
            else:
                can_delete = False

            found: list[ScannedMessage] = []
            channel_checked = 0
            channel_started = time.monotonic()
            try:
                async for msg in ch.history(limit=None):
                    channel_checked += 1
                    checked_total += 1
                    if msg.author.id == target.id:
                        found.append(_snapshot_message(msg, ch.id, ch.name))
                        found_so_far += 1
                        active_matched_ids.add(ch.id)
                    if channel_checked % PROGRESS_LOG_EVERY == 0:
                        LOGGER.info(
                            "[SCAN] [%s/%s] #%s: checked %s msg(s) (found %s here, %s total)",
                            index,
                            total_targets,
                            ch.name,
                            channel_checked,
                            len(found),
                            found_so_far,
                        )
                        if on_progress is not None:
                            await on_progress(
                                ScanProgress(
                                    done=channels_done,
                                    total=total_targets,
                                    channel_name=ch.name,
                                    found_so_far=found_so_far,
                                    channels_with_matches=len(active_matched_ids),
                                    checked_total=checked_total,
                                )
                            )
            except discord.Forbidden:
                result.skipped_channels.append(f"#{ch.name} (access denied)")
                channels_done += 1
                LOGGER.info(
                    "[SCAN] [%s/%s] skipped #%s (access denied)", index, total_targets, ch.name
                )
                return
            except discord.HTTPException as exc:
                LOGGER.warning(
                    "Failed scanning channel %s in guild %s (status=%s, code=%s): %s",
                    ch.id,
                    guild.id,
                    exc.status,
                    exc.code,
                    exc.text,
                )
                result.skipped_channels.append(f"#{ch.name} (read error)")
                channels_done += 1
                return

            if found:
                found.sort(key=lambda m: (m.created_at, m.id))
                result.channels.append(
                    ChannelScan(
                        channel=ch,
                        channel_id=ch.id,
                        channel_name=ch.name,
                        category_name=category_name,
                        is_thread=is_thread,
                        can_delete=can_delete,
                        messages=found,
                    )
                )
            channels_done += 1
            LOGGER.info(
                "[SCAN] [%s/%s] #%s: checked %s msg(s), found %s (running total: %s | %s)",
                index,
                total_targets,
                ch.name,
                channel_checked,
                len(found),
                found_so_far,
                format_duration(time.monotonic() - channel_started),
            )

    await asyncio.gather(
        *(
            _scan_one(index, ch, category_name, is_thread)
            for index, (ch, category_name, is_thread) in enumerate(targets, 1)
        )
    )

    result.channels.sort(key=lambda c: (-len(c.messages), c.channel_name.lower(), c.channel_id))
    elapsed = time.monotonic() - started_at
    rate = checked_total / elapsed if elapsed > 0 else 0.0
    LOGGER.info(
        "[SCAN] Scan complete for user %s: %s message(s) across %s channel(s) "
        "(%s skipped, %s checked | elapsed=%s, rate=%.1f msg/s)",
        target.id,
        result.total_messages,
        len(result.channels),
        len(result.skipped_channels),
        checked_total,
        format_duration(elapsed),
        rate,
    )
    return result


def format_scan_summary(
    scan: ScanResult,
    *,
    selected_ids: set[int] | None = None,
    active_filters: frozenset[str] | None = None,
    page: int = 0,
    page_size: int = 50,
) -> str:
    """Format an ephemeral Discord message summarizing the scan counts per channel."""
    matched = scan.matching_channels(active_filters)
    deletable_count = sum(1 for ch, _ in matched if ch.can_delete)
    total_matched = sum(len(msgs) for _, msgs in matched)
    lines = [
        f"**Message scan for {scan.target_display_name}** (`@{scan.target_name}`, "
        f"ID `{scan.target_id}`)",
        f"Found **{total_matched}** message(s) across **{len(matched)}** channel(s).",
        f"Filter: **{format_filter_summary(active_filters)}**",
    ]
    if not scan.message_content_enabled:
        lines.append(
            "⚠️ `ENABLE_MESSAGE_EXPORT` is off (Message Content Intent disabled) — "
            "exported message bodies and text/link filters may be incomplete."
        )
    if selected_ids is not None and deletable_count > page_size:
        total_pages = (deletable_count + page_size - 1) // page_size
        lines.append(
            f"Selected channels: **{len(selected_ids)}** • Page **{page + 1}/{total_pages}**"
        )

    if not matched:
        lines.append("No messages match the current filter in accessible channels.")
    else:
        lines.append("")
        for shown, (ch, msgs) in enumerate(matched):
            suffix = "" if ch.can_delete else " *(missing Manage Messages)*"
            marker = "✅ " if (selected_ids and ch.channel_id in selected_ids) else ""
            entry = f"{marker}• **#{ch.channel_name}**: {len(msgs)} message(s){suffix}"
            if sum(len(line) + 1 for line in lines) + len(entry) > MESSAGE_CONTENT_MAX_LEN - 120:
                remaining = len(matched) - shown
                lines.append(f"… and {remaining} more channel(s).")
                break
            lines.append(entry)

    if scan.skipped_channels:
        skip_line = f"\nSkipped {len(scan.skipped_channels)} inaccessible channel(s)."
        if sum(len(line) + 1 for line in lines) + len(skip_line) <= MESSAGE_CONTENT_MAX_LEN:
            lines.append(skip_line)

    return "\n".join(lines)


async def _delete_single(
    channel: Any,
    msg: ScannedMessage,
    report: ClearReport,
) -> str:
    try:
        partial = channel.get_partial_message(msg.id)
        await partial.delete()
        return "deleted"
    except discord.NotFound:
        report.not_found_count += 1
        return "missing"
    except discord.Forbidden as exc:
        report.failed_count += 1
        LOGGER.warning(
            "[CLEAR] Forbidden deleting msg id=%s in #%s (status=%s, code=%s): %s",
            msg.id,
            msg.channel_name,
            exc.status,
            exc.code,
            exc.text,
        )
        note = f"#{msg.channel_name}: missing permission to delete messages"
        if note not in report.errors:
            report.errors.append(note)
        return "failed"
    except discord.HTTPException as exc:
        report.failed_count += 1
        LOGGER.warning(
            "[CLEAR] HTTP error deleting msg id=%s in #%s (status=%s, code=%s): %s",
            msg.id,
            msg.channel_name,
            exc.status,
            exc.code,
            exc.text,
        )
        note = f"#{msg.channel_name}: failed to delete some message(s)"
        if note not in report.errors:
            report.errors.append(note)
        return "failed"


async def delete_selected_messages(
    scan: ScanResult,
    selected_channel_ids: set[int],
    *,
    active_filters: frozenset[str] | None = None,
    reason: str | None = None,
    now: datetime | None = None,
    delete_delay: float = SINGLE_DELETE_DELAY,
    bulk_delay: float = BULK_DELETE_DELAY,
    max_concurrency: int = MAX_CONCURRENT_CHANNELS,
    on_progress: Callable[[DeleteProgress], Awaitable[None]] | None = None,
) -> ClearReport:
    """Delete matching messages in the selected channels and track confirmed deletions."""
    report = ClearReport()
    selected_channels = [
        (ch_scan, msgs)
        for ch_scan, msgs in scan.deletable_channels_for(active_filters)
        if ch_scan.channel_id in selected_channel_ids
    ]
    total_channels = len(selected_channels)
    planned_total = sum(len(msgs) for _, msgs in selected_channels)
    deleted_so_far = 0
    processed_so_far = 0
    channels_done = 0
    started_at = time.monotonic()
    workers = max(1, min(max_concurrency, total_channels or 1))
    semaphore = asyncio.Semaphore(workers)
    per_channel_deleted: dict[int, tuple[str, list[ScannedMessage]]] = {}

    LOGGER.info(
        "[CLEAR] [0/%s] Delete started for user %s across %s channel(s) (workers=%s, filter=%s)",
        planned_total,
        scan.target_id,
        total_channels,
        workers,
        format_filter_summary(active_filters),
    )

    def _make_progress(channel_name: str) -> DeleteProgress:
        return DeleteProgress(
            done=channels_done,
            total=total_channels,
            channel_name=channel_name,
            deleted_so_far=deleted_so_far,
            planned_total=planned_total,
            not_found_so_far=report.not_found_count,
            failed_so_far=report.failed_count,
            elapsed_seconds=time.monotonic() - started_at,
        )

    def _status_suffix(channel_index: int) -> str:
        pct = (processed_so_far / planned_total * 100.0) if planned_total else 100.0
        remaining = max(0, planned_total - processed_so_far)
        eta = _format_eta(processed_so_far, planned_total, time.monotonic() - started_at)
        return (
            f"channel {channel_index}/{total_channels} | {pct:.1f}% | left={remaining} | eta={eta}"
        )

    async def _clear_channel(
        index: int, ch_scan: ChannelScan, target_messages: list[ScannedMessage]
    ) -> None:
        nonlocal deleted_so_far, processed_so_far, channels_done
        async with semaphore:
            if on_progress is not None:
                await on_progress(_make_progress(ch_scan.channel_name))

            channel_started = time.monotonic()
            deleted: list[ScannedMessage] = []
            channel_missing = 0
            channel_failed = 0
            cutoff = _ensure_utc(now or datetime.now(UTC)) - BULK_DELETE_MAX_AGE
            recent = [m for m in target_messages if m.created_at > cutoff]
            older = [m for m in target_messages if m.created_at <= cutoff]
            sent_single = False
            sent_bulk = False

            async def _paced_single(
                channel: Any,
                msg: ScannedMessage,
            ) -> None:
                nonlocal sent_single, processed_so_far, deleted_so_far
                nonlocal channel_missing, channel_failed
                if sent_single and delete_delay > 0:
                    await asyncio.sleep(delete_delay)
                sent_single = True
                outcome = await _delete_single(channel, msg, report)
                processed_so_far += 1
                if outcome == "deleted":
                    deleted.append(msg)
                    deleted_so_far += 1
                elif outcome == "missing":
                    channel_missing += 1
                elif outcome == "failed":
                    channel_failed += 1
                LOGGER.info(
                    "[CLEAR] [%s/%s] #%s: %s msg id=%s (%s)",
                    processed_so_far,
                    planned_total,
                    msg.channel_name,
                    outcome,
                    msg.id,
                    _status_suffix(index),
                )

            for start in range(0, len(recent), BULK_DELETE_BATCH_SIZE):
                batch = recent[start : start + BULK_DELETE_BATCH_SIZE]
                if len(batch) == 1:
                    await _paced_single(ch_scan.channel, batch[0])
                else:
                    if sent_bulk and bulk_delay > 0:
                        await asyncio.sleep(bulk_delay)
                    sent_bulk = True
                    try:
                        snowflakes = [ch_scan.channel.get_partial_message(m.id) for m in batch]
                        await ch_scan.channel.delete_messages(snowflakes, reason=reason)
                        deleted.extend(batch)
                        deleted_so_far += len(batch)
                        processed_so_far += len(batch)
                        LOGGER.info(
                            "[CLEAR] [%s/%s] #%s: bulk deleted %s msg(s) (%s)",
                            processed_so_far,
                            planned_total,
                            ch_scan.channel_name,
                            len(batch),
                            _status_suffix(index),
                        )
                    except discord.HTTPException as exc:
                        LOGGER.warning(
                            "[CLEAR] Bulk delete failed in #%s (status=%s, code=%s): %s; "
                            "falling back to single deletes",
                            ch_scan.channel_name,
                            exc.status,
                            exc.code,
                            exc.text,
                        )
                        # Fall back to single deletes so we record exact confirmed deletions.
                        for msg in batch:
                            await _paced_single(ch_scan.channel, msg)
                if on_progress is not None:
                    await on_progress(_make_progress(ch_scan.channel_name))

            for offset, msg in enumerate(older, 1):
                await _paced_single(ch_scan.channel, msg)
                if on_progress is not None and (offset % 10 == 0 or offset == len(older)):
                    await on_progress(_make_progress(ch_scan.channel_name))

            if deleted:
                deleted.sort(key=lambda m: (m.created_at, m.id))
                per_channel_deleted[ch_scan.channel_id] = (ch_scan.channel_name, deleted)

            channels_done += 1
            LOGGER.info(
                "[CLEAR] [%s/%s] #%s complete (channel %s/%s: deleted %s, missing: %s, "
                "failed: %s | left=%s | elapsed=%s)",
                processed_so_far,
                planned_total,
                ch_scan.channel_name,
                index,
                total_channels,
                len(deleted),
                channel_missing,
                channel_failed,
                max(0, planned_total - processed_so_far),
                format_duration(time.monotonic() - channel_started),
            )

    await asyncio.gather(
        *(
            _clear_channel(index, ch_scan, target_messages)
            for index, (ch_scan, target_messages) in enumerate(selected_channels, 1)
        )
    )

    for ch_scan, _ in selected_channels:
        if entry := per_channel_deleted.get(ch_scan.channel_id):
            ch_name, msgs = entry
            report.deleted_by_channel[ch_scan.channel_id] = msgs
            report.channel_names[ch_scan.channel_id] = ch_name

    elapsed = time.monotonic() - started_at
    rate = processed_so_far / elapsed if elapsed > 0 else 0.0
    LOGGER.info(
        "[CLEAR] [%s/%s] Delete complete for user %s: %s deleted, %s missing, %s failed "
        "(elapsed=%s, rate=%.2f msg/s)",
        processed_so_far,
        planned_total,
        scan.target_id,
        report.deleted_count,
        report.not_found_count,
        report.failed_count,
        format_duration(elapsed),
        rate,
    )
    return report


def build_markdown_export(
    scan: ScanResult,
    report: ClearReport,
    *,
    actor_name: str,
    actor_id: int,
    active_filters: frozenset[str] | None = None,
    exported_at: datetime | None = None,
) -> str:
    """Render all confirmed-deleted messages into a structured Markdown document."""
    timestamp = _ensure_utc(exported_at or datetime.now(UTC)).strftime("%Y-%m-%d %H:%M:%S UTC")
    lines = [
        f"# Deleted Messages — {scan.target_display_name} (@{scan.target_name})",
        "",
        f"- **User ID:** `{scan.target_id}`",
        f"- **Server:** {scan.guild_name} (`{scan.guild_id}`)",
        f"- **Cleared by:** {actor_name} (`{actor_id}`)",
        f"- **Exported:** {timestamp}",
        f"- **Filters:** {format_filter_summary(active_filters)}",
        f"- **Deleted messages:** {report.deleted_count}",
        f"- **Channels cleared:** {len(report.deleted_by_channel)}",
    ]
    if report.not_found_count:
        lines.append(f"- **Already removed before deletion:** {report.not_found_count}")
    if report.failed_count:
        lines.append(f"- **Failed to delete:** {report.failed_count}")
    if not scan.message_content_enabled:
        lines.extend(
            [
                "",
                "> **Note:** Message Content Intent (`ENABLE_MESSAGE_EXPORT`) was disabled "
                "during this scan, so message text bodies may be blank.",
            ]
        )

    if not report.deleted_by_channel:
        lines.extend(["", "_No messages were deleted._"])
        return "\n".join(lines) + "\n"

    for ch_id, msgs in report.deleted_by_channel.items():
        ch_name = report.channel_names.get(ch_id, str(ch_id))
        lines.extend(
            [
                "",
                f"## #{ch_name} (`{ch_id}`) — {len(msgs)} message(s)",
            ]
        )
        for msg in msgs:
            flags: list[str] = []
            if msg.edited_at is not None:
                flags.append("edited")
            if msg.pinned:
                flags.append("pinned")
            if msg.reply_to_id is not None:
                flags.append(f"reply to `{msg.reply_to_id}`")
            flag_text = f" ({', '.join(flags)})" if flags else ""
            msg_time = msg.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
            lines.extend(["", f"### {msg_time} — ID `{msg.id}`{flag_text}"])
            if msg.content:
                lines.extend(f"> {line}" if line else ">" for line in msg.content.splitlines())
            elif not (msg.attachments or msg.embeds or msg.stickers):
                lines.append("_(no text content)_")
            for att_name, att_url, att_size in msg.attachments:
                lines.append(f"- Attachment: [{att_name}]({att_url}) ({att_size} bytes)")
            for emb in msg.embeds:
                lines.append(f"- Embed: {emb}")
            for sticker in msg.stickers:
                lines.append(f"- Sticker: {sticker}")

    return "\n".join(lines) + "\n"


def split_markdown_files(filename: str, content: str, limit: int) -> list[tuple[str, bytes]]:
    """Return one UTF-8 Markdown file, or split on line boundaries to fit Discord's limit."""
    encoded = content.encode("utf-8")
    if len(encoded) <= limit:
        return [(filename, encoded)]

    base = filename.removesuffix(".md")
    safe_limit = max(256, limit)
    parts: list[bytes] = []
    chunk = bytearray()

    for line in content.splitlines(keepends=True):
        line_bytes = line.encode("utf-8")
        if len(line_bytes) > safe_limit:
            if chunk:
                parts.append(bytes(chunk))
                chunk.clear()
            start = 0
            while start < len(line_bytes):
                end = min(start + safe_limit, len(line_bytes))
                if end < len(line_bytes):
                    boundary = end
                    while boundary > start and (line_bytes[boundary] & 0xC0) == 0x80:
                        boundary -= 1
                    if boundary > start:
                        end = boundary
                parts.append(line_bytes[start:end])
                start = end
            continue
        if chunk and len(chunk) + len(line_bytes) > safe_limit:
            parts.append(bytes(chunk))
            chunk.clear()
        chunk.extend(line_bytes)

    if chunk:
        parts.append(bytes(chunk))

    return [(f"{base}_part{idx}.md", data) for idx, data in enumerate(parts, 1)]


def save_markdown_export(
    filename: str,
    content: str,
    *,
    export_dir: Path | None = None,
    timestamp: datetime | None = None,
) -> Path:
    """Write the Markdown export to an owner-only file without overwriting prior exports."""
    target_dir = export_dir or DEFAULT_EXPORT_DIR
    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(target_dir, 0o700)

    safe_name = Path(filename).name
    if not safe_name.endswith(".md"):
        safe_name = f"{safe_name}.md"
    base = safe_name.removesuffix(".md")

    candidate = target_dir / safe_name
    if candidate.exists():
        stamp = _ensure_utc(timestamp or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
        candidate = target_dir / f"{base}-{stamp}.md"
        counter = 1
        while candidate.exists():
            candidate = target_dir / f"{base}-{stamp}-{counter}.md"
            counter += 1

    data = content.encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(candidate, flags, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    return candidate
