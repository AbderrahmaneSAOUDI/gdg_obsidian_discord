"""Service layer for Update Departments previews, execution, cancellation, and rollback."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

from bot.config import Settings
from bot.departments import DEPARTMENT_UPDATE_SCOPES, audit_department
from bot.policy.execution import authorize, cancel, execute, lookup, private_dir, save
from bot.policy.live import Live
from bot.policy.model import GUILD, ROLES, TECH, Refused, State
from bot.policy.plan import Plan, preview
from bot.policy.report import report

SCOPE_LABELS: tuple[tuple[str, str], ...] = (
    ("dept:all", "All departments"),
    ("dept:relations-logistics", "Relations and Logistics"),
    ("dept:relations", "Relations"),
    ("dept:logistics", "Logistics"),
    ("dept:media", "Media"),
    ("dept:design", "Design"),
    ("dept:dev", "Dev"),
)
MAX_PAGE_CHARS = 1850


@dataclass(frozen=True)
class DepartmentPreviewResult:
    scope: str
    plan: Plan
    plan_id: str | None
    allow_announcement_reactions: bool
    summary_text: str
    pages: tuple[str, ...]
    report_text: str
    can_confirm: bool
    up_to_date: bool


@dataclass(frozen=True)
class DepartmentExecutionResult:
    plan_id: str
    message: str
    report_text: str
    remaining_steps: int
    remaining_blockers: int


def authorize_operator(state: State, actor_id: str, president_id: int | None) -> None:
    """Enforce owner or explicitly delegated President, blocking bots and Discord Manager role."""
    authorize(state, actor_id, president_id)
    if ROLES[TECH] in state.members[actor_id].roles:
        raise Refused("التقارير الخاصة وتحديث الأقسام غير متاح لمسؤول ديسكورد.")


def scope_teams(scope: str) -> tuple[str, ...]:
    if scope not in DEPARTMENT_UPDATE_SCOPES:
        raise Refused("نطاق الأقسام غير صالح.")
    return DEPARTMENT_UPDATE_SCOPES[scope]


def paginate_text(text: str, *, limit: int = MAX_PAGE_CHARS) -> tuple[str, ...]:
    lines = text.splitlines() or [""]
    pages: list[str] = []
    current: list[str] = []
    size = 0
    for line in lines:
        chunk = line
        while len(chunk) > limit:
            if current:
                pages.append("\n".join(current))
                current = []
                size = 0
            pages.append(chunk[:limit])
            chunk = chunk[limit:]
        added = len(chunk) + (1 if current else 0)
        if current and size + added > limit:
            pages.append("\n".join(current))
            current = [chunk]
            size = len(chunk)
        else:
            current.append(chunk)
            size += added
    if current:
        pages.append("\n".join(current))
    return tuple(pages)


def build_summary_and_report(
    state: State,
    plan: Plan,
    scope: str,
    *,
    allow_announcement_reactions: bool,
    plan_id: str | None,
    dry_run: bool,
) -> tuple[str, str]:
    teams = scope_teams(scope)
    lines: list[str] = []
    matched = renamed = missing = extras = unknowns = 0
    detail_sections: list[str] = []
    for team in teams:
        inspection = audit_department(state, team)
        t_matched = sum(
            m.channel_id is not None and m.current == m.expected for m in inspection.matches
        )
        t_renamed = sum(
            m.channel_id is not None and m.current != m.expected and not m.conflict
            for m in inspection.matches
        )
        t_missing = sum(m.channel_id is None and not m.conflict for m in inspection.matches)
        matched += t_matched
        renamed += t_renamed
        missing += t_missing
        extras += len(inspection.extra_work_ids)
        unknowns += len(inspection.unknown_channel_ids)
        extra_note = (
            f" | إضافية معتمدة {len(inspection.extra_work_ids)}"
            if inspection.extra_work_ids
            else ""
        )
        unknown_note = (
            f" | غير معروفة {len(inspection.unknown_channel_ids)}"
            if inspection.unknown_channel_ids
            else ""
        )
        conflict_note = f" | تعارضات {len(inspection.conflicts)}" if inspection.conflicts else ""
        lines.append(
            f"**{team}**: مطابق {t_matched} | إعادة تسمية {t_renamed} | إنشاء {t_missing}"
            + extra_note
            + unknown_note
            + conflict_note
        )
        dept_lines = [f"=== {team} ({inspection.category_id}) ==="]
        for match in inspection.matches:
            if match.conflict:
                status = f"CONFLICT: {match.conflict}"
            elif match.channel_id is None:
                status = "missing (create)"
            elif match.current != match.expected:
                status = f"{match.channel_id} ({match.kind}): {match.current} → {match.expected}"
            else:
                status = f"{match.channel_id} ({match.kind}): OK"
            dept_lines.append(f"- {match.key}: {status}")
        for cid in inspection.extra_work_ids:
            ch = state.channels[cid]
            dept_lines.append(f"- extra (keep): {cid} ({ch.kind}) {ch.name}")
        for cid in inspection.unknown_channel_ids:
            ch = state.channels[cid]
            dept_lines.append(f"- unknown (isolated, no change): {cid} ({ch.kind}) {ch.name}")
        detail_sections.append("\n".join(dept_lines))

    overwrites = sum(step.kind == "overwrite" for step in plan.steps)
    renames = sum(step.kind == "rename" for step in plan.steps)
    creates = sum(step.kind == "create" for step in plan.steps)
    if plan.blockers:
        headline = f"توقفت المعاينة بسبب {len(plan.blockers)} مانع. لن يُنشأ أي تعديل."
    elif not plan.steps:
        headline = "الأقسام محدّثة — لا توجد تغييرات مطلوبة."
    elif dry_run:
        headline = (
            f"وضع المعاينة فقط | {len(plan.steps)} خطوة "
            f"(تعديلات صلاحيات {overwrites}، أسماء {renames}، إنشاء {creates})."
        )
    else:
        headline = (
            f"خطة جاهزة للتأكيد (صالحة 15 دقيقة) | `{plan_id}` | "
            f"{len(plan.steps)} خطوة (صلاحيات {overwrites}، أسماء {renames}، إنشاء {creates})."
        )
    summary = "\n".join(
        [
            headline,
            f"الإعداد: `allow_announcement_reactions={str(allow_announcement_reactions).lower()}`",
            f"الإجمالي: مطابق {matched} | إعادة تسمية {renamed} | إنشاء {missing} | "
            f"إضافية محفوظة {extras} | غير معروفة معزولة {unknowns}",
            *lines,
        ]
    )
    full_report = "\n\n".join(
        [
            summary,
            *detail_sections,
            report(state, plan),
        ]
    )
    return summary, full_report


async def build_department_preview(
    live: Live,
    settings: Settings,
    actor_id: str,
    scope: str,
    *,
    allow_announcement_reactions: bool = True,
    root: Path | None = None,
) -> DepartmentPreviewResult:
    """Read live state and build a private preview. Saves a plan only when executable."""
    if not settings.enable_policy:
        raise Refused("سياسة الوصول معطلة؛ تحديث الأقسام غير متاح.")
    scope_teams(scope)
    state = await live.read()
    if state.guild != GUILD:
        raise Refused("الخادم غير معتمد.")
    authorize_operator(state, actor_id, settings.president_id)
    plan = await asyncio.to_thread(
        preview,
        state,
        scope,
        False,
        allow_announcement_reactions=allow_announcement_reactions,
    )
    plan_id: str | None = None
    can_confirm = not settings.dry_run and bool(plan.steps) and not plan.blockers
    if can_confirm:
        store = root if root is not None else private_dir()
        plan_id = await asyncio.to_thread(save, store, state, plan, actor_id)
    summary, report_text = build_summary_and_report(
        state,
        plan,
        scope,
        allow_announcement_reactions=allow_announcement_reactions,
        plan_id=plan_id,
        dry_run=settings.dry_run,
    )
    pages = paginate_text(report_text)
    return DepartmentPreviewResult(
        scope=scope,
        plan=plan,
        plan_id=plan_id,
        allow_announcement_reactions=allow_announcement_reactions,
        summary_text=summary,
        pages=pages,
        report_text=report_text,
        can_confirm=can_confirm,
        up_to_date=not plan.steps and not plan.blockers,
    )


async def confirm_department_plan(
    live: Live,
    settings: Settings,
    actor_id: str,
    plan_id: str,
    *,
    root: Path | None = None,
) -> DepartmentExecutionResult:
    """Execute a saved department plan after full revalidation and re-read verification."""
    if not settings.enable_policy or settings.dry_run:
        raise Refused("وضع المعاينة فقط. تطبيق التغييرات معطل.")
    store = root if root is not None else private_dir()
    message = await execute(store, live, plan_id, actor_id, settings.president_id, rollback=False)
    try:
        fresh = await live.read()
        data = await asyncio.to_thread(lookup, store, plan_id)
        scope = data["plan"]["name"]
        allow_reactions = bool(
            data["plan"].get("options", {}).get("allow_announcement_reactions", True)
        )
        remaining = await asyncio.to_thread(
            preview,
            fresh,
            scope,
            False,
            allow_announcement_reactions=allow_reactions,
        )
        _, report_text = build_summary_and_report(
            fresh,
            remaining,
            scope,
            allow_announcement_reactions=allow_reactions,
            plan_id=plan_id,
            dry_run=False,
        )
        return DepartmentExecutionResult(
            plan_id=plan_id,
            message=message,
            report_text=f"{message}\n\n{report_text}",
            remaining_steps=len(remaining.steps),
            remaining_blockers=len(remaining.blockers),
        )
    except Exception:
        return DepartmentExecutionResult(
            plan_id=plan_id,
            message=message,
            report_text=message,
            remaining_steps=-1,
            remaining_blockers=-1,
        )


async def cancel_department_plan(
    live: Live,
    settings: Settings,
    actor_id: str,
    plan_id: str,
    *,
    root: Path | None = None,
) -> str:
    """Invalidate a saved department plan with zero Discord writes."""
    if not settings.enable_policy:
        raise Refused("سياسة الوصول معطلة؛ تحديث الأقسام غير متاح.")
    store = root if root is not None else private_dir()
    return await cancel(store, live, plan_id, actor_id, settings.president_id)


async def rollback_department_plan(
    live: Live,
    settings: Settings,
    actor_id: str,
    plan_id: str,
    *,
    root: Path | None = None,
) -> DepartmentExecutionResult:
    """Conditionally roll back confirmed department changes, isolating new channels."""
    if not settings.enable_policy or settings.dry_run:
        raise Refused("وضع المعاينة فقط. التراجع معطل.")
    store = root if root is not None else private_dir()
    message = await execute(store, live, plan_id, actor_id, settings.president_id, rollback=True)
    try:
        fresh = await live.read()
        data = await asyncio.to_thread(lookup, store, plan_id)
        scope = data["plan"]["name"]
        allow_reactions = bool(
            data["plan"].get("options", {}).get("allow_announcement_reactions", True)
        )
        remaining = await asyncio.to_thread(
            preview,
            fresh,
            scope,
            False,
            allow_announcement_reactions=allow_reactions,
        )
        return DepartmentExecutionResult(
            plan_id=plan_id,
            message=message,
            report_text=f"{message}\n\n{report(fresh, remaining)}",
            remaining_steps=len(remaining.steps),
            remaining_blockers=len(remaining.blockers),
        )
    except Exception:
        return DepartmentExecutionResult(
            plan_id=plan_id,
            message=message,
            report_text=message,
            remaining_steps=-1,
            remaining_blockers=-1,
        )
