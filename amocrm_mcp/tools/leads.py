"""Сделки: поиск с фильтрами, выгрузка, создание, изменение, закрытие, массовые операции."""
from typing import Any, Literal, Optional, Union

from pydantic import BaseModel, Field

from ..types import Bool, ListOf, Money  # noqa: F401  (терпимые к вводу типы)
from .. import refs
from ..client import AmoError, amo
from ..config import cfg
from .. import safety
from ..core import chunks, out, tool
from .common import ExportFormat, date_range, listing, order

Ref = Optional[Union[int, str]]
CF = Optional[dict[str, Any]]


class LeadFilter(BaseModel):
    query: Optional[str] = Field(None, description="Полнотекстовый поиск (название, поля, контакты)")
    ids: Optional[ListOf[int]] = None
    pipeline: Optional[ListOf[Union[int, str]]] = Field(None, description="Воронки (ID или названия)")
    status: Optional[ListOf[Union[int, str]]] = Field(None, description="Этапы (ID или названия); ограничиваются воронками из pipeline, если заданы")
    result: Optional[Literal["open", "won", "lost", "closed"]] = Field(None, description="open — в работе, won — успешно, lost — не реализовано, closed — won+lost")
    responsible: Optional[ListOf[Union[int, str]]] = Field(None, description="Ответственные (ID, имя или email)")
    created_by: Optional[ListOf[Union[int, str]]] = None
    price_from: Optional[Money] = None
    price_to: Optional[Money] = None
    created_from: Ref = None
    created_to: Ref = None
    updated_from: Ref = None
    updated_to: Ref = None
    closed_from: Ref = None
    closed_to: Ref = None
    closest_task_from: Ref = None
    closest_task_to: Ref = None
    tags: Optional[ListOf[str]] = Field(None, description="Есть хотя бы один из тегов (фильтруется на стороне сервера MCP)")
    without_tags: Optional[ListOf[str]] = Field(None, description="Нет ни одного из тегов")
    custom_field_equals: Optional[dict[str, Any]] = Field(None, description="{Название поля: значение или список значений} — совпадение без учёта регистра, ё/е, пробелов; числа и даты сравниваются как числа и даты")
    custom_field_contains: Optional[dict[str, Any]] = Field(None, description="{Название поля: часть текста} — значение поля содержит этот текст (например {\"РОП\": \"Напольникова\"})")
    custom_field_empty: Optional[ListOf[str]] = Field(None, description="Поля, которые должны быть НЕ заполнены")
    custom_field_filled: Optional[ListOf[str]] = Field(None, description="Поля, которые должны быть заполнены")
    include_deleted: Bool = Field(False, description="Только удалённые сделки (корзина)")


