from uuid import uuid4
from psycopg.errors import UniqueViolation
from nimbus.storage.db import get_connection
from psycopg.types.json import Jsonb
import os
import re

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

async def save_memory(user_id, fact, cfg, models, memory_key=None):
    fact = fact.strip()
    if not fact or len(fact) > 2000:
        raise ValueError("invalid_fact")

    if memory_key is not None:
        memory_key = memory_key.strip()
        if not memory_key or len(memory_key) > 128:
            raise ValueError("invalid_memory_key")

    vector = (await models.embed([fact]))[0]
    memory_id = str(uuid4())

    with get_connection() as conn:
        if memory_key is not None:
            conn.execute("select pg_advisory_xact_lock(hashtext(%s), hashtext(%s))", (user_id, memory_key))
            conn.execute("""
                update agent.memories set deleted_at = now()
                where user_id = %s and memory_key = %s and deleted_at is null
            """, (user_id, memory_key))

        conn.execute("""
            insert into agent.memories (memory_id, user_id, memory_key, fact, embedding, embedding_model)
            values (%s, %s, %s, %s, %s::vector, %s)
        """, (memory_id, user_id, memory_key, fact, str(vector), cfg.model.embedding.name))

    return memory_id


def get_memories(user_id):
    with get_connection() as conn:
        return conn.execute("""
            select memory_id::text, memory_key, fact
            from agent.memories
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

def redact_trace(payload):
    secrets = sorted({
        value
        for key, value in os.environ.items()
        if value and (
            key.startswith("TOKEN_")
            or key in {
                "LLM_API_KEY",
                "EMBEDDING_API_KEY",
                "DOMAIN_API_TOKEN",
                "POSTGRES_PASSWORD"
            }
        )
    }, key=len, reverse=True)

    def clean(value):
        if isinstance(value, dict):
            return {
                key: "[REDACTED]" if key.lower() in {
                    "authorization", "api_key", "access_token",
                    "token", "password"
                } else clean(item)
                for key, item in value.items()
            }

        if isinstance(value, (list, tuple)):
            return [clean(item) for item in value]

        if isinstance(value, str):
            for secret in secrets:
                value = value.replace(secret, "[REDACTED]")

            return re.sub(
                r"(?i)\bBearer\s+[^\s\"']+",
                "Bearer [REDACTED]",
                value
            )

        return value

    return clean(payload)


def save_trace(request_id, event_type, payload):
    with get_connection() as conn:
        conn.execute("""
            insert into agent.traces (request_id, event_type, payload)
            values (%s, %s, %s)
        """, (request_id, event_type, Jsonb(redact_trace(payload))))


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

def delete_memory_by_key(memory_key, user_id):
    with get_connection() as conn:
        conn.execute("select pg_advisory_xact_lock(hashtext(%s), hashtext(%s))", (user_id, memory_key))
        row = conn.execute("""
            update agent.memories set deleted_at = now()
            where memory_key = %s and user_id = %s and deleted_at is null
            returning memory_id
        """, (memory_key, user_id)).fetchone()
    return row is not None

def validate_memories(candidates, user_id):
    from uuid import UUID

    if not candidates:
        return []

    ids = [UUID(str(m["memory_id"])) for m in candidates]

    with get_connection() as conn:
        rows = conn.execute("""
            select memory_id::text as memory_id, memory_key, fact
            from agent.memories
            where memory_id = any(%s::uuid[])
              and user_id = %s and deleted_at is null
        """, (ids, user_id)).fetchall()

    active = {m["memory_id"]: m for m in rows}
    return [active[str(mid)] for mid in ids if str(mid) in active]
