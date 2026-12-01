from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from .models import Base
import os

# Defaults to local SQLite for easy development. 
# In production/Docker, we will pass a PostgreSQL URL via .env
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_DB_PATH = os.path.join(BASE_DIR, "undersec.db")
DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{DEFAULT_DB_PATH}")

connect_args = {"check_same_thread": False} if "sqlite" in DATABASE_URL else {}
engine = create_engine(DATABASE_URL, connect_args=connect_args)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

def init_db():
    """Creates all tables if they don't exist and adds columns introduced after the first release."""
    from sqlalchemy import inspect, text

    Base.metadata.create_all(bind=engine)
    existing = {c["name"] for c in inspect(engine).get_columns("query_logs")}
    added = {"decided_by": "VARCHAR DEFAULT 'none'", "findings": "VARCHAR DEFAULT ''", "source": "VARCHAR DEFAULT 'api'"}
    with engine.begin() as conn:
        for name, ddl in added.items():
            if name not in existing:
                conn.execute(text(f"ALTER TABLE query_logs ADD COLUMN {name} {ddl}"))

def get_db():
    """Dependency to get the database session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()