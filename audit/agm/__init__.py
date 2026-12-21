"""AGM-wise fallback classes. Each AGM has their own file — no merge conflicts."""
from __future__ import annotations

from typing import Set


class AGMFallback:
    """Base class for AGM-specific stockist rules."""

    AGM: str = ""

    # Override in subclass: stockist name (UPPER) -> set of flags to suppress
    SUPPRESS: dict[str, set[str]] = {}

    # Override in subclass: stockist name (UPPER) -> expected file format
    FORMATS: dict[str, str] = {}

    @classmethod
    def suppress_flags(cls, stockist_name: str) -> Set[str]:
        return cls.SUPPRESS.get((stockist_name or "").strip().upper(), set())

    @classmethod
    def expected_format(cls, stockist_name: str) -> str:
        return cls.FORMATS.get((stockist_name or "").strip().upper(), "")


# Registry: AGM name -> class
_registry: dict[str, type[AGMFallback]] = {}


def _norm(name: str) -> str:
    return (name or "").strip().upper().replace(" ", "-")


def register(cls: type[AGMFallback]) -> type[AGMFallback]:
    _registry[_norm(cls.AGM)] = cls
    return cls


def get_fallback(agm_name: str) -> type[AGMFallback] | None:
    return _registry.get(_norm(agm_name))


def get_suppress_flags(agm_name: str, stockist_name: str) -> Set[str]:
    fb = get_fallback(agm_name)
    if fb is None:
        return set()
    return fb.suppress_flags(stockist_name)


def load_all():
    """Import all AGM modules to populate the registry."""
    import importlib
    import pkgutil
    import os
    pkg_dir = os.path.dirname(__file__)
    for _, name, _ in pkgutil.iter_modules([pkg_dir]):
        if name.startswith("_"):
            continue
        importlib.import_module(f".{name}", __package__)
