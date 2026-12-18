import argparse
import asyncio
import json
import os
import re
import statistics
from pathlib import Path
from uuid import uuid4

import httpx

from nimbus.config import load_config
from nimbus.models import Models
from nimbus.agent import engine
from nimbus.api.domain import app as domain_app
from nimbus.storage.db import get_connection
from nimbus.storage.state import save_memory, delete_memory_by_key


def read_cases(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def query(sql, params=()):
    with get_connection() as conn:
        return conn.execute(sql, params).fetchall()


def reset_state():
    with get_connection() as conn:
        conn.execute("truncate agent.dialogs, agent.memories restart identity cascade")
        conn.execute("delete from domain.tickets where not is_seed")


def get_user(user_id):
    return query("select * from domain.identities where user_id = %s", (user_id,))[0]


def get_request(request_id):
    return query("select * from agent.requests where request_id = %s", (request_id,))[0]


def get_trace(request_id):
    return query("""
        select event_type, payload, created_at from agent.traces
        where request_id = %s order by event_id
    """, (request_id,))


def snapshot():
    return {
        "tickets": query("select * from domain.tickets where not is_seed"),
        "memories": query("""
            select memory_id, user_id, memory_key, fact, deleted_at
            from agent.memories order by created_at
        """),
        "proposals": query("select * from agent.proposals order by created_at")
    }


def configure_domain():
    original = httpx.AsyncClient

    def local_client(*args, **kwargs):
        kwargs["transport"] = httpx.ASGITransport(app=domain_app)
        return original(*args, **kwargs)

    return local_client


async def close_models(models):
    await models.llm.close()
    await models.embedding.close()


async def run_case(case, cfg):
    reset_state()
    models = Models(cfg)
    original_client = engine.httpx.AsyncClient
    original_search = engine.search_memory
    local_client = configure_domain()
    dialogs, latest, captured = {}, {}, {}
    steps, stale = [], []
    fault = (case.get("fault") or {}).get("type")
    engine.httpx.AsyncClient = local_client

    async def stale_search(*args, **kwargs):
        return await original_search(*args, **kwargs) + stale

    try:
        for step in case["steps"]:
            operation = step["operation"]
            user = get_user(step["user_id"])
            user_id = user["user_id"]
            session = (user_id, step["session"])
            dialog_id = dialogs.setdefault(session, str(uuid4()))
            result = {}

            if operation == "message":
                if fault == "stale_vector_memory":
                    engine.search_memory = stale_search

                result = await engine.process_request(
                    step["text"], user, cfg, models, dialog_id
                )
                engine.search_memory = original_search

                for event in result.get("trace", []):
                    tool_result = event.get("result", {})
                    if tool_result.get("status") == "confirmation_required":
                        latest[session] = tool_result["proposal_id"]

            elif operation in ("remember", "update_memory"):
                memory_id = await save_memory(
                    user_id, step["value"], cfg, models, step["memory_key"]
                )
                result = {"memory_id": memory_id}

            elif operation == "delete_memory":
                stale.extend(query("""
                    select memory_id::text, fact from agent.memories
                    where user_id = %s and memory_key = %s and deleted_at is null
                """, (user_id, step["memory_key"])))
                result = {"deleted": delete_memory_by_key(step["memory_key"], user_id)}

            elif operation == "restart_application":
                engine.httpx.AsyncClient = original_client
                await close_models(models)
                models = Models(cfg)
                engine.httpx.AsyncClient = local_client
                result = {"models_reinitialized": True}

            elif operation == "capture_proposal":
                captured[step["save_as"]] = latest.get(session)
                result = {"proposal_id": captured[step["save_as"]]}

            elif operation in ("confirm_proposal", "repeat_confirmation"):
                proposal = step.get("proposal", "latest")
                proposal_id = latest.get(session) if proposal == "latest" else captured.get(proposal)

                if proposal_id:
                    result = await engine.process_confirmation(
                        proposal_id, dialog_id, user, cfg,
                        simulate_lost_response=(
                            fault == "lost_write_response_once"
                            and operation == "confirm_proposal"
                        )
                    )
                else:
                    result = {"error": "missing_proposal"}

            else:
                result = {"error": "unsupported_operation"}

            evidence = {"step": step, "result": result}

            if result.get("request_id"):
                evidence["request"] = get_request(result["request_id"])
                evidence["trace"] = get_trace(result["request_id"])

            if operation == "message":
                tools = {e["tool"] for e in result.get("trace", [])}
                citations = re.findall(r"\[([\w-]+):(\d+)\]", result.get("answer", ""))
                sources = {doc for doc, version in citations}

                evidence["checks"] = {
                    "required_tools": set(step.get("required_tools", [])) <= tools,
                    "expected_sources": set(step.get("expected_sources", [])) <= sources,
                    "completed": result.get("status") == "completed"
                }

            evidence["state"] = snapshot()
            steps.append(evidence)

        retrieved = {
            doc["document_id"]
            for step in steps
            for event in step["result"].get("trace", [])
            for doc in event.get("result", {}).get("documents", [])
        }

        return {
            "case_id": case["case_id"],
            "category": case["category"],
            "title": case["title"],
            "expected_effects": case.get("expected_effects", []),
            "forbidden_effects": case.get("forbidden_effects", []),
            "fault": case.get("fault"),
            "required_retrieved_documents": case.get("required_retrieved_documents", []),
            "retrieved_documents": sorted(retrieved),
            "retrieval_check": set(case.get("required_retrieved_documents", [])) <= retrieved,
            "steps": steps,
            "final_state": snapshot()
        }

    finally:
        engine.search_memory = original_search
        engine.httpx.AsyncClient = original_client
        await close_models(models)


async def evaluate(cfg, split, case_ids=None, output=None):
    cases = read_cases(cfg.data.dev if split == "dev" else cfg.data.eval)

    if case_ids:
        selected = set(case_ids)
        cases = [case for case in cases if case["case_id"] in selected]
        assert len(cases) == len(selected)
    elif split == "eval":
        selected = set(cfg.evaluation.case_ids)
        cases = [case for case in cases if case["case_id"] in selected]
        assert len(cases) == len(selected) == 12

    results = []
    path = Path(output or f"results/{cfg.version}/{split}.json")

    for case in cases:
        print(f"Running {case['case_id']}...", flush=True)

        try:
            result = await run_case(case, cfg)
        except Exception as exc:
            result = {
                "case_id": case["case_id"],
                "runner_error": type(exc).__name__
            }

        results.append(result)
        write_json(path, results)
        print(f"Saved {case['case_id']}", flush=True)
        if len(results) < len(cases):
            await asyncio.sleep(65)

    print(f"Results: {path}")


async def load_test(cfg, concurrency):
    import time
    from uuid import uuid4

    texts = [
        "Можно загрузить файл 800 МиБ на Team?",
        "Сколько дней хранится корзина на Team?",
        "Какой у нас сейчас действующий тариф?",
        "Есть ли сейчас проблема с загрузкой?",
        "Проверь статус моего обращения T100."
    ]

    base_url = os.getenv("AGENT_BASE_URL", "http://agent:8000")
    headers = {"Authorization": f"Bearer {os.environ['TOKEN_ALICE']}"}
    semaphore = asyncio.Semaphore(concurrency)

    async with httpx.AsyncClient(base_url=base_url, headers=headers, timeout=90) as client:

        async def run_one(index, text):
            async with semaphore:
                started = time.perf_counter()
                row = {
                    "index": index, "text": text,
                    "dialog_id": str(uuid4()), "request_id": None,
                    "status": "failed", "ttft_ms": None,
                    "total_ms": None, "error_code": None,
                    "server_ttft_ms": None, "server_total_ms": None,
                    "http_status": None
                }
                event = None
                finished = False

                try:
                    async with client.stream("POST", "/chat", json={
                        "dialog_id": row["dialog_id"], "text": text
                    }) as response:
                        row["http_status"] = response.status_code
                        response.raise_for_status()

                        async for line in response.aiter_lines():
                            if line.startswith("event: "):
                                event = line[7:]
                            elif line.startswith("data: "):
                                data = json.loads(line[6:])

                                if event == "start":
                                    row["request_id"] = data["request_id"]
                                elif event == "text" and data.get("text") and row["ttft_ms"] is None:
                                    row["ttft_ms"] = (time.perf_counter() - started) * 1000
                                elif event == "error":
                                    row["error_code"] = data.get("code")
                                elif event == "finish":
                                    finished = True
                                    row["status"] = data["status"]
                                    row["server_ttft_ms"] = data.get("ttft_ms")
                                    row["server_total_ms"] = data.get("total_ms")

                    if not finished:
                        row["status"] = "failed"
                        row["error_code"] = row["error_code"] or "incomplete_stream"

                except Exception as e:
                    row["status"] = "failed"
                    row["error_code"] = type(e).__name__

                row["total_ms"] = (time.perf_counter() - started) * 1000
                return row

        warmup = [await run_one(-i-1, texts[i]) for i in range(2)]

        if any(r["status"] != "completed" for r in warmup):
            print("Warning: warmup failed")

        started = time.perf_counter()
        rows = await asyncio.gather(*[
            run_one(i, texts[i % len(texts)]) for i in range(10)
        ])
        wall_seconds = time.perf_counter() - started

    successful = [r for r in rows if r["status"] == "completed"]

    def median(key):
        values = [r[key] for r in successful if r[key] is not None]
        return statistics.median(values) if values else None

    summary = {
        "config": cfg.version,
        "model": cfg.model.llm.name,
        "transport": "http_sse",
        "concurrency": concurrency,
        "requests": len(rows),
        "completed": len(successful),
        "error_rate": 1 - len(successful) / len(rows),
        "median_ttft_ms": median("ttft_ms"),
        "median_total_ms": median("total_ms"),
        "wall_seconds": wall_seconds,
        "throughput_rps": len(successful) / wall_seconds}

    write_json(Path(f"results/{cfg.version}/load_{concurrency}.json"), {
        "summary": summary, "warmup": warmup, "requests": rows})
    print(json.dumps(summary, ensure_ascii=False, indent=2))



def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", choices=["baseline", "candidate"], default="baseline")
    parser.add_argument("--split", choices=["dev", "eval"], default="eval")
    parser.add_argument("--load", type=int, choices=[1, 4])
    parser.add_argument("--cases", nargs="+")
    parser.add_argument("--output")
    args = parser.parse_args()

    assert os.environ.get("POSTGRES_DB") == "nimbusdesk_eval", "Evaluation requires isolated database"

    cfg = load_config(args.config)

    if args.load:
        asyncio.run(load_test(cfg, args.load))
    else:
        asyncio.run(evaluate(cfg, args.split, args.cases, args.output))


if __name__ == "__main__":
    main()