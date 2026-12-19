"""Module switches per customer (provider console). A router that belongs to
a module answers 403 while the customer has that module off."""
from fastapi import HTTPException, status

from app.core import tenancy


def require_module(name: str):
    if name not in tenancy.MODULES:
        raise ValueError(f"Unknown module {name}")

    def dependency() -> None:
        if not tenancy.module_enabled(name):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                detail=f"{tenancy.MODULES[name]} is not enabled for your company.")
    dependency.__name__ = f"require_module_{name}"
    return dependency


def enabled_modules() -> list[str]:
    return [name for name in tenancy.MODULES if tenancy.module_enabled(name)]
