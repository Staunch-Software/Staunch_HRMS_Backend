"""Provider console API, mounted at /control-api. Exists only in multi mode
and only on the host names in CONSOLE_HOSTS."""
from fastapi import APIRouter, Depends

from app.control.console import auth, customers, operations, people
from app.control.console.security import require_console_host

CONSOLE_PREFIX = "/control-api"

console_router = APIRouter(prefix=CONSOLE_PREFIX, dependencies=[Depends(require_console_host)])
console_router.include_router(auth.router)
console_router.include_router(customers.router)
console_router.include_router(operations.router)
console_router.include_router(people.router)
