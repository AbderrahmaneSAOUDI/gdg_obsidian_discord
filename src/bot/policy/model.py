"""Discord IDs stay strings. No display names, messages or ticket bodies in snapshots."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

import discord

MAP = json.loads(Path(__file__).with_name("map.json").read_text(encoding="utf-8"))
GUILD = "1037696683330506802"
if MAP["guild_id"] != GUILD or MAP["roles"]["@everyone"] != GUILD:
    raise ValueError("Invalid access map")
ROLES: dict[str, str] = MAP["roles"]
if len(set(ROLES.values())) != len(ROLES):
    raise ValueError("Role IDs must be unique.")
CATEGORIES = {n.removeprefix("╭-➤ "): c["id"] for n, c in MAP["categories"].items()}
ROOM = "⚙️🎧・discord・room"
NEW = "🆕 NEW"
HR = "IR-HR"
TECH = "Discord"
CORE = "CORE"


class Refused(Exception):
    """A safe, private explanation."""


def digest(data: object) -> str:
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def bits(*names: str) -> int:
    return discord.Permissions(**dict.fromkeys(names, True)).value


def flags(mask: int) -> str:
    names = [
        ("view_channel" if k == "read_messages" else k) for k, b in discord.Permissions(mask) if b
    ]
    if unknown := mask & ~discord.Permissions.all().value:
        names.append(f"unknown({unknown})")
    return ", ".join(names) or "—"


VIEW = bits("view_channel")
HISTORY = bits("read_message_history")
SEND = bits("send_messages")
THREAD = bits("send_messages_in_threads")
WRITE = (
    SEND | THREAD | bits("create_public_threads", "create_private_threads", "send_voice_messages")
)
VOICE = bits("connect", "speak")
STREAM = bits("stream")
ADMIN = bits("administrator")
REACT = bits("add_reactions")
READ = VIEW | HISTORY
EXCESS = bits(
    "manage_roles",
    "manage_channels",
    "manage_guild",
    "kick_members",
    "ban_members",
    "moderate_members",
    "manage_messages",
    "manage_nicknames",
    "view_audit_log",
)
ACCESS = READ | WRITE | VOICE | STREAM
type Pair = tuple[int, int]


@dataclass(frozen=True)
class Role:
    name: str
    position: int
    permissions: int
    managed: bool = False


@dataclass(frozen=True)
class Person:
    roles: tuple[str, ...] = ()
    bot: bool = False
    timed_out: bool = False


@dataclass
class Channel:
    name: str
    kind: str
    parent: str | None = None
    rules: dict[str, Pair] = field(default_factory=dict)


EXPECTED = {}
for name, category in MAP["categories"].items():
    EXPECTED[category["id"]] = Channel(name, "category")
    for label, info in category["channels"].items():
        EXPECTED[info["id"]] = Channel(label, info["kind"], category["id"])
for name, info in MAP["uncategorized"].items():
    EXPECTED[info["id"]] = Channel(name, info["kind"])


def children(parent: str) -> list[str]:
    return [cid for cid, c in EXPECTED.items() if c.parent == parent]


@dataclass
class State:
    guild: str
    owner: str
    bot: str | None
    roles: dict[str, Role]
    members: dict[str, Person]
    channels: dict[str, Channel]

    def validate(self) -> None:
        if self.guild != GUILD or self.owner not in self.members or GUILD not in self.roles:
            raise Refused("تعذر التحقق من السيرفر أو المالك أو قائمة الأعضاء.")
        if self.bot and (self.bot not in self.members or not self.members[self.bot].bot):
            raise Refused("تعذر التحقق من حساب البوت.")
        if any(set(m.roles) - self.roles.keys() for m in self.members.values()):
            raise Refused("بيانات الرتب ناقصة.")
        for c in self.channels.values():
            if c.parent and c.parent not in self.channels:
                raise Refused("بيانات التصنيفات ناقصة.")
            for target, (allow, deny) in c.rules.items():
                if (not target.startswith("u:") and target not in self.roles) or allow & deny:
                    raise Refused("قاعدة صلاحيات غير معروفة أو متعارضة.")

    def fingerprint(self) -> str:
        return digest(asdict(self))

    def synced(self, cid: str) -> list[str]:
        p = self.channels[cid]
        return sorted(k for k, c in self.channels.items() if c.parent == cid and c.rules == p.rules)

    def base(self, member: Person, uid: str = "") -> int:
        base = self.roles[GUILD].permissions
        for rid in member.roles:
            base |= self.roles[rid].permissions
        if uid == self.owner or base & ADMIN:
            return discord.Permissions.all().value
        return base

    def effective(self, c: Channel, member: Person, uid: str = "") -> int:
        p = discord.Permissions(self.base(member, uid))
        if not p.administrator:
            p.handle_overwrite(*c.rules.get(GUILD, (0, 0)))
            allow = deny = 0
            for role in member.roles:
                a, d = c.rules.get(role, (0, 0))
                allow |= a
                deny |= d
            p.handle_overwrite(allow, deny)
            p.handle_overwrite(*c.rules.get("u:" + uid, (0, 0)))
            if member.timed_out:
                p.value &= READ
        if not p.view_channel:
            return 0
        if not p.send_messages:
            p.value &= ~bits("send_tts_messages", "mention_everyone", "embed_links", "attach_files")
        if c.kind in ("text", "news", "forum", "media"):
            p.value &= ~discord.Permissions.voice().value
        if c.kind in ("voice", "stage_voice") and not p.connect:
            p.value &= ~(
                discord.Permissions.voice().value | bits("manage_channels", "manage_roles")
            )
        return p.value

    def has_role(self, uid: str, name: str) -> bool:
        rid = ROLES[name]
        role = self.roles.get(rid)
        return bool(
            role and role.name == name and not role.managed and rid in self.members[uid].roles
        )

    def for_role(self, c: Channel, rid: str) -> int:
        return self.effective(c, Person(() if rid == GUILD else (rid,)))
