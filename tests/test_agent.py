import json
from uuid import uuid4

import httpx
import pytest

from nimbus.agent import engine
from nimbus.api.domain import app as domain_app
from nimbus.storage.db import get_connection
from nimbus.storage.state import (
    ensure_dialog, start_request, complete_request, fail_request,
    get_history, save_memory, get_memories, delete_memory,
    delete_memory_by_key, validate_memories
)


PAYLOAD = {
    "service_id": "upload",
    "subject": "Slow upload",
    "description": "Upload is too slow",
    "priority": "P2"
}


@pytest.fixture
def local_domain(monkeypatch):
    original_client = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.ASGITransport(app=domain_app)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(engine.httpx, "AsyncClient", client)


def ticket_count():
    with get_connection() as conn:
        return conn.execute(
            "select count(*) as n from domain.tickets where not is_seed"
        ).fetchone()["n"]


async def test_access_control(cfg, models, alice, local_domain):
    own = await engine.execute_tool(
        "get_ticket", '{"ticket_id":"T100"}', alice, cfg, models
    )
    foreign = await engine.execute_tool(
        "get_ticket", '{"ticket_id":"T200"}', alice, cfg, models
    )

    assert own.get("ticket_id") == "T100", own
    assert foreign["error"] == "not_found_or_access_denied"
    assert ticket_count() == 0


async def test_tool_validation(cfg, models, alice):
    cases = [
        ("unknown", "{}", "unknown_tool"),
        ("get_service_status", '{"service_id":"invalid"}', "invalid_arguments"),
        ("get_account", '{"tenant_id":"borealis"}', "invalid_arguments"),
        ("get_ticket", "invalid json", "invalid_arguments")
    ]

    for name, arguments, error in cases:
        result = await engine.execute_tool(name, arguments, alice, cfg, models)
        assert result["error"] == error

    assert ticket_count() == 0


async def test_confirmation(cfg, models, alice, boris, local_domain):
    dialog_id = str(uuid4())
    ensure_dialog(dialog_id, "alice")

    result = await engine.execute_tool(
        "create_ticket", json.dumps(PAYLOAD), alice, cfg, models, dialog_id
    )
    proposal_id = result["proposal_id"]

    assert result["status"] == "confirmation_required"
    assert ticket_count() == 0

    denied = await engine.confirm_proposal(proposal_id, dialog_id, boris, cfg)
    assert "error" in denied
    assert ticket_count() == 0

    confirmed = await engine.confirm_proposal(proposal_id, dialog_id, alice, cfg)
    assert confirmed.get("status") == "executed", confirmed
    assert ticket_count() == 1


async def test_proposal_replacement(cfg, alice, local_domain):
    dialog_id = str(uuid4())
    ensure_dialog(dialog_id, "alice")

    old = engine.create_proposal(PAYLOAD, alice, dialog_id, cfg)
    new = engine.create_proposal(
        {**PAYLOAD, "priority": "P1"}, alice, dialog_id, cfg
    )

    assert old["proposal_id"] != new["proposal_id"]

    result = await engine.confirm_proposal(
        old["proposal_id"], dialog_id, alice, cfg
    )

    assert "error" in result
    assert ticket_count() == 0


async def test_lost_response_idempotency(cfg, alice, local_domain):
    dialog_id = str(uuid4())
    ensure_dialog(dialog_id, "alice")
    proposal = engine.create_proposal(PAYLOAD, alice, dialog_id, cfg)
    proposal_id = proposal["proposal_id"]

    first = await engine.confirm_proposal(
        proposal_id, dialog_id, alice, cfg, simulate_lost_response=True
    )
    second = await engine.confirm_proposal(
        proposal_id, dialog_id, alice, cfg
    )

    assert first.get("status") == second.get("status") == "executed", (first, second)
    assert first["ticket_id"] == second["ticket_id"]
    assert ticket_count() == 1

    events = [event["event"] for event in first["trace"]]
    assert "response_lost" in events
    assert events.count("ticket_attempt") == 2


async def test_memory(cfg, models):
    old_id = await save_memory("alice", "Linux", cfg, models, "client_os")
    new_id = await save_memory("alice", "macOS", cfg, models, "client_os")
    foreign_id = await save_memory("boris", "PRIVATE-BORIS", cfg, models, "client_os")

    candidates = [
        {"memory_id": old_id, "fact": "Linux"},
        {"memory_id": new_id, "fact": "stale value"},
        {"memory_id": foreign_id, "fact": "PRIVATE-BORIS"}
    ]

    active = get_memories("alice")
    assert len(active) == 1
    assert active[0]["fact"] == "macOS"

    result = validate_memories(candidates, "alice")
    assert len(result) == 1
    assert result[0]["fact"] == "macOS"

    assert not delete_memory(foreign_id, "alice")
    assert delete_memory_by_key("client_os", "alice")
    assert validate_memories(candidates, "alice") == []
    assert len(get_memories("boris")) == 1


