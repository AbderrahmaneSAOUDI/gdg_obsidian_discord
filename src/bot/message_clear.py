"""Scan, selectively delete, and export a user's Discord messages to Markdown."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import discord

from bot.channels import fetch_channels

LOGGER = logging.getLogger(__name__)

# Slightly below Discord's 14-day bulk delete limit to absorb clock skew.
BULK_DELETE_MAX_AGE = timedelta(days=13, hours=23)
BULK_DELETE_BATCH_SIZE = 100
OPTION_MAX_LEN = 100
MESSAGE_CONTENT_MAX_LEN = 1850
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_-]+")

type MessageableGuildChannel = (
    discord.TextChannel | discord.VoiceChannel | discord.StageChannel | discord.Thread
)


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


def sanitize_filename(name: str, user_id: int) -> str:
    """Build a safe ASCII Markdown filename based on the user's Discord name."""
    cleaned = _SAFE_NAME_RE.sub("_", name).strip("_-")
    if not cleaned:
        return f"user-{user_id}.md"
    return f"{cleaned[:80]}.md"


def format_channel_label(scan: ChannelScan) -> str:
    """Format a CheckboxGroupOption label showing channel name and message count."""
    suffix = f" ({len(scan.messages)})"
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
) -> ScanResult:
    """Scan all accessible text-capable channels and active threads for target's messages."""
    display_name = getattr(target, "display_name", target.name)
    result = ScanResult(
        guild_id=int(guild.id),
        guild_name=guild.name,
        target_id=int(target.id),
        target_name=target.name,
        target_display_name=display_name,
        message_content_enabled=message_content_enabled,
    )

    all_channels = await fetch_channels(guild)
    categories = {c.id: c.name for c in all_channels if isinstance(c, discord.CategoryChannel)}

    targets: list[tuple[Any, str | None, bool]] = []
    seen_ids: set[int] = set()
    for ch in all_channels:
        if isinstance(ch, (discord.TextChannel, discord.VoiceChannel, discord.StageChannel)):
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
        seen_ids.add(thread.id)
        parent = getattr(thread, "parent", None)
        parent_label = f"Thread in #{parent.name}" if parent is not None else "Thread"
        targets.append((thread, parent_label, True))

    me = guild.me
    for ch, category_name, is_thread in targets:
        if me is not None:
            perms = ch.permissions_for(me)
            if not (perms.view_channel and perms.read_message_history):
                result.skipped_channels.append(f"#{ch.name} (missing read/history permission)")
                continue
            can_delete = bool(perms.manage_messages)
        else:
            can_delete = False

        found: list[ScannedMessage] = []
        try:
            async for msg in ch.history(limit=None):
                if msg.author.id == target.id:
                    found.append(_snapshot_message(msg, ch.id, ch.name))
        except discord.Forbidden:
            result.skipped_channels.append(f"#{ch.name} (access denied)")
            continue
        except discord.HTTPException:
            LOGGER.warning("Failed scanning channel %s in guild %s", ch.id, guild.id)
            result.skipped_channels.append(f"#{ch.name} (read error)")
            continue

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

    result.channels.sort(key=lambda c: (-len(c.messages), c.channel_name.lower(), c.channel_id))
    return result


def format_scan_summary(
    scan: ScanResult,
    *,
    selected_ids: set[int] | None = None,
    page: int = 0,
    page_size: int = 50,
) -> str:
    """Format an ephemeral Discord message summarizing the scan counts per channel."""
    lines = [
        f"**Message scan for {scan.target_display_name}** (`@{scan.target_name}`, "
        f"ID `{scan.target_id}`)",
        f"Found **{scan.total_messages}** message(s) across **{len(scan.channels)}** channel(s).",
    ]
    if not scan.message_content_enabled:
        lines.append(
            "⚠️ `ENABLE_MESSAGE_EXPORT` is off (Message Content Intent disabled) — "
            "exported message bodies may be empty."
        )
    if selected_ids is not None and len(scan.deletable_channels) > page_size:
        total_pages = (len(scan.deletable_channels) + page_size - 1) // page_size
        lines.append(
            f"Selected channels: **{len(selected_ids)}** • Page **{page + 1}/{total_pages}**"
        )

    if not scan.channels:
        lines.append("No messages found for this user in accessible channels.")
    else:
        lines.append("")
        for shown, ch in enumerate(scan.channels):
            suffix = "" if ch.can_delete else " *(missing Manage Messages)*"
            marker = "✅ " if (selected_ids and ch.channel_id in selected_ids) else ""
            entry = f"{marker}• **#{ch.channel_name}**: {len(ch.messages)} message(s){suffix}"
            if sum(len(line) + 1 for line in lines) + len(entry) > MESSAGE_CONTENT_MAX_LEN - 120:
                remaining = len(scan.channels) - shown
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
    deleted: list[ScannedMessage],
) -> None:
    try:
        partial = channel.get_partial_message(msg.id)
        await partial.delete()
        deleted.append(msg)
    except discord.NotFound:
        report.not_found_count += 1
    except discord.Forbidden:
        report.failed_count += 1
        note = f"#{msg.channel_name}: missing permission to delete messages"
        if note not in report.errors:
            report.errors.append(note)
    except discord.HTTPException:
        report.failed_count += 1
        note = f"#{msg.channel_name}: failed to delete some message(s)"
        if note not in report.errors:
            report.errors.append(note)


async def delete_selected_messages(
    scan: ScanResult,
    selected_channel_ids: set[int],
    *,
    reason: str | None = None,
    now: datetime | None = None,
) -> ClearReport:
    """Delete target user's messages in the selected channels and track confirmed deletions."""
    report = ClearReport()
    cutoff = _ensure_utc(now or datetime.now(UTC)) - BULK_DELETE_MAX_AGE

    for ch_scan in scan.channels:
        if ch_scan.channel_id not in selected_channel_ids or not ch_scan.can_delete:
            continue

        deleted: list[ScannedMessage] = []
        recent = [m for m in ch_scan.messages if m.created_at > cutoff]
        older = [m for m in ch_scan.messages if m.created_at <= cutoff]

        for start in range(0, len(recent), BULK_DELETE_BATCH_SIZE):
            batch = recent[start : start + BULK_DELETE_BATCH_SIZE]
            if len(batch) == 1:
                await _delete_single(ch_scan.channel, batch[0], report, deleted)
                continue
            try:
                snowflakes = [ch_scan.channel.get_partial_message(m.id) for m in batch]
                await ch_scan.channel.delete_messages(snowflakes, reason=reason)
                deleted.extend(batch)
            except discord.HTTPException:
                # Fall back to single deletes so we record exact confirmed deletions.
                for msg in batch:
                    await _delete_single(ch_scan.channel, msg, report, deleted)

        for msg in older:
            await _delete_single(ch_scan.channel, msg, report, deleted)

        if deleted:
            deleted.sort(key=lambda m: (m.created_at, m.id))
            report.deleted_by_channel[ch_scan.channel_id] = deleted
            report.channel_names[ch_scan.channel_id] = ch_scan.channel_name

    return report


def build_markdown_export(
    scan: ScanResult,
    report: ClearReport,
    *,
    actor_name: str,
    actor_id: int,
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
            for start in range(0, len(line_bytes), safe_limit):
                parts.append(line_bytes[start : start + safe_limit])
            continue
        if chunk and len(chunk) + len(line_bytes) > safe_limit:
            parts.append(bytes(chunk))
            chunk.clear()
        chunk.extend(line_bytes)

    if chunk:
        parts.append(bytes(chunk))

    return [(f"{base}_part{idx}.md", data) for idx, data in enumerate(parts, 1)]
