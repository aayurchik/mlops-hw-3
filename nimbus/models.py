from openai import AsyncOpenAI


class Models:
    def __init__(self, cfg):
        self.cfg = cfg
        self.llm = AsyncOpenAI(base_url=cfg.model.llm.base_url, api_key=cfg.model.llm.api_key, timeout=cfg.runtime.llm_timeout, max_retries=cfg.runtime.max_retries)
        self.embedding = AsyncOpenAI(base_url=cfg.model.embedding.base_url, api_key=cfg.model.embedding.api_key, timeout=cfg.runtime.embedding_timeout, max_retries=0)

    async def embed(self, texts):
        response = await self.embedding.embeddings.create(model=self.cfg.model.embedding.name, input=texts)
        vectors = [item.embedding for item in response.data]
        if len(vectors) != len(texts) or any(len(v) != self.cfg.model.embedding.dimension for v in vectors):
            raise ValueError("Invalid embedding shape")
        return vectors
