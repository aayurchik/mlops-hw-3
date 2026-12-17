import os
import secrets
from fastapi import Header, HTTPException
from nimbus.storage.db import get_connection

def authenticate(authorization: str = Header(default="")) -> dict:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "Missing bearer token")
    for user_id in ("alice", "anton", "olga", "boris"):
        expected = os.getenv(f"TOKEN_{user_id.upper()}", "")
        if expected and secrets.compare_digest(token, expected):
            with get_connection() as conn:
                user = conn.execute(
                    "select * from domain.identities where user_id = %s", (user_id,)).fetchone()
            if user:
                return user

    raise HTTPException(401, "Invalid token")
