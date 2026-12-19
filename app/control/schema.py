"""Customer database schema versions against the code's migration head."""
import subprocess
import sys
from functools import lru_cache
from pathlib import Path
from typing import Optional

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

BACKEND_DIR = Path(__file__).resolve().parents[2]


@lru_cache(maxsize=1)
def _script() -> ScriptDirectory:
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return ScriptDirectory.from_config(config)


def code_head() -> str:
    return _script().get_current_head()


@lru_cache(maxsize=256)
def is_behind(revision: Optional[str]) -> bool:
    """True when a customer database at `revision` lacks migrations this code
    needs. A revision this code does not know is newer, so not behind."""
    if not revision:
        return False
    head = code_head()
    if revision == head:
        return False
    try:
        ancestors = {r.revision for r in _script().iterate_revisions(revision, "base")}
    except Exception:
        return False
    return head not in ancestors


def read_revision(database_url: str) -> Optional[str]:
    if database_url.startswith("sqlite"):
        database = make_url(database_url).database
        if not database or not Path(database).exists():
            return None
    connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
    engine = create_engine(database_url, connect_args=connect_args)
    try:
        with engine.connect() as conn:
            rows = [r[0] for r in conn.execute(text("SELECT version_num FROM alembic_version"))]
    except Exception:
        return None
    finally:
        engine.dispose()
    return ",".join(sorted(rows)) or None


def run_alembic(slug: str, *args: str, timeout: int = 1800) -> tuple[bool, str]:
    """Runs alembic for one customer in a separate process (alembic keeps
    module-level state, so customers are never migrated in threads)."""
    command = [sys.executable, "-m", "alembic", "-x", f"tenant={slug}", *(args or ("upgrade", "head"))]
    try:
        done = subprocess.run(command, cwd=BACKEND_DIR, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"Timed out after {timeout} s"
    output = (done.stdout + done.stderr).strip()
    return done.returncode == 0, output[-4000:]
