"""Simulate Excel or explicitly read Discord. Never issue executable plans."""

from __future__ import annotations

import argparse
import asyncio
import os
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

from bot.policy.model import (
    CATEGORIES,
    EXPECTED,
    GUILD,
    ROLES,
    VIEW,
    Channel,
    Person,
    Refused,
    Role,
    State,
    bits,
)
from bot.policy.plan import preview, transition
from bot.policy.report import map_audit, report
from bot.policy.rules import SCOPES, TEAMS


def read_inventory(path: Path) -> State:
    import openpyxl

    book = openpyxl.load_workbook(path, read_only=True)
    try:
        sheets = {sheet.title: list(sheet.values)[1:] for sheet in book}
    finally:
        book.close()
    info = dict(sheets["Overview"])
    counts = {
        "Members": "Members including bots",
        "Roles": "Roles including @everyone",
        "Categories": "Categories",
        "Channels": "Channels excluding threads",
        "Permissions": "Permission overrides",
    }
    if info["Server ID"] != GUILD or any(
        info[key] != len(sheets[tab]) for tab, key in counts.items()
    ):
        raise ValueError("Wrong guild or incomplete inventory")

    def exact(value: str) -> str:
        if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
            raise ValueError("Expected IDs and masks stored as decimal text")
        return value

    roles = {
        exact(rid): Role(name, pos, int(exact(mask)), managed == "Yes")
        for name, rid, pos, managed, *_, mask in sheets["Roles"]
    }
    assigned = defaultdict(list)
    for _, uid, _, rid in sheets["Role assignments"]:
        if rid not in roles or rid in assigned[uid] or rid == GUILD:
            raise ValueError("Invalid role assignment")
        assigned[uid].append(rid)
    members = {
        exact(uid): Person(tuple(sorted(assigned[uid])), bot == "Yes")
        for _, _, uid, bot, *_ in sheets["Members"]
    }
    memberships = Counter(rid for m in members.values() for rid in m.roles)
    memberships[GUILD] = len(members)
    if (
        len(roles) != len(sheets["Roles"])
        or len(members) != len(sheets["Members"])
        or assigned.keys() - members.keys()
        or any(row[4] != memberships[row[1]] for row in sheets["Roles"])
    ):
        raise ValueError("Duplicate or incomplete assignments")
    channels = {exact(cid): Channel(name, "category") for name, cid, *_ in sheets["Categories"]}
    channels.update(
        {
            exact(cid): Channel(name, kind, pid or None)
            for name, cid, kind, _, pid, *_ in sheets["Channels"]
        }
    )
    for _, cid, _, kind, _, target, _, _, allow, deny in sheets["Permissions"]:
        key = target if kind == "Role" else f"u:{target}"
        exact(target)
        if kind not in ("Role", "Member") or cid not in channels or key in channels[cid].rules:
            raise ValueError("Unknown or duplicate overwrite")
        channels[cid].rules[key] = (int(exact(allow)), int(exact(deny)))
    rows = sheets["Categories"] + sheets["Channels"]
    if len(channels) != len(rows) or any(len(channels[r[1]].rules) != r[-1] for r in rows):
        raise ValueError("Duplicate channels or missing overwrites")
    state = State(GUILD, info["Owner ID"], None, roles, members, channels)
    state.validate()
    return state


def totals(s: State) -> dict[str, tuple[int, ...]]:
    counts = {}
    for team in TEAMS:
        ids = [k for k, c in EXPECTED.items() if c.parent == CATEGORIES[team.upper() + " TEAM"]]
        chat = s.channels.get(next(i for i in ids if EXPECTED[i].name.endswith("・chat")))
        voice = s.channels.get(next(i for i in ids if EXPECTED[i].kind == "voice"))
        if chat is None or voice is None or ROLES[team] not in s.roles:
            continue
        people = [(u, m) for u, m in s.members.items() if not m.bot and ROLES[team] in m.roles]
        counts[team] = (
            *tuple(
                sum(bool(s.effective(c, m, u) & flag) for u, m in people)
                for c, flag in [
                    (chat, VIEW),
                    (voice, bits("connect")),
                    (chat, bits("read_message_history")),
                    (chat, bits("send_messages")),
                    (voice, bits("speak")),
                ]
            ),
            len(people),
        )
    return counts


def summary(s: State) -> str:
    categories = sum(c.kind == "category" for c in s.channels.values())
    return (
        f"{len(s.members)} حسابًا منها {sum(m.bot for m in s.members.values())} بوتات، "
        f"{len(s.roles)} رتبة، {categories} تصنيفًا، {len(s.channels) - categories} قناة، "
        f"{sum(len(c.rules) for c in s.channels.values())} قاعدة."
    )


