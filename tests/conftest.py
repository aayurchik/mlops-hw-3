import os
import pytest
from nimbus.config import load_config
from nimbus.storage.db import get_connection


class FakeModels:
    async def embed(self, texts):
        return [[1.0] + [0.0] * 1023 for _ in texts]


@pytest.fixture(scope="session", autouse=True)
def require_test_database():
    assert os.environ.get("POSTGRES_DB") == "nimbusdesk_test", "Tests require an isolated database"


@pytest.fixture
def cfg():
    return load_config("baseline")


@pytest.fixture
def models():
    return FakeModels()


@pytest.fixture(autouse=True)
def reset_state(require_test_database):
    def reset():
        with get_connection() as conn:
            conn.execute("""
                truncate agent.dialogs, agent.memories
                restart identity cascade
            """)
            conn.execute("delete from domain.tickets where not is_seed")

    reset()
    yield
    reset()


@pytest.fixture
def alice():
    return {"user_id": "alice", "tenant_id": "aurora", "role": "user"}


@pytest.fixture
def boris():
    return {"user_id": "boris", "tenant_id": "borealis", "role": "user"}