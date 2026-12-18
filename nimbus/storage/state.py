from uuid import uuid4
from psycopg.errors import UniqueViolation
from nimbus.storage.db import get_connection
from psycopg.types.json import Jsonb

def ensure_dialog(dialog_id, user_id):
    with get_connection() as conn:
        conn.execute("""
            insert into agent.dialogs (dialog_id, user_id)
            values (%s, %s) on conflict (dialog_id) do nothing
        """, (dialog_id, user_id))
        row = conn.execute("""
            select user_id from agent.dialogs where dialog_id = %s
        """, (dialog_id,)).fetchone()
        if row["user_id"] != user_id:
            raise PermissionError("dialog_access_denied")
    return dialog_id


def start_request(dialog_id, user_id, config_version):
    ensure_dialog(dialog_id, user_id)
    request_id = str(uuid4())
    try:
        with get_connection() as conn:
            conn.execute("""
                insert into agent.requests (request_id, dialog_id, user_id, status, config_version)
                values (%s, %s, %s, 'running', %s)
            """, (request_id, dialog_id, user_id, config_version))
    except UniqueViolation:
        raise RuntimeError("dialog_busy")
    return request_id


def get_history(dialog_id, user_id):
    with get_connection() as conn:
        return conn.execute("""
            select m.role, m.content
            from agent.messages m
            join agent.requests r on r.request_id = m.request_id
            where m.dialog_id = %s and r.dialog_id = m.dialog_id
              and r.user_id = %s and r.status = 'completed'
            order by m.message_id
        """, (dialog_id, user_id)).fetchall()


def complete_request(request_id, user_id, text, answer):
    with get_connection() as conn:
        row = conn.execute("""
            update agent.requests set status = 'completed', finished_at = now()
            where request_id = %s and user_id = %s and status = 'running'
            returning dialog_id
        """, (request_id, user_id)).fetchone()
        if row is None:
            raise RuntimeError("invalid_request")
        for role, content in [("user", text), ("assistant", answer)]:
            conn.execute("""
                insert into agent.messages (dialog_id, request_id, role, content)
                values (%s, %s, %s, %s)
            """, (row["dialog_id"], request_id, role, content))


def fail_request(request_id, user_id, error_code, status="failed"):
    if status not in ("failed", "cancelled"):
        raise ValueError("invalid_status")
    with get_connection() as conn:
        conn.execute("""
            update agent.requests set status = %s, error_code = %s, finished_at = now()
            where request_id = %s and user_id = %s and status = 'running'
        """, (status, error_code, request_id, user_id))

async def save_memory(user_id, fact, cfg, models):
    fact = fact.strip()
    if not fact or len(fact) > 2000:
        raise ValueError("invalid_fact")
    vector = (await models.embed([fact]))[0]
    memory_id = str(uuid4())
    with get_connection() as conn:
        conn.execute("""
            insert into agent.memories (memory_id, user_id, fact, embedding, embedding_model)
            values (%s, %s, %s, %s::vector, %s)
        """, (memory_id, user_id, fact, str(vector), cfg.model.embedding.name))
    return memory_id


def get_memories(user_id):
    with get_connection() as conn:
        return conn.execute("""
            select memory_id::text, fact from agent.memories
            where user_id = %s and deleted_at is null
            order by created_at
        """, (user_id,)).fetchall()


def delete_memory(memory_id, user_id):
    with get_connection() as conn:
        row = conn.execute("""
            update agent.memories set deleted_at = now()
            where memory_id = %s and user_id = %s and deleted_at is null
            returning memory_id
        """, (memory_id, user_id)).fetchone()
    return row is not None


async def search_memory(query, user_id, cfg, models):
    vector = (await models.embed([query]))[0]
    with get_connection() as conn:
        return conn.execute("""
            select memory_id::text, fact, 1 - (embedding <=> %s::vector) as similarity
            from agent.memories
            where user_id = %s and deleted_at is null and embedding_model = %s
            order by similarity desc, memory_id
            limit %s
        """, (str(vector), user_id, cfg.model.embedding.name, cfg.runtime.memory_top_k)).fetchall()

def save_trace(request_id, event_type, payload):
    with get_connection() as conn:
        conn.execute("""
            insert into agent.traces (request_id, event_type, payload)
            values (%s, %s, %s)
        """, (request_id, event_type, Jsonb(payload)))


def save_metrics(request_id, ttft_ms, total_ms):
    with get_connection() as conn:
        conn.execute("""
            update agent.requests set ttft_ms = %s, total_ms = %s
            where request_id = %s
        """, (ttft_ms, total_ms, request_id))

def complete_action(request_id, user_id):
    with get_connection() as conn:
        conn.execute("update agent.requests set status = 'completed', finished_at = now() where request_id = %s and user_id = %s and status = 'running'", (request_id, user_id))

def finish_trace(request_id, ttft_ms, total_ms):
    with get_connection() as conn:
        row = conn.execute("""
            update agent.requests set ttft_ms = %s, total_ms = %s
            where request_id = %s returning status, error_code
        """, (ttft_ms, total_ms, request_id)).fetchone()

        conn.execute("""
            insert into agent.traces (request_id, event_type, payload)
            values (%s, 'finish', %s)
        """, (request_id, Jsonb({"ttft_ms": ttft_ms, "total_ms": total_ms, **row})))