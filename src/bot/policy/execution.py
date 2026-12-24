"""Private immutable previews, write-ahead recovery and conditional reverse replay."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

from filelock import AsyncFileLock, Timeout

from bot.policy.live import Live, RateLimitStop, write_once
from bot.policy.model import CORE, GUILD, HR, ROLES, TECH, VIEW, Refused, State, digest
from bot.policy.plan import Plan, Step, preflight, preview, transition
from bot.policy.rules import ROOM_RULES

LOGGER = logging.getLogger(__name__)
TTL = 900
type Record = dict[str, Any]


def private_dir() -> Path:
    return Path.home() / ".local" / "state" / "gdg-ghardaia" / GUILD


def secure(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or path.stat().st_mode & 0o077 or path.stat().st_uid != os.getuid():
        raise Refused("مجلد الاسترجاع غير خاص.")


def persist(path: Path, data: Record) -> None:
    secure(path.parent)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        json.dump(data, f, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def load(path: Path) -> Record:
    if not path.is_file() or path.is_symlink():
        raise Refused("معرّف الخطة غير صالح.")
    return json.loads(path.read_text())


@asynccontextmanager
async def exclusive(root: Path, *, wait: bool = False) -> AsyncIterator[None]:
    await asyncio.to_thread(secure, root)
    lock = AsyncFileLock(root / "execution.lock", thread_local=False)
    try:
        await lock.acquire(timeout=-1 if wait else 0)
    except Timeout as exc:
        raise Refused("هناك عملية جارية.") from exc
    try:
        yield
    finally:
        await lock.release()


def authorize(s: State, uid: str, president: int | None) -> None:
    if (
        uid not in s.members
        or s.members[uid].bot
        or (uid != s.owner and not (uid == str(president) and s.has_role(uid, "President")))
    ):
        raise Refused("التنفيذ للمالك أو الرئيس المفوّض فقط.")


def approver(s: State, uid: str, role: str) -> bool:
    return (
        uid in s.members
        and not s.members[uid].bot
        and not s.has_role(uid, TECH)
        and role in (CORE, HR)
        and s.has_role(uid, role)
    )


def save(root: Path, s: State, p: Plan, actor: str) -> str:
    if (
        not s.bot
        or p.blockers
        or not p.steps
        or s.guild != GUILD
        or p.base != s.fingerprint()
        or actor not in s.members
        or s.members[actor].bot
        or (s.has_role(actor, TECH) and HR not in p.approvals)
    ):
        raise Refused("الخطة غير قابلة للتطبيق.")
    data = {"plan": asdict(p), "guild": GUILD, "requested": actor, "expires": time.time() + TTL}
    pid = digest(data)[:32]
    persist(root / f"{pid}.json", data)
    return pid


def lookup(root: Path, pid: str) -> Record:
    if not re.fullmatch("[0-9a-f]{32}", pid):
        raise Refused("معرّف غير صالح.")
    data = load(root / f"{pid}.json")
    if digest(data)[:32] != pid or data["guild"] != GUILD:
        raise Refused("تغيّر محتوى الخطة.")
    return data


def recover_plan(data: Record) -> Plan:
    info = data["plan"]
    steps = [Step(**{**t, "synced": tuple(t["synced"])}) for t in info["steps"]]
    return Plan(**{**info, "steps": steps})


async def approve(root: Path, live: Live, pid: str, actor: str, role: str) -> None:
    async with exclusive(root):
        data = await asyncio.to_thread(lookup, root, pid)
        progress = root / f"{pid}.progress.json"
        if await asyncio.to_thread(progress.exists):
            record = await asyncio.to_thread(load, progress)
            if record.get("cancelled"):
                raise Refused("أُلغيت هذه الخطة من قبل. أعد المعاينة.")
            raise Refused("استُخدمت هذه الخطة من قبل.")
        s = await live.read()
        if (
            role not in data["plan"]["approvals"]
            or not approver(s, actor, role)
            or data["expires"] < time.time()
            or s.fingerprint() != data["plan"]["base"]
        ):
            raise Refused("الموافقة غير صالحة أو المعاينة قديمة.")
        await asyncio.to_thread(
            persist,
            root / f"{pid}.{role}.json",
            {"id": pid, "role": role, "actor": actor, "at": time.time()},
        )


async def cancel(root: Path, live: Live, pid: str, actor: str, president: int | None) -> str:
    """Invalidate a saved plan without sending any Discord writes."""
    async with exclusive(root):
        data = await asyncio.to_thread(lookup, root, pid)
        s = await live.read()
        authorize(s, actor, president)
        if ROLES[TECH] in s.members[actor].roles:
            raise Refused("التقارير الخاصة غير متاحة لمسؤول ديسكورد.")
        if actor != data["requested"]:
            raise Refused("هذه الخطة مرتبطة بصاحب المعاينة فقط.")
        progress = root / f"{pid}.progress.json"
        if await asyncio.to_thread(progress.exists):
            record = await asyncio.to_thread(load, progress)
            if record.get("cancelled"):
                raise Refused("أُلغيت هذه الخطة من قبل.")
            raise Refused("لا يمكن إلغاء خطة استُخدمت أو نُفذت من قبل.")
        await asyncio.to_thread(
            persist,
            progress,
            {
                "id": pid,
                "expected": None,
                "invalid": True,
                "cancelled": True,
                "cancelled_by": actor,
                "at": time.time(),
            },
        )
        return f"أُلغيت الخطة {pid} دون إجراء أي تعديل."


async def check_approvals(root: Path, pid: str, s: State, p: Plan) -> None:
    for role in p.approvals:
        path = root / f"{pid}.{role}.json"
        if not await asyncio.to_thread(path.is_file):
            raise Refused(f"تلزم موافقة {role}.")
        record = await asyncio.to_thread(load, path)
        if record["id"] != pid or record["role"] != role or not approver(s, record["actor"], role):
            raise Refused("انتهى التفويض.")


def _resolve_created(journal: Record, key: str) -> str:
    created = journal.get("created", {})
    if key in created:
        return created[key]
    return key


def _step_with_options(p: Plan) -> bool:
    return bool(p.options.get("allow_announcement_reactions", True))


def undo_steps(journal: Record, p: Plan) -> list[Step]:
    result = []
    created = journal.get("created", {})
    for t in reversed(p.steps[: journal["done"]]):
        if t.kind == "create":
            if t.target:
                real_id = created.get(t.target)
                if not real_id:
                    raise Refused(f"معرّف القناة المنشأة غير مسجل | {t.target}")
                rules = t.after["rules"]
                everyone_rule = tuple(rules.get(GUILD, (0, 0)))
                if everyone_rule != (0, VIEW):
                    result.append(
                        Step(
                            "overwrite",
                            real_id,
                            GUILD,
                            everyone_rule,
                            (0, VIEW),
                            "عزل القناة المستحدثة للمراجعة دون حذف",
                        )
                    )
                for rid in sorted(rules):
                    if rid == GUILD:
                        continue
                    result.append(
                        Step(
                            "overwrite",
                            real_id,
                            rid,
                            tuple(rules[rid]),
                            None,
                            "عزل القناة المستحدثة للمراجعة دون حذف",
                        )
                    )
            else:
                for rid in (ROLES[TECH], ROLES[HR]):
                    result.append(
                        Step(
                            "overwrite",
                            journal["room"],
                            rid,
                            ROOM_RULES[rid],
                            None,
                            "عزل الغرفة للمراجعة دون حذف",
                        )
                    )
        else:
            rev = t.reverse()
            resolved_cid = _resolve_created(journal, rev.cid)
            if resolved_cid != rev.cid:
                rev = Step(
                    rev.kind,
                    resolved_cid,
                    rev.target,
                    rev.before,
                    rev.after,
                    rev.reason,
                    rev.synced,
                )
            result.append(rev)
    return result[journal["undone"] :]


async def execute(
    root: Path, live: Live, pid: str, actor: str, president: int | None, *, rollback: bool = False
) -> str:
    async with exclusive(root):
        data = await asyncio.to_thread(lookup, root, pid)
        p = recover_plan(data)
        path = root / f"{pid}.progress.json"
        s = await live.read()
        authorize(s, actor, president)
        if not s.bot or s.guild != GUILD:
            raise Refused("تعذر التحقق من حساب التنفيذ.")
        allow_reactions = _step_with_options(p)
        if rollback:
            journal = await asyncio.to_thread(load, path)
            if (
                journal.get("cancelled")
                or journal.get("pending")
                or journal["expected"] != s.fingerprint()
                or journal["id"] != pid
            ):
                raise Refused("تعديل لاحق أو نتيجة معلقة. راجع النسخة الخاصة.")
            steps = undo_steps(journal, p)
            if not steps:
                raise Refused("لا توجد خطوات مؤكدة للتراجع.")
        else:
            if p.name.startswith("dept:") and actor != data["requested"]:
                raise Refused("هذه الخطة مرتبطة بصاحب المعاينة فقط.")
            if await asyncio.to_thread(path.exists):
                existing = await asyncio.to_thread(load, path)
                if existing.get("cancelled"):
                    raise Refused("أُلغيت هذه الخطة من قبل. أعد المعاينة.")
                raise Refused("استُخدمت هذه الخطة من قبل.")
            if time.time() > data["expires"] or s.fingerprint() != p.base:
                await asyncio.to_thread(
                    persist, path, {"id": pid, "expected": None, "invalid": True}
                )
                raise Refused("انتهت الخطة أو تغيرت الحالة. أعد المعاينة.")
            current = await asyncio.to_thread(
                preview,
                s,
                p.name,
                HR in p.approvals,
                allow_announcement_reactions=allow_reactions,
            )
            if (
                current.blockers
                or current.changes() != p.changes()
                or current.approvals != p.approvals
            ):
                raise Refused("تغيّرت السياسة أو الصلاحيات. أعد المعاينة.")
            await check_approvals(root, pid, s, p)
            backup = root / f"{pid}.backup.json"
            await asyncio.to_thread(persist, backup, asdict(s))
            if digest(await asyncio.to_thread(load, backup)) != p.base:
                raise Refused("النسخة الاحتياطية غير صالحة.")
            journal = {
                "id": pid,
                "done": 0,
                "undone": 0,
                "expected": p.base,
                "events": [],
                "created": {},
            }
            steps = p.steps
        key = "undone" if rollback else "done"
        for t in steps:
            if not rollback and t.kind != "create":
                resolved_cid = _resolve_created(journal, t.cid)
                if resolved_cid != t.cid:
                    t = Step(t.kind, resolved_cid, t.target, t.before, t.after, t.reason, t.synced)
            index = journal[key] + 1
            reason = f"GDG {pid} {key} {index} by {actor} - {t.reason}"
            try:
                preflight(s, t)
                if tuple(s.synced(t.cid)) != t.synced and t.kind == "overwrite":
                    raise Refused("تعارض مزامنة.")
                journal["pending"] = reason
                if t.kind == "create":
                    journal["pending_create"] = t.target or "room"
                await asyncio.to_thread(persist, path, journal)
                room = await write_once(live, t, reason)
                if t.kind == "create":
                    if not room or not room.isascii() or not room.isdecimal():
                        raise Refused("معرّف القناة الجديدة غير متاح أو غير صالح.")
                    if t.target:
                        journal.setdefault("created", {})[t.target] = room
                    else:
                        journal["room"] = room
                    await asyncio.to_thread(persist, path, journal)
                transition(s, t, room or "")
                fresh = await live.read()
                if fresh.fingerprint() != s.fingerprint():
                    raise Refused("تغيّرت الحالة بعد الكتابة.")
                journal[key] = index
                journal["events"].append({"reason": reason, "at": time.time()})
                journal["pending"] = None
                journal["pending_create"] = None
                journal["expected"] = s.fingerprint()
                await asyncio.to_thread(persist, path, journal)
                LOGGER.info("Confirmed %s", reason)
                s = fresh
            except Exception as exc:
                LOGGER.exception("Stopped %s", reason)
                if isinstance(exc, RateLimitStop):
                    journal["pending"] = None
                    journal["pending_create"] = None
                    await asyncio.to_thread(persist, path, journal)
                status = "تعذر التحقق من النتيجة"
                try:
                    actual = await live.read()
                    remaining = await asyncio.to_thread(
                        preview,
                        actual,
                        p.name,
                        allow_announcement_reactions=allow_reactions,
                    )
                    status = (
                        f"فروق {len(remaining.steps)} وموانع {len(remaining.blockers)}"
                        if not journal.get("pending")
                        and actual.fingerprint() == journal["expected"]
                        else "اختلاف أو نتيجة مجهولة. يلزم تدخل يدوي"
                    )
                except Exception:
                    LOGGER.exception("Recheck failed for %s", pid)
                pending_note = (
                    f" إنشاء معلق: {journal['pending_create']}."
                    if journal.get("pending_create")
                    else ""
                )
                return (
                    f"توقفت {pid} عند {index} ({t.cid}). تم {journal['done']} "
                    f"وتراجع {journal['undone']}.{pending_note} {status}. راجع verify قبل rollback."
                )
        if rollback:
            created_ids = list(journal.get("created", {}).values())
            if created_ids:
                room_note = f" القنوات المستحدثة معزولة دون حذف: {', '.join(created_ids)}."
            elif "room" in journal:
                room_note = f" الغرفة {journal['room']} معزولة للمراجعة."
            else:
                room_note = ""
            return f"تم التراجع عن التغييرات المؤكدة للخطة {pid}.{room_note}"
        remaining = await asyncio.to_thread(
            preview,
            s,
            p.name,
            allow_announcement_reactions=allow_reactions,
        )
        created_summary = (
            ", ".join(journal["created"].values())
            if journal.get("created")
            else journal.get("room", "—")
        )
        return (
            f"{pid} | تم {journal['done']} | فروق {len(remaining.steps)} "
            f"| موانع {len(remaining.blockers)} | القنوات الجديدة {created_summary}"
        )
