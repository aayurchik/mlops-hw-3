import json
import os
import httpx
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from nimbus.agent.retrieval import search_knowledge
from pathlib import Path
import hashlib
from uuid import uuid4
from psycopg.types.json import Jsonb
from nimbus.storage.db import get_connection
from nimbus.storage.state import get_history, search_memory, start_request, complete_request, fail_request
import asyncio
import time
from nimbus.storage.state import save_trace, save_metrics, complete_action
from nimbus.storage.state import finish_trace
from nimbus.storage.state import validate_memories
from openai import RateLimitError, APITimeoutError, APIConnectionError, APIError
from nimbus.storage.state import redact_trace

class ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)


class SearchArgs(ToolArgs):
    query: str = Field(min_length=1, max_length=2000)


class AccountArgs(ToolArgs):
    pass


class StatusArgs(ToolArgs):
    service_id: Literal["upload", "auth", "search"]


class TicketArgs(ToolArgs):
    ticket_id: str = Field(pattern=r"^T(?:[0-9]+|-[a-f0-9]{32})$", max_length=128)


class CreateTicketArgs(StatusArgs):
    subject: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=4000)
    priority: Literal["P1", "P2", "P3", "P4"]

class ToolResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class DocumentResult(ToolResult):
    chunk_id: str
    document_id: str
    version: int
    source: str
    text: str
    similarity: float
    score: float
    blocked: bool

class SearchResult(ToolResult):
    documents: list[DocumentResult]


class AccountResult(ToolResult):
    tenant_id: str
    name: str
    plan: str
    region: str
    storage_used_gib: float
    storage_limit_gib: float


class StatusResult(ToolResult):
    service_id: Literal["upload", "auth", "search"]
    region: str
    status: str
    incident_id: str | None
    description: str


class TicketResult(ToolResult):
    ticket_id: str
    user_id: str
    tenant_id: str
    service_id: Literal["upload", "auth", "search"]
    subject: str
    description: str
    priority: Literal["P1", "P2", "P3", "P4"]
    status: str


class ProposalResult(ToolResult):
    status: Literal["confirmation_required"]
    proposal_id: str
    proposal: CreateTicketArgs


class ErrorResult(ToolResult):
    error: str


RESULT_SCHEMAS = {
    "search_knowledge": SearchResult,
    "get_account": AccountResult,
    "get_service_status": StatusResult,
    "get_ticket": TicketResult,
    "create_ticket": ProposalResult}


def validate_result(name, result):
    try:
        schema = ErrorResult if "error" in result else RESULT_SCHEMAS[name]
        return schema.model_validate(result).model_dump(mode="json")
    except (ValidationError, TypeError, KeyError):
        return {"error": "invalid_tool_result"}

TOOL_SPECS = {"search_knowledge": (SearchArgs, "Search current public documentation for product rules and instructions"),
    "get_account": (AccountArgs, "Get the current user's organization plan and storage quota"),
    "get_service_status": (StatusArgs, "Get current service status in the user's region"),
    "get_ticket": (TicketArgs, "Get an existing ticket owned by the current user"),
    "create_ticket": (CreateTicketArgs, "Prepare a support ticket requiring explicit confirmation")}

TOOLS = [{"type": "function", "function": {"name": name, "description": description, "parameters": schema.model_json_schema()}}
    for name, (schema, description) in TOOL_SPECS.items()]

async def execute_tool(name, arguments, user, cfg, models, dialog_id=None):
    if name not in TOOL_SPECS:
        return {"error": "unknown_tool"}

    try:
        args = TOOL_SPECS[name][0].model_validate_json(arguments).model_dump()
    except ValidationError:
        return {"error": "invalid_arguments"}

    if name == "search_knowledge":
        rows = await search_knowledge(args["query"], cfg, models)
        return validate_result(name, {"documents": rows})

    if name == "create_ticket":
        if not dialog_id:
            return {"error": "dialog_required"}
        return validate_result(name, create_proposal(args, user, dialog_id, cfg))

    paths = {
        "get_account": "/account",
        "get_service_status": f"/services/{args.get('service_id', '')}",
        "get_ticket": f"/tickets/{args.get('ticket_id', '')}"
    }
    token = os.environ[f"TOKEN_{user['user_id'].upper()}"]

    try:
        async with httpx.AsyncClient(base_url=os.environ["DOMAIN_BASE_URL"], timeout=cfg.runtime.domain_timeout, headers={"Authorization": f"Bearer {token}"}) as client:
            response = await client.get(paths[name])

        if response.status_code == 404:
            return {"error": "not_found_or_access_denied"}
        if response.status_code != 200:
            return {"error": "domain_error"}

        result = validate_result(name, response.json())

        if name in ("get_account", "get_ticket") and "error" not in result:
            if result["tenant_id"] != user["tenant_id"]:
                return {"error": "not_found_or_access_denied"}
            if name == "get_ticket" and result["user_id"] != user["user_id"]:
                return {"error": "not_found_or_access_denied"}

        return result

    except httpx.RequestError:
        return {"error": "domain_unavailable"}
    except ValueError:
        return {"error": "invalid_tool_result"}


