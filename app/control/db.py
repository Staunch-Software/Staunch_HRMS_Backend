import threading
from typing import Optional

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.tenancy import TenancyError

_engine: Optional[Engine] = None
_engine_url: Optional[str] = None
_lock = threading.Lock()


def control_engine() -> Engine:
    global _engine, _engine_url
    url = (settings.CONTROL_DATABASE_URL or "").strip()
    if not url:
        raise TenancyError("CONTROL_DATABASE_URL is not set; it is required when TENANCY_MODE=multi.")
    with _lock:
        if _engine is None or _engine_url != url:
            if _engine is not None:
                _engine.dispose()
            if url.startswith("sqlite"):
                _engine = create_engine(url, connect_args={"check_same_thread": False})
            else:
                _engine = create_engine(url, pool_pre_ping=True, pool_size=2, max_overflow=3)
            _engine_url = url
        return _engine


def control_session() -> Session:
    return Session(bind=control_engine(), autoflush=False)


def reset_control_engine() -> None:
    global _engine, _engine_url
    with _lock:
        if _engine is not None:
            _engine.dispose()
        _engine, _engine_url = None, None
