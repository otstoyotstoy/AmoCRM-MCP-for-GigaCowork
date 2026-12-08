"""Сквозной тест: настоящий HTTP-сервер MCP + MCP-клиент + имитация amoCRM."""
import json
import os
import socket
import tempfile
import threading
import time

os.environ.update({
    "AMOCRM_DOMAIN": "test", "AMOCRM_TOKEN": "test-token", "MCP_AUTH_TOKEN": "secret-mcp",
    "AMOCRM_RPS": "1000", "PUBLIC_BASE_URL": "http://localhost", "EXPORT_DIR": tempfile.mkdtemp(),
    "MCP_AUDIT_DIR": tempfile.mkdtemp(),
})

import httpx  # noqa: E402
import pytest  # noqa: E402
import uvicorn  # noqa: E402
from mcp import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamablehttp_client  # noqa: E402

from amocrm_mcp.client import amo  # noqa: E402
from amocrm_mcp.server import build_app  # noqa: E402
from tests.mock_amo import MockAmo  # noqa: E402

MOCK = MockAmo()
amo._client = httpx.AsyncClient(base_url="https://test.amocrm.ru", transport=httpx.MockTransport(MOCK.handler),
                                headers={"Authorization": "Bearer test-token"})


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


PORT = _free_port()
URL = f"http://127.0.0.1:{PORT}"


