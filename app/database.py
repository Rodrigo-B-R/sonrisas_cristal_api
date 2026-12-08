"""SQLAlchemy engine, session and base class."""

from collections.abc import Iterator

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import settings

_is_sqlite = settings.database_url.startswith("sqlite")


def _pool_options() -> dict:
    """Connection pool: reuse a few open connections instead of opening one per request.

    - pool_size / max_overflow: at most this many connections at once, so a traffic spike cannot use
      up PostgreSQL's connections (max_connections) and take the database down (OWASP API4).
    - pool_timeout: if all are busy, wait this long and then fail, instead of piling up requests.
    - pool_recycle: renew old connections; pool_pre_ping drops dead ones (database restarted).
    - With PgBouncer in transaction mode, consecutive transactions may land on different server
      connections, so psycopg must not keep prepared statements (prepare_threshold=None).
    """
    if _is_sqlite:
        return {}
    options = {
        "pool_size": settings.db_pool_size,
        "max_overflow": settings.db_max_overflow,
        "pool_timeout": settings.db_pool_timeout,
        "pool_recycle": settings.db_pool_recycle,
        "pool_pre_ping": True,
    }
    if settings.db_pgbouncer:
        options["connect_args"] = {"prepare_threshold": None}
    return options


engine = create_engine(settings.database_url, **_pool_options())

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db() -> Iterator[Session]:
    """One session per request. Anything not committed is rolled back when it closes."""
    with SessionLocal() as db:
        yield db


def set_audit_user(db: Session, user_id: int) -> None:
    """Tell the database triggers who is making the change.

    Call it before writing to registro_entradas or asistencia, and commit
    in the same transaction (the setting only lives until the transaction ends).
    """
    if db.get_bind().dialect.name != "postgresql":
        return
    db.execute(text("SELECT set_config('app.id_usuario', :user_id, true)"), {"user_id": str(user_id)})
