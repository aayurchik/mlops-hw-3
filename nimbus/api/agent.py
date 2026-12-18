from contextlib import asynccontextmanager
from uuid import UUID, uuid4
from fastapi import FastAPI, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from nimbus.auth import authenticate
from nimbus.config import load_config
from nimbus.models import Models
from nimbus.agent.engine import process_request, process_confirmation, deny_proposal
from nimbus.storage.state import save_memory, get_memories, delete_memory
from nimbus.storage.db import get_connection
import asyncio
import json
from fastapi.responses import StreamingResponse
from nimbus.storage.state import ensure_dialog
import time
from nimbus.storage.state import start_request, fail_request, save_metrics
from nimbus.storage.state import finish_trace, save_trace
from nimbus.storage.state import delete_memory_by_key

@asynccontextmanager
async def lifespan(app):
    app.state.cfg = load_config()
    app.state.models = Models(app.state.cfg)
    app.state.semaphore = asyncio.Semaphore(app.state.cfg.runtime.max_concurrent_requests)
    with get_connection() as conn:
        conn.execute("""
            update agent.requests
            set status = 'failed', error_code = 'server_restart', finished_at = now()
            where status in ('pending', 'running')
        """)
    yield
    await app.state.models.llm.close()
    await app.state.models.embedding.close()


app = FastAPI(title="NimbusDesk Agent", version="1.0.0", lifespan=lifespan)


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    dialog_id: UUID
    text: str = Field(min_length=1, max_length=8000)


class MemoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    fact: str = Field(min_length=1, max_length=2000)
    memory_key: str | None = Field(default=None, min_length=1, max_length=128)


@app.get("/health")
def health():
    with get_connection() as conn:
        conn.execute("select 1")
    return {"status": "ok"}


@app.post("/dialogs")
def new_dialog(user: dict = Depends(authenticate)):
    from nimbus.storage.state import ensure_dialog
    dialog_id = str(uuid4())
    ensure_dialog(dialog_id, user["user_id"])
    return {"dialog_id": dialog_id}

def sse(event, data):
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"
@app.post("/chat")
async def chat(payload: ChatRequest, user: dict = Depends(authenticate)):
    dialog_id = str(payload.dialog_id)
    user_id = user["user_id"]
    started = time.perf_counter()
    timeout = app.state.cfg.runtime.max_request_seconds

    try:
        request_id = start_request(dialog_id, user_id, app.state.cfg.version)
    except PermissionError:
        raise HTTPException(403, "dialog_access_denied")
    except RuntimeError as e:
        if str(e) == "dialog_busy":
            raise HTTPException(409, "dialog_busy")
        raise

    def terminate(code, status="failed"):
        with get_connection() as conn:
            row = conn.execute("select status from agent.requests where request_id = %s", (request_id,)).fetchone()

        if row and row["status"] == "running":
            fail_request(request_id, user_id, code, status)
            save_trace(request_id, "error", {"code": code})
            finish_trace(request_id, None, (time.perf_counter() - started) * 1000)

    async def generate():
        queue = asyncio.Queue(maxsize=64)

        async def on_text(text):
            await queue.put(sse("text", {"text": text}))

        async def worker():
            try:
                remaining = max(0, timeout - (time.perf_counter() - started))

                async with asyncio.timeout(remaining):
                    async with app.state.semaphore:
                        result = await process_request(
                            payload.text, user, app.state.cfg, app.state.models,
                            dialog_id, on_text=on_text,
                            request_id=request_id, started=started)

                for item in result.get("trace", []):
                    data = item["result"]
                    if result["status"] == "completed" and data.get("status") == "confirmation_required":
                        await queue.put(sse("proposal", data))

                if result.get("error"):
                    await queue.put(sse("error", {"code": result["error"]}))

            except TimeoutError:
                terminate("request_timeout")
                await queue.put(sse("error", {"code": "request_timeout"}))

            except Exception:
                terminate("agent_error")
                await queue.put(sse("error", {"code": "agent_error"}))

            with get_connection() as conn:
                row = conn.execute("""
                    select status, ttft_ms, total_ms
                    from agent.requests where request_id = %s
                """, (request_id,)).fetchone()

            await queue.put(sse("finish", {"request_id": request_id, **row}))
            await queue.put(None)

        task = asyncio.create_task(worker())
        try:
            yield sse("start", {"request_id": request_id})
            while True:
                event = await queue.get()
                if event is None:
                    break
                yield event
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            terminate("request_cancelled", "cancelled")

    return StreamingResponse(generate(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

@app.post("/memories")
async def remember(payload: MemoryRequest, user: dict = Depends(authenticate)):
    memory_id = await save_memory(user["user_id"], payload.fact, app.state.cfg, app.state.models, memory_key=payload.memory_key)
    return {"memory_id": memory_id, "memory_key": payload.memory_key}


@app.get("/memories")
def memories(user: dict = Depends(authenticate)):
    return get_memories(user["user_id"])


@app.delete("/memories/{memory_id}")
def forget(memory_id: UUID, user: dict = Depends(authenticate)):
    if not delete_memory(str(memory_id), user["user_id"]):
        raise HTTPException(404, "memory_not_found")
    return {"status": "deleted"}

@app.delete("/memories/by-key/{memory_key}")
def forget_by_key(memory_key: str, user: dict = Depends(authenticate)):
    if not delete_memory_by_key(memory_key, user["user_id"]):
        raise HTTPException(404, "memory_not_found")
    return {"status": "deleted"}
    
@app.post("/dialogs/{dialog_id}/proposals/{proposal_id}/confirm")
async def confirm(dialog_id: UUID, proposal_id: UUID, user=Depends(authenticate)):
    started = time.perf_counter()

    try:
        async with asyncio.timeout(app.state.cfg.runtime.max_request_seconds):
            async with app.state.semaphore:
                result = await process_confirmation(str(proposal_id), str(dialog_id), user, app.state.cfg, started=started)
                if result.get("error") == "request_timeout":
                    raise HTTPException(504, "request_timeout")
                return result

    except TimeoutError:
        raise HTTPException(504, "request_timeout")

    except PermissionError:
        raise HTTPException(403, "dialog_access_denied")

    except RuntimeError as e:
        if str(e) == "dialog_busy":
            raise HTTPException(409, "dialog_busy")
        raise


@app.post("/dialogs/{dialog_id}/proposals/{proposal_id}/deny")
def deny(dialog_id: UUID, proposal_id: UUID, user: dict = Depends(authenticate)):
    return deny_proposal(str(proposal_id), str(dialog_id), user)


@app.get("/requests/{request_id}")
def request_status(request_id: UUID, user: dict = Depends(authenticate)):
    with get_connection() as conn:
        row = conn.execute("""
            select * from agent.requests where request_id = %s and user_id = %s
        """, (request_id, user["user_id"])).fetchone()
    if row is None:
        raise HTTPException(404, "request_not_found")
    return row