async def lead_params(f: LeadFilter) -> tuple[dict, Any]:
    p: dict[str, Any] = {"with": "contacts,loss_reason"}
    if f.query:
        p["query"] = f.query
    if f.ids:
        p["filter[id][]"] = f.ids
    if f.responsible:
        p["filter[responsible_user_id][]"] = [await refs.user_id(x) for x in f.responsible]
    if f.created_by:
        p["filter[created_by][]"] = [await refs.user_id(x) for x in f.created_by]
    if f.price_from is not None:
        p["filter[price][from]"] = f.price_from
    if f.price_to is not None:
        p["filter[price][to]"] = f.price_to
    date_range(p, "created_at", f.created_from, f.created_to)
    date_range(p, "updated_at", f.updated_from, f.updated_to)
    date_range(p, "closed_at", f.closed_from, f.closed_to)
    date_range(p, "closest_task_at", f.closest_task_from, f.closest_task_to)
    if f.include_deleted:
        p["with"] += ",only_deleted"

    pipes = list(dict.fromkeys([await refs.pipeline_id(x) for x in f.pipeline])) if f.pipeline else None
    pairs: list[tuple[int, int]] = []
    if f.status:
        for st in f.status:
            found, last_err = [], None
            for pp in (pipes or [None]):
                try:
                    found += await refs.status_ids(st, pp)
                except AmoError as e:  # этапа нет в одной из воронок — это нормально, если он есть в другой
                    last_err = e
            if not found:
                raise last_err or AmoError(404, f"Этап «{st}» не найден")
            pairs += found
    if f.result:
        closed = (refs.WON, refs.LOST)
        match = {"won": lambda s: s == refs.WON, "lost": lambda s: s == refs.LOST,
                 "closed": lambda s: s in closed, "open": lambda s: s not in closed}[f.result]
        by_result = [(pl["id"], s["id"]) for pl in await refs.pipelines() if not pipes or pl["id"] in pipes
                     for s in (pl.get("_embedded") or {}).get("statuses") or [] if match(s["id"])]
        pairs = [x for x in pairs if x in by_result] if f.status else by_result
        if not pairs:
            raise AmoError(404, "Под сочетание status и result не подходит ни один этап")
    if pipes and not pairs:
        # Только воронка: перечисляем её этапы явно (filter[statuses]) — так amoCRM отвечает стабильно,
        # тот же путь, что и при поиске по этапу. filter[pipeline_id] на части аккаунтов давал ошибки.
        pairs = [(pl["id"], s["id"]) for pl in await refs.pipelines() if pl["id"] in pipes
                 for s in (pl.get("_embedded") or {}).get("statuses") or []]
    pairs = list(dict.fromkeys(pairs))
    status_set = None
    if pairs and len(pairs) <= 40:
        for i, (pid, sid) in enumerate(pairs):
            p[f"filter[statuses][{i}][pipeline_id]"] = pid
            p[f"filter[statuses][{i}][status_id]"] = sid
    elif pairs:  # слишком много этапов для URL — фильтруем по воронкам, этапы проверяем сами
        p["filter[pipeline_id][]"] = sorted({x[0] for x in pairs})
        status_set = set(pairs)
    elif pipes:
        p["filter[pipeline_id][]"] = pipes

    pred = None
    cf_checks = await _cf_checks(f)
    if status_set or f.tags or f.without_tags or cf_checks:
        want = {refs._skel(t) for t in f.tags or []}
        ban = {refs._skel(t) for t in f.without_tags or []}

        def pred(e: dict) -> bool:
            if status_set and (e.get("pipeline_id"), e.get("status_id")) not in status_set:
                return False
            tags = {refs._skel(t) for t in refs._tags(e)}
            if want and not (tags & want):
                return False
            if ban and tags & ban:
                return False
            if cf_checks:
                by_id = {}
                for cf in e.get("custom_fields_values") or [] if isinstance(e.get("custom_fields_values"), list) else []:
                    if isinstance(cf, dict):
                        by_id[cf.get("field_id")] = [v.get("value") if isinstance(v, dict) else v for v in cf.get("values") or []]
                for fid, check in cf_checks:
                    if not check(by_id.get(fid) or []):
                        return False
            return True
    return p, pred


def _canon(v: Any, ftype: Optional[str]) -> set[str]:
    """Значение поля → набор нормализованных представлений для сравнения (текст, число, дата)."""
    from ..timeutil import _from_ts, parse_dmy
    if v is None or v == "":
        return set()
    if isinstance(v, dict):
        return {refs._norm(x) for x in v.values() if x not in (None, "")}
    out = {refs._norm(v), refs._skel(v)}
    num = None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        num = float(v)
    else:
        t = str(v).replace("\u00a0", "").replace(" ", "").replace(",", ".")
        try:
            num = float(t)
        except ValueError:
            pass
    if num is not None:
        out.add(f"n:{num:g}")
        if ftype in ("date", "date_time", "birthday") or abs(num) > 10_000_000:
            d = _from_ts(num)
            if d:
                out.add(f"d:{d:%Y-%m-%d}")
    dmy = parse_dmy(v) if not isinstance(v, (int, float)) else None
    if dmy and dmy[2]:
        out.add(f"d:{dmy[2]:04d}-{dmy[1]:02d}-{dmy[0]:02d}")
    if isinstance(v, bool) or refs._norm(v) in ("true", "false", "да", "нет"):
        out.add("b:" + str(refs._norm(v) in ("true", "да") or v is True))
    return out


