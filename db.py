import time
import psycopg2
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
from sqlalchemy import create_engine

from config import (
    DATABASE_URL,
    DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD, DB_SSLMODE,
)


def _clean_dsn(url: str) -> str:
    """Убирает параметры, которые psycopg2/libpq не понимает."""
    parsed = urlparse(url)
    q = parse_qs(parsed.query)
    # Оставляем только те, что понимает libpq
    allowed = {"sslmode", "connect_timeout", "application_name",
               "sslrootcert", "sslcert", "sslkey"}
    q = {k: v for k, v in q.items() if k in allowed}
    new_query = urlencode(q, doseq=True)
    return urlunparse(parsed._replace(query=new_query))


def get_conn(retries: int = 3, delay: int = 5):
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            if DATABASE_URL:
                dsn = _clean_dsn(DATABASE_URL)
                return psycopg2.connect(dsn, connect_timeout=30)
            return psycopg2.connect(
                host=DB_HOST, port=DB_PORT, dbname=DB_NAME,
                user=DB_USER, password=DB_PASSWORD,
                sslmode=DB_SSLMODE, connect_timeout=30,
            )
        except psycopg2.OperationalError as e:
            last_err = e
            print(f"Подключение не удалось (попытка {attempt}/{retries}): {e}")
            if attempt < retries:
                time.sleep(delay)
    raise last_err


def get_engine():
    if DATABASE_URL:
        url = _clean_dsn(DATABASE_URL).replace(
            "postgresql://", "postgresql+psycopg2://", 1
        )
    else:
        url = (
            f"postgresql+psycopg2://{DB_USER}:{DB_PASSWORD}"
            f"@{DB_HOST}:{DB_PORT}/{DB_NAME}?sslmode={DB_SSLMODE}"
        )
    return create_engine(url, pool_pre_ping=True,
                         connect_args={"connect_timeout": 30})