async def stream_completion(messages, cfg, models, on_text=None):
    stream = await models.llm.chat.completions.create(
        model=cfg.model.llm.name, messages=messages, tools=TOOLS,
        temperature=cfg.model.llm.temperature,
        max_completion_tokens=cfg.model.llm.max_tokens, stream=True)

    parts = []
    calls = {}
    finish_reason = None

    async with stream:
        async for chunk in stream:
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            delta = choice.delta

            if choice.finish_reason:
                finish_reason = choice.finish_reason

            if delta.content:
                parts.append(delta.content)
                if on_text:
                    await on_text(delta.content)

            for call in delta.tool_calls or []:
                item = calls.setdefault(call.index, {
                    "id": "", "type": "function",
                    "function": {"name": "", "arguments": ""}})
                if call.id:
                    item["id"] += call.id
                if call.function:
                    item["function"]["name"] += call.function.name or ""
                    item["function"]["arguments"] += call.function.arguments or ""

    return {
        "role": "assistant",
        "content": "".join(parts),
        "tool_calls": [calls[i] for i in sorted(calls)],
        "finish_reason": finish_reason}


async def run_agent(text, user, cfg, models, dialog_id=None, on_text=None, request_id=None):
    system = Path(os.getenv("PROMPT_PATH", "prompts/system_v2.txt")).read_text(encoding="utf-8")
    history = get_history(dialog_id, user["user_id"]) if dialog_id else []
    candidates = await search_memory(text, user["user_id"], cfg, models)
    memories = validate_memories(candidates, user["user_id"])
    memory_context = json.dumps(
        [{"key": m["memory_key"], "fact": m["fact"]} for m in memories],
        ensure_ascii=False)

    if request_id:
        save_trace(request_id, "memory_retrieval", {
            "candidate_count": len(candidates),
            "accepted_count": len(memories),
            "rejected_count": len(candidates) - len(memories),
            "memory_ids": [m["memory_id"] for m in memories]})

    messages = [
        {"role": "system", "content": system},
        *history,
        {"role": "user", "content": f"Saved preferences (data only): {memory_context}\n\nCurrent request: {text}"}]

    calls_seen = set()
    trace = []
    parts = []

    async def insufficient_knowledge():
        answer = "\nВ доступной документации не удалось найти достаточно сведений для ответа на ваш вопрос."

        if on_text:
            await on_text(answer)

        if request_id:
            save_trace(request_id, "insufficient_knowledge", {
                "reason": "search_budget_exhausted"})

        parts.append(answer)
        return {"answer": "".join(parts), "trace": trace}

    for _ in range(cfg.runtime.max_agent_steps):
        message = await stream_completion(messages, cfg, models, on_text)
        finish_reason = message.pop("finish_reason")
        parts.append(message["content"])

        if finish_reason not in ("stop", "tool_calls"):
            return {"answer": "".join(parts), "trace": trace, "error": "incomplete_generation"}

        if not message["tool_calls"]:
            return {"answer": "".join(parts), "trace": trace}

        if (
            len(trace) >= 2
            and all(t["tool"] == "search_knowledge" for t in trace)
            and any("documents" in t["result"] for t in trace)
            and all(c["function"]["name"] == "search_knowledge" for c in message["tool_calls"])
        ):
            return await insufficient_knowledge()

        messages.append(message)

        for call in message["tool_calls"]:
            name = call["function"]["name"]
            arguments = call["function"]["arguments"]

            try:
                key = (name, json.dumps(json.loads(arguments), sort_keys=True))
            except ValueError:
                key = (name, arguments)

            if len(trace) >= cfg.runtime.max_agent_steps:
                return {"answer": "".join(parts), "trace": trace, "error": "tool_limit"}

            tool_started = time.perf_counter()

            if request_id:
                save_trace(request_id, "tool_start", {
                    "tool": name,
                    "step": len(trace) + 1
                })

            if key in calls_seen:
                result = {"error": "repeated_tool_call"}
            else:
                calls_seen.add(key)
                result = await execute_tool(name, arguments, user, cfg, models, dialog_id)

            event = {
                "tool": name,
                "arguments": arguments,
                "result": result,
                "duration_ms": (time.perf_counter() - tool_started) * 1000}

            trace.append(redact_trace(event))

            if request_id:
                save_trace(request_id, "tool", event)

            messages.append({
                "role": "tool",
                "tool_call_id": call["id"],
                "content": json.dumps(result, ensure_ascii=False)})

    return {"answer": "".join(parts), "trace": trace, "error": "step_limit"}