def private_report(s: State, reference: State | None = None) -> str:
    source = "قراءتان متطابقتان من Discord" if s.bot else "محاكاة من ملف التصدير فقط"
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    sections = [
        f"GDG Ghardaia Members | معاينة خاصة فقط | {stamp}",
        f"{source} | {summary(s)}",
        "لا تعديل ولا اعتماد. البصمات للمقارنة فقط ولا تصلح للتنفيذ أو التراجع.",
        "الترتيب المقترح يبدأ بـ pilot ثم remaining. تتطلب كل مرحلة قراءة ومعاينة واعتمادًا جديدًا.",
        "كل نطاق أدناه محاكاة مستقلة من نفس الحالة. departments يجمع المرحلتين ولا يضاف إليهما.",
        "الأرشفة بديل مستقبلي مشروط بإغلاق النشاط وحفظ التسليمات. لا تنفذ مع خطة النشاط.",
        "الأعداد للبشر وتشمل الاستثناء الإداري. الزيادة والنقص لكل قناة وقد يتكرر الشخص.",
        "الأزواج الرقمية تمثل السماح ثم المنع. None يعني غياب القاعدة. "
        "أبناء التصنيف يتأثرون بالمزامنة.",
    ]
    if reference:
        shared = s.members.keys() & reference.members.keys()
        changed_members = sum(s.members[i] != reference.members[i] for i in shared)
        changed = [
            cid
            for cid, c in s.channels.items()
            if cid in reference.channels and reference.channels[cid] != c
        ]
        sections.extend(
            [
                "مقارنة بالتصدير | " + summary(reference),
                f"حسابات جديدة {len(s.members.keys() - reference.members.keys())}، "
                f"مغادرة {len(reference.members.keys() - s.members.keys())}، "
                f"تغيرت عضويات أو حالة {changed_members}، "
                f"مطابقة الرتب {'نعم' if s.roles == reference.roles else 'لا'}، "
                f"عناصر جديدة {len(s.channels.keys() - reference.channels.keys())}، "
                f"غائبة {len(reference.channels.keys() - s.channels.keys())}، "
                f"تغيرت {len(changed)} "
                + ", ".join(EXPECTED[i].name for i in changed if i in EXPECTED),
            ]
        )
    sections.append(map_audit(s))
    overview = []
    for name in SCOPES:
        if name == "departments":
            continue
        plan = preview(s, name)
        details = report(s, plan)
        overview.append(details.splitlines()[0])
        sections.append("━" * 60 + "\n" + details)
        if plan.blockers:
            continue
        end = deepcopy(s)
        for step in plan.steps:
            transition(end, step)
        again = preview(end, name)
        sections.append(
            f"إعادة المعاينة بعد المحاكاة | فروق {len(again.steps)} | موانع {len(again.blockers)}"
        )
        if name in ("pilot", "remaining"):
            before, after = totals(s), totals(end)
            sections.append("رؤية المحادثة · دخول الصوت · السجل · الكتابة · الكلام · العدد")
            sections.extend(
                f"{team} {before[team]} → {after[team]}"
                for team in before
                if before[team] != after[team]
            )
    sections.insert(3, "\n".join(overview))
    return "\n\n".join(sections) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "inventory", type=Path, nargs="?", help="Excel input or comparison with --live"
    )
    parser.add_argument("--live", action="store_true", help="Read-only Discord REST audit")
    parser.add_argument("scope", choices=SCOPES, nargs="?", default="departments")
    parser.add_argument("--private-report", type=Path, help="New private file for all scopes")
    args = parser.parse_args()
    if not args.inventory and not args.live:
        parser.error("Provide an inventory or explicitly request --live.")
    inventory = read_inventory(args.inventory) if args.inventory else None
    if args.live:
        from bot.policy.live import read_only_snapshot

        try:
            state = asyncio.run(read_only_snapshot())
        except Refused as exc:
            parser.error(str(exc))
        except Exception as exc:
            parser.error(f"تعذر التحقق من Discord ({type(exc).__name__}). لم تُستخدم لقطة بديلة.")
    else:
        state = inventory
    if args.private_report:
        data = private_report(state, inventory if args.live else None)
        fd = os.open(args.private_report, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(data)
    plan = preview(state, args.scope)
    print(
        "قراءة مباشرة فقط |" if args.live else "محاكاة محلية فقط |",
        args.scope,
        "| فروق",
        len(plan.steps),
    )
    for issue in plan.blockers:
        print("يتطلب مراجعة", issue.split("|")[0])
    if plan.blockers:
        return
    end = deepcopy(state)
    for step in plan.steps:
        transition(end, step)
    if args.scope in ("pilot", "remaining", "departments"):
        print("رؤية · دخول · سجل · نشر · كلام · العدد")
        before, after = totals(state), totals(end)
        for name in before:
            print(name, before[name], "→", after[name])
    again = preview(end, args.scope)
    print("المعاينة الثانية | فروق", len(again.steps), "| موانع", len(again.blockers))


if __name__ == "__main__":
    main()
