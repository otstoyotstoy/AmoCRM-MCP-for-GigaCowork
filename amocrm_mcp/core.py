"""Экземпляр MCP-сервера, регистрация инструментов и общие помощники ответов."""
from __future__ import annotations

import functools
import json
import logging
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .client import AmoError
from .config import cfg

log = logging.getLogger("amocrm_mcp")

INSTRUCTIONS = """Сервер полного доступа к amoCRM (API v4) с защитой данных.

Как работать:
• Ответ {"ok": false, "error": ..., "hint": ...} — инструмент не выполнен: прочитайте error и hint, исправьте аргументы. Тот же вызов с теми же аргументами больше 2 раз не повторяйте. error_kind=amocrm_unavailable — подождите минуту.
• Названия можно писать как угодно: регистр, ё/е, кавычки, начало слова («структура» → «Структура компании»). При неоднозначности придёт список вариантов.
• Поля сделки: custom_field_equals (точно), custom_field_contains (часть текста, например {"РОП": "Напольникова"}), custom_field_filled / custom_field_empty.
• Дни рождения (кто празднует в ближайшие N дней, кого поздравить/о ком напомнить через N дней) — ОДИН вызов upcoming_birthdays(pipeline, status, days | exactly_in_days). Не собирайте это вручную из search_leads и search_contacts.
• Сотни карточек целиком — export_format="xlsx" в search_*, а не десятки вызовов маленькими пачками.
• Воронки, этапы, пользователей, поля, теги, причины отказа и типы задач можно указывать НАЗВАНИЯМИ — сервер сам найдёт ID. Если название неоднозначно, придёт ошибка со списком вариантов. Справочники: list_pipelines, list_users, list_custom_fields, list_loss_reasons, list_tags, get_account_info.
• Пользовательские поля передаются словарём {"Название или ID поля": значение}. Для списков — текст варианта, для дат — 'YYYY-MM-DD', для мультисписков — массив. null очищает поле.
• Даты: 'YYYY-MM-DD', 'YYYY-MM-DD HH:MM', 'DD.MM.YYYY', unix timestamp, 'today', 'tomorrow', 'yesterday', '+3d', '-2h'. Часовой пояс аккаунта.
• Большие выборки: в search_* укажите fetch_all=true (до max_items записей) или export_format='xlsx'/'csv' — придёт ссылка на файл. Для сводок — leads_report / tasks_report.

Правила безопасности (обязательно соблюдать):
• Если ответ содержит needs_confirmation=true — НИЧЕГО ЕЩЁ НЕ ИЗМЕНЕНО. Покажите пользователю preview (что изменится, «было → станет») и спросите согласия. Только после явного «да» повторите тот же вызов с теми же аргументами и confirm_token. Никогда не подставляйте confirm_token без согласия пользователя.
• Массовые изменения (bulk_update_leads), изменения больше нескольких записей, отклонение заявок, удаление настроек и откат всегда проходят через такое подтверждение.
• Перед массовым изменением уточняйте у пользователя фильтр; пустой фильтр запрещён.
• Каждое изменение возвращает op_id. Ошибку можно отменить: undo_change(op_id). История: get_change_log.
• Если ответ ok=false с failed_ids — изменения применены ЧАСТИЧНО: сообщите пользователю, что применено, а что нет; не повторяйте всю операцию целиком.
• Если при создании пришла ошибка таймаута — запрос мог выполниться: сначала проверьте поиском, создалось ли, и только потом повторяйте.
• duplicate_call=true означает, что такой же вызов уже выполнен — повторно ничего не создано.
• Сделки, контакты и компании через API НЕ удаляются. Вместо удаления: закрыть сделку (close_leads), снять теги, отвязать, сменить ответственного.
• Телефоны и email контактов по умолчанию ДОБАВЛЯЮТСЯ; заменять — только если пользователь прямо попросил (replace_phones / replace_emails).
• При смене этапа без указания воронки этап ищется в текущей воронке сделки. Для переноса в другую воронку указывайте pipeline явно.
"""