async def _cf_checks(f: "LeadFilter") -> list[tuple[int, Any]]:
    """Условия по полям → [(field_id, проверка(значения))]. Поле ищется по названию в любом написании."""
    checks: list[tuple[int, Any]] = []
    if not (f.custom_field_equals or f.custom_field_contains or f.custom_field_empty or f.custom_field_filled):
        return checks
    defs = await refs.custom_fields("leads")
    for key, want in (f.custom_field_equals or {}).items():
        fd = refs.find_field(defs, key, "leads")
        ft = fd.get("type")
        wants = [w for w in (want if isinstance(want, list) else [want])]
        want_sets = [_canon(w, ft) for w in wants]
        checks.append((fd["id"], lambda vals, ws=want_sets, ft=ft: any(
            any(ws_i & _canon(v, ft) for v in vals) for ws_i in ws)))
    for key, part in (f.custom_field_contains or {}).items():
        fd = refs.find_field(defs, key, "leads")
        parts = [refs._norm(x) for x in (part if isinstance(part, list) else [part]) if x not in (None, "")]
        checks.append((fd["id"], lambda vals, ps=parts: any(
            any(pp in refs._norm(v if not isinstance(v, dict) else " ".join(map(str, v.values()))) for v in vals) for pp in ps)))
    for key in f.custom_field_empty or []:
        fd = refs.find_field(defs, key, "leads")
        checks.append((fd["id"], lambda vals: not any(v not in (None, "") for v in vals)))
    for key in f.custom_field_filled or []:
        fd = refs.find_field(defs, key, "leads")
        checks.append((fd["id"], lambda vals: any(v not in (None, "") for v in vals)))
    return checks


async def _fmt():
    c = await refs.ctx(need_leads=True)
    return lambda e: refs.lead(e, c)


@tool("leads", title="Поиск и выгрузка сделок")
async def search_leads(
    query: Optional[str] = None, ids: Optional[ListOf[int]] = None,
    pipeline: Optional[ListOf[Union[int, str]]] = None, status: Optional[ListOf[Union[int, str]]] = None,
    result: Optional[Literal["open", "won", "lost", "closed"]] = None,
    responsible: Optional[ListOf[Union[int, str]]] = None,
    price_from: Optional[Money] = None, price_to: Optional[Money] = None,
    created_from: Ref = None, created_to: Ref = None, updated_from: Ref = None, updated_to: Ref = None,
    closed_from: Ref = None, closed_to: Ref = None,
    tags: Optional[ListOf[str]] = None, without_tags: Optional[ListOf[str]] = None,
    custom_field_equals: CF = None, custom_field_contains: CF = None,
    custom_field_empty: Optional[ListOf[str]] = None, custom_field_filled: Optional[ListOf[str]] = None,
    include_deleted: Bool = False,
    order_by: Literal["created_at", "updated_at", "id"] = "updated_at", order_dir: Literal["asc", "desc"] = "desc",
    page: int = 1, limit: int = 50, fetch_all: Bool = False, max_items: int = 500,
    export_format: ExportFormat = None,
) -> str:
    """Найти сделки по любым условиям: воронка, этап, результат (open/won/lost), ответственный, бюджет,
    даты создания/изменения/закрытия, теги, значения полей (точно, по части текста, заполнено/пусто), текстовый поиск.
    Постранично (page/limit ≤250), fetch_all=true — все подряд до max_items, export_format — файл со всеми записями.
    Воронки, этапы и ответственных можно указывать названиями."""
    f = LeadFilter(query=query, ids=ids, pipeline=pipeline, status=status, result=result, responsible=responsible,
                   price_from=price_from, price_to=price_to, created_from=created_from, created_to=created_to,
                   updated_from=updated_from, updated_to=updated_to, closed_from=closed_from, closed_to=closed_to,
                   tags=tags, without_tags=without_tags, custom_field_equals=custom_field_equals,
                   custom_field_contains=custom_field_contains, custom_field_empty=custom_field_empty,
                   custom_field_filled=custom_field_filled, include_deleted=include_deleted)
    p, pred = await lead_params(f)
    order(p, order_by, order_dir)
    return await listing("/leads", "leads", p, await _fmt(), page=page, limit=limit, fetch_all=fetch_all,
                         max_items=max_items, export_format=export_format, export_name="leads", predicate=pred)


