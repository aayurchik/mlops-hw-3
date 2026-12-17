import json
from nimbus.config import load_config
from nimbus.agent.retrieval import split_text

cfg = load_config()
with open(cfg.data.knowledge, encoding="utf-8") as f:
    docs = [json.loads(line) for line in f if line.strip()]

active = [d for d in docs if d["scope"] == "public" and d["status"] == "current"]
chunks = [c for d in active for c in split_text(d["text"], cfg.retrieval.chunk_size, cfg.retrieval.chunk_overlap)]

assert chunks
assert all(0 < len(c) <= cfg.retrieval.chunk_size for c in chunks)
print("total documents:", len(docs))
print("active public documents:", len(active))
print("chunks:", len(chunks))
print("max chunk length:", max(map(len, chunks)))