@pytest.fixture(scope="session", autouse=True)
def server():
    srv = uvicorn.Server(uvicorn.Config(build_app(), host="127.0.0.1", port=PORT, log_level="error"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(100):
        try:
            httpx.get(URL + "/health")
            break
        except httpx.HTTPError:
            time.sleep(0.05)
    yield
    srv.should_exit = True


async def call(name, args=None, headers=None):
    async with streamablehttp_client(URL + "/mcp", headers=headers or {"Authorization": "Bearer secret-mcp"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool(name, args or {})
            text = res.content[0].text if res.content else ""
            if res.isError:
                return True, text
            d = json.loads(text)
            if isinstance(d, dict) and "error_kind" in d:  # мягкая ошибка: ok=false, не сбой протокола
                return True, d["error"]
            return False, d


async def call_raw(name, args=None, list_first=True):
    """Как платформа: сначала tools/list, потом вызов. Возвращает CallToolResult целиком."""
    async with streamablehttp_client(URL + "/mcp", headers={"Authorization": "Bearer secret-mcp"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            if list_first:
                await s.list_tools()
            return await s.call_tool(name, args or {})


def test_auth_required():
    assert httpx.post(URL + "/mcp", json={}).status_code == 401
    assert httpx.post(URL + "/mcp?key=wrong", json={}).status_code == 401
    assert httpx.get(URL + "/health").status_code == 200


@pytest.mark.asyncio
async def test_auth_query_key_and_list_tools():
    async with streamablehttp_client(URL + "/mcp?key=secret-mcp") as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = (await s.list_tools()).tools
            assert len(tools) >= 45
            assert all("title" not in json.dumps(t.inputSchema) for t in tools)


@pytest.mark.asyncio
async def test_reference():
    err, d = await call("list_pipelines")
    assert not err and d["count"] == 2
    err, d = await call("list_custom_fields", {"entity_type": "leads"})
    assert d["items"][0]["enums"][0]["value"] == "Сайт"


@pytest.mark.asyncio
async def test_search_pagination_and_names():
    err, d = await call("search_leads", {"pipeline": ["Продажи"], "status": ["Переговоры"], "responsible": ["Иван"]})
    assert not err, d
    assert d["items"] and all(x["status"] == "Переговоры" and x["responsible"] == "Иван Петров" for x in d["items"])
    err, d = await call("search_leads", {"fetch_all": True, "max_items": 400})
    assert d["count"] == 400 and d["truncated"] is True


@pytest.mark.asyncio
async def test_result_filter_and_tags():
    err, d = await call("search_leads", {"result": "won", "fetch_all": True})
    assert not err and d["count"] > 0 and all(x["status_id"] == 142 for x in d["items"])
    err, d = await call("search_leads", {"tags": ["VIP"], "limit": 5})
    assert all("vip" in x["tags"] for x in d["items"]) and d["count"] == 5


@pytest.mark.asyncio
async def test_empty_result_204():
    err, d = await call("search_leads", {"query": "нет-такой-сделки"})
    assert not err and d["count"] == 0 and d["items"] == []


@pytest.mark.asyncio
async def test_export_xlsx():
    err, d = await call("search_leads", {"export_format": "xlsx"})
    assert not err and d["rows"] == 620
    url = d["download_url"].replace("http://localhost", URL)
    r = httpx.get(url)
    assert r.status_code == 200 and r.content[:2] == b"PK"
    assert httpx.get(URL + "/files/..%2F..%2Fetc%2Fpasswd").status_code == 404
    assert httpx.get(URL + "/files/nope__x.csv").status_code == 404


@pytest.mark.asyncio
async def test_create_update_close():
    err, d = await call("create_leads", {"leads": [{"name": "Новая", "price": 5000, "pipeline": "Партнёры", "status": "Новый",
                                                   "responsible": "maria@x.ru", "tags": ["mcp"],
                                                   "custom_fields": {"Источник": "Звонок", "Дата встречи": "2026-12-01"},
                                                   "contact_ids": [1]}]})
    assert not err, d
    lid = d["ids"][0]
    post = [c for c in MOCK.calls if c[0] == "POST" and c[1] == "/api/v4/leads"][-1][3][0]
    assert post["pipeline_id"] == 20 and post["status_id"] == 201 and post["responsible_user_id"] == 2
    assert {"field_id": 500, "values": [{"enum_id": 2}]} in post["custom_fields_values"]
    link = [c for c in MOCK.calls if c[1] == f"/api/v4/leads/{lid}/link"][-1][3]
    assert link[0]["to_entity_id"] == 1
    err, d = await call("update_leads", {"leads": [{"id": lid, "status": "Переговоры", "pipeline": "Партнёры", "tags_to_add": ["горячий"]}]})
    assert not err and MOCK.leads[lid]["status_id"] == 202
    err, d = await call("close_leads", {"lead_ids": [lid], "outcome": "lost", "loss_reason": "Дорого", "comment": "клиент ушёл"})
    assert not err and MOCK.leads[lid]["status_id"] == 143 and MOCK.leads[lid]["loss_reason_id"] == 7


@pytest.mark.asyncio
async def test_bulk_requires_token_then_applies_and_undo():
    args = {"filter": {"pipeline": ["Продажи"], "status": ["Первичный контакт"]},
            "changes": {"responsible": "Иван Петров", "tags_to_add": ["перераспределено"]}}
    target = [l["id"] for l in MOCK.leads.values() if l["pipeline_id"] == 10 and l["status_id"] == 101]
    patches_before = sum(1 for c in MOCK.calls if c[0] == "PATCH")
    err, d = await call("bulk_update_leads", args)
    assert not err and d["needs_confirmation"] and d["applied"] is False and d["preview"]["count"] == len(target)
    assert sum(1 for c in MOCK.calls if c[0] == "PATCH") == patches_before  # ничего не изменено
    err, bad = await call("bulk_update_leads", {**args, "confirm_token": "wrong"})
    assert bad["needs_confirmation"]
    err, d2 = await call("bulk_update_leads", {**args, "confirm_token": d["confirm_token"]})
    assert d2["ok"] and d2["updated"] == len(target) and d2["op_id"]
    assert all(MOCK.leads[i]["responsible_user_id"] == 1 for i in target)


@pytest.mark.asyncio
async def test_errors_are_readable():
    err, txt = await call("update_leads", {"leads": [{"id": 999999, "name": "x"}]})
    assert err and "не найдены" in txt and "Ничего не изменено" in txt
    MOCK.fail[("PATCH", "/leads")] = MOCK.counts.get(("PATCH", "/leads"), 0) + 1
    try:
        err, d = await call("update_leads", {"leads": [{"id": 2, "name": "y"}]})
    finally:
        MOCK.fail.clear()
    assert not err and d["ok"] is False and "mock failure" in d["error"] and d["failed_ids"] == [2]
    err, txt = await call("search_leads", {"status": ["Несуществующий этап"]})
    assert err and "не найден" in txt
    err, txt = await call("create_leads", {"leads": [{"name": "x", "custom_fields": {"Источник": "Телепатия"}}]})
    assert err and "Сайт" in txt  # подсказка вариантов


@pytest.mark.asyncio
async def test_contacts_tasks_events_raw():
    err, d = await call("search_contacts", {"query": "+79990001122"})
    assert d["items"][0]["phones"] == ["+79990001122"]
    err, d = await call("create_contacts", {"contacts": [{"name": "Пётр", "phone": "+79990001122"}], "skip_duplicates_by_phone": True})
    assert d["created"] == 0 and d["already_existed"][0]["id"] == 1
    err, d = await call("search_tasks", {"state": "overdue"})
    assert d["items"][0]["overdue"] is True
    err, d = await call("create_tasks", {"tasks": [{"text": "Перезвонить", "complete_till": "tomorrow", "entity_type": "leads", "entity_id": 1, "task_type": "Встреча"}]})
    assert not err and d["created"] == 1
    err, d = await call("get_events", {"entity_type": "leads", "entity_ids": [1]})
    assert d["items"][0]["after"][0]["status"] == "Переговоры"
    err, d = await call("amocrm_api_request", {"method": "GET", "path": "/api/v4/webhooks"})
    assert not err and d["ok"]
    err, txt = await call("amocrm_api_request", {"method": "GET", "path": "https://evil.com/x"})
    assert err


@pytest.mark.asyncio
async def test_report():
    err, d = await call("leads_report", {"group_by": ["pipeline", "responsible"]})
    assert not err and d["totals"]["count"] >= 620 and d["totals"]["win_rate_pct"] is not None


@pytest.mark.asyncio
async def test_basic_auth():
    import base64
    good = base64.b64encode(b"amocrm:secret-mcp").decode()
    bad = base64.b64encode(b"user@mail.ru:wrong").decode()
    assert httpx.post(URL + "/mcp", json={}, headers={"Authorization": "Basic " + bad}).status_code == 401
    err, d = await call("list_pipelines", headers={"Authorization": "Basic " + good})
    assert not err and d["count"] == 2


# ============================================================ безопасность

async def ok(name, args):
    err, d = await call(name, args)
    assert not err, d
    return d


async def confirmed(name, args):
    d = await ok(name, args)
    if d.get("needs_confirmation"):
        d = await ok(name, {**args, "confirm_token": d["confirm_token"]})
    return d


@pytest.mark.asyncio
async def test_bulk_empty_filter_refused():
    for f in [None, {}, {"include_deleted": False}, {"tags": []}]:
        args = {"changes": {"responsible": "Мария"}}
        if f is not None:
            args["filter"] = f
        err, txt = await call("bulk_update_leads", args)
        assert err and ("пустой" in txt or "Нужен" in txt or "filter" in txt), txt
    err, txt = await call("bulk_update_leads", {"filter": {"pipeline": ["Продажи"]}, "changes": {}})
    assert err and "что менять" in txt


@pytest.mark.asyncio
async def test_update_threshold_preview_shows_before_after():
    ids = list(MOCK.leads)[100:115]
    old = {i: MOCK.leads[i]["price"] for i in ids}
    d = await ok("update_leads", {"leads": [{"id": i, "price": 1} for i in ids]})
    assert d["needs_confirmation"] and d["preview"]["count"] == 15
    assert d["preview"]["items"][0]["changes"]["price"]["было"] == old[ids[0]]
    assert all(MOCK.leads[i]["price"] == old[i] for i in ids)  # не применено


@pytest.mark.asyncio
async def test_undo_restores_previous_values():
    lid = 7
    before = dict(MOCK.leads[lid])
    d = await ok("update_leads", {"leads": [{"id": lid, "price": 999, "name": "Изменено ИИ"}]})
    assert MOCK.leads[lid]["price"] == 999
    u = await ok("undo_change", {"op_id": d["op_id"]})
    assert u["needs_confirmation"]
    u2 = await ok("undo_change", {"op_id": d["op_id"], "confirm_token": u["confirm_token"]})
    assert u2["ok"] and MOCK.leads[lid]["price"] == before["price"] and MOCK.leads[lid]["name"] == before["name"]
    log = await ok("get_change_log", {"limit": 5})
    assert any(x["tool"] == "undo_change" for x in log["items"])


@pytest.mark.asyncio
async def test_status_resolved_in_current_pipeline():
    # сделка 3 в «Партнёры» (pipeline 20); этап «Переговоры» есть в обеих воронках — должна остаться в 20
    lid = next(i for i, l in MOCK.leads.items() if l["pipeline_id"] == 20 and l["status_id"] == 201)
    await ok("update_leads", {"leads": [{"id": lid, "status": "Переговоры"}]})
    assert MOCK.leads[lid]["pipeline_id"] == 20 and MOCK.leads[lid]["status_id"] == 202
    # этап, которого нет в текущей воронке, — ошибка, а не тихий перенос
    err, txt = await call("update_leads", {"leads": [{"id": lid, "status": "Первичный контакт"}]})
    assert err and "текущей воронке" in txt and MOCK.leads[lid]["pipeline_id"] == 20


@pytest.mark.asyncio
async def test_create_dedupe_and_no_retry_on_timeout():
    n0 = len(MOCK.leads)
    a = {"leads": [{"name": "Уникальная сделка X", "price": 1}]}
    d1 = await ok("create_leads", a)
    d2 = await ok("create_leads", a)
    assert d1["created"] == 1 and d2.get("duplicate_call") and len(MOCK.leads) == n0 + 1
    MOCK.fail[("POST", "/leads")] = "timeout"
    try:
        c0 = MOCK.counts.get(("POST", "/leads"), 0)
        d3 = await ok("create_leads", {"leads": [{"name": "Таймаут"}]})
        assert d3["ok"] is False and "мог быть выполнен" in d3["error"]
        assert MOCK.counts[("POST", "/leads")] == c0 + 1  # ровно одна попытка, без повтора
    finally:
        MOCK.fail.clear()


@pytest.mark.asyncio
async def test_partial_failure_reported():
    ids = list(MOCK.leads)[200:260]  # 60 сделок = 2 пачки
    MOCK.fail[("PATCH", "/leads")] = MOCK.counts.get(("PATCH", "/leads"), 0) + 2  # вторая пачка падает
    try:
        d = await confirmed("update_leads", {"leads": [{"id": i, "price": 5} for i in ids]})
    finally:
        MOCK.fail.clear()
    assert d["ok"] is False and d["updated"] == 50 and len(d["failed_ids"]) == 10 and d["op_id"]
    assert all(MOCK.leads[i]["price"] == 5 for i in ids[:50]) and all(MOCK.leads[i]["price"] != 5 for i in ids[50:])


@pytest.mark.asyncio
async def test_phones_are_added_not_replaced():
    await ok("update_contacts", {"contacts": [{"id": 1, "phone": "+7 999 111-22-33"}]})
    phones = [v["value"] for c in MOCK.contacts[1]["custom_fields_values"] if c.get("field_code") == "PHONE"
              for v in c["values"]]
    assert "+79990001122" in phones and "+7 999 111-22-33" in phones
    await ok("update_contacts", {"contacts": [{"id": 1, "phone": "8 (999) 000-11-22"}]})  # тот же номер — не дублируется
    phones = [v["value"] for c in MOCK.contacts[1]["custom_fields_values"] if c.get("field_code") == "PHONE" for v in c["values"]]
    assert len(phones) == 2


@pytest.mark.asyncio
async def test_destructive_admin_blocked_by_default():
    for args in [{"action": "delete", "pipeline": "Партнёры"},
                 ]:
        err, txt = await call("manage_pipeline", args)
        assert err and "MCP_ALLOW_DESTRUCTIVE" in txt
    err, txt = await call("manage_status", {"action": "delete", "pipeline": "Продажи", "status": "Переговоры"})
    assert err and "MCP_ALLOW_DESTRUCTIVE" in txt
    err, txt = await call("manage_custom_field", {"action": "delete", "entity_type": "leads", "field": "Источник"})
    assert err and "MCP_ALLOW_DESTRUCTIVE" in txt
    err, txt = await call("manage_status", {"action": "delete", "pipeline": "Продажи", "status": "won"})
    assert err and "Системные" in txt
    assert not MOCK.deleted


@pytest.mark.asyncio
async def test_enum_update_keeps_existing_options():
    await ok("manage_custom_field", {"action": "update", "entity_type": "leads", "field": "Источник",
                                     "enums": [{"value": "Реклама"}]})
    vals = [e["value"] for e in MOCK.last_cf_patch[0]["enums"]]
    assert "Сайт" in vals and "Звонок" in vals and "Реклама" in vals


@pytest.mark.asyncio
async def test_raw_api_read_only_by_default():
    d = await ok("amocrm_api_request", {"path": "/api/v4/webhooks"})
    assert d["ok"]
    err, txt = await call("amocrm_api_request", {"method": "DELETE", "path": "/api/v4/leads/pipelines/10"})
    assert err  # параметра method нет — запись невозможна
    assert ("pipeline", 10) not in MOCK.deleted


@pytest.mark.asyncio
async def test_unsorted_decline_needs_confirmation():
    d = await ok("process_unsorted", {"uids": ["u1"], "action": "decline"})
    assert d["needs_confirmation"] and "u1" in MOCK.unsorted
    d2 = await ok("process_unsorted", {"uids": ["u1"], "action": "decline", "confirm_token": d["confirm_token"]})
    assert d2["ok"] and "u1" not in MOCK.unsorted and d2["op_id"]


@pytest.mark.asyncio
async def test_unlink_logged_and_undoable():
    d = await ok("unlink_entities", {"entity_type": "leads", "entity_id": 1,
                                     "links": [{"to_entity_type": "contacts", "to_entity_id": 1}]})
    assert MOCK.links[("leads", 1)] == []
    u = await confirmed("undo_change", {"op_id": d["op_id"]})
    assert u["ok"] and MOCK.links[("leads", 1)][0]["metadata"] == {"main_contact": True}


@pytest.mark.asyncio
async def test_missing_ids_change_nothing():
    n = sum(1 for c in MOCK.calls if c[0] == "PATCH")
    err, txt = await call("update_leads", {"leads": [{"id": 1, "price": 3}, {"id": 99999999, "price": 3}]})
    assert err and "не найдены" in txt.lower()
    assert sum(1 for c in MOCK.calls if c[0] == "PATCH") == n


@pytest.mark.asyncio
async def test_write_limit():
    err, txt = await call("update_leads", {"leads": [{"id": i, "price": 1} for i in range(1, 600)]})
    assert err and "не более" in txt


def test_health_deep():
    r = httpx.get(URL + "/health?deep=1").json()
    assert r["audit"] == "ok" and r["allow_destructive"] is False and r["allow_raw_write"] is False


@pytest.mark.asyncio
async def test_destructive_when_enabled_still_guarded():
    from amocrm_mcp.config import cfg
    cfg.allow_destructive = True
    try:
        err, txt = await call("manage_pipeline", {"action": "delete", "pipeline": "Продажи"})
        assert err and "есть сделки" in txt
        MOCK.pipelines.append({"id": 30, "name": "Пустая", "_embedded": {"statuses": [{"id": 301, "name": "Новый"}]}})
        from amocrm_mcp import refs
        refs.invalidate("pipelines")
        d = await ok("manage_pipeline", {"action": "delete", "pipeline": "Пустая"})
        assert d["needs_confirmation"] and ("pipeline", 30) not in MOCK.deleted
        d2 = await ok("manage_pipeline", {"action": "delete", "pipeline": "Пустая", "confirm_token": d["confirm_token"]})
        assert d2["ok"] and ("pipeline", 30) in MOCK.deleted
        f = await ok("manage_custom_field", {"action": "delete", "entity_type": "leads", "field": "Источник"})
        assert f["needs_confirmation"] and f["preview"]["records_with_values"] > 0
        f2 = await ok("manage_custom_field", {"action": "delete", "entity_type": "leads", "field": "Источник",
                                              "confirm_token": f["confirm_token"]})
        assert f2["values_backed_up"] > 0 and ("field", 500) in MOCK.deleted
        log = await ok("get_change_log", {"op_id": f2["op_id"]})
        assert len(log["result"]["values_backup"]) == f2["values_backed_up"]
    finally:
        cfg.allow_destructive = False
        MOCK.pipelines[:] = [p for p in MOCK.pipelines if p["id"] != 30]


@pytest.mark.asyncio
async def test_audit_unwritable_blocks_changes(tmp_path):
    from amocrm_mcp.config import cfg
    old = cfg.audit_dir
    blocker = tmp_path / "file"
    blocker.write_text("x")
    cfg.audit_dir = str(blocker / "sub")  # невозможный путь
    try:
        n = sum(1 for c in MOCK.calls if c[0] in ("PATCH", "POST"))
        err, txt = await call("update_leads", {"leads": [{"id": 3, "price": 42}]})
        assert err and "Журнал изменений недоступен" in txt
        assert sum(1 for c in MOCK.calls if c[0] in ("PATCH", "POST")) == n
    finally:
        cfg.audit_dir = old


@pytest.mark.asyncio
async def test_read_only_tools_unaffected_by_safety():
    d = await ok("search_leads", {"pipeline": ["Продажи"], "limit": 5})
    assert d["count"] == 5
    d = await ok("leads_report", {"group_by": ["status"]})
    assert d["totals"]["count"] > 0


def test_platform_probes_do_not_trigger_oauth():
    # OAuth-обнаружение: 404 без вызова авторизации, чтобы клиент не пытался «обновлять токен»
    for p in ["/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp",
              "/.well-known/oauth-authorization-server", "/.well-known/openid-configuration"]:
        r = httpx.get(URL + p)
        assert r.status_code == 404 and "www-authenticate" not in r.headers, p
    # 401 без ключа: только Basic, без Bearer
    r = httpx.post(URL + "/mcp", json={})
    assert r.status_code == 401 and "bearer" not in r.headers["www-authenticate"].lower()
    # GET-поток в stateless-режиме не держится открытым
    r = httpx.get(URL + "/mcp", headers={"Authorization": "Bearer secret-mcp", "Accept": "text/event-stream"}, timeout=5)
    assert r.status_code == 405 and "POST" in r.headers["allow"]


def test_unknown_protocol_version_tolerated():
    h = {"Authorization": "Bearer secret-mcp", "Content-Type": "application/json",
         "Accept": "application/json, text/event-stream"}
    for ver in ["2099-01-01", "2026-06-01", "garbage"]:
        r = httpx.post(URL + "/mcp", headers={**h, "mcp-protocol-version": ver},
                       json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 200 and '"tools"' in r.text, (ver, r.status_code, r.text[:200])
    r = httpx.post(URL + "/mcp", headers={**h, "mcp-protocol-version": "2025-06-18"},
                   json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 200


# ============================================================ «грязные» данные реальной CRM

@pytest.mark.asyncio
async def test_bad_field_values_do_not_break_listing():
    lid = next(i for i, l in MOCK.leads.items() if l["pipeline_id"] == 20)
    saved = MOCK.leads[lid].get("custom_fields_values")
    MOCK.leads[lid]["custom_fields_values"] = [
        {"field_id": 901, "field_name": "Дата рождения", "field_type": "birthday", "values": [{"value": 253402300800}]},
        {"field_id": 902, "field_name": "Дата приёма", "field_type": "date", "values": [{"value": 1700000000000}]},
        {"field_id": 903, "field_name": "Договор", "field_type": "file", "values": [{"value": {"file_uuid": "x", "file_name": "a.pdf"}}]},
        {"field_id": 904, "field_name": "Юрлицо", "field_type": "legal_entity", "values": [{"value": {"name": "ООО", "inn": "1"}}]},
        {"field_id": 905, "field_name": "Комментарий", "field_type": "text", "values": [{"value": "строка\x0bс\x01мусором"}]},
        {"field_id": 906, "field_name": "Формула", "field_type": "text", "values": [{"value": "=HYPERLINK(\"x\")"}]},
        {"field_id": 907, "field_name": "Пусто", "field_type": "text", "values": None},
    ]
    try:
        d = await ok("search_leads", {"pipeline": ["Партнёры"], "limit": 250})
        assert d["count"] > 0
        it = next(x for x in d["items"] if x["id"] == lid)
        cf = it["custom_fields"]
        assert cf["Дата рождения"] == "253402300800"         # невозможная дата — как есть, без падения
        assert cf["Дата приёма"].startswith("2023-11-1")     # миллисекунды распознаны
        assert cf["Договор"]["file_name"] == "a.pdf"
        for fmt in ("xlsx", "csv"):
            e = await ok("search_leads", {"pipeline": ["Партнёры"], "export_format": fmt})
            assert e.get("url") or e.get("file") or e.get("rows"), e
    finally:
        MOCK.leads[lid]["custom_fields_values"] = saved


def test_formatter_isolates_broken_record():
    from amocrm_mcp.tools.common import safe_formatter

    def boom(x):
        if x["id"] == 2:
            raise KeyError("oops")
        return {"id": x["id"]}
    f = safe_formatter(boom)
    res = [f({"id": 1}), f({"id": 2, "name": "Сделка"}), f({"id": 3})]
    assert res[0] == {"id": 1} and res[2] == {"id": 3}
    assert res[1]["id"] == 2 and res[1]["name"] == "Сделка" and "format_warning" in res[1]


def test_dates_never_raise():
    from amocrm_mcp.timeutil import fmt, fmt_date
    for v in [253402300800, -62135596800, 1700000000000, "abc", 1.5e18, -1, "1700000000"]:
        fmt(v), fmt_date(v)
    assert fmt_date(1700000000000) == fmt_date(1700000000)


def test_export_cells_safe(tmp_path):
    from amocrm_mcp import exports
    from amocrm_mcp.config import cfg
    old = cfg.export_dir
    cfg.export_dir = str(tmp_path)
    try:
        rows = [{"id": 1, "name": "a\x0bb", "custom_fields": {"x": {"a": 1}, "y": [1, {"b": 2}], "z": "=1+1", "n": "-5"}}]
        for fmt in ("xlsx", "csv"):
            exports.save(rows, fmt, "t")
        c = exports._flatten(rows[0])
        assert c["name"] == "a b" and c["z"] == "'=1+1" and c["n"] == "-5"
    finally:
        cfg.export_dir = old


@pytest.mark.asyncio
async def test_listing_stops_by_time_budget():
    from amocrm_mcp.client import amo as client
    import time as _t
    orig = client.list_page
    calls = {"n": 0}

    async def slow(*a, **k):
        calls["n"] += 1
        items, _ = await orig(*a, **k)
        _t.sleep(0.3)
        return items, True  # «бесконечный» список
    client.list_page = slow
    try:
        t0 = _t.monotonic()
        items, truncated = await client.list_all("/leads", "leads", {}, max_items=10**6, limit=5, budget=1)
        assert truncated and _t.monotonic() - t0 < 3 and calls["n"] >= 2
    finally:
        client.list_page = orig


@pytest.mark.asyncio
async def test_unexpected_error_is_readable(monkeypatch):
    from amocrm_mcp import refs

    async def broken(*a, **k):
        raise KeyError("pipelines")
    monkeypatch.setattr(refs, "pipeline_id", broken)
    err, txt = await call("search_leads", {"pipeline": ["Продажи"]})
    assert err and "Внутренняя ошибка коннектора" in txt and "KeyError" in txt


# ============================================================ дни рождения / поиск только по воронке

@pytest.mark.asyncio
async def test_pipeline_only_uses_status_filter():
    n0 = len(MOCK.calls)
    d = await ok("search_leads", {"pipeline": ["Партнёры"], "limit": 5})
    assert d["count"] == 5 and all(x["pipeline_id"] == 20 for x in d["items"])
    qs = [c[2] for c in MOCK.calls[n0:] if c[0] == "GET" and str(c[1]).endswith("/leads")]
    assert qs and not any(any(k.startswith("filter[pipeline_id]") for k in q) for q in qs), qs
    assert all(any(k.startswith("filter[statuses]") for k in q) for q in qs)


@pytest.mark.asyncio
async def test_upcoming_birthdays():
    from datetime import date, timedelta
    from amocrm_mcp.timeutil import now, tz
    from datetime import datetime as _dt
    today = now().date()

    def ts(d):  # полночь по часовому поясу аккаунта, как хранит amoCRM
        return int(_dt(d.year, d.month, d.day, tzinfo=tz()).timestamp())
    people = {
        9101: ("Иванова Анна", ts(date(1990, (today + timedelta(days=3)).month, (today + timedelta(days=3)).day))),
        9102: ("Петров Олег", ts(date(1985, (today + timedelta(days=10)).month, (today + timedelta(days=10)).day))),
        9103: ("Сидоров Иван", ts(date(1980, (today + timedelta(days=60)).month, (today + timedelta(days=60)).day))),
        9104: ("Без даты", None),
        9105: ("Строкой", (today + timedelta(days=5)).strftime("%d.%m.1995")),
    }
    saved = {}
    lids = [i for i, l in MOCK.leads.items() if l["pipeline_id"] == 20 and l["status_id"] == 201][:5]
    for lid, (cid, (nm, bd)) in zip(lids, people.items()):
        cf = [{"field_id": 610, "field_name": "Дата рождения", "field_type": "birthday", "values": [{"value": bd}]}] if bd else []
        MOCK.contacts[cid] = {"id": cid, "name": nm, "custom_fields_values": cf, "_embedded": {"tags": []}}
        saved[lid] = dict(MOCK.leads[lid])
        MOCK.leads[lid]["_embedded"] = {**MOCK.leads[lid]["_embedded"], "contacts": [{"id": cid, "is_main": True}]}
        MOCK.leads[lid]["custom_fields_values"] = [{"field_id": 520, "field_name": "РОП", "field_type": "text", "values": [{"value": "Напольникова"}]}]
    try:
        d = await ok("upcoming_birthdays", {"pipeline": "Партнёры", "status": ["Новый"], "days": 30})
        names = [x["name"] for x in d["items"]]
        assert names == ["Иванова Анна", "Строкой", "Петров Олег"], d
        first = d["items"][0]
        assert first["days_left"] == 3 and first["turns"] == today.year - 1990 + (1 if (today + timedelta(days=3)).year > today.year else 0)
        assert first["lead_fields"]["РОП"] == "Напольникова" and first["contact_id"] == 9101
        assert d["without_birthday_count"] >= 1 and any(x["name"] == "Без даты" for x in d["without_birthday"])
        d3 = await ok("upcoming_birthdays", {"pipeline": "Партнёры", "status": ["Новый"], "exactly_in_days": [3]})
        assert [x["name"] for x in d3["items"]] == ["Иванова Анна"]
    finally:
        for lid, L in saved.items():
            MOCK.leads[lid] = L
        for cid in people:
            MOCK.contacts.pop(cid, None)


def test_birthday_parsing():
    from datetime import date
    from amocrm_mcp.tools.birthdays import _next_occurrence, _parse_birthday
    assert _parse_birthday("05.12.1990") == (5, 12, 1990)
    assert _parse_birthday("1990-12-05") == (5, 12, 1990)
    assert _parse_birthday("05.12") == (5, 12, None)
    assert _parse_birthday("ерунда") is None and _parse_birthday(None) is None
    assert _parse_birthday(253402300800) is None  # невозможная дата
    assert _next_occurrence(29, 2, date(2027, 2, 1)) == date(2027, 2, 28)
    assert _next_occurrence(1, 1, date(2026, 12, 20)) == date(2027, 1, 1)


# ============================================================ ввод в разных написаниях: смысл, а не только «без ошибки»

@pytest.mark.asyncio
async def test_names_in_any_spelling():
    base = (await ok("search_leads", {"pipeline": ["Продажи"], "limit": 250}))["count"]
    for v in ["Продажи", "продажи ", "«Продажи»", "Прадажи", "ПРОДАЖ", ["Продажи"]]:
        d = await ok("search_leads", {"pipeline": v, "limit": 250})
        assert d["count"] == base and all(x["pipeline"] == "Продажи" for x in d["items"]), v
    for v in ["Пaртнёры", "партнеры"]:  # латинская «a», е вместо ё
        d = await ok("search_leads", {"pipeline": v, "limit": 5})
        assert all(x["pipeline"] == "Партнёры" for x in d["items"]), v
    d = await ok("search_leads", {"status": "переговоры", "fetch_all": True})
    assert d["count"] > 0 and all(x["status"] == "Переговоры" for x in d["items"])
    d = await ok("search_leads", {"responsible": "петров", "limit": 5})
    assert all(x["responsible"] == "Иван Петров" for x in d["items"])
    err, txt = await call("search_leads", {"pipeline": "Склад"})
    assert err and "не найден" in txt and "Доступно" in txt


@pytest.mark.asyncio
async def test_status_present_in_one_of_pipelines():
    d = await ok("search_leads", {"pipeline": ["Продажи", "Партнёры"], "status": "Первичный контакт", "fetch_all": True})
    assert d["count"] > 0 and all(x["status"] == "Первичный контакт" for x in d["items"])


@pytest.mark.asyncio
async def test_scalars_strings_money_dates():
    d = await ok("search_leads", {"ids": "1, 2, 3"})
    assert sorted(x["id"] for x in d["items"]) == [1, 2, 3]
    d = await ok("search_leads", {"price_from": "600 000 ₽", "fetch_all": True})
    assert d["count"] > 0 and all(x["price"] >= 600000 for x in d["items"])
    await ok("update_leads", {"leads": {"id": 5, "price": "150 000 ₽"}})
    assert MOCK.leads[5]["price"] == 150000
    await ok("update_leads", {"leads": [{"id": 5, "price": "1,5 млн"}]})
    assert MOCK.leads[5]["price"] == 1500000
    d = await ok("search_leads", {"created_from": "1 января 2026", "created_to": "31.12.26", "limit": 5})
    assert d["count"] > 0
    d = await ok("create_tasks", {"tasks": {"text": "Позвонить клиенту", "entity_type": "leads", "entity_id": 1,
                                            "complete_till": "завтра 15:00", "responsible": "мария"}})
    assert d["created"] == 1


@pytest.mark.asyncio
async def test_custom_field_filters_tolerant():
    a = await ok("search_leads", {"custom_field_equals": {"Источник": "Сайт"}, "fetch_all": True, "max_items": 2000})
    b = await ok("search_leads", {"custom_field_equals": {"источник": "сайт "}, "fetch_all": True, "max_items": 2000})
    c = await ok("search_leads", {"custom_field_equals": {"Источн": ["САЙТ"]}, "fetch_all": True, "max_items": 2000})
    assert a["count"] == b["count"] == c["count"] > 0
    d = await ok("search_leads", {"custom_field_contains": {"Источник": "зво"}, "fetch_all": True, "max_items": 2000})
    assert d["count"] > 0 and all(x["custom_fields"]["Источник"] == "Звонок" for x in d["items"])
    e = await ok("search_leads", {"custom_field_empty": "Комментарий", "limit": 5})
    assert e["count"] == 5
    err, txt = await call("search_leads", {"custom_field_equals": {"Несуществующее": "x"}})
    assert err and "не найдено" in txt


@pytest.mark.asyncio
async def test_raw_api_path_fixed():
    d = await ok("amocrm_api_request", {"path": "/api/v4/pipelines"})
    assert d["ok"] and d["data"]["_embedded"]["pipelines"]
    d = await ok("amocrm_api_request", {"path": "leads/pipelines"})
    assert d["ok"]


@pytest.mark.asyncio
async def test_all_read_tools_survive_corrupted_data():
    import copy
    snap = {k: copy.deepcopy(getattr(MOCK, k)) for k in ("leads", "contacts", "tasks", "notes", "companies")}
    weird = [None, [], "строка", [None, 5, "x"], [{"field_id": 1}], [{"field_id": 2, "field_name": None, "values": None}],
             [{"field_id": 3, "field_name": "Д.Р.", "field_type": "birthday", "values": [{"value": "abc"}, None, 5]}],
             [{"field_id": 4, "field_name": "Сумма", "field_type": "numeric", "values": [{"value": "1 000,5"}]}],
             [{"field_id": 6, "field_name": "Дата", "field_type": "date", "values": [{"value": "2026-12-05T00:00:00+03:00"}]}]]
    try:
        for i, L in list(MOCK.leads.items())[:60]:
            L["custom_fields_values"] = weird[i % len(weird)]
            if i % 7 == 0: L["_embedded"] = None
            if i % 11 == 0: L["name"] = None
            if i % 13 == 0: L["price"] = None
            if i % 17 == 0: L["_embedded"] = {"tags": [None, {"name": None}, {"id": 5}], "contacts": [{"is_main": True}, None]}
            if i % 19 == 0: L["status_id"] = 999999; L["pipeline_id"] = 888
            if i % 29 == 0: L["closed_at"] = 10**13; L["closest_task_at"] = -10**12
        MOCK.contacts[3] = {"id": 3, "name": "Тест\x00\x0b", "custom_fields_values": "bad", "_embedded": {"leads": [None, {"x": 1}]}}
        MOCK.tasks[2] = {"id": 2, "text": None, "complete_till": "завтра", "is_completed": None, "result": "строка", "entity_type": None}
        MOCK.notes[701] = {"id": 701, "entity_id": None, "note_type": "call_in", "params": None}
        calls = [("search_leads", {}), ("search_leads", {"fetch_all": True, "max_items": 2000}),
                 ("search_leads", {"export_format": "xlsx"}), ("search_leads", {"tags": "vip", "fetch_all": True}),
                 ("search_leads", {"custom_field_equals": {"Источник": "Сайт"}, "fetch_all": True}),
                 ("get_lead", {"lead_id": 1, "with_notes": True, "with_tasks": True}), ("get_lead", {"lead_id": 17}),
                 ("search_contacts", {"fetch_all": True}), ("search_contacts", {"export_format": "xlsx"}),
                 ("get_contact", {"contact_id": 3}), ("search_tasks", {"state": "overdue"}), ("tasks_report", {}),
                 ("leads_report", {"group_by": ["status", "month", "tag", "responsible", "loss_reason"]}),
                 ("upcoming_birthdays", {"pipeline": "Продажи", "days": 366}), ("get_notes", {"entity_type": "leads"})]
        for name, args in calls:
            err, d = await call(name, args)
            assert not err, (name, args, d)
    finally:
        for k, v in snap.items():
            setattr(MOCK, k, v)


def test_date_parsing_variants():
    from amocrm_mcp.timeutil import fmt, parse_dmy, to_ts
    assert fmt(to_ts("1 декабря 2025")).startswith("2025-12-01")
    assert fmt(to_ts("31.12.26")).startswith("2026-12-31")
    assert fmt(to_ts("05/12/2026")).startswith("2026-12-05")
    assert fmt(to_ts("December 5, 2026")).startswith("2026-12-05")
    assert to_ts("завтра 15:00") > to_ts("завтра")
    assert to_ts("через 3 дня") > to_ts("завтра")
    assert parse_dmy("5 декабря 1990 г.") == (5, 12, 1990) and parse_dmy("31.02.2000") is None
    with pytest.raises(ValueError):
        to_ts("когда-нибудь")


def test_money_and_lists():
    from amocrm_mcp.types import as_list, parse_money
    assert parse_money("150 000 ₽") == 150000 and parse_money("1 500,50") == 1501 and parse_money("1,5 млн") == 1500000
    assert parse_money("2.5к") == 2500 and parse_money(1999.6) == 2000 and parse_money("1.500.000") == 1500000
    assert as_list("a") == ["a"] and as_list("1, 2;3") == ["1", "2", "3"] and as_list('["x","y"]') == ["x", "y"]
    assert as_list({"id": 1}) == [{"id": 1}] and as_list(None) is None


def test_phone_query_normalized():
    from amocrm_mcp.tools.contacts import phone_query
    assert phone_query("+7 (999) 000-11-22") == phone_query("8 999 000 11 22") == "9990001122"
    assert phone_query("Иванов") is None and phone_query("ivan@mail.ru") is None


@pytest.mark.asyncio
async def test_admin_requires_exact_names():
    from amocrm_mcp.config import cfg
    cfg.allow_destructive = True
    n_del = len(MOCK.deleted)
    try:
        for args in [{"action": "delete", "pipeline": "Партн"}, {"action": "update", "pipeline": "Прадажи", "name": "X"}]:
            err, txt = await call("manage_pipeline", args)
            assert err and "точное название" in txt, txt
        err, txt = await call("manage_custom_field", {"action": "delete", "entity_type": "leads", "field": "Источн"})
        assert err and "точное название" in txt
        err, txt = await call("manage_status", {"action": "delete", "pipeline": "Продажи", "status": "Перег"})
        assert err and "точное название" in txt
        assert len(MOCK.deleted) == n_del
    finally:
        cfg.allow_destructive = False



# ============================================================ стабильность для платформы (регрессия прошлых сбоев)

@pytest.mark.asyncio
async def test_errors_are_soft_not_protocol_failures():
    """Ошибки «не найдено», неверные аргументы, сбой amoCRM — обычный ответ ok=false, а не isError:
    раньше серия таких ошибок заставляла GigaCowork снимать инструменты («Unknown tool») и отвечать 503."""
    cases = [("search_leads", {"pipeline": "Склад"}), ("get_lead", {"lead_id": 99999999}),
             ("search_leads", {"limit": "много"}), ("search_leads", {"created_from": "когда-нибудь"}),
             ("update_leads", {"leads": [{"id": 1, "status": "Нет такого"}]})]
    for name, args in cases:
        r = await call_raw(name, args)
        assert not r.isError, (name, r.content[0].text)
        d = json.loads(r.content[0].text)
        assert d["ok"] is False and d["error"] and d["error_kind"] and d["hint"], d
    MOCK.fail[("GET", "/leads")] = "502"
    try:
        r = await call_raw("search_leads", {"limit": 1})
        d = json.loads(r.content[0].text)
        assert not r.isError and d["ok"] is False and d["error_kind"] == "amocrm_unavailable"
    finally:
        MOCK.fail.clear()


@pytest.mark.asyncio
async def test_tool_names_any_spelling():
    for name in ["search-leads", "Search_Leads", "amocrm__search_leads", "mcp-amocrm-search-leads", "amocrm.search-leads"]:
        r = await call_raw(name, {"limit": 2})
        assert not r.isError, (name, r.content[0].text)
        d = json.loads(r.content[0].text)
        assert d.get("count") == 2, (name, d)
    r = await call_raw("bulk-update-leads", {"changes": {}})  # не должен «съехать» на update_leads
    d = json.loads(r.content[0].text)
    assert d["ok"] is False and "changes" in d["error"]
    r = await call_raw("nonexistent-tool", {})
    d = json.loads(r.content[0].text)
    assert not r.isError and d["ok"] is False and "search_leads" in d["error"]


@pytest.mark.asyncio
async def test_after_list_tools_tolerant_args_still_work():
    """Платформа всегда сначала запрашивает список инструментов — терпимый ввод должен работать и после этого."""
    r = await call_raw("search_leads", {"pipeline": "продажи", "status": "переговоры", "ids": None, "limit": "5"})
    d = json.loads(r.content[0].text)
    assert not r.isError and d["count"] == 5, d


@pytest.mark.asyncio
async def test_series_of_calls_stays_healthy():
    """30 вызовов подряд вперемешку с ошибками: ни одного isError, сервер отвечает на /health."""
    for i in range(30):
        args = {"limit": 1} if i % 3 else {"pipeline": "Нет такой"}
        r = await call_raw("search_leads", args, list_first=(i % 5 == 0))
        assert not r.isError
    assert httpx.get(URL + "/health").json()["ok"]


def test_big_response_is_valid_json():
    from amocrm_mcp.core import MAX_CHARS, out
    s = out({"data": "x" * (MAX_CHARS + 1000)})
    d = json.loads(s)
    assert d["truncated"] and len(s) <= MAX_CHARS + 500
    s = out({"items": [{"t": "y" * 1000} for _ in range(500)]})
    d = json.loads(s)
    assert d["truncated"] and d["returned"] < 500