@tool("leads", title="Карточка сделки")
async def get_lead(lead_id: int, with_notes: Bool = False, with_tasks: Bool = False) -> str:
    """Полная карточка сделки: поля, контакты (с телефонами), компания, теги; опционально последние примечания и задачи."""
    e = await amo.get(f"/leads/{lead_id}", {"with": "contacts,catalog_elements,loss_reason,source_id"})
    if not e:
        raise AmoError(404, f"Сделка {lead_id} не найдена")
    c = await refs.ctx(need_leads=True)
    from .common import safe_formatter as _sf
    r = _sf(lambda x: refs.lead(x, c))(e)
    from .common import safe_formatter
    emb_contacts = [x for x in refs._emb(e, "contacts") if x.get("id")]
    if emb_contacts:
        ids = [x["id"] for x in emb_contacts]
        main = next((x["id"] for x in emb_contacts if x.get("is_main")), None)
        cs, _ = await amo.list_page("/contacts", "contacts", {"filter[id][]": ids}, limit=50)
        fc = safe_formatter(lambda x: refs.contact(x, c))
        r["contacts"] = [{**fc(x), **({"is_main": True} if x.get("id") == main else {})} for x in cs]
    comps = [x for x in refs._emb(e, "companies") if x.get("id")]
    if comps:
        co = await amo.get(f"/companies/{comps[0]['id']}")
        if co:
            r["company"] = safe_formatter(lambda x: refs.company(x, c))(co)
    if refs._emb(e, "catalog_elements"):
        r["catalog_elements"] = refs._emb(e, "catalog_elements")
    if with_notes:
        ns, _ = await amo.list_page(f"/leads/{lead_id}/notes", "notes", {"order[updated_at]": "desc"}, limit=20)
        r["notes"] = [safe_formatter(lambda x: refs.note(x, c))(n) for n in ns]
    if with_tasks:
        ts, _ = await amo.list_page("/tasks", "tasks", {"filter[entity_type]": "leads", "filter[entity_id][]": [lead_id]}, limit=50)
        r["tasks"] = [safe_formatter(lambda x: refs.task(x, c))(t) for t in ts]
    return out(r)


class LeadIn(BaseModel):
    name: Optional[str] = Field(None, description="Название сделки")
    price: Optional[Money] = Field(None, description="Бюджет")
    pipeline: Ref = Field(None, description="Воронка (ID или название), по умолчанию основная")
    status: Ref = Field(None, description="Этап (ID или название)")
    responsible: Ref = Field(None, description="Ответственный (ID, имя или email)")
    tags: Optional[ListOf[str]] = None
    custom_fields: CF = Field(None, description="{Название/ID поля: значение}")
    contact_ids: Optional[ListOf[int]] = Field(None, description="Привязать существующие контакты (первый — основной)")
    company_id: Optional[int] = None
    created_at: Ref = None


class LeadUpdate(BaseModel):
    id: int
    name: Optional[str] = None
    price: Optional[Money] = None
    pipeline: Ref = Field(None, description="Перенести в воронку")
    status: Ref = Field(None, description="Перевести на этап (ID или название; 'won'/'lost' — закрыть)")
    responsible: Ref = None
    loss_reason: Ref = Field(None, description="Причина отказа (для status=lost)")
    tags_to_add: Optional[ListOf[str]] = None
    tags_to_delete: Optional[ListOf[str]] = None
    tags_replace: Optional[ListOf[str]] = Field(None, description="Заменить все теги этим списком ([] — снять все)")
    custom_fields: CF = None
    closed_at: Ref = None


