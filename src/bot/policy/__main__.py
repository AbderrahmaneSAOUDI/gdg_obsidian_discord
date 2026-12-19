"""Read a local inventory for simulation. Never load the token or create an executable plan."""

from __future__ import annotations

import argparse
import os
from collections import defaultdict
from copy import deepcopy
from pathlib import Path

from bot.policy.model import (
    CATEGORIES,
    EXPECTED,
    GUILD,
    ROLES,
    VIEW,
    Channel,
    Person,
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
    if info["Server ID"] != GUILD or not info["Members including bots"] == len(sheets["Members"]):
        raise ValueError("Wrong guild or incomplete roster")
    roles = {
        rid: Role(name, pos, int(mask), managed == "Yes")
        for name, rid, pos, managed, *_, mask in sheets["Roles"]
    }
    assigned = defaultdict(list)
    for _, uid, _, rid in sheets["Role assignments"]:
        if rid != GUILD:
            assigned[uid].append(rid)
    members = {
        uid: Person(tuple(sorted(assigned[uid])), bot == "Yes")
        for _, _, uid, bot, *_ in sheets["Members"]
    }
    channels = {cid: Channel(name, "category") for name, cid, *_ in sheets["Categories"]}
    channels.update(
        {
            cid: Channel(name, kind, pid or None)
            for name, cid, kind, _, pid, *_ in sheets["Channels"]
        }
    )
    for _, cid, _, kind, _, target, _, _, allow, deny in sheets["Permissions"]:
        key = target if kind == "Role" else f"u:{target}"
        channels[cid].rules[key] = (int(allow), int(deny))
    state = State(GUILD, info["Owner ID"], None, roles, members, channels)
    state.validate()
    return state


def totals(s: State) -> dict[str, tuple[int, ...]]:
    counts = {}
    for team in TEAMS:
        ids = [k for k, c in EXPECTED.items() if c.parent == CATEGORIES[team.upper() + " TEAM"]]
        chat = s.channels[next(i for i in ids if EXPECTED[i].name.endswith("・chat"))]
        voice = s.channels[next(i for i in ids if EXPECTED[i].kind == "voice")]
        people = [(u, m) for u, m in s.members.items() if ROLES[team] in m.roles]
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("scope", choices=SCOPES, nargs="?", default="departments")
    parser.add_argument("--private-report", type=Path, help="New private file for all scopes")
    args = parser.parse_args()
    state = read_inventory(args.inventory)
    if args.private_report:
        sections = [map_audit(state)]
        for name in SCOPES:
            p = preview(state, name)
            sections.append(report(state, p))
        fd = os.open(args.private_report, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write("محاكاة خاصة من تصدير سابق. لا تصلح للتنفيذ أو الاسترجاع.\n\n")
            output.write("\n\n".join(sections))
    plan = preview(state, args.scope)
    print("محاكاة محلية فقط |", args.scope, "| فروق", len(plan.steps))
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
