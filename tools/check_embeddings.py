import os
import numpy as np
from openai import OpenAI

client = OpenAI(base_url=os.environ["EMBEDDING_BASE_URL"], api_key=os.environ["EMBEDDING_API_KEY"], timeout=60)
response = client.embeddings.create(model=os.environ["EMBEDDING_MODEL"], input=["Лимит хранилища", "Восстановление пароля"])
vectors = np.array([item.embedding for item in response.data])

assert vectors.shape == (2, int(os.environ["EMBEDDING_DIM"]))
assert np.isfinite(vectors).all()
assert np.all(np.linalg.norm(vectors, axis=1) > 0)
print("shape:", vectors.shape)
print("embedding checks passed")