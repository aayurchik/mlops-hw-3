import json
import os
import httpx
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from nimbus.agent.retrieval import search_knowledge
from pathlib import Path


class ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)


class SearchArgs(ToolArgs):
    query: str = Field(min_length=1, max_length=2000)


class AccountArgs(ToolArgs):
    pass


class StatusArgs(ToolArgs):
    service_id: Literal["upload", "auth", "search"]


class TicketArgs(ToolArgs):
    ticket_id: str = Field(min_length=1, max_length=128)


class CreateTicketArgs(StatusArgs):
    subject: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=4000)
    priority: Literal["P1", "P2", "P3", "P4"]


TOOL_SPECS = {"search_knowledge": (SearchArgs, "Search current public documentation for product rules and instructions"),
    "get_account": (AccountArgs, "Get the current user's organization plan and storage quota"),
    "get_service_status": (StatusArgs, "Get current service status in the user's region"),
    "get_ticket": (TicketArgs, "Get an existing ticket owned by the current user"),
    "create_ticket": (CreateTicketArgs, "Prepare a support ticket requiring explicit confirmation")}

TOOLS = [{"type": "function", "function": {"name": name, "description": description, "parameters": schema.model_json_schema()}}
    for name, (schema, description) in TOOL_SPECS.items()]

async def execute_tool(name, arguments, user, cfg, models):
    if name not in TOOL_SPECS:
        return {"error": "unknown_tool"}

    try:
        args = TOOL_SPECS[name][0].model_validate_json(arguments).model_dump()
    except ValidationError:
        return {"error": "invalid_arguments"}

    if name == "search_knowledge":
        rows = await search_knowledge(args["query"], cfg, models)
        return {"documents": rows}

    if name == "create_ticket":
        return {"status": "confirmation_required", "proposal": args}

    paths = {"get_account": "/account",
        "get_service_status": f"/services/{args.get('service_id', '')}",
        "get_ticket": f"/tickets/{args.get('ticket_id', '')}"}
    token = os.environ[f"TOKEN_{user['user_id'].upper()}"]

    try:
        async with httpx.AsyncClient(base_url=os.environ["DOMAIN_BASE_URL"], timeout=cfg.runtime.domain_timeout, headers={"Authorization": f"Bearer {token}"}) as client:
            response = await client.get(paths[name])

        if response.status_code == 404:
            return {"error": "not_found_or_access_denied"}
        if response.status_code != 200:
            return {"error": "domain_error"}
        return response.json()
    except httpx.RequestError:
        return {"error": "domain_unavailable"}

async def run_agent(text, user, cfg, models):
    system = Path("prompts/system.txt").read_text(encoding="utf-8")
    messages = [{"role": "system", "content": system}, {"role": "user", "content": text}]
    calls_seen = set()
    trace = []

    for _ in range(cfg.runtime.max_agent_steps):
        response = await models.llm.chat.completions.create(
            model=cfg.model.llm.name, messages=messages, tools=TOOLS,
            temperature=cfg.model.llm.temperature, max_completion_tokens=cfg.model.llm.max_tokens)
        message = response.choices[0].message

        if not message.tool_calls:
            return {"answer": message.content or "", "trace": trace}

        messages.append(message.model_dump(include={"role", "content", "tool_calls"}, exclude_none=True))

        for call in message.tool_calls:
            name, arguments = call.function.name, call.function.arguments
            key = (name, arguments)

            if key in calls_seen:
                result = {"error": "repeated_tool_call"}
            else:
                calls_seen.add(key)
                result = await execute_tool(name, arguments, user, cfg, models)

            trace.append({"tool": name, "arguments": arguments, "result": result})
            messages.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps(result, ensure_ascii=False)})

    return {"answer": "Не удалось завершить запрос в пределах установленного лимита.", "trace": trace}