"""Long console actions (provisioning, releases) run on a thread of the
web process; the console polls the control database for progress. A key
can run only once at a time."""
import logging
import threading
from typing import Callable

logger = logging.getLogger(__name__)

_running: set[str] = set()
_lock = threading.Lock()
# Tests set this to run actions inline.
INLINE = False


def is_running(key: str) -> bool:
    with _lock:
        return key in _running


def start(key: str, action: Callable[[], None]) -> bool:
    """False when an action with this key is already running."""
    with _lock:
        if key in _running:
            return False
        _running.add(key)

    def run() -> None:
        try:
            action()
        except Exception:
            logger.exception("Console action %s failed", key)
        finally:
            with _lock:
                _running.discard(key)

    if INLINE:
        run()
    else:
        threading.Thread(target=run, name=f"console-{key}", daemon=True).start()
    return True
