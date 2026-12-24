"""Leadership decisions. Only channels explicitly selected here are writable."""

from __future__ import annotations

from dataclasses import dataclass, field

from bot.config import DEPARTMENTS
from bot.policy.model import (
    CATEGORIES,
    CORE,
    EXPECTED,
    GUILD,
    HR,
    MAP,
    NEW,
    REACT,
    READ,
    ROLES,
    ROOM,
    SEND,
    STREAM,
    TECH,
    THREAD,
    VIEW,
    VOICE,
    WRITE,
    Pair,
    Person,
    Refused,
    State,
    children,
)

PILOT = ("Relations", "Logistics")
TEAMS = tuple(DEPARTMENTS)
SCOPES = (
    "pilot",
    "departments",
    "remaining",
    "governance",
    "technical-role",
    "community",
    "polygon",
    "5arja",
    "drawing",
    "archive-polygon",
    "archive-5arja",
    "archive-drawing",
    "bin",
)
DISCUSSION: Pair = (READ | SEND | THREAD, 0)
READER: Pair = (READ, WRITE)
SPEAKER: Pair = (READ | VOICE, 0)
OBSERVER: Pair = (READ, WRITE | VOICE | STREAM)
MANAGERS = CATEGORIES["MANAGERS"]
HR_TEAM = CATEGORIES["HR TEAM"]
POLYGON = CATEGORIES["THEE POLYGON"]
TICKETS = CATEGORIES["TICKETS"]
BIN = CATEGORIES["🗑 BIN"]
ROOM_KEY = "new-room"
ROOM_RULES = {GUILD: (0, VIEW), ROLES[HR]: SPEAKER, ROLES[TECH]: SPEAKER}


@dataclass
class Policy:
    reason: str
    grants: dict[str, Pair]
    public: bool = False
    archive: bool = False
    clear: tuple[str, ...] = ()

    def expected(self, member: Person) -> Pair:
        required = denied = 0
        for role, (yes, no) in self.grants.items():
            if role == "@everyone" or ROLES[role] in member.roles:
                required |= yes
                denied |= no
        if not required and not self.public:
            return 0, VIEW
        if required & SEND:
            denied &= ~WRITE
        if required & VOICE:
            denied &= ~(STREAM | WRITE)
        return required, denied & ~required


@dataclass
class Scope:
    targets: dict[str, Policy] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    approvals: set[str] = field(default_factory=set)
    rename: str | None = None
    create: bool = False
    check_roles: set[str] = field(default_factory=set)


def department_rules(scope: Scope, teams: tuple[str, ...]) -> None:
    for team in teams:
        cat = CATEGORIES[f"{team.upper()} TEAM"]
        lead = f"{team} Co-Manager"
        advisor = f"{'Logistic' if team == 'Logistics' else team} Advisor"
        for cid in [cat, *children(cat)]:
            c = EXPECTED[cid]
            reason = "عمل القسم وسجل المحادثة"
            if c.name.endswith("・advisor"):
                grants = {lead: DISCUSSION, advisor: DISCUSSION}
                reason = "خصوصية المستشار والمسؤول"
            elif c.name.endswith("・announcements"):
                grants = {lead: (READ | SEND, 0), advisor: READER, team: READER, TECH: READER}
                reason = "النشر للمسؤول فقط"
            else:
                work = SPEAKER if c.kind == "voice" else DISCUSSION
                if c.kind == "category":
                    work = (DISCUSSION[0] | VOICE, 0)
                grants = {
                    lead: work,
                    advisor: work,
                    team: work,
                    TECH: OBSERVER if c.kind != "text" else READER,
                }
            clear = ("Logistics",) if team == "Relations" else ()
            scope.targets[cid] = Policy(reason, grants, clear=clear)
        for cid in children(MANAGERS):
            if EXPECTED[cid].name.endswith("・" + team.lower()):
                scope.targets[cid] = Policy("تنسيق عبر المجلس فقط", {CORE: DISCUSSION})


