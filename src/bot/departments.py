"""Identification and map reconciliation for the five department categories."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from bot.policy.model import CATEGORIES, CORE, GUILD, MAP, ROLES, TECH, Channel, State

DEPARTMENT_MAP = json.loads(
    Path(__file__).with_name("departments_map.json").read_text(encoding="utf-8")
)
CHANNEL_KEYS = ("advisor", "announcements", "chat", "resources", "advisor_room", "room")
VOICE_KEYS = frozenset({"advisor_room", "room"})
COLORS = {
    "Relations": ("🟡", "🟨"),
    "Logistics": ("🟤", "🟫"),
    "Media": ("🔵", "🟦"),
    "Design": ("🟢", "🟩"),
    "Dev": ("🟣", "🟪"),
}
DEPARTMENT_CATEGORY_IDS = frozenset(
    info["category"] for info in DEPARTMENT_MAP["departments"].values()
)
DEPARTMENT_UPDATE_SCOPES: dict[str, tuple[str, ...]] = {
    "dept:all": tuple(COLORS),
    "dept:relations-logistics": ("Relations", "Logistics"),
    **{f"dept:{name.lower()}": (name,) for name in COLORS},
}
# Legacy names kept in map.json / departments_map.json exports before correction.
LEGACY_CHANNEL_NAMES: dict[str, tuple[str, ...]] = {
    cid: (name,)
    for info in MAP["categories"].values()
    for name, meta in info["channels"].items()
    for cid in (meta["id"],)
}


def validate_department_maps() -> None:
    """Confirm departments_map.json agrees with policy/map.json on shared IDs."""
    if (
        DEPARTMENT_MAP["guild_id"] != GUILD
        or DEPARTMENT_MAP["core_role"] != ROLES[CORE]
        or DEPARTMENT_MAP["discord_manager_role"] != ROLES[TECH]
        or DEPARTMENT_MAP["managers_category"] != CATEGORIES["MANAGERS"]
    ):
        raise ValueError("departments_map.json does not match policy/map.json globals.")
    managers_channels = {
        meta["id"] for meta in MAP["categories"]["╭-➤ MANAGERS"]["channels"].values()
    }
    for department, info in DEPARTMENT_MAP["departments"].items():
        if department not in COLORS:
            raise ValueError(f"Unknown department in departments_map.json: {department}")
        pcat = MAP["categories"][f"╭-➤ {department.upper()} TEAM"]
        if info["category"] != pcat["id"]:
            raise ValueError(f"Category mismatch for {department}.")
        if info["member_role"] != ROLES[department]:
            raise ValueError(f"Member role mismatch for {department}.")
        if info["advisor_role"] != ROLES[info["advisor_name"]]:
            raise ValueError(f"Advisor role mismatch for {department}.")
        if info["co_manager_role"] != ROLES[f"{department} Co-Manager"]:
            raise ValueError(f"Co-manager role mismatch for {department}.")
        if info["managers_channel_read_only_check"] not in managers_channels:
            raise ValueError(f"MANAGERS read-only channel mismatch for {department}.")
        pmap_ids = {meta["id"]: meta["kind"] for meta in pcat["channels"].values()}
        dmap_ids = {cid: key for key, cid in info["channels"].items() if cid}
        for cid in info["extra_work_channels"]:
            dmap_ids[cid] = "extra"
        missing_in_local = set(pmap_ids) - set(dmap_ids)
        if missing_in_local:
            raise ValueError(f"channels missing from departments_map.json: {missing_in_local}")
        for cid, kind in pmap_ids.items():
            key = dmap_ids[cid]
            if key != "extra" and kind not in allowed_kinds(key):
                raise ValueError(f"Kind mismatch for {department}.{key} ({cid}): {kind}")


def allowed_kinds(channel_key: str) -> frozenset[str]:
    if channel_key not in CHANNEL_KEYS:
        raise ValueError("Unknown channel key")
    if channel_key in VOICE_KEYS:
        return frozenset({"voice"})
    if channel_key == "announcements":
        return frozenset({"text", "news"})
    return frozenset({"text"})


def create_kind(channel_key: str) -> str:
    return "voice" if channel_key in VOICE_KEYS else "text"


def create_target_key(department: str, channel_key: str) -> str:
    return f"dept:{department}:{channel_key}"


def expected_channel_name(department: str, channel_key: str) -> str:
    text_color, voice_color = COLORS[department]
    if channel_key not in CHANNEL_KEYS:
        raise ValueError("Unknown channel key")
    voice = channel_key in VOICE_KEYS
    prefix = department.lower()
    if department == "Relations" and not voice:
        prefix = "rel"
    icon = {
        "advisor": "💭",
        "announcements": "📢",
        "chat": "💭",
        "resources": "📂",
        "advisor_room": "🎧",
        "room": "🎧",
    }[channel_key]
    return (
        f"{voice_color if voice else text_color}{icon}・{prefix}・{channel_key.replace('_', '・')}"
    )


def department_channel_key(department: str, channel_id: str, name: str) -> str | None:
    """Resolve a known channel key explicitly, checking advisor_room before advisor."""
    info = DEPARTMENT_MAP["departments"][department]
    for key, cid in info["channels"].items():
        if cid == channel_id:
            return key
    normalized = _normalized(name)
    for key in ("advisor_room", "advisor", "announcements", "resources", "chat", "room"):
        if normalized == _normalized(expected_channel_name(department, key)):
            return key
    return None


def _normalized(name: str) -> tuple[str, ...]:
    words = re.findall(r"[a-z]+", name.lower())
    return tuple("relations" if word == "rel" else word for word in words)


@dataclass(frozen=True)
class ChannelMatch:
    key: str
    expected: str
    channel_id: str | None = None
    current: str | None = None
    conflict: str | None = None
    kind: str | None = None


@dataclass(frozen=True)
class DepartmentInspection:
    department: str
    category_id: str
    matches: tuple[ChannelMatch, ...]
    extra_work_ids: tuple[str, ...]
    unknown_channel_ids: tuple[str, ...]
    conflicts: tuple[str, ...]


def inspect_department(state: State, department: str) -> list[ChannelMatch]:
    """Identify channels conservatively; this function never writes to Discord."""
    info = DEPARTMENT_MAP["departments"][department]
    category_id = info["category"]
    category = state.channels.get(category_id)
    if category is None or category.kind != "category":
        return [
            ChannelMatch(key, expected_channel_name(department, key), conflict="Invalid category")
            for key in CHANNEL_KEYS
        ]
    children = {cid: c for cid, c in state.channels.items() if c.parent == category_id}
    known_ids = {cid for cid in info["channels"].values() if cid}
    extra_work = set(info["extra_work_channels"])
    result: list[ChannelMatch] = []
    # Match advisor_room before advisor to avoid suffix ambiguity.
    for key in CHANNEL_KEYS:
        expected = expected_channel_name(department, key)
        known_id = info["channels"][key]
        kinds = allowed_kinds(key)
        channel: Channel | None = state.channels.get(known_id) if known_id else None
        if known_id and channel is not None:
            if channel.parent != category_id or channel.kind not in kinds:
                result.append(
                    ChannelMatch(
                        key,
                        expected,
                        known_id,
                        channel.name,
                        conflict=f"Invalid known channel {known_id}",
                        kind=channel.kind,
                    )
                )
                continue
            cid = known_id
        else:
            candidates = [
                (cand_id, cand)
                for cand_id, cand in children.items()
                if cand_id not in extra_work
                and (cand_id not in known_ids or cand_id == known_id)
                and (
                    _normalized(cand.name) == _normalized(expected)
                    or (cand.name in LEGACY_CHANNEL_NAMES.get(cand_id, ()) and known_id == cand_id)
                )
            ]
            if len(candidates) > 1 or (candidates and candidates[0][1].kind not in kinds):
                result.append(ChannelMatch(key, expected, conflict="Ambiguous channel"))
                continue
            cid, channel = candidates[0] if candidates else (None, None)
        if cid is not None:
            duplicates = [
                other
                for other, other_ch in children.items()
                if other != cid
                and other not in known_ids
                and other not in extra_work
                and _normalized(other_ch.name) == _normalized(expected)
                and other_ch.kind in kinds
            ]
            if duplicates:
                result.append(
                    ChannelMatch(
                        key,
                        expected,
                        cid,
                        channel.name if channel else None,
                        "Ambiguous duplicate channel",
                        kind=channel.kind if channel else None,
                    )
                )
                continue
        if any(c.name == expected and other != cid for other, c in children.items()):
            result.append(
                ChannelMatch(
                    key,
                    expected,
                    cid,
                    channel.name if channel else None,
                    "Expected name already in use",
                    kind=channel.kind if channel else None,
                )
            )
        else:
            result.append(
                ChannelMatch(
                    key,
                    expected,
                    cid,
                    channel.name if channel else None,
                    kind=channel.kind if channel else None,
                )
            )
    return result


def audit_department(state: State, department: str) -> DepartmentInspection:
    """Return full identification including extra work and unknown channels."""
    info = DEPARTMENT_MAP["departments"][department]
    category_id = info["category"]
    matches = tuple(inspect_department(state, department))
    conflicts = [f"{department}.{m.key}: {m.conflict}" for m in matches if m.conflict]
    category = state.channels.get(category_id)
    if category is None or category.kind != "category":
        return DepartmentInspection(
            department, category_id, matches, (), (), tuple(dict.fromkeys(conflicts))
        )
    matched_ids = {m.channel_id for m in matches if m.channel_id}
    extra_work_ids: list[str] = []
    for cid in info["extra_work_channels"]:
        ch = state.channels.get(cid)
        if ch is None:
            continue
        if ch.parent != category_id or ch.kind not in {"text", "news"}:
            conflicts.append(f"{department}.extra:{cid}: Invalid extra work channel")
        else:
            extra_work_ids.append(cid)
    unknown_ids = sorted(
        cid
        for cid, ch in state.channels.items()
        if ch.parent == category_id and cid not in matched_ids and cid not in extra_work_ids
    )
    return DepartmentInspection(
        department,
        category_id,
        matches,
        tuple(extra_work_ids),
        tuple(unknown_ids),
        tuple(dict.fromkeys(conflicts)),
    )


validate_department_maps()
