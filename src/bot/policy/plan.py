"""Build and simulate ordered changes. Never send a channel-wide replacement."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from bot.policy.model import (
    ACCESS,
    ADMIN,
    CORE,
    EXCESS,
    EXPECTED,
    GUILD,
    HR,
    READ,
    ROLES,
    ROOM,
    SEND,
    TECH,
    THREAD,
    VIEW,
    VOICE,
    Channel,
    Pair,
    Person,
    Refused,
    State,
    bits,
    digest,
)
from bot.policy.rules import (
    BIN,
    HR_TEAM,
    ROOM_KEY,
    ROOM_RULES,
    TICKETS,
    Policy,
    Scope,
    rules,
)


@dataclass(frozen=True)
class Step:
    kind: str
    cid: str
    target: str
    before: Any
    after: Any
    reason: str
    synced: tuple[str, ...] = ()

    def reverse(self) -> Step:
        return replace(self, before=self.after, after=self.before)


@dataclass
class Plan:
    name: str
    base: str
    approvals: list[str]
    steps: list[Step] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    impact: list[str] = field(default_factory=list)

    def changes(self) -> str:
        return digest([asdict(step) for step in self.steps])


def transition(s: State, step: Step, created: str = ROOM_KEY) -> None:
    if step.kind == "role":
        s.roles[step.target] = replace(s.roles[step.target], permissions=step.after)
    elif step.kind == "create":
        s.channels[created] = Channel(ROOM, "voice", HR_TEAM, dict(ROOM_RULES))
    elif step.kind == "rename":
        s.channels[step.cid].name = step.after
    else:
        if tuple(s.synced(step.cid)) != step.synced:
            raise Refused("تغيّرت مزامنة القنوات. يلزم فحص جديد.")
        for cid in (step.cid, *step.synced):
            ruleset = s.channels[cid].rules
            if step.after is None:
                ruleset.pop(step.target, None)
            else:
                ruleset[step.target] = tuple(step.after)


def check_map(s: State, scope: Scope) -> None:
    ids = set(scope.targets)
    ids.update(c.parent for k, c in EXPECTED.items() if k in scope.targets and c.parent)
    for cid in sorted(ids):
        expected = EXPECTED.get(cid, Channel(ROOM, "voice", HR_TEAM))
        c = s.channels.get(cid)
        names = [expected.name]
        if scope.rename == cid:
            names.append(expected.name.removeprefix("╭-➤ "))
        if not c or c.kind != expected.kind or c.name not in names or c.parent != expected.parent:
            scope.blockers.append(f"هوية أو نوع أو أب مختلف | {expected.name} {cid}")
    for cid in scope.targets:
        if cid not in s.channels:
            continue
        for key in s.channels[cid].rules:
            for role_name, rid in ROLES.items():
                if rid == key and role_name not in {"ADMIN", "Ticket Tool"}:
                    scope.check_roles.add(role_name)
    for p in scope.targets.values():
        scope.check_roles.update((*p.grants, *p.clear))
    for name in sorted(scope.check_roles | {"@everyone"}):
        role = s.roles.get(ROLES[name])
        if not role or role.name != name or role.managed != (name == "Ticket Tool"):
            scope.blockers.append(f"تحقق من الرتبة | {name} {ROLES[name]}")
        elif role.permissions & ADMIN and name != "Ticket Tool":
            scope.blockers.append(f"رتبة محمية بصلاحية Administrator | {name}")


def patch(pair: Pair, allow: int, deny: int) -> Pair:
    a, d = pair
    return (a & ~deny) | allow, (d & ~allow) | deny


def desired(s: State, c: Channel, policy: Policy) -> Channel:
    c = deepcopy(c)
    if not policy.public and s.for_role(c, GUILD) & VIEW:
        c.rules[GUILD] = patch(c.rules.get(GUILD, (0, 0)), 0, VIEW)
    for target, (allow, deny) in list(c.rules.items()):
        if target == GUILD:
            continue
        person = s.members.get(target[2:]) if target.startswith("u:") else None
        role = s.roles.get(target)
        if role and (role.managed or role.permissions & ADMIN or target == ROLES["ADMIN"]):
            continue
        if policy.archive:
            if (role and target in {ROLES[n] for n in policy.clear}) or (
                person and allow and not person.bot and not s.base(person, target[2:]) & ADMIN
            ):
                del c.rules[target]
            elif role and target in ROLES.values() and allow & VIEW:
                c.rules[target] = (allow & ~VIEW, deny)
        elif role and (
            target in {ROLES[n] for n in policy.clear}
            or (
                not policy.public
                and target in ROLES.values()
                and target not in {ROLES[n] for n in policy.grants}
                and allow & VIEW
            )
        ):
            mask = ACCESS if role.name in policy.clear and role.name == "Logistics" else VIEW
            c.rules[target] = (allow & ~mask, deny)
    for name, (yes, no) in policy.grants.items():
        rid = ROLES[name]
        pair = c.rules.get(rid, (0, 0))
        actual = s.for_role(c, rid)
        # Explicit writer allows must survive reader denies on another valid role.
        stacked = 0
        for _, other_denies in policy.grants.values():
            stacked |= other_denies
        need = yes & (~actual | stacked)
        if need or no:
            c.rules[rid] = patch(pair, need, no)
    return c


def conflicts(s: State, c: Channel, p: Policy) -> list[str]:
    result = []
    cases = [(u, m) for u, m in s.members.items() if not m.bot]
    cases.extend(("", Person((ROLES[name],))) for name in p.grants if name != "@everyone")
    cases.extend(
        ("", Person((rid,)))
        for rid in c.rules
        if rid in s.roles and rid != GUILD and not s.roles[rid].managed
    )
    cases.append(("", Person()))
    for u, m in cases:
        if s.base(m, u) & ADMIN:
            continue
        yes, no = p.expected(m)
        if m.timed_out:
            yes &= READ
        effective = s.effective(c, m, u)
        if yes & ~effective or no & effective:
            result.append(u or ",".join(m.roles) or GUILD)
    return result


def preflight(s: State, step: Step) -> None:
    if not s.bot:
        raise Refused("لقطة غير قابلة للتطبيق.")
    me = s.members[s.bot]
    base = s.base(me, s.bot)
    if step.kind == "role":
        role = s.roles[step.target]
        if (
            not base & bits("manage_roles")
            or role.position >= max((s.roles[i].position for i in me.roles), default=0)
            or step.after & ~base
        ):
            raise Refused("ترتيب البوت أو صلاحيات الرتبة غير كافية.")
        return
    c = s.channels[step.cid]
    perms = s.effective(c, me, s.bot)
    needed = VIEW | bits("manage_channels" if step.kind in ("rename", "create") else "manage_roles")
    if step.kind == "create":
        needed |= bits("manage_roles") | READ | VOICE
    if needed & ~perms:
        raise Refused(f"صلاحيات البوت ناقصة | {step.cid}")
    if step.kind == "overwrite":
        a, d = step.after or (0, 0)
        if (a | d) & ~base and not base & ADMIN:
            raise Refused(f"صلاحيات القاعدة تتجاوز البوت | {step.cid}")


def add(s: State, plan: Plan, step: Step) -> None:
    if s.bot:
        try:
            preflight(s, step)
        except Refused as exc:
            plan.blockers.append(str(exc))
    plan.steps.append(step)
    transition(s, step)


def impact(s: State, end: State, cid: str, plan: Plan) -> None:
    c = s.channels[cid]
    before = [s.effective(c, m, u) for u, m in s.members.items() if not m.bot]
    after = [end.effective(end.channels[cid], m, u) for u, m in s.members.items() if not m.bot]
    history = sum(a & READ == READ and b & READ != READ for a, b in zip(after, before, strict=True))
    summary = []
    for name, mask in (
        ("رؤية", VIEW),
        ("سجل", READ),
        ("نشر", SEND),
        ("رد في موضوع", THREAD),
        ("دخول", bits("connect")),
        ("كلام", bits("speak")),
    ):
        count = sum(x & mask == mask for x in before)
        future = sum(x & mask == mask for x in after)
        if count != future:
            summary.append(f"{name} {count}→{future}")
    status = "متزامنة" if c.parent and s.channels[c.parent].rules == c.rules else "مستقلة"
    plan.impact.append(
        f"{c.name} {cid} | {status} | سجل قديم متاح لـ {history} جدد | "
        + ("، ".join(summary) or "ثبات العدّ")
    )


def preview(s: State, name: str, maintenance: bool = False) -> Plan:
    s.validate()
    scope = rules(s, name)
    if maintenance:
        scope.approvals.add(HR)
    check_map(s, scope)
    plan = Plan(
        name, s.fingerprint(), sorted(scope.approvals), blockers=scope.blockers, notes=scope.notes
    )
    if plan.blockers:
        return plan
    end = deepcopy(s)
    if name == "technical-role":
        rid = ROLES[TECH]
        perms = s.roles[rid].permissions
        if perms & EXCESS:
            add(
                end, plan, Step("role", GUILD, rid, perms, perms & ~EXCESS, "تقليص الإدارة الدائمة")
            )
        for u, m in s.members.items():
            if rid in m.roles:
                plan.impact.append(
                    f"{u} | امتيازات قبل {s.base(m, u) & EXCESS} بعد {end.base(m, u) & EXCESS}"
                )
        return plan
    if name == "bin":
        for k, c in s.channels.items():
            if (k == BIN or (c.parent == BIN and k not in scope.targets)) and conflicts(
                s, c, Policy("", {})
            ):
                plan.notes.append(f"يحتاج قرارًا | وصول غير إداري في BIN {k} دون تعديل")
    if name == "community":
        for cid, c in s.channels.items():
            if c.parent == TICKETS and cid not in scope.targets:
                core = s.for_role(c, ROLES[CORE])
                if (
                    s.for_role(c, ROLES[TECH]) & VIEW
                    or core & (READ | SEND) != READ | SEND
                    or s.for_role(c, GUILD) & VIEW
                ):
                    plan.notes.append("يحتاج قرارًا | راجع عزل التذاكر المفتوحة داخل Ticket Tool.")
                    break
    for u, m in s.members.items():
        if s.base(m, u) & ADMIN or m.bot:
            continue
        if ROLES[TECH] in m.roles and any(
            ROLES[r] in m.roles
            for r in [CORE, HR, *[n for n in ROLES if n.endswith((" Advisor", " Co-Manager"))]]
        ):
            plan.blockers.append(f"تعارض صفة Discord مع منصب محمي | {u}")
    final = {i: desired(s, s.channels[i], p) for i, p in scope.targets.items()}
    for cid, p in scope.targets.items():
        if s.bot and not s.effective(s.channels[cid], s.members[s.bot], s.bot) & VIEW:
            plan.blockers.append(f"البوت لا يرى العنصر {cid}")
        for key in s.channels[cid].rules:
            if key.startswith("u:"):
                a, d = s.channels[cid].rules[key]
                plan.notes.append(f"مراجعة استثناء فردي {key[2:]} في {cid} | سماح {a} منع {d}")
                if key[2:] not in s.members:
                    plan.blockers.append(f"استثناء مجهول {key} | {cid}")
        bad = conflicts(s, final[cid], p)
        if bad:
            plan.blockers.append(f"تعارض فعلي {cid} | {', '.join(bad)}")
    # Keep sync where the parent's final rules satisfy the child exactly.
    inherited = set()
    for cid, p in scope.targets.items():
        c = s.channels[cid]
        if c.parent in final and c.rules == s.channels[c.parent].rules:
            candidate = replace(c, rules=final[c.parent].rules)
            if desired(s, candidate, p).rules == candidate.rules and not conflicts(s, candidate, p):
                inherited.add(cid)
                final[cid] = candidate
    for cid in sorted(final, key=lambda k: (s.channels[k].kind == "category", k)):
        if cid in inherited:
            continue
        c = end.channels[cid]
        after = final[cid].rules

        def priority(key: str, current: Channel = c, goal: dict = after) -> tuple[int, str]:
            if key == GUILD:
                return 0, key
            return (2 if goal.get(key, (0, 0))[0] & ~current.rules.get(key, (0, 0))[0] else 1, key)

        for key in sorted(c.rules.keys() | after.keys(), key=priority):
            if c.rules.get(key) == after.get(key):
                continue
            synced = tuple(end.synced(cid))
            for child in synced:
                if child not in final or final[child].rules.get(key) != after.get(key):
                    plan.blockers.append(f"تأثير مزامنة غير معتمد | {child}")
            add(
                end,
                plan,
                Step(
                    "overwrite",
                    cid,
                    key,
                    c.rules.get(key),
                    after.get(key),
                    scope.targets[cid].reason,
                    synced,
                ),
            )
            # A step may revoke a previous grant or add an approved grant, never a third one.
            for affected in (cid, *synced):
                if affected not in final:
                    continue
                for uid, member in s.members.items():
                    if member.bot:
                        continue
                    before = s.effective(s.channels[affected], member, uid)
                    goal = s.effective(final[affected], member, uid)
                    now = end.effective(end.channels[affected], member, uid)
                    if now & ACCESS & ~(before | goal):
                        plan.blockers.append(f"توسع مؤقت غير معتمد | {affected}")
                        break
    if scope.rename:
        cid = scope.rename
        old = end.channels[cid].name
        if old.startswith("╭-➤ "):
            add(end, plan, Step("rename", cid, "", old, old.removeprefix("╭-➤ "), "إغلاق النشاط"))
    if scope.create:
        add(end, plan, Step("create", HR_TEAM, "", None, ROOM_RULES, "غرفة خاصة منذ الإنشاء"))
    for cid, p in scope.targets.items():
        impact(s, end, cid, plan)
        if name == "community" and EXPECTED[cid].name.endswith("ticket・log"):
            for u, m in s.members.items():
                if (
                    m.bot
                    and ROLES["Ticket Tool"] in m.roles
                    and not end.effective(end.channels[cid], m, u) & SEND
                ):
                    plan.blockers.append("تعذر ضمان استمرار التسجيل.")
        if conflicts(end, end.channels[cid], p):
            plan.blockers.append(f"تعذر تحقيق السياسة | {cid}")
    if s.bot:
        for cid in [*scope.targets, *([ROOM_KEY] if scope.create else [])]:
            if not end.effective(end.channels[cid], end.members[s.bot], s.bot) & VIEW:
                plan.blockers.append(f"يفقد البوت وصول التحقق | {cid}")
    plan.blockers = list(dict.fromkeys(plan.blockers))
    return plan
