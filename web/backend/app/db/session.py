from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings

_ssl_args = settings.mysql_ssl_args
_connect_args = {"ssl": _ssl_args} if _ssl_args is not None else {}

engine = create_engine(
    settings.sqlalchemy_url,
    connect_args=_connect_args,
    # Avoid a ~75ms cloud-MySQL ping round-trip on every FastAPI request;
    # pool_recycle keeps connections well under MySQL's wait_timeout.
    pool_pre_ping=False,
    pool_recycle=180,
    pool_size=min(settings.MYSQL_POOL_SIZE, 10),
)
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
