"""Leadership decisions. Only channels explicitly selected here are writable."""

from __future__ import annotations

from dataclasses import dataclass, field

from bot.config import DEPARTMENTS
from bot.departments import (
    DEPARTMENT_MAP,
    DEPARTMENT_UPDATE_SCOPES,
    audit_department,
    create_kind,
    create_target_key,
)
from bot.policy.model import (
    ADMIN,
    CATEGORIES,
    CORE,
    EXCESS,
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
    bits,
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
EMBED_ATTACH = bits("embed_links", "attach_files")
PUBLIC_THREAD = bits("create_public_threads")
PRIVATE_THREAD = bits("create_private_threads")
VOICE_MSG = bits("send_voice_messages")
WORK_TEXT: Pair = (READ | SEND | REACT | PUBLIC_THREAD | THREAD, 0)
RESOURCES_TEXT: Pair = (READ | SEND | EMBED_ATTACH | REACT | PUBLIC_THREAD | THREAD, 0)
VOICE_WORK: Pair = (READ | VOICE | SEND | REACT, 0)
CATEGORY_WORK: Pair = (READ | SEND | REACT | PUBLIC_THREAD | THREAD | VOICE, 0)
ANN_THREAD_DENY = PUBLIC_THREAD | PRIVATE_THREAD | THREAD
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
    keep_denies: int = 0

    def expected(self, member: Person) -> Pair:
        required = denied = 0
        for role, (yes, no) in self.grants.items():
            if role == "@everyone" or ROLES[role] in member.roles:
                required |= yes
                denied |= no
        if not required and not self.public:
            return 0, VIEW
        if required & SEND:
            denied &= ~(WRITE & ~self.keep_denies)
        if required & VOICE:
            denied &= ~((STREAM | WRITE) & ~self.keep_denies)
        return required, denied & ~required


@dataclass(frozen=True)
class CreateSpec:
    key: str
    name: str
    kind: str
    parent: str
    policy: Policy
    reason: str


@dataclass
class Scope:
    targets: dict[str, Policy] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    approvals: set[str] = field(default_factory=set)
    rename: str | None = None
    renames: dict[str, tuple[str, str]] = field(default_factory=dict)
    create: bool = False
    creates: list[CreateSpec] = field(default_factory=list)
    check_roles: set[str] = field(default_factory=set)
    department_mode: bool = False


def _announcement_policy(*, lead: str, advisor: str, team: str, allow_reactions: bool) -> Policy:
    lead_allow = READ | SEND | EMBED_ATTACH | (REACT if allow_reactions else 0)
    lead_deny = ANN_THREAD_DENY | (0 if allow_reactions else REACT)
    reader_allow = READ | (REACT if allow_reactions else 0)
    reader_deny = WRITE | (0 if allow_reactions else REACT)
    tech_deny = WRITE | (0 if allow_reactions else REACT)
    return Policy(
        "النشر للمسؤول فقط ومنع المواضيع للجميع",
        {
            lead: (lead_allow, lead_deny),
            advisor: (reader_allow, reader_deny),
            team: (reader_allow, reader_deny),
            TECH: (READ, tech_deny),
        },
        keep_denies=ANN_THREAD_DENY | (0 if allow_reactions else REACT),
    )


def _policy_for_department_key(
    team: str, key: str, *, allow_announcement_reactions: bool
) -> Policy:
    lead = f"{team} Co-Manager"
    advisor = f"{'Logistic' if team == 'Logistics' else team} Advisor"
    clear = ("Logistics",) if team == "Relations" else ()
    if key == "advisor_room":
        return Policy(
            "خصوصية غرفة المستشار والمسؤول", {lead: VOICE_WORK, advisor: VOICE_WORK}, clear=clear
        )
    if key == "advisor":
        return Policy(
            "خصوصية قناة المستشار والمسؤول", {lead: WORK_TEXT, advisor: WORK_TEXT}, clear=clear
        )
    if key == "announcements":
        base = _announcement_policy(
            lead=lead, advisor=advisor, team=team, allow_reactions=allow_announcement_reactions
        )
        return Policy(base.reason, base.grants, clear=clear, keep_denies=base.keep_denies)
    if key == "resources":
        return Policy(
            "موارد القسم والملفات والروابط",
            {lead: RESOURCES_TEXT, advisor: RESOURCES_TEXT, team: RESOURCES_TEXT, TECH: READER},
            clear=clear,
        )
    if key == "room":
        return Policy(
            "غرفة صوتية لأعضاء القسم",
            {lead: VOICE_WORK, advisor: VOICE_WORK, team: VOICE_WORK, TECH: OBSERVER},
            clear=clear,
        )
    if key == "category":
        return Policy(
            "عمل القسم وسجل المحادثة",
            {lead: CATEGORY_WORK, advisor: CATEGORY_WORK, team: CATEGORY_WORK, TECH: OBSERVER},
            clear=clear,
        )
    return Policy(
        "عمل القسم وسجل المحادثة",
        {lead: WORK_TEXT, advisor: WORK_TEXT, team: WORK_TEXT, TECH: READER},
        clear=clear,
    )


def _note_managers_read_only(s: State, scope: Scope, teams: tuple[str, ...]) -> None:
    for team in teams:
        info = DEPARTMENT_MAP["departments"][team]
        mgr_cid = info["managers_channel_read_only_check"]
        ch = s.channels.get(mgr_cid)
        if ch is None or ch.parent != MANAGERS:
            scope.notes.append(
                f"فحص MANAGERS للقراءة فقط ({team}) | غير موجودة أو أب مختلف: {mgr_cid}"
            )
            continue
        issues = []
        core_perm = s.for_role(ch, ROLES[CORE]) if ROLES[CORE] in s.roles else 0
        if core_perm & (READ | SEND) != (READ | SEND):
            issues.append("CORE تفتقد القراءة أو الكتابة")
        for role_label, rid in (
            (f"{team} Co-Manager", info["co_manager_role"]),
            (info["advisor_name"], info["advisor_role"]),
            (team, info["member_role"]),
            (TECH, ROLES[TECH]),
        ):
            if rid in s.roles and s.for_role(ch, rid) & VIEW:
                issues.append(f"{role_label} ترى القناة")
        status = "مطابق" if not issues else " / ".join(issues)
        scope.notes.append(f"فحص MANAGERS للقراءة فقط ({team}, {mgr_cid}) | {status} | دون تعديل")


def department_rules(scope: Scope, teams: tuple[str, ...]) -> None:
    for team in teams:
        cat = CATEGORIES[f"{team.upper()} TEAM"]
        for cid in [cat, *children(cat)]:
            c = EXPECTED[cid]
            if c.kind == "category":
                key = "category"
            elif c.name.endswith("・advisor・room"):
                key = "advisor_room"
            elif c.name.endswith("・advisor"):
                key = "advisor"
            elif c.name.endswith("・announcements"):
                key = "announcements"
            elif c.name.endswith("・resources"):
                key = "resources"
            elif c.kind == "voice":
                key = "room"
            else:
                key = "chat"
            scope.targets[cid] = _policy_for_department_key(
                team, key, allow_announcement_reactions=True
            )


def department_update_rules(
    s: State,
    scope: Scope,
    teams: tuple[str, ...],
    *,
    allow_announcement_reactions: bool = True,
) -> None:
    scope.department_mode = True
    scope.notes.append(
        f"إعداد تفاعلات الإعلانات | allow_announcement_reactions="
        f"{str(allow_announcement_reactions).lower()}"
        + (
            ""
            if allow_announcement_reactions
            else " | ملاحظة: قد يتيح ديسكورد استخدام تفاعل موجود مسبقًا."
        )
    )
    if ROLES[TECH] in s.roles and s.roles[ROLES[TECH]].permissions & EXCESS:
        scope.notes.append(
            "تحذير صلاحيات Discord الدائمة | لا تزال تحتوي امتيازات إدارية؛ "
            "لم تُعدّل الرتبة ولم تتوقف إصلاحات الأعضاء المستقلة."
        )
    excluded_bots = sum(m.bot for m in s.members.values())
    excluded_admins = sum(
        not m.bot and (u == s.owner or bool(s.base(m, u) & ADMIN)) for u, m in s.members.items()
    )
    scope.notes.append(
        f"الاستبعادات | استُبعد {excluded_bots} بوتات من الإحصائيات "
        f"وفُصل {excluded_admins} من المالك/Administrator عن تقييم الأعضاء العاديين."
    )
    _note_managers_read_only(s, scope, teams)
    for team in teams:
        info = DEPARTMENT_MAP["departments"][team]
        scope.check_roles.update({team, info["advisor_name"], f"{team} Co-Manager", TECH})
        inspection = audit_department(s, team)
        scope.blockers.extend(inspection.conflicts)
        if inspection.category_id not in s.channels:
            continue
        scope.targets[inspection.category_id] = _policy_for_department_key(
            team, "category", allow_announcement_reactions=allow_announcement_reactions
        )
        for match in inspection.matches:
            if match.conflict:
                continue
            policy = _policy_for_department_key(
                team, match.key, allow_announcement_reactions=allow_announcement_reactions
            )
            if match.channel_id is None:
                scope.creates.append(
                    CreateSpec(
                        key=create_target_key(team, match.key),
                        name=match.expected,
                        kind=create_kind(match.key),
                        parent=inspection.category_id,
                        policy=policy,
                        reason=f"إنشاء {match.expected} بصلاحيات مغلقة منذ البداية",
                    )
                )
            else:
                scope.targets[match.channel_id] = policy
                if match.current != match.expected:
                    scope.renames[match.channel_id] = (
                        match.expected,
                        "تصحيح اسم القناة مع الحفاظ على المعرّف والنوع والرسائل",
                    )
        for extra_id in inspection.extra_work_ids:
            scope.targets[extra_id] = _policy_for_department_key(
                team, "chat", allow_announcement_reactions=allow_announcement_reactions
            )
            scope.notes.append(
                f"حفظ قناة إضافية معتمدة ({team}) | {s.channels[extra_id].name} ({extra_id}) "
                "دون إعادة تسمية أو حذف."
            )
        for unknown_id in inspection.unknown_channel_ids:
            ch = s.channels[unknown_id]
            scope.notes.append(
                f"قناة إضافية غير معروفة محفوظة معزولة ({team}) | "
                f"{ch.name} ({unknown_id}, {ch.kind}) | يلزم قرار قبل توسيع الرؤية."
            )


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


def rules(s: State, name: str, *, allow_announcement_reactions: bool = True) -> Scope:
    if name in DEPARTMENT_UPDATE_SCOPES:
        scope = Scope()
        department_update_rules(
            s,
            scope,
            DEPARTMENT_UPDATE_SCOPES[name],
            allow_announcement_reactions=allow_announcement_reactions,
        )
        return scope
    if name not in SCOPES:
        raise Refused("نطاق غير معروف.")
    scope = Scope()
    if name in ("pilot", "remaining", "departments"):
        department_rules(
            scope, {"pilot": PILOT, "remaining": TEAMS[2:], "departments": TEAMS}[name]
        )
        _note_managers_read_only(
            s, scope, {"pilot": PILOT, "remaining": TEAMS[2:], "departments": TEAMS}[name]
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
