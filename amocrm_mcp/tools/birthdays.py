"""Дни рождения: кто из людей в воронке/на этапе празднует в ближайшие N дней.

Один вызов вместо десятков: сделки → связанные контакты → поле даты рождения → ближайшая дата.
Сделано под задачу «сотрудники в воронке "Структура компании", этап "АКТИВНЫЕ": ДР в ближайшие 30 дней,
уведомить РОПа за 3 дня»."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any, Optional, Union

from pydantic import Field

from ..types import Bool, ListOf, Money  # noqa: F401  (терпимые к вводу типы)
from .. import refs
from ..client import AmoError, amo
from ..config import cfg
from ..core import out, tool
from ..timeutil import _from_ts, now, parse_dmy, tz
from .leads import LeadFilter, lead_params

_BDAY_NAME = re.compile(r"рожд|birth|^др$|^drozhd|^dob$|dateofbirth", re.I)


def _parse_birthday(v: Any) -> tuple[int, int, Optional[int]] | None:
    """Значение поля → (день, месяц, год|None). Понимает unix-время (в т.ч. мс), «ДД.ММ.ГГГГ», «ГГГГ-ММ-ДД», «ДД.ММ»."""
    if v is None or v == "":
        return None
    if isinstance(v, dict):
        v = v.get("value")
    if isinstance(v, (int, float)) or (isinstance(v, str) and re.fullmatch(r"-?\d{6,}", v.strip())):
        d = _from_ts(v)
        return (d.day, d.month, d.year) if d else None
    r = parse_dmy(v)
    if r and r[2] is not None and r[2] > now().year:  # «05.12.30» — это 1930, а не 2030
        r = (r[0], r[1], r[2] - 100)
    return r


def _next_occurrence(d: int, mo: int, today: date) -> date:
    for year in (today.year, today.year + 1):
        try:
            x = date(year, mo, d)
        except ValueError:  # 29 февраля в невисокосный год → 28 февраля
            x = date(year, mo, 28) if (mo, d) == (2, 29) else None
        if x and x >= today:
            return x
    return date(today.year + 1, mo, min(d, 28))


def _find_field(cfv: list, wanted: Optional[str]) -> tuple[Optional[str], Any]:
    """Поле даты рождения в карточке: по имени/ID, иначе первое поле типа birthday или с «рожд» в названии."""
    cfv = [f for f in cfv or [] if isinstance(f, dict)]
    def val(f):
        vals = f.get("values") or []
        return (vals[0].get("value") if isinstance(vals[0], dict) else vals[0]) if vals else None
    if wanted:
        by_id = [f for f in cfv if str(f.get("field_id")) == str(wanted).strip()]
        if by_id:
            return by_id[0].get("field_name"), val(by_id[0])
        _, hit = refs.match(wanted, cfv, lambda f: [f.get("field_name")])
        return (hit[0].get("field_name"), val(hit[0])) if len(hit) == 1 else (None, None)
    for f in cfv:
        if f.get("field_type") == "birthday" and val(f) not in (None, ""):
            return f.get("field_name"), val(f)
    for f in cfv:
        nm = f.get("field_name") or ""
        if (_BDAY_NAME.search(refs._skel(nm)) or _BDAY_NAME.search(re.sub(r"[\W_]+", "", refs._norm(nm)))) and f.get("field_type") in (
                None, "date", "birthday", "text", "date_time", "textarea") and val(f) not in (None, ""):
            return f.get("field_name"), val(f)
    return None, None


@tool("reports", title="Дни рождения в воронке")
async def upcoming_birthdays(
    pipeline: Union[int, str] = Field(..., description="Воронка (ID или название), например «Структура компании»"),
    status: Optional[ListOf[Union[int, str]]] = Field(None, description="Этапы (ID или названия), например [\"АКТИВНЫЕ\"]. Не задано — все этапы воронки"),
    days: int = Field(30, ge=0, le=366, description="Окно: дни рождения от from_date до from_date + days включительно"),
    from_date: Optional[str] = Field(None, description="Начало окна (ДД.ММ.ГГГГ или ГГГГ-ММ-ДД). По умолчанию — сегодня"),
    exactly_in_days: Optional[ListOf[int]] = Field(None, description="Только те, у кого ДР ровно через указанное число дней, например [3] — для напоминания за 3 дня"),
    birthday_field: Optional[str] = Field(None, description="Название или ID поля с датой рождения. Не задано — найдётся автоматически (тип «День рождения» или «рожд» в названии)"),
    source: str = Field("auto", pattern="^(auto|contact|lead)$", description="Где искать дату: auto — в сделке, а если нет — в её контактах; contact — только в контактах; lead — только в сделке"),
    responsible: Optional[ListOf[Union[int, str]]] = Field(None, description="Ответственные за сделки (ID, имя или email)"),
    show_missing: Bool = Field(True, description="Вернуть список карточек без даты рождения (до 100), чтобы их можно было заполнить"),
) -> str:
    """Кто из людей в воронке/на этапе празднует день рождения в ближайшие days дней (или ровно через N дней).
    Сам собирает сделки, связанные контакты и дату рождения, считает ближайшую дату, сколько дней осталось
    и сколько исполнится. В каждой строке — поля сделки (например «РОП», «Роль», «Офис»), ответственный и этап,
    чтобы сразу понять, кого уведомлять. Пример: pipeline="Структура компании", status=["АКТИВНЫЕ"], days=30."""
    tzi = tz()
    if from_date:
        from ..timeutil import to_ts
        try:
            today = _from_ts(to_ts(from_date)).date()
        except Exception:  # noqa: BLE001
            raise AmoError(400, f"Не понял дату from_date «{from_date}». Например: 01.12.2026, завтра")
    else:
        today = now().date()
    end = today + timedelta(days=days)

    f = LeadFilter(pipeline=[pipeline], status=status, responsible=responsible)
    params, pred = await lead_params(f)
    leads, leads_trunc = await amo.list_all("/leads", "leads", params, max_items=cfg.max_bulk_items,
                                            predicate=pred, budget=cfg.call_budget)
    c = await refs.ctx(need_leads=True)

    # контакты сделок — пачками по 100 ID
    contact_ids: ListOf[int] = []
    for L in leads:
        for x in ((L.get("_embedded") or {}).get("contacts") or []):
            if isinstance(x, dict) and x.get("id") and x["id"] not in contact_ids:
                contact_ids.append(x["id"])
    contacts: dict[int, dict] = {}
    contacts_trunc = False
    if source != "lead" and contact_ids:
        t0 = datetime.now().timestamp()
        for i in range(0, len(contact_ids), 100):
            if datetime.now().timestamp() - t0 > cfg.call_budget:
                contacts_trunc = True
                break
            items, _ = await amo.list_all("/contacts", "contacts", {"filter[id][]": contact_ids[i:i + 100]},
                                          max_items=100, limit=100)
            contacts.update({x["id"]: x for x in items if isinstance(x, dict) and "id" in x})

    rows: list[dict] = []
    missing: list[dict] = []
    missing_count = 0
    for L in leads:
        name_field = bd_raw = None
        who = {"name": L.get("name"), "contact_id": None}
        if source in ("auto", "lead"):
            name_field, bd_raw = _find_field(L.get("custom_fields_values"), birthday_field)
        if bd_raw in (None, "") and source in ("auto", "contact"):
            embedded = [x for x in ((L.get("_embedded") or {}).get("contacts") or []) if isinstance(x, dict)]
            embedded.sort(key=lambda x: not x.get("is_main"))
            for x in embedded:
                C = contacts.get(x.get("id"))
                if not C:
                    continue
                if who["contact_id"] is None:  # для списка «без даты» — имя человека, а не сделки
                    who = {"name": C.get("name") or L.get("name"), "contact_id": C["id"]}
                nf, val = _find_field(C.get("custom_fields_values"), birthday_field)
                if val not in (None, ""):
                    name_field, bd_raw = nf, val
                    who = {"name": C.get("name") or L.get("name"), "contact_id": C["id"]}
                    break
        base = {"lead_id": L.get("id"), "lead_name": L.get("name"),
                "status": c.statuses.get((L.get("pipeline_id"), L.get("status_id")), L.get("status_id")),
                "responsible": c.user(L.get("responsible_user_id"))}
        parsed = _parse_birthday(bd_raw)
        if not parsed:
            missing_count += 1
            if len(missing) < 100:
                missing.append({**base, "name": who["name"], "contact_id": who["contact_id"],
                                **({"birthday_raw": str(bd_raw)[:50]} if bd_raw not in (None, "") else {})})
            continue
        d, mo, y = parsed
        nxt = _next_occurrence(d, mo, today)
        left = (nxt - today).days
        if nxt > end or (exactly_in_days and left not in exactly_in_days):
            continue
        age = nxt.year - y if y and 1900 <= y <= today.year and nxt.year - y < 120 else None
        try:
            lead_fields = refs.cf_from_api(L.get("custom_fields_values"))
        except Exception:  # noqa: BLE001
            lead_fields = {}
        rows.append({
            "name": who["name"], "birthday": f"{d:02d}.{mo:02d}" + (f".{y}" if y else ""),
            "next_date": nxt.strftime("%d.%m.%Y"), "weekday": ["пн", "вт", "ср", "чт", "пт", "сб", "вс"][nxt.weekday()],
            "days_left": left, "turns": age, "birthday_field": name_field,
            "contact_id": who["contact_id"], **base, "lead_fields": lead_fields,
        })
    rows.sort(key=lambda r: (r["days_left"], r["name"] or ""))
    res: dict[str, Any] = {
        "period": f"{today.strftime('%d.%m.%Y')} — {end.strftime('%d.%m.%Y')}",
        "timezone": str(tzi), "checked_leads": len(leads), "checked_contacts": len(contacts),
        "count": len(rows), "items": rows,
        "without_birthday_count": missing_count,
    }
    if show_missing and missing:
        res["without_birthday"] = missing
    if leads_trunc or contacts_trunc:
        res["truncated"] = True
        res["warning"] = ("Проверены не все карточки (много записей или медленный ответ amoCRM). "
                          "Сузьте выборку: укажите этап или ответственного.")
    return out(res)
