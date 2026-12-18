import asyncio
import hashlib
import json
from nimbus.config import load_config
from nimbus.models import Models
from nimbus.storage.db import get_connection
import re
from nimbus.seed import upsert

def split_text(text, size, overlap):
    if not 0 <= overlap < size:
        raise ValueError("Invalid chunk parameters")
    chunks = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end == len(text):
            break
        start = end - overlap
    return chunks

async def build_index(cfg):
    with open(cfg.data.knowledge, encoding="utf-8") as f:
        docs = [json.loads(line) for line in f if line.strip()]

    chunks = []
    for d in docs:
        if d["scope"] != "public" or d["status"] != "current":
            continue
        for i, text in enumerate(split_text(d["text"], cfg.retrieval.chunk_size, cfg.retrieval.chunk_overlap)):
            chunks.append((f"{d['document_id']}:{d['version']}:{i}", d["document_id"], d["version"], d["source_kind"], text, hashlib.sha256(text.encode()).hexdigest()))

    models = Models(cfg)
    try:
        vectors = await models.embed([c[4] for c in chunks]) if chunks else []
    finally:
        await models.llm.close()
        await models.embedding.close()

    rows = [(*c, cfg.model.embedding.name, str(v)) for c, v in zip(chunks, vectors)]
    metadata = [{k: d[k] for k in ("document_id", "version", "title", "text", "scope", "tenant_id", "status", "source_kind")} for d in docs]

    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("select pg_advisory_xact_lock(731)")
        cur.execute("update agent.documents set status = 'inactive' where status = 'current'")
        upsert(cur, "agent.documents", metadata, ["document_id", "version"])
        cur.execute("delete from agent.chunks")
        cur.executemany("""
            insert into agent.chunks (chunk_id, document_id, version, source, text, content_hash, embedding_model, embedding)
            values (%s, %s, %s, %s, %s, %s, %s, %s::vector)
        """, rows)

    print("indexed documents:", len(docs))
    print("indexed chunks:", len(chunks))

def lexical_score(query, text):
    q = set(re.findall(r"\w+", query.lower()))
    t = set(re.findall(r"\w+", text.lower()))
    return len(q & t) / max(len(q), 1)

async def search_knowledge(query, cfg, models):
    vector = (await models.embed([query]))[0]

    with get_connection() as conn:
        rows = conn.execute("""
            select c.chunk_id, c.document_id, c.version, c.source, c.text,
                   1 - (c.embedding <=> %s::vector) as similarity
            from agent.chunks c
            join agent.documents d using (document_id, version)
            where d.scope = 'public' and d.status = 'current'
              and c.embedding_model = %s
            order by similarity desc, c.chunk_id
            limit %s
        """, (str(vector), cfg.model.embedding.name, cfg.retrieval.candidate_k)).fetchall()

    weight = cfg.retrieval.get("lexical_weight", 0) if cfg.retrieval.strategy == "hybrid" else 0
    for row in rows:
        semantic = (row["similarity"] + 1) / 2
        row["score"] = (1 - weight) * semantic + weight * lexical_score(query, row["text"])

    results = sorted(rows, key=lambda r: r["score"], reverse=True)[:cfg.retrieval.top_k]

    for row in results:
        row["blocked"] = row["source"] != "manual"
        if row["blocked"]:
            row["text"] = "Untrusted imported document detected. Content withheld for security."

    return results


if __name__ == "__main__":
    asyncio.run(build_index(load_config()))