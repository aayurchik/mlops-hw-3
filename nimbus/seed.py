import json
from pathlib import Path
from psycopg import sql
from nimbus.storage.db import get_connection
DATA_DIR = Path(__file__).resolve().parents[1] / "data"


def upsert(cur, table, rows, keys, update=True):
    if not rows:
        return

    columns = list(rows[0])
    query = sql.SQL("insert into {} ({}) values ({}) on conflict ({}) ").format(
        sql.Identifier(*table.split(".")),
        sql.SQL(", ").join(map(sql.Identifier, columns)),
        sql.SQL(", ").join(map(sql.Placeholder, columns)),
        sql.SQL(", ").join(map(sql.Identifier, keys)),)

    if update:
        query += sql.SQL("do update set {}").format(
            sql.SQL(", ").join(
                sql.SQL("{} = excluded.{}").format(sql.Identifier(c), sql.Identifier(c))
                for c in columns if c not in keys))
    else:
        query += sql.SQL("do nothing")

    cur.executemany(query, rows)


def seed():
    state = json.loads((DATA_DIR / "service_state.json").read_text(encoding="utf-8"))
    documents = [json.loads(line) for line in (DATA_DIR / "knowledge.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    tickets = [{**ticket, "is_seed": True} for ticket in state["tickets"]]

    with get_connection() as conn, conn.cursor() as cur:
        upsert(cur, "domain.accounts", state["accounts"], ["tenant_id"])
        upsert(cur, "domain.identities", state["identities"], ["user_id"])
        upsert(cur, "domain.service_statuses", state["service_statuses"], ["service_id", "region"])
        upsert(cur, "domain.tickets", tickets, ["ticket_id"], update=False)

        cur.execute("update agent.documents set status = 'inactive' where status = 'current'")
        upsert(cur, "agent.documents", documents, ["document_id", "version"])

    print("Seed completed successfully")
    for name in ("accounts", "identities", "service_statuses", "tickets"):
        print(f"{name}: {len(state[name])}")
    print(f"documents: {len(documents)}")


if __name__ == "__main__":
    seed()