async def _lead_body(x: BaseModel, is_update: bool, current_pipeline: Optional[int] = None) -> dict:
    """Тело запроса. Для изменения этап ищется в ТЕКУЩЕЙ воронке сделки, если воронка не указана явно —
    чтобы сделку нельзя было случайно перенести в другую воронку с одноимённым этапом."""
    from ..timeutil import to_ts
    b: dict[str, Any] = {}
    d = x.model_dump()
    if is_update:
        b["id"] = d["id"]
    for k in ("name", "price"):
        if d.get(k) is not None:
            b[k] = d[k]
    if d.get("status") is not None:
        explicit = d.get("pipeline") is not None
        scope = d.get("pipeline") if explicit else current_pipeline
        try:
            pid, sid = await refs.one_status(d["status"], scope)
        except AmoError:
            if explicit or scope is None:
                raise
            raise AmoError(400, f"Этап «{d['status']}» не найден в текущей воронке сделки {d.get('id')}. "
                                "Если нужно перенести сделку в другую воронку — укажите pipeline явно.")
        b["status_id"] = sid
        if sid not in (refs.WON, refs.LOST) and (explicit or pid != current_pipeline):
            b["pipeline_id"] = pid
        elif explicit:
            b["pipeline_id"] = pid
    elif d.get("pipeline") is not None:
        b["pipeline_id"] = await refs.pipeline_id(d["pipeline"])
    if d.get("responsible") is not None:
        b["responsible_user_id"] = await refs.user_id(d["responsible"])
    if d.get("loss_reason") is not None:
        b["loss_reason_id"] = await refs.loss_reason_id(d["loss_reason"])
    cf = await refs.cf_to_api("leads", d.get("custom_fields"))
    if cf:
        b["custom_fields_values"] = cf
    for k in ("created_at", "closed_at"):
        if d.get(k) is not None:
            b[k] = to_ts(d[k])
    emb: dict[str, Any] = {}
    if d.get("tags"):
        emb["tags"] = refs.tags_payload(d["tags"])
    if d.get("tags_replace") is not None:
        emb["tags"] = refs.tags_payload(d["tags_replace"]) or []
    if d.get("tags_to_add"):
        b["tags_to_add"] = refs.tags_payload(d["tags_to_add"])
    if d.get("tags_to_delete"):
        b["tags_to_delete"] = refs.tags_payload(d["tags_to_delete"])
    if emb:
        b["_embedded"] = emb
    return b


async def link_after_create(entity: str, eid: int, contact_ids=None, company_id=None, lead_ids=None) -> None:
    links = []
    for i, cid in enumerate(contact_ids or []):
        links.append({"to_entity_id": cid, "to_entity_type": "contacts",
                      **({"metadata": {"main_contact": True}} if i == 0 and entity == "leads" else {})})
    if company_id:
        links.append({"to_entity_id": company_id, "to_entity_type": "companies"})
    for lid in lead_ids or []:
        links.append({"to_entity_id": lid, "to_entity_type": "leads"})
    if links:
        await amo.post(f"/{entity}/{eid}/link", links)


@tool("leads", write=True, title="Создать сделки")
async def create_leads(leads: ListOf[LeadIn]) -> str:
    """Создать одну или несколько сделок (пачками по 50). Можно сразу привязать существующие контакты/компанию,
    задать этап, ответственного, теги и любые поля. Повторный одинаковый вызов в течение нескольких минут
    дублей не создаёт."""
    bodies = [await _lead_body(l, False) for l in leads]

    async def after(lid, idx, x=None):
        l = leads[idx]
        await link_after_create("leads", lid, l.contact_ids, l.company_id)

    res = await safety.apply_create(tool="create_leads", entity="leads", bodies=bodies,
                                    args={"leads": [l.model_dump(exclude_none=True) for l in leads]},
                                    url="/leads", result_key="leads", after=after)
    return out(res)


class ContactLite(BaseModel):
    name: Optional[str] = None
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    phone: Optional[Union[str, list[str]]] = None
    email: Optional[Union[str, list[str]]] = None
    responsible: Ref = None
    custom_fields: CF = None


class CompanyLite(BaseModel):
    name: str
    phone: Optional[Union[str, list[str]]] = None
    email: Optional[Union[str, list[str]]] = None
    custom_fields: CF = None


class ComplexLeadIn(LeadIn):
    contact: Optional[ContactLite] = Field(None, description="Новый контакт, создаётся вместе со сделкой")
    company: Optional[CompanyLite] = Field(None, description="Новая компания, создаётся вместе со сделкой")


