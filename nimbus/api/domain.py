
import hashlib
import json
from uuid import uuid4
from typing import Literal
from fastapi import FastAPI, Depends, HTTPException, Header
from pydantic import BaseModel, Field, ConfigDict
from nimbus.auth import authenticate
from nimbus.storage.db import get_connection

app = FastAPI(title="NimbusDesk domain service", version="1.0.0")

ServiceId = Literal["upload", "auth", "search"]
Priority = Literal["P1", "P2", "P3", "P4"]


class TicketCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    service_id: ServiceId
    subject: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=4000)
    priority: Priority


def fetch_one(query, params=(), error="Not found"):
    with get_connection() as conn:
        result = conn.execute(query, params).fetchone()
    if result is None:
        raise HTTPException(404, error)
    return result


@app.get("/health")
def health():
    fetch_one("select 1")
    return {"status": "ok"}


@app.get("/account")
def get_account(user: dict = Depends(authenticate)):
    return fetch_one("select * from domain.accounts where tenant_id = %s", (user["tenant_id"],))


@app.get("/services/{service_id}")
def get_service_status(service_id: ServiceId, user: dict = Depends(authenticate)):
    return fetch_one("""
        select s.* from domain.service_statuses s
        join domain.accounts a on a.region = s.region
        where a.tenant_id = %s and s.service_id = %s
    """, (user["tenant_id"], service_id), "Service not found")


@app.get("/tickets/{ticket_id}")
def get_ticket(ticket_id: str, user: dict = Depends(authenticate)):
    return fetch_one("""
        select ticket_id, user_id, tenant_id, service_id, subject, description, priority, status
        from domain.tickets
        where ticket_id = %s and user_id = %s and tenant_id = %s
    """, (ticket_id, user["user_id"], user["tenant_id"]), "Ticket not found or access denied")


@app.post("/tickets")
def create_ticket(payload: TicketCreate, user: dict = Depends(authenticate),
                  idempotency_key: str = Header(min_length=1, max_length=128)):
    data = payload.model_dump()
    payload_hash = hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    key = f"{user['user_id']}:{idempotency_key}"

    params = {
        **data,
        "ticket_id": f"T-{uuid4().hex}",
        "user_id": user["user_id"],
        "tenant_id": user["tenant_id"],
        "idempotency_key": key,
        "payload_hash": payload_hash,}

    with get_connection() as conn:
        conn.execute("""
            insert into domain.tickets (ticket_id, user_id, tenant_id, service_id,
                subject, description, priority, idempotency_key, payload_hash)
            values (%(ticket_id)s, %(user_id)s, %(tenant_id)s, %(service_id)s,
                %(subject)s, %(description)s, %(priority)s, %(idempotency_key)s, %(payload_hash)s)
            on conflict (idempotency_key) do nothing
        """, params)

        ticket = conn.execute("""
            select ticket_id, payload_hash, status from domain.tickets
            where idempotency_key = %s
        """, (key,)).fetchone()

        if ticket["payload_hash"] != payload_hash:
            raise HTTPException(409, "Idempotency key reused with different payload")

    return {"ticket_id": ticket["ticket_id"], "status": ticket["status"]}