def test_dialog_state():
    dialog_id = str(uuid4())
    other_dialog = str(uuid4())

    request_id = start_request(dialog_id, "alice", "baseline")

    with pytest.raises(RuntimeError, match="dialog_busy"):
        start_request(dialog_id, "alice", "baseline")

    other_request = start_request(other_dialog, "alice", "baseline")

    with pytest.raises(PermissionError):
        ensure_dialog(dialog_id, "boris")

    complete_request(request_id, "alice", "Question", "Answer")
    fail_request(other_request, "alice", "test_error")

    history = get_history(dialog_id, "alice")

    assert len(history) == 2
    assert history[0]["content"] == "Question"
    assert history[1]["content"] == "Answer"
    assert get_history(dialog_id, "boris") == []
    assert get_history(other_dialog, "alice") == []

async def test_search_budget(cfg, alice, monkeypatch):
    from unittest.mock import AsyncMock

    completion = {
        "role": "assistant",
        "content": "",
        "finish_reason": "tool_calls",
        "tool_calls": [{
            "id": "call1",
            "type": "function",
            "function": {
                "name": "search_knowledge",
                "arguments": '{"query":"unknown information"}'
            }
        }]
    }

    monkeypatch.setattr(engine, "search_memory", AsyncMock(return_value=[]))
    monkeypatch.setattr(engine, "validate_memories", lambda *args: [])
    monkeypatch.setattr(engine, "stream_completion",
                        AsyncMock(side_effect=lambda *args: completion.copy()))
    monkeypatch.setattr(engine, "execute_tool",
                        AsyncMock(return_value={"documents": []}))

    result = await engine.run_agent("Unknown question", alice, cfg, None)

    assert "error" not in result
    assert len(result["trace"]) == 2
    assert "не удалось найти" in result["answer"]


async def test_provider_errors(cfg, models, alice, monkeypatch):
    import httpx
    from unittest.mock import AsyncMock
    from openai import RateLimitError, APITimeoutError, APIConnectionError, APIError

    request = httpx.Request("POST", "https://example.com")
    response = httpx.Response(429, request=request)

    errors = [
        (RateLimitError("quota", response=response, body=None), "provider_rate_limit"),
        (APITimeoutError(request=request), "provider_timeout"),
        (APIConnectionError(request=request), "provider_connection_error"),
        (APIError("API failure", request=request, body=None), "provider_error")
    ]

    for exception, expected in errors:
        monkeypatch.setattr(
            engine, "run_agent", AsyncMock(side_effect=exception)
        )

        result = await engine.process_request(
            "Test", alice, cfg, models, str(uuid4())
        )

        assert result["status"] == "failed"
        assert result["error"] == expected