mcp = FastMCP(
    "amoCRM",
    instructions=INSTRUCTIONS,
    host=cfg.host,
    port=cfg.port,
    stateless_http=cfg.stateless,
    json_response=cfg.json_response,
    log_level="WARNING",
)

REGISTERED: list[str] = []


def tool(group: str, *, write: bool = False, destructive: bool = False, title: str | None = None):
    """Регистрирует инструмент, если включена его группа (MCP_TOOLSETS) и он разрешён режимом MCP_READ_ONLY."""

    def deco(fn):
        if not cfg.group_enabled(group) or (write and cfg.read_only):
            return fn

        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            try:
                return await fn(*args, **kwargs)
            except AmoError as e:
                log.warning("%s: %s", fn.__name__, e)
                return fail(str(e), _kind(e.status), fn.__name__)
            except ValueError as e:
                if type(e) is ValueError:  # наши понятные сообщения (неверная дата и т.п.)
                    log.warning("%s: %s", fn.__name__, e)
                    return fail(str(e), "bad_request", fn.__name__)
                log.exception("Ошибка в инструменте %s", fn.__name__)
                return fail(f"Внутренняя ошибка коннектора: {type(e).__name__}: {e}", "internal", fn.__name__)
            except Exception as e:  # noqa: BLE001
                log.exception("Ошибка в инструменте %s", fn.__name__)
                return fail(f"Внутренняя ошибка коннектора: {type(e).__name__}: {e}", "internal", fn.__name__)

        mcp.tool(annotations=ToolAnnotations(
            title=title, readOnlyHint=not write, destructiveHint=destructive,
            idempotentHint=not write, openWorldHint=True,
        ))(wrapper)
        REGISTERED.append(fn.__name__)
        return fn

    return deco


_HINTS = {
    "not_found": "Проверьте название/ID. Справочники: list_pipelines, list_users, list_custom_fields.",
    "bad_request": "Исправьте аргументы по тексту ошибки и повторите.",
    "amocrm_auth": "Токен amoCRM недействителен — администратору нужно выпустить новый (AMOCRM_TOKEN). Повторять бесполезно.",
    "amocrm_unavailable": "Временный сбой amoCRM или сети. Повторите через минуту; не повторяйте больше 2 раз подряд.",
    "rate_limit": "amoCRM просит снизить частоту запросов. Подождите 10–20 секунд и повторите.",
    "internal": "Сбой в коннекторе на этих данных. Попробуйте сузить выборку; подробности — в журнале сервера.",
}


def _kind(status: int) -> str:
    if status in (401, 402, 403):
        return "amocrm_auth"
    if status == 404:
        return "not_found"
    if status == 429:
        return "rate_limit"
    if status == 0 or status >= 500:
        return "amocrm_unavailable"
    return "bad_request"


def fail(message: str, kind: str = "bad_request", tool_name: str = "") -> str:
    """Ошибка инструмента. По умолчанию — обычный ответ ok=false (MCP_SOFT_ERRORS=1): модель читает текст и
    исправляет вызов, а платформа не считает это сбоем сервера. При MCP_SOFT_ERRORS=0 — ошибка протокола."""
    if not cfg.soft_errors:
        raise ValueError(message)
    return out({"ok": False, "error": message, "error_kind": kind, "hint": _HINTS.get(kind, ""),
                **({"tool": tool_name} if tool_name else {})})


def _alias(name: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in str(name or "").strip().lower()).strip("_")


