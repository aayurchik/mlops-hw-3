import os
from contextlib import contextmanager
import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row
load_dotenv()


def connection_kwargs() -> dict:
    return {"host": os.getenv("DB_HOST", "db"),
        "port": int(os.getenv("DB_PORT", "5432")),
        "dbname": os.environ["POSTGRES_DB"],
        "user": os.environ["POSTGRES_USER"],
        "password": os.environ["POSTGRES_PASSWORD"],
        "connect_timeout": 5,}


@contextmanager
def get_connection():
    with psycopg.connect(
        **connection_kwargs(),
        row_factory=dict_row,
    ) as conn:
        yield conn


@contextmanager
def get_async_connection_placeholder():
    raise NotImplementedError
    yield