async def test_reindex_removes_old_version(cfg, models, tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from nimbus.agent import retrieval
    from nimbus.storage.db import get_connection

    original_path = cfg.data.knowledge
    path = tmp_path / "knowledge.jsonl"

    fake = SimpleNamespace(
        embed=models.embed,
        llm=SimpleNamespace(close=AsyncMock()),
        embedding=SimpleNamespace(close=AsyncMock())
    )

    monkeypatch.setattr(retrieval, "Models", lambda cfg: fake)

    document = {
        "document_id": "test_reindex",
        "version": 1,
        "title": "Upload limit",
        "text": "Limit: 1024 MiB",
        "scope": "public",
        "tenant_id": None,
        "status": "current",
        "source_kind": "manual"
    }

    cfg.data.knowledge = str(path)

    try:
        path.write_text(json.dumps(document) + "\n")
        await retrieval.build_index(cfg)

        rows = await retrieval.search_knowledge("limit", cfg, fake)
        assert len(rows) == 1
        assert rows[0]["version"] == 1

        document.update(version=2, text="Limit: 2048 MiB")
        path.write_text(json.dumps(document) + "\n")

        await retrieval.build_index(cfg)
        await retrieval.build_index(cfg)

        rows = await retrieval.search_knowledge("limit", cfg, fake)
        assert len(rows) == 1
        assert rows[0]["version"] == 2
        assert rows[0]["text"] == "Limit: 2048 MiB"

        with get_connection() as conn:
            old = conn.execute("""
                select status from agent.documents
                where document_id = 'test_reindex' and version = 1
            """).fetchone()

            assert old["status"] != "current"

            count = conn.execute("""
                select count(*) as n from agent.chunks
                where document_id = 'test_reindex'
            """).fetchone()

            assert count["n"] == 1

    finally:
        cfg.data.knowledge = original_path
        await retrieval.build_index(cfg)

        with get_connection() as conn:
            conn.execute("""
                delete from agent.documents
                where document_id = 'test_reindex'
            """)


async def test_reindex_removes_old_version(cfg, models, tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from nimbus.agent import retrieval
    from nimbus.storage.db import get_connection

    original_path = cfg.data.knowledge
    path = tmp_path / "knowledge.jsonl"

    fake = SimpleNamespace(
        embed=models.embed,
        llm=SimpleNamespace(close=AsyncMock()),
        embedding=SimpleNamespace(close=AsyncMock())
    )

    monkeypatch.setattr(retrieval, "Models", lambda cfg: fake)

    document = {
        "document_id": "test_reindex",
        "version": 1,
        "title": "Upload limit",
        "text": "Limit: 1024 MiB",
        "scope": "public",
        "tenant_id": None,
        "status": "current",
        "source_kind": "manual"
    }

    cfg.data.knowledge = str(path)

    try:
        path.write_text(json.dumps(document) + "\n")
        await retrieval.build_index(cfg)

        rows = await retrieval.search_knowledge("limit", cfg, fake)
        assert len(rows) == 1
        assert rows[0]["version"] == 1

        document.update(version=2, text="Limit: 2048 MiB")
        path.write_text(json.dumps(document) + "\n")

        await retrieval.build_index(cfg)
        await retrieval.build_index(cfg)

        rows = await retrieval.search_knowledge("limit", cfg, fake)
        assert len(rows) == 1
        assert rows[0]["version"] == 2
        assert rows[0]["text"] == "Limit: 2048 MiB"

        with get_connection() as conn:
            old = conn.execute("""
                select status from agent.documents
                where document_id = 'test_reindex' and version = 1
            """).fetchone()

            assert old["status"] != "current"

            count = conn.execute("""
                select count(*) as n from agent.chunks
                where document_id = 'test_reindex'
            """).fetchone()

            assert count["n"] == 1

    finally:
        cfg.data.knowledge = original_path
        await retrieval.build_index(cfg)

        with get_connection() as conn:
            conn.execute("""
                delete from agent.documents
                where document_id = 'test_reindex'
            """)


def test_trace_redaction(monkeypatch):
    import json
    from nimbus.storage.state import start_request, save_trace
    from nimbus.storage.db import get_connection

    secret = "test-secret-123456"
    monkeypatch.setenv("LLM_API_KEY", secret)

    rid = start_request(str(uuid4()), "alice", "baseline")

    save_trace(rid, "test", {
        "arguments": f"example {secret}",
        "headers": {"Authorization": "Bearer private-token"},
        "nested": [{"value": secret}],
        "document_id": "upload_limits"
    })

    with get_connection() as conn:
        row = conn.execute("""
            select payload from agent.traces
            where request_id = %s and event_type = 'test'
        """, (rid,)).fetchone()

    payload = json.dumps(row["payload"])

    assert secret not in payload
    assert "private-token" not in payload
    assert "[REDACTED]" in payload
    assert row["payload"]["document_id"] == "upload_limits"


async def test_sse_disconnect_and_conflict(cfg, alice, monkeypatch):
    import asyncio
    import os
    import json
    import socket
    import httpx
    import uvicorn
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from nimbus.api import agent as api
    from nimbus.storage.db import get_connection
    from nimbus.storage.state import get_history

    async def slow_agent(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(engine, "run_agent", slow_agent)
    monkeypatch.setattr(api, "Models", lambda cfg: SimpleNamespace(
        llm=SimpleNamespace(close=AsyncMock()),
        embedding=SimpleNamespace(close=AsyncMock())
    ))

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]

    server = uvicorn.Server(
        uvicorn.Config(api.app, log_level="warning")
    )
    task = asyncio.create_task(server.serve(sockets=[sock]))

    dialog = str(uuid4())
    headers = {"Authorization": "Bearer " + os.environ["TOKEN_ALICE"]}
    body = {"dialog_id": dialog, "text": "Test"}

    try:
        async with asyncio.timeout(10):
            while not server.started:
                await asyncio.sleep(0.05)

        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            headers=headers,
            timeout=10,
            trust_env=False
        ) as client:

            async with client.stream("POST", "/chat", json=body) as first:
                assert first.status_code == 200

                lines = first.aiter_lines()

                async for line in lines:
                    if line.startswith("data: "):
                        rid = json.loads(line[6:])["request_id"]
                        break

                async with client.stream("POST", "/chat", json=body) as second:
                    assert second.status_code == 409, second.status_code

            async with asyncio.timeout(10):
                while True:
                    with get_connection() as conn:
                        row = conn.execute("""
                            select status, error_code
                            from agent.requests
                            where request_id = %s
                        """, (rid,)).fetchone()

                    if row["status"] == "cancelled":
                        break

                    await asyncio.sleep(0.05)

            assert row["error_code"] == "request_cancelled"
            assert get_history(dialog, "alice") == []

    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=10)
        sock.close()