async def person_body(entity: str, x: BaseModel) -> dict:
    d = x.model_dump()
    b: dict[str, Any] = {}
    for k in ("name", "first_name", "last_name"):
        if d.get(k):
            b[k] = d[k]
    if d.get("responsible") is not None:
        b["responsible_user_id"] = await refs.user_id(d["responsible"])
    cf = dict(d.get("custom_fields") or {})
    for code, key in (("PHONE", "phone"), ("EMAIL", "email"), ("WEB", "web"), ("ADDRESS", "address")):
        if d.get(key) is not None:
            cf[code] = d[key]
    vals = await refs.cf_to_api(entity, cf)
    if vals:
        b["custom_fields_values"] = vals
    return b


@tool("leads", write=True, title="Создать сделку с контактом и компанией")
async def create_leads_complex(leads: ListOf[ComplexLeadIn]) -> str:
    """Создать сделки вместе с НОВЫМИ контактом и/или компанией одним запросом (например, заявка с сайта).
    Если контакт уже есть в CRM — используйте create_leads с contact_ids. Повторный одинаковый вызов
    дублей не создаёт."""
    body = []
    for l in leads:
        b = await _lead_body(l, False)
        emb = b.setdefault("_embedded", {})
        if l.contact:
            emb["contacts"] = [await person_body("contacts", l.contact)]
        if l.company:
            emb["companies"] = [await person_body("companies", l.company)]
        body.append(b)
    res = await safety.apply_create(tool="create_leads_complex", entity="leads", bodies=body,
                                    args={"leads": [l.model_dump(exclude_none=True) for l in leads]},
                                    url="/leads/complex", result_key="leads")
    return out(res)


@tool("leads", write=True, title="Изменить сделки")
async def update_leads(leads: ListOf[LeadUpdate], confirm_token: Optional[str] = None) -> str:
    """Изменить одну или много сделок: название, бюджет, воронку/этап, ответственного, поля, теги
    (добавить/снять/заменить), причину отказа. Передавайте только то, что меняется.
    Этап ищется в текущей воронке сделки (чтобы перенести в другую — укажите pipeline).
    Если сделок больше порога, сначала вернётся предпросмотр «было → станет» и confirm_token.
    Всё записывается в журнал; отменить: undo_change(op_id)."""
    safety.check_limit(len(leads))
    before = await safety.snapshot("leads", [l.id for l in leads])
    missing = [l.id for l in leads if l.id not in before]
    if missing:
        raise AmoError(404, f"Сделки не найдены: {missing[:20]}. Ничего не изменено.")
    bodies = [await _lead_body(l, True, before[l.id].get("pipeline_id")) for l in leads]
    bodies = [b for b in bodies if len(b) > 1]
    if not bodies:
        raise AmoError(400, "Не указано, что менять")
    res = await safety.apply_patch(tool="update_leads", entity="leads", bodies=bodies, before=before,
                                   args={"leads": [l.model_dump(exclude_none=True) for l in leads]},
                                   confirm_token_value=confirm_token)
    return out(res)


@tool("leads", write=True, title="Закрыть сделки")
async def close_leads(lead_ids: ListOf[int], outcome: Literal["won", "lost"],
                      loss_reason: Ref = None, comment: Optional[str] = None,
                      confirm_token: Optional[str] = None) -> str:
    """Закрыть сделки как успешные (won) или нереализованные (lost, можно с причиной отказа).
    Замена удалению: через API amoCRM сделки удалять нельзя. comment добавится примечанием.
    Обратимо: undo_change(op_id) вернёт прежние этапы."""
    sid = refs.WON if outcome == "won" else refs.LOST
    lr = await refs.loss_reason_id(loss_reason) if outcome == "lost" else None
    ids = list(dict.fromkeys(lead_ids))
    body = [{"id": i, "status_id": sid, **({"loss_reason_id": lr} if lr else {})} for i in ids]
    args = {"lead_ids": ids, "outcome": outcome, "loss_reason": loss_reason, "comment": comment}
    res = await safety.apply_patch(tool="close_leads", entity="leads", bodies=body, args=args,
                                   confirm_token_value=confirm_token)
    if comment and res.get("ids"):
        try:
            for part in chunks(res["ids"]):
                await amo.post("/leads/notes", [{"entity_id": i, "note_type": "common", "params": {"text": comment}}
                                                for i in part])
        except AmoError as e:
            res["note_error"] = f"Сделки закрыты, но примечание не добавлено: {e}"
    if res.get("ok") and "updated" in res:
        res["outcome"] = outcome
    return out(res)


