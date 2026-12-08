"""Общая логика списков: страницы, выгрузка всего, экспорт в файл."""
import asyncio
import logging
import time
from typing import Any, Callable, Literal, Optional

from .. import exports
from ..client import amo
from ..config import cfg
from ..core import out

ExportFormat = Optional[Literal["csv", "xlsx"]]
log = logging.getLogger("amocrm_mcp")


def safe_formatter(formatter: Callable[[dict], dict]) -> Callable[[dict], dict]:
    """Ошибка в данных одной записи (нестандартное поле, некорректная дата) не должна ломать весь ответ:
    такая запись возвращается в сокращённом виде с пометкой, остальные — полностью."""
    def f(x: dict) -> dict:
        try:
            return formatter(x)
        except Exception as e:  # noqa: BLE001
            log.warning("Не удалось оформить запись %s: %s: %s", x.get("id") if isinstance(x, dict) else "?",
                        type(e).__name__, e)
            base = {k: x.get(k) for k in ("id", "name", "pipeline_id", "status_id", "responsible_user_id")
                    if isinstance(x, dict) and x.get(k) is not None}
            return {**base, "format_warning": f"Запись оформлена не полностью: {type(e).__name__}: {e}"}
    return f


def safe_predicate(pred: Callable[[dict], bool] | None) -> Callable[[dict], bool] | None:
    """Ошибка проверки условия на одной записи = запись не подходит (а не падение всего поиска)."""
    if pred is None:
        return None

    def f(x: dict) -> bool:
        try:
            return bool(pred(x))
        except Exception as e:  # noqa: BLE001
            log.warning("Условие фильтра не проверено для записи %s: %s: %s",
                        x.get("id") if isinstance(x, dict) else "?", type(e).__name__, e)
            return False
    return f


def date_range(params: dict, field: str, frm: Any, to: Any) -> None:
    from ..timeutil import to_ts
    a, b = to_ts(frm), to_ts(to, end_of_day=True)
    if a is not None:
        params[f"filter[{field}][from]"] = a
    if b is not None:
        params[f"filter[{field}][to]"] = b


def order(params: dict, order_by: Optional[str], order_dir: Optional[str]) -> None:
    if order_by:
        params[f"order[{order_by}]"] = (order_dir or "desc").lower()


async def listing(path: str, key: str, params: dict, formatter: Callable[[dict], dict], *,
                  page: int = 1, limit: int = 50, fetch_all: bool = False, max_items: int = 500,
                  export_format: ExportFormat = None, export_name: str = "export",
                  predicate: Callable[[dict], bool] | None = None, extra: dict | None = None) -> str:
    formatter = safe_formatter(formatter)
    predicate = safe_predicate(predicate)
    page = max(1, int(page or 1))
    limit = max(1, min(int(limit or 50), 250))
    started = time.monotonic()
    if export_format:
        raw, truncated = await amo.list_all(path, key, params, max_items=cfg.max_fetch_items, predicate=predicate,
                                            budget=cfg.export_budget)
        rows = [formatter(x) for x in raw]
        res = await asyncio.to_thread(exports.save, rows, export_format, export_name)
        if truncated:
            res["warning"] = (f"Выгружены не все записи (ограничение {cfg.max_fetch_items} записей или "
                              f"{cfg.export_budget} с на выгрузку). Сузьте фильтры (даты, этапы) и выгрузите частями.")
        res["preview"] = rows[:5]
        return out(res)
    if fetch_all or predicate is not None:
        cap = min(max_items or 500, cfg.max_inline_items) if not fetch_all else min(max_items or 500, cfg.max_inline_items)
        if predicate is not None and not fetch_all:
            cap = min(limit, cfg.max_inline_items)
        raw, truncated = await amo.list_all(path, key, params, max_items=cap, predicate=predicate,
                                            budget=cfg.call_budget)
        res: dict[str, Any] = {"count": len(raw), "truncated": truncated, "items": [formatter(x) for x in raw]}
        if truncated:
            res["hint"] = (f"Показаны первые {len(raw)}. Чтобы получить все — export_format='xlsx', "
                           f"для подсчётов — инструменты отчётов.")
    else:
        raw, has_next = await amo.list_page(path, key, params, page=page, limit=limit)
        res = {"page": page, "count": len(raw), "has_more": has_next, "items": [formatter(x) for x in raw]}
        if has_next:
            res["next_page"] = page + 1
    bad = sum(1 for x in res.get("items") or [] if "format_warning" in x)
    if bad:
        res["format_warnings"] = f"{bad} записей с нестандартными данными показаны сокращённо (см. format_warning)"
    if extra:
        res.update(extra)
    log.info("%s: %s записей за %.1f с", path, res.get("count", res.get("rows")), time.monotonic() - started)
    return out(res)


def created_ids(data: Any, key: str) -> list[int]:
    return [x.get("id") for x in ((data or {}).get("_embedded") or {}).get(key) or []]
