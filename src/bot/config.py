from __future__ import annotations

import os
from dataclasses import dataclass, field

from dotenv import find_dotenv, load_dotenv

from bot.policy.model import CATEGORIES, GUILD, ROLES

DEPARTMENTS = {
    "Relations": "Partnerships, sponsors and community outreach",
    "Logistics": "Venues, equipment and event operations",
    "Media": "Photography, video and social coverage",
    "Design": "Visual identity and creative assets",
    "Dev": "Software, websites and technical projects",
}


@dataclass(frozen=True, slots=True)
class Department:
    name: str
    role_id: int | None = None
    category_id: int | None = None


@dataclass(frozen=True, slots=True)
class Settings:
    """Runtime configuration loaded from environment variables."""

    token: str = field(repr=False)
    guild_id: int = int(GUILD)
    president_id: int | None = None
    enable_policy: bool = False
    dry_run: bool = True
    enable_new_role: bool = False
    staff_role_ids: frozenset[int] = frozenset()
    welcome_channel_id: int | None = None
    enable_member_export: bool = False
    enable_message_export: bool = False
    staff_channel_id: int | None = None
    directory_channel_id: int | None = None
    member_role_id: int | None = None
    departments: tuple[Department, ...] = tuple(Department(n) for n in DEPARTMENTS)


def _parse_optional_int(name: str, raw: str | None) -> int | None:
    if raw is None or not raw.strip():
        return None
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer ID.") from exc
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer ID.")
    return value


def _parse_id_set(name: str, raw: str | None) -> frozenset[int]:
    if raw is None or not raw.strip():
        return frozenset()
    ids: set[int] = set()
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        parsed = _parse_optional_int(name, item)
        if parsed is not None:
            ids.add(parsed)
    return frozenset(ids)


def load_settings(*, load_env_file: bool = True) -> Settings:
    """Load and validate bot settings from environment variables."""
    if load_env_file:
        load_dotenv(find_dotenv(".env.local"))
        load_dotenv()

    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise ValueError("Set DISCORD_TOKEN in .env.local or the process environment.")

    guild_id = _parse_optional_int("GUILD_ID", os.getenv("GUILD_ID"))
    if guild_id is not None and str(guild_id) != GUILD:
        raise ValueError("GUILD_ID must match GDG Ghardaia Members.")
    staff_role_ids = _parse_id_set("STAFF_ROLE_IDS", os.getenv("STAFF_ROLE_IDS"))
    welcome_channel_id = _parse_optional_int(
        "WELCOME_CHANNEL_ID",
        os.getenv("WELCOME_CHANNEL_ID"),
    )

    def optional_id(key: str) -> int | None:
        return _parse_optional_int(key, os.getenv(key))

    departments = tuple(
        Department(
            name, optional_id(f"{name.upper()}_ROLE_ID"), optional_id(f"{name.upper()}_CATEGORY_ID")
        )
        for name in DEPARTMENTS
    )
    member_role_id = optional_id("MEMBER_ROLE_ID")
    for ids in ([d.role_id for d in departments], [d.category_id for d in departments]):
        configured = [i for i in ids if i is not None]
        if len(configured) != len(set(configured)):
            raise ValueError("Departments must use distinct roles and categories.")
    if any(
        d.role_id and (d.role_id in staff_role_ids or d.role_id == member_role_id)
        for d in departments
    ):
        raise ValueError("Department roles must be separate from staff and member roles.")

    def flag(name: str, default: str = "false") -> bool:
        value = os.getenv(name, default).strip().lower() or default
        if value not in {"true", "false"}:
            raise ValueError(f"{name} must be true or false.")
        return value == "true"

    policy = flag("ENABLE_ACCESS_POLICY")
    auto = flag("ENABLE_NEW_ROLE")
    if auto and (not policy or not flag("EXTERNAL_AUTOROLE_DISABLED")):
        raise ValueError("Check existing automation before enabling NEW.")
    if policy:
        departments = tuple(
            Department(n, int(ROLES[n]), int(CATEGORIES[f"{n.upper()} TEAM"])) for n in DEPARTMENTS
        )
        member_role_id = int(ROLES["MEMBER"])
    return Settings(
        enable_member_export=flag("ENABLE_MEMBER_EXPORT"),
        enable_message_export=flag("ENABLE_MESSAGE_EXPORT"),
        staff_channel_id=optional_id("STAFF_CHANNEL_ID"),
        directory_channel_id=optional_id("DIRECTORY_CHANNEL_ID"),
        departments=departments,
        member_role_id=member_role_id,
        token=token,
        guild_id=int(GUILD),
        president_id=optional_id("DELEGATED_PRESIDENT_ID"),
        enable_policy=policy,
        dry_run=flag("POLICY_DRY_RUN", "true"),
        enable_new_role=auto,
        staff_role_ids=staff_role_ids,
        welcome_channel_id=welcome_channel_id,
    )
