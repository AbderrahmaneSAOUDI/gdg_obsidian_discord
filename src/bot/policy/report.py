from __future__ import annotations

from bot.policy.model import ADMIN, EXCESS, EXPECTED, GUILD, ROLES, ROOM, TECH, VIEW, State, flags
from bot.policy.plan import Plan, Step


def describe(s: State, t: Step) -> str:
    label = s.channels[t.cid].name if t.cid in s.channels else "السيرفر"
    target = s.roles[t.target].name if t.target in s.roles else "استثناء"
    header = f"{label} ({t.cid}) | {t.reason}"
    if t.kind == "create":
        if t.target:
            spec = t.after
            return (
                f"{header} | {spec['name']} ({spec['kind']}, أب {spec['parent']}) "
                f"| مفتاح {t.target} | صلاحيات مغلقة منذ الإنشاء {spec['rules']}"
            )
        return f"{header} | {ROOM} | منع الجميع والسماح لـ IR-HR وDiscord فقط {t.after}"
    if t.kind == "rename":
        return f"{header} | {t.before} → {t.after}"
    if t.kind == "role":
        removed = flags(t.before & ~t.after)
        return f"{header} | {target} {t.target} | إزالة {removed} | {t.before} → {t.after}"
    a, d = t.before or (0, 0)
    x, y = t.after or (0, 0)
    changes = []
    for old, first in (("سماح", a), ("منع", d), ("حياد", ~(a | d))):
        for new, last in (("سماح", x), ("منع", y), ("حياد", ~(x | y))):
            if old != new and first & last:
                changes.append(f"{old} → {new} {flags(first & last)}")
    return (
        f"{header} | {target} {t.target} | "
        + " / ".join(changes)
        + f" | {t.before} → {t.after}"
        + (" | أبناء " + ", ".join(t.synced) if t.synced else "")
    )


def report(s: State, p: Plan) -> str:
    status = "تعذر التحقق" if p.blockers else "يحتاج تعديلًا" if p.steps else "مطابق"
    if (
        p.name in ("5arja", "drawing", "archive-5arja", "archive-drawing")
        and p.blockers
        and any("تأكيد الحالة" in reason for reason in p.blockers)
    ):
        status = "يحتاج قرارًا"
    lines = [
        f"{p.name} | {status} | {len(p.steps)} خطوة",
        f"{GUILD} | {s.bot or 'محاكاة دون بوت'} | {p.base}",
        "المالك وAdministrator يتجاوزون القيود. تظل القواعد والبتات غير المذكورة دون تغيير.",
        "لا تُفحص نصوص التذاكر أو الرسائل. السجل تقدير لإمكانية القراءة.",
        "موافقات إضافية | " + (", ".join(p.approvals) or "لا توجد"),
    ]
    if s.bot:
        lines.append(f"صلاحيات البوت {s.base(s.members[s.bot], s.bot)}")
    if s.roles[GUILD].permissions & EXCESS:
        lines.append("يحتاج قرارًا | صلاحيات عامة مرتفعة")
    if ROLES[TECH] in s.roles and s.roles[ROLES[TECH]].permissions & EXCESS:
        lines.append("يحتاج قرارًا | مخاطر صلاحيات Discord الدائمة ضمن technical-role")
    lines.append(
        "تجاوز إداري | " + ", ".join(i for i, r in s.roles.items() if r.permissions & ADMIN)
    )
    if p.blockers:
        lines.append("النطاق موقوف. أي فروق معروضة أدناه للمراجعة فقط.")
    lines.extend(f"موقوف | {b}" for b in p.blockers)
    lines.extend(p.notes)
    lines.extend(f"{i}. {describe(s, t)}" for i, t in enumerate(p.steps, 1))
    return "\n".join([*lines, *p.impact])


def map_audit(s: State) -> str:
    """Check even mapped items outside the writable scopes, without guessing event status."""
    lines = ["مطابقة الخريطة | لا تعديل للأسماء أو المواقع أو الرتب المُدارة"]
    for name, rid in ROLES.items():
        role = s.roles.get(rid)
        if not role or role.name != name or role.managed != (name == "Ticket Tool"):
            lines.append(f"تعذر التحقق | رتبة {name} {rid}")
    for cid, expected in EXPECTED.items():
        c = s.channels.get(cid)
        if not c or (c.name, c.kind, c.parent) != (expected.name, expected.kind, expected.parent):
            lines.append(f"تعذر التحقق | {expected.name} {cid}")
    if len(lines) == 1:
        lines.append(f"مطابق | {len(ROLES)} رتبة و{len(EXPECTED)} عنصرًا في الخريطة")
    for cid, c in s.channels.items():
        if c.kind.startswith("Unknown"):
            lines.append(f"تعذر التحقق | نوع غير مدعوم {c.kind} {cid} دون تعديل")
        if c.kind == "category" and cid not in EXPECTED:
            ids = [cid, *[k for k, v in s.channels.items() if v.parent == cid]]
            count = sum(
                any(s.effective(s.channels[k], m, u) & VIEW for k in ids)
                for u, m in s.members.items()
                if not m.bot and not s.base(m, u) & ADMIN
            )
            lines.append(f"يحتاج قرارًا | تصنيف غير مصنف {cid} | وصول غير إداري {count}")
    return "\n".join(lines)