def governance(s: State, scope: Scope) -> None:
    for cid in children(CATEGORIES["ADMIN PANEL"]):
        c = EXPECTED[cid]
        if c.name.endswith("・announcements"):
            scope.targets[cid] = Policy("إعلانات الإدارة للقراءة", {CORE: READER})
        if c.name.endswith("・chat"):
            scope.targets[cid] = Policy("شؤون المجلس", {CORE: DISCUSSION})
    scope.notes.append("يحتاج قرارًا | bot-commands دون تغيير. ناشرو admin-hr قيد المراجعة.")
    for cid in children(MANAGERS):
        if any(EXPECTED[cid].name.endswith("・" + team.lower()) for team in TEAMS):
            scope.targets[cid] = Policy("تنسيق المجلس", {CORE: DISCUSSION})
    for cid in [HR_TEAM, *children(HR_TEAM)]:
        c = EXPECTED[cid]
        if "discord" in c.name:
            scope.targets[cid] = Policy("صيانة خاصة", {HR: DISCUSSION, TECH: DISCUSSION})
        else:
            rights = SPEAKER if c.kind == "voice" else DISCUSSION
            grants = {HR: rights, CORE: rights}
            if c.name.endswith("admin・hr"):
                for name in grants:
                    rid = ROLES[name]
                    if cid in s.channels and rid in s.roles:
                        access = s.for_role(s.channels[cid], rid)
                        # A new reader restriction must not remove existing CORE
                        # thread rights from a member who also holds IR-HR.
                        grants[name] = (READ | (access & WRITE), 0) if access & VIEW else READER
            scope.targets[cid] = Policy("المجلس والموارد البشرية", grants)
    matches = [
        cid
        for cid, c in s.channels.items()
        if c.name == ROOM
        or (
            c.kind in ("voice", "stage_voice")
            and ("discord" in c.name.casefold() or (c.parent == HR_TEAM and cid not in EXPECTED))
        )
    ]
    if not matches:
        scope.create = True
    elif (
        len(matches) == 1
        and (room := s.channels[matches[0]]).name == ROOM
        and (room.kind, room.parent) == ("voice", HR_TEAM)
    ):
        cid = matches[0]
        scope.notes.append(f"غرفة موجودة | {cid}")
        scope.targets[cid] = Policy("غرفة الصيانة الخاصة", {HR: SPEAKER, TECH: SPEAKER})
    else:
        scope.blockers.append("غرفة صيانة محتملة أو مكررة. راجع الهوية والموقع.")


def community(s: State, scope: Scope) -> None:
    for group in ("GENERAL", "EXTRAS", "STUDY"):
        cat = CATEGORIES[group]
        for cid in [cat, *children(cat)]:
            c = EXPECTED[cid]
            rights = SPEAKER if c.kind == "voice" else DISCUSSION
            # Preserve other live read-only text channels even if the map predates the change.
            current = s.channels.get(cid)
            member = ROLES["MEMBER"]
            if c.kind == "text" and current and member in s.roles:
                effective = s.for_role(current, member)
                if effective & VIEW and not effective & SEND:
                    rights = READER
            if c.name.endswith("knowledge"):
                rights = READER
            if c.name.endswith(("polls", "ask・your・question")) and current and member in s.roles:
                # Mirror only current posting rights, including replies independently.
                access = s.for_role(current, member)
                rights = (READ | (access & WRITE), WRITE & ~access)
                scope.notes.append(
                    f"{c.name} | تثبيت سياسة MEMBER ومطابقة ALUMNI في الكتابة "
                    f"والردود فقط | نشر {bool(access & SEND)}، رد {bool(access & THREAD)}"
                )
            if c.kind == "category":
                rights = (READ | SEND | THREAD | VOICE, 0)
            grants = {"MEMBER": rights, "ALUMNI": rights}
            if group == "STUDY":
                grants[CORE] = rights
            scope.targets[cid] = Policy("وصول مجتمعي متساوٍ دون نسخ الإدارة", grants)
    login = MAP["uncategorized"]["🔐・log・in"]["id"]
    scope.targets[login] = Policy(
        "لا سجل تسجيلات للقادمين",
        {NEW: (VIEW | SEND, READ & ~VIEW | (WRITE & ~SEND)), HR: (READ | SEND, 0)},
    )
    scope.check_roles.add("Ticket Tool")
    for cid in children(TICKETS):
        if EXPECTED[cid].name.endswith("log"):
            scope.targets[cid] = Policy("سجل المجلس للقراءة", {CORE: (READ, WRITE | REACT)})
            bots = [
                s.effective(s.channels[cid], m, u)
                for u, m in s.members.items()
                if m.bot and ROLES["Ticket Tool"] in m.roles and cid in s.channels
            ]
            if not bots or not all(p & SEND for p in bots):
                scope.blockers.append("تعذر إثبات قدرة Ticket Tool على التسجيل.")
        else:
            scope.targets[cid] = Policy("لوحة التذاكر القائمة", {"@everyone": READER}, public=True)
    scope.notes.extend(
        [
            "يتطلب إعدادًا خارجيًا | تحقق يدويًا من Ticket Tool: اقتراح، استفسار، انشغال.",
            "اختبر NEW والرد لصاحب التذكرة دون الإغلاق. تحقق من رد وإغلاق CORE بعد الإحالة.",
            "لا Claim ولا تأكيد حذف. منع إضافة تفاعل لا يمنع استعمال تفاعل موجود.",
            "لم تتغير التذاكر المفتوحة. لا تثبت الرؤية صلاحية الزر. راجع أتمتة NEW قبل تفعيلها.",
        ]
    )