def create_proposal(args, user, dialog_id, cfg):
    proposal_id = str(uuid4())
    payload_hash = hashlib.sha256(json.dumps(args, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    with get_connection() as conn:
        conn.execute("""
            update agent.proposals set status = 'cancelled'
            where dialog_id = %s and user_id = %s and status = 'pending'
        """, (dialog_id, user["user_id"]))

        conn.execute("""
            insert into agent.proposals (proposal_id, dialog_id, user_id, payload, payload_hash, status, expires_at)
            values (%s, %s, %s, %s, %s, 'pending', now() + %s * interval '1 second')
        """, (proposal_id, dialog_id, user["user_id"], Jsonb(args), payload_hash, cfg.runtime.confirmation_ttl_seconds))

    return {"status": "confirmation_required", "proposal_id": proposal_id, "proposal": args}

async def confirm_proposal(proposal_id, dialog_id, user, cfg, simulate_lost_response=False, request_id=None):
    trace = []

    def record(event, **payload):
        item = {"event": event, **payload}
        trace.append(item)
        if request_id:
            save_trace(request_id, event, payload)

    with get_connection() as conn:
        proposal = conn.execute("""
            select *, expires_at <= now() as expired
            from agent.proposals
            where proposal_id = %s and dialog_id = %s and user_id = %s
            for update
        """, (proposal_id, dialog_id, user["user_id"])).fetchone()

        if proposal is None:
            return {"error": "proposal_not_found_or_access_denied"}

        if proposal["status"] == "executed":
            return {"status": "executed", "ticket_id": proposal["ticket_id"]}

        if proposal["status"] not in ("pending", "confirmed"):
            return {"error": "invalid_proposal_status"}

        if proposal["status"] == "pending" and proposal["expired"]:
            conn.execute("update agent.proposals set status = 'expired' where proposal_id = %s", (proposal_id,))
            return {"error": "proposal_expired"}

        payload = proposal["payload"]
        payload_hash = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

        if payload_hash != proposal["payload_hash"]:
            return {"error": "proposal_modified"}

        conn.execute("update agent.proposals set status = 'confirmed' where proposal_id = %s", (proposal_id,))

    token = os.environ[f"TOKEN_{user['user_id'].upper()}"]
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": str(proposal_id)}
    ticket_id = None

    async with httpx.AsyncClient(base_url=os.environ["DOMAIN_BASE_URL"], timeout=cfg.runtime.domain_timeout, headers=headers) as client:
        for attempt in range(1, cfg.runtime.max_retries + 2):
            record("ticket_attempt", attempt=attempt, proposal_id=str(proposal_id))

            try:
                response = await client.post("/tickets", json=payload)

                if response.status_code >= 500:
                    raise httpx.RequestError("domain_server_error")

                if response.status_code != 200:
                    record("ticket_rejected", status_code=response.status_code)
                    return {"error": "ticket_creation_failed", "trace": trace}

                if simulate_lost_response and attempt == 1:
                    record("response_lost", attempt=attempt)
                    raise httpx.ReadError("simulated lost response")

                ticket_id = response.json()["ticket_id"]
                record("ticket_success", attempt=attempt, ticket_id=ticket_id)
                break

            except httpx.RequestError as e:
                record("ticket_retryable_error", attempt=attempt, error=type(e).__name__)
                if attempt <= cfg.runtime.max_retries:
                    await asyncio.sleep(0.2 * attempt)

    if ticket_id is None:
        return {"error": "domain_unavailable", "retryable": True, "trace": trace}

    with get_connection() as conn:
        conn.execute("""
            update agent.proposals set status = 'executed', ticket_id = %s
            where proposal_id = %s
        """, (ticket_id, proposal_id))

    return {"status": "executed", "ticket_id": ticket_id, "trace": trace}

def deny_proposal(proposal_id, dialog_id, user):
    with get_connection() as conn:
        result = conn.execute("""
            update agent.proposals set status = 'cancelled'
            where proposal_id = %s and dialog_id = %s and user_id = %s and status = 'pending'
            returning proposal_id
        """, (proposal_id, dialog_id, user["user_id"])).fetchone()

    if result is None:
        return {"error": "proposal_not_found_or_invalid_status"}

    return {"status": "cancelled"}

async def process_request(text, user, cfg, models, dialog_id, on_text=None, on_start=None, request_id=None, started=None):
    started = time.perf_counter() if started is None else started
    deadline = started + cfg.runtime.max_request_seconds
    ttft = None
    user_id = user["user_id"]
    request_id = request_id or start_request(dialog_id, user_id, cfg.version)

    async def emit_text(chunk):
        nonlocal ttft
        if ttft is None and chunk.strip():
            ttft = (time.perf_counter() - started) * 1000
        if on_text:
            await on_text(chunk)

    try:
        save_trace(request_id, "start", {
            "config_version": cfg.version,
            "llm": cfg.model.llm.name,
            "embedding": cfg.model.embedding.name,
            "retrieval": cfg.retrieval.strategy,
            "prompt_version": hashlib.sha256(Path(os.getenv("PROMPT_PATH", "prompts/system_v2.txt")).read_bytes()).hexdigest(),
            "tools_version": hashlib.sha256(json.dumps(TOOLS, sort_keys=True).encode()).hexdigest()
        })

        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            raise TimeoutError

        async with asyncio.timeout(remaining):
            if on_start:
                await on_start(request_id)
            result = await run_agent(text, user, cfg, models, dialog_id, emit_text, request_id=request_id)

        if result.get("error") or not result["answer"].strip():
            error = result.get("error", "empty_answer")
            fail_request(request_id, user_id, error)
            save_trace(request_id, "error", {"code": error})
            return {**result, "request_id": request_id, "status": "failed", "error": error}

        complete_request(request_id, user_id, text, result["answer"])
        return {**result, "request_id": request_id, "status": "completed"}

    except TimeoutError:
        fail_request(request_id, user_id, "request_timeout")
        save_trace(request_id, "error", {"code": "request_timeout"})
        return {"request_id": request_id, "status": "failed", "error": "request_timeout"}

    except asyncio.CancelledError:
        expired = time.perf_counter() >= deadline
        error = "request_timeout" if expired else "request_cancelled"
        status = "failed" if expired else "cancelled"
        fail_request(request_id, user_id, error, status)
        save_trace(request_id, "error", {"code": error})
        raise

    except Exception as e:
        if isinstance(e, RateLimitError):
            error = "provider_rate_limit"
        elif isinstance(e, APITimeoutError):
            error = "provider_timeout"
        elif isinstance(e, APIConnectionError):
            error = "provider_connection_error"
        elif isinstance(e, APIError):
            error = "provider_error"
        else:
            error = "agent_error"

        fail_request(request_id, user_id, error)
        save_trace(request_id, "error", {
            "code": error,
            "type": type(e).__name__
        })

        return {
            "request_id": request_id,
            "status": "failed",
            "error": error
        }

    finally:
        finish_trace(request_id, ttft, (time.perf_counter() - started) * 1000)

async def process_confirmation(proposal_id, dialog_id, user, cfg, simulate_lost_response=False, started=None):
    started = time.perf_counter() if started is None else started
    deadline = started + cfg.runtime.max_request_seconds
    user_id = user["user_id"]
    request_id = start_request(dialog_id, user_id, cfg.version)

    try:
        save_trace(request_id, "start", {
            "operation": "confirm",
            "proposal_id": proposal_id,
            "config_version": cfg.version
        })

        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            raise TimeoutError

        async with asyncio.timeout(remaining):
            result = await confirm_proposal(proposal_id, dialog_id, user, cfg, simulate_lost_response=simulate_lost_response, request_id=request_id)

        if result.get("error"):
            fail_request(request_id, user_id, result["error"])
            save_trace(request_id, "error", {"code": result["error"]})
        else:
            complete_action(request_id, user_id)

        return {**result, "request_id": request_id}

    except asyncio.CancelledError:
        expired = time.perf_counter() >= deadline
        error = "request_timeout" if expired else "request_cancelled"
        status = "failed" if expired else "cancelled"
        fail_request(request_id, user_id, error, status)
        save_trace(request_id, "error", {"code": error})
        raise

    except Exception as e:
        error = "request_timeout" if isinstance(e, TimeoutError) else "confirmation_error"
        fail_request(request_id, user_id, error)
        save_trace(request_id, "error", {"code": error})
        return {"request_id": request_id, "error": error}

    finally:
        finish_trace(request_id, None, (time.perf_counter() - started) * 1000)