class LeadChanges(BaseModel):
    pipeline: Ref = None
    status: Ref = None
    responsible: Ref = None
    price: Optional[Money] = None
    loss_reason: Ref = None
    tags_to_add: Optional[ListOf[str]] = None
    tags_to_delete: Optional[ListOf[str]] = None
    custom_fields: CF = None


def _filter_is_empty(f: Optional[LeadFilter]) -> bool:
    if f is None:
        return True
    d = f.model_dump(exclude_none=True)
    d.pop("include_deleted", None)
    return not any(v not in ([], {}, "") for v in d.values())


@tool("leads", write=True, destructive=True, title="Массовое изменение сделок")
async def bulk_update_leads(changes: LeadChanges, filter: Optional[LeadFilter] = None,
                            lead_ids: Optional[ListOf[int]] = None, add_note: Optional[str] = None,
                            confirm_token: Optional[str] = None) -> str:
    """Применить одни и те же изменения ко всем сделкам по фильтру (или списку lead_ids): перенести на этап,
    сменить ответственного, добавить/снять теги, заполнить поле.
    ВСЕГДА в два шага: первый вызов ничего не меняет и показывает, сколько и какие сделки затронет,
    и возвращает confirm_token; второй вызов с теми же аргументами и confirm_token применяет.
    Фильтр не может быть пустым (защита от изменения всех сделок). Отменить: undo_change(op_id)."""
    if not changes.model_dump(exclude_none=True):
        raise AmoError(400, "Не указано, что менять (changes пустой)")
    if lead_ids:
        ids = list(dict.fromkeys(lead_ids))
        safety.check_limit(len(ids), limit=cfg.max_bulk_items)
        before = await safety.snapshot("leads", ids)
        targets = [before[i] for i in ids if i in before]
        if len(targets) != len(ids):
            raise AmoError(404, f"Не найдены сделки: {[i for i in ids if i not in before][:20]}. Ничего не изменено.")
    else:
        if _filter_is_empty(filter):
            raise AmoError(400, "Фильтр пустой — это изменило бы ВСЕ сделки аккаунта. Укажите условия "
                                "(воронка, этап, ответственный, даты, теги…) или lead_ids.")
        p, pred = await lead_params(filter)
        targets, truncated = await amo.list_all("/leads", "leads", p, max_items=cfg.max_bulk_items, predicate=pred)
        if truncated:
            raise AmoError(400, f"Под фильтр попадает больше {cfg.max_bulk_items} сделок (MCP_MAX_BULK_ITEMS). "
                                "Сузьте фильтр и выполните по частям. Ничего не изменено.")
        if not targets:
            return out({"ok": True, "updated": 0, "note": "Под фильтр не попало ни одной сделки"})
        before = {t["id"]: safety._strip(t) for t in targets}
    bodies = []
    for t in targets:
        b = await _lead_body(LeadUpdate(id=t["id"], **changes.model_dump()), True, t.get("pipeline_id"))
        bodies.append(b)
    args = {"changes": changes.model_dump(exclude_none=True),
            "filter": filter.model_dump(exclude_none=True) if filter else None,
            "lead_ids": lead_ids, "add_note": add_note}
    res = await safety.apply_patch(tool="bulk_update_leads", entity="leads", bodies=bodies, before=before,
                                   args=args, confirm_token_value=confirm_token, limit=cfg.max_bulk_items,
                                   force_confirm=f"Массовое изменение {len(bodies)} сделок")
    if add_note and res.get("ids"):
        try:
            for part in chunks(res["ids"]):
                await amo.post("/leads/notes", [{"entity_id": i, "note_type": "common", "params": {"text": add_note}}
                                                for i in part])
        except AmoError as e:
            res["note_error"] = f"Изменения применены, но примечания не добавлены: {e}"
    return out(res)