def activity(s: State, scope: Scope, name: str) -> None:
    archive = name.startswith("archive-")
    key = name.removeprefix("archive-")
    binding = MAP["activities"][key]
    parent = binding["category"]
    ids = binding["work"]
    scope.approvals.add(CORE)
    if parent not in CATEGORIES.values() or not ids or not set(ids) <= set(children(parent)):
        scope.blockers.append("تحقق من معرّفات النشاط.")
        return
    scope.check_roles.add(CORE)
    for cid in [parent, *ids]:
        c = s.channels.get(cid)
        expected = EXPECTED[cid]
        if (
            not c
            or c.kind != expected.kind
            or c.parent != expected.parent
            or (
                c.name != expected.name
                and not (
                    archive
                    and cid == parent
                    and key != "drawing"
                    and c.name == expected.name.removeprefix("╭-➤ ")
                )
            )
        ):
            scope.blockers.append(f"تعارض مع خريطة النشاط | {cid}")
            return
    if not binding["manager"] or not binding["participant"] or not binding["coordination"]:
        for cid in ids:
            if cid in s.channels and ROLES[CORE] in s.roles:
                p = s.for_role(s.channels[cid], ROLES[CORE])
                scope.notes.append(
                    f"{cid} CORE رؤية {bool(p & VIEW)} سجل {bool(p & READ == READ)} "
                    f"كتابة {bool(p & SEND)} كلام {bool(p & VOICE == VOICE)}"
                )
        scope.blockers.append(
            "يلزم تأكيد الحالة وتعيين المسؤول والمشاركين وربط رتبهم "
            "وقناة تنسيق مستقلة. لا استنتاج من ⛰️ أو الاستثناء الفردي."
        )
        scope.notes.append("يحتاج قرارًا | لا تعديل لتصنيف EVENTS المشترك أو إنشاء تلقائي.")
        return
    manager, participant = binding["manager"], binding["participant"]
    coordination = binding["coordination"]
    if (
        manager == participant
        or manager not in ROLES
        or participant not in ROLES
        or not set(coordination) <= set(children(MANAGERS))
        or any(
            EXPECTED[cid].name.endswith(tuple("・" + team.lower() for team in TEAMS))
            for cid in coordination
        )
        or {manager, participant}
        & {
            CORE,
            TECH,
            HR,
            NEW,
            "MEMBER",
            "ALUMNI",
            "President",
            "V-President",
            "ADMIN",
            "@everyone",
            "Ticket Tool",
            *TEAMS,
            *(n for n in ROLES if n.endswith((" Advisor", " Co-Manager"))),
        }
        or any(
            other != key
            and (
                set(item["coordination"]) & set(coordination)
                or {manager, participant} & {item["manager"], item["participant"]}
            )
            for other, item in MAP["activities"].items()
        )
    ):
        scope.blockers.append("تعارض رتب النشاط أو قنوات التنسيق.")
        return
    categories = [] if key == "drawing" else [parent]
    selected = {*categories, *ids, *coordination}
    if categories and any(c.parent == parent and k not in ids for k, c in s.channels.items()):
        scope.blockers.append("قناة نشاط غير محددة. تحقق من الخريطة.")
    for role in (manager, participant):
        rid = ROLES[role]
        if any(rid in c.rules for k, c in s.channels.items() if k not in selected):
            scope.blockers.append(f"{role} مستخدمة خارج النشاط. راجع الأثر.")
    if archive:
        scope.rename = parent if categories else None
        scope.notes.append("اعتماد CORE للأرشفة يقر بحفظ التسليمات والإغلاق. تبقى رتب الإنجاز.")
    for cid in [*categories, *ids, *coordination]:
        c = EXPECTED[cid]
        access = SPEAKER if c.kind == "voice" else DISCUSSION
        if c.kind == "category":
            access = (READ | SEND | THREAD | VOICE, 0)
        if archive:
            scope.targets[cid] = Policy(
                "أرشفة للإدارة فقط", {}, archive=True, clear=(manager, participant)
            )
        elif cid in coordination:
            scope.targets[cid] = Policy("تنسيق النشاط", {CORE: access, manager: access})
        else:
            observer = OBSERVER if c.kind != "text" else READER
            scope.targets[cid] = Policy(
                "مشاركة مخصصة واطلاع فقط",
                {manager: access, participant: access, CORE: observer, TECH: observer},
            )


def rules(s: State, name: str) -> Scope:
    if name not in SCOPES:
        raise Refused("نطاق غير معروف.")
    scope = Scope()
    if name in ("pilot", "remaining", "departments"):
        department_rules(
            scope, {"pilot": PILOT, "remaining": TEAMS[2:], "departments": TEAMS}[name]
        )
    elif name == "governance":
        governance(s, scope)
    elif name == "community":
        community(s, scope)
    elif name == "bin":
        for cid in children(BIN):
            scope.targets[cid] = Policy("عزل المحذوفات", {}, clear=("Media Co-Manager",))
    elif name == "technical-role":
        scope.check_roles.add(TECH)
        scope.notes.append(
            "يحتاج قرارًا | تفويض مؤقت محدود بموافقة IR-HR. "
            "إدارة الرتب العامة لا تفصل توزيع العضوية عن الصيانة."
        )
    else:
        activity(s, scope, name)
    return scope