def install_tool_aliases() -> None:
    """Имена инструментов в любом написании: search-leads, Search_Leads, amocrm__search_leads, mcp-amocrm-search-leads.
    Платформы (Context Forge / GigaCowork) показывают и иногда передают имена через дефис или с префиксом сервера —
    раньше это давало «Unknown tool». Аргументы с ошибкой типа тоже возвращаются как ok=false, а не сбой."""
    tm = mcp._tool_manager
    orig_get = tm.get_tool
    orig_call = tm.call_tool

    def get_tool(name: str):
        t = orig_get(name)
        if t is not None:
            return t
        a = _alias(name)
        names = {_alias(n): n for n in tm._tools}
        if a in names:
            return orig_get(names[a])
        best = max((n for n in names if a.endswith("_" + n)), key=len, default=None)
        return orig_get(names[best]) if best else None

    async def call_tool(name, arguments, context=None, convert_result=False):
        from mcp.server.fastmcp.exceptions import ToolError
        tool = get_tool(name)
        if tool is None:
            if not cfg.soft_errors:
                raise ToolError(f"Unknown tool: {name}")
            msg = fail(f"Инструмента «{name}» нет. Доступные: " + ", ".join(sorted(tm._tools)), "bad_request")
            from mcp.types import TextContent
            return [TextContent(type="text", text=msg)] if convert_result else msg
        try:
            return await orig_call(tool.name, arguments, context=context, convert_result=convert_result)
        except ToolError as e:
            if not cfg.soft_errors:
                raise
            text = str(e).replace(f"Error executing tool {tool.name}: ", "")
            log.warning("%s: неверные аргументы: %s", tool.name, text[:500])
            msg = fail("Неверные аргументы: " + text[:1500], "bad_request", tool.name)
            return tool.fn_metadata.convert_result(msg) if convert_result else msg

    tm.get_tool = get_tool
    tm.call_tool = call_tool


def _compact(node):
    """Ужимает JSON-схему: убирает title, сворачивает anyOf[X, null] → X. Валидация не меняется."""
    if isinstance(node, list):
        return [_compact(x) for x in node]
    if not isinstance(node, dict):
        return node
    node = {k: _compact(v) for k, v in node.items() if k != "title"}
    any_of = node.get("anyOf")
    if isinstance(any_of, list):
        rest = [x for x in any_of if x != {"type": "null"}]
        if all(set(x) == {"type"} and isinstance(x["type"], str) for x in rest) and rest:
            node.pop("anyOf")
            types = [x["type"] for x in rest]
            node["type"] = types[0] if len(types) == 1 else types
        elif len(rest) == 1:
            node.pop("anyOf")
            node = {**rest[0], **node}
        else:
            node["anyOf"] = rest
    if node.get("default", 0) is None:
        node.pop("default")
    return node


def compact_schemas() -> None:
    for t in mcp._tool_manager.list_tools():
        t.parameters = _compact(t.parameters)


MAX_CHARS = cfg.max_response_chars


def out(data: Any) -> str:
    """Компактный JSON для модели; слишком большие списки обрезаются с подсказкой."""
    s = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(s) <= MAX_CHARS:
        return s
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return json.dumps({"truncated": True, "note": "Ответ слишком большой и обрезан. Сузьте запрос.",
                           "partial": s[:MAX_CHARS - 300]}, ensure_ascii=False)
    items = data["items"]
    keep = len(items)
    while keep > 1:
        keep = int(keep * 0.7)
        trial = {**data, "items": items[:keep], "returned": keep, "truncated": True,
                 "hint": "Ответ слишком большой — показана часть. Для полного списка используйте export_format='xlsx' или сузьте фильтры."}
        s = json.dumps(trial, ensure_ascii=False, separators=(",", ":"), default=str)
        if len(s) <= MAX_CHARS:
            return s
    if len(s) <= MAX_CHARS:
        return s
    # не список — всё равно отдаём корректный JSON, а не обрубок
    return json.dumps({"truncated": True, "note": "Ответ слишком большой и обрезан. Сузьте запрос.",
                       "partial": s[:MAX_CHARS - 300]}, ensure_ascii=False)


def chunks(seq: list, n: int = 50):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]
