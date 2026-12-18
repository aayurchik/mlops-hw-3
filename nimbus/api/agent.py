from contextlib import asynccontextmanager
from uuid import UUID, uuid4
from fastapi import FastAPI, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from nimbus.auth import authenticate
from nimbus.config import load_config
from nimbus.models import Models
from nimbus.agent.engine import process_request, confirm_proposal, deny_proposal
from nimbus.storage.state import save_memory, get_memories, delete_memory
from nimbus.storage.db import get_connection


@asynccontextmanager
async def lifespan(app):
    app.state.cfg = load_config()
    app.state.models = Models(app.state.cfg)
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


@app.post("/chat")
async def chat(payload: ChatRequest, user: dict = Depends(authenticate)):
    try:
        return await process_request(payload.text, user, app.state.cfg, app.state.models, str(payload.dialog_id))
    except PermissionError:
        raise HTTPException(403, "dialog_access_denied")
    except RuntimeError as e:
        if str(e) == "dialog_busy":
            raise HTTPException(409, "dialog_busy")
        raise


@app.post("/memories")
async def remember(payload: MemoryRequest, user: dict = Depends(authenticate)):
    memory_id = await save_memory(user["user_id"], payload.fact, app.state.cfg, app.state.models)
    return {"memory_id": memory_id}


@app.get("/memories")
def memories(user: dict = Depends(authenticate)):
    return get_memories(user["user_id"])


@app.delete("/memories/{memory_id}")
def forget(memory_id: UUID, user: dict = Depends(authenticate)):
    if not delete_memory(str(memory_id), user["user_id"]):
        raise HTTPException(404, "memory_not_found")
    return {"status": "deleted"}


@app.post("/dialogs/{dialog_id}/proposals/{proposal_id}/confirm")
async def confirm(dialog_id: UUID, proposal_id: UUID, user: dict = Depends(authenticate)):
    return await confirm_proposal(str(proposal_id), str(dialog_id), user, app.state.cfg)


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