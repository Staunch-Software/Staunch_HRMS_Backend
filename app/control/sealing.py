"""Seals customer secrets kept in the control database (database URLs, data
keys) with TENANCY_MASTER_KEY. The master key lives only in the server
environment and an offline backup; losing it loses every customer's keys."""
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from app.core.config import settings
from app.core.tenancy import TenancyError


def _master_keys() -> tuple[str, ...]:
    keys = tuple(k.strip() for k in (settings.TENANCY_MASTER_KEY or "").split(",") if k.strip())
    if not keys:
        raise TenancyError("TENANCY_MASTER_KEY is not set; it is required when TENANCY_MODE=multi. "
                           "Create one with `python -m app.control.cli generate-master-key`.")
    return keys


@lru_cache(maxsize=4)
def _build(keys: tuple[str, ...]) -> MultiFernet:
    try:
        return MultiFernet([Fernet(k.encode("ascii")) for k in keys])
    except (ValueError, TypeError) as exc:
        raise TenancyError(f"TENANCY_MASTER_KEY contains an invalid key: {exc}") from exc


def seal(value: str) -> str:
    return _build(_master_keys()).encrypt(value.encode("utf-8")).decode("ascii")


def unseal(token: str) -> str:
    try:
        return _build(_master_keys()).decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise TenancyError("TENANCY_MASTER_KEY cannot open a value in the control database: "
                           "the key it was sealed with is missing.") from exc


def new_key() -> str:
    return Fernet.generate_key().decode("ascii")
