from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from app.config import get_settings

settings = get_settings()
engine = create_engine(settings.database_url, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def init_db():
    from app import models  # noqa: F401
    Base.metadata.create_all(engine)


def transaction_query(session):
    """Expose bound SQL and RETURNING rows inside a single SQLAlchemy transaction."""
    def query(statement: str, params: dict):
        result = session.execute(text(statement), params)
        return result.mappings().first() if result.returns_rows else None

    return query
