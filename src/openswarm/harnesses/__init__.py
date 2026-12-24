"""The worker harnesses OpenSwarm can run, one module each.

To add a harness, write a ``Backend`` subclass in its own module (see ``base.py`` for
the interface and the existing modules for examples) and list it in ``HARNESSES``.
Nothing outside this package needs to change.
"""

from __future__ import annotations

import os
from typing import Any

from .agy import AgyBackend
from .pi import PiBackend
from .base import PROMPT_ARG, SERVER_NAME, Backend, Launch, TurnResult, worker_access, worker_mode
from .claude import ClaudeBackend
from .codex import CodexBackend
from .dsh import DshBackend

# In this order when nothing else picks one (see ``default_backend``).
HARNESSES: tuple[Backend, ...] = (ClaudeBackend(), CodexBackend(), DshBackend(), AgyBackend(), PiBackend())
BACKENDS: dict[str, Backend] = {b.name: b for b in HARNESSES}


def default_backend() -> str:
    """``$OPENSWARM_BACKEND``, else the harness we run inside, else the first CLI found."""
    chosen = os.environ.get("OPENSWARM_BACKEND", "").strip().lower()
    if chosen in BACKENDS:
        return chosen
    for be in HARNESSES:
        if be.inside():
            return be.name
    for be in HARNESSES:
        if be.available():
            return be.name
    return HARNESSES[0].name


def catalog(with_models: bool = True) -> list[dict[str, Any]]:
    """Every harness: whether it is installed here, how to write its models and reasoning
    efforts, and (``with_models``) the models it can list."""
    rows = []
    for be in HARNESSES:
        row: dict[str, Any] = {"backend": be.name, "name": be.label or be.name, "available": be.available(),
                               "fork": be.can_fork, "model_format": be.model_hint}
        if be.effort_hint:
            row["effort"] = be.effort_hint
        if be.efforts:
            row["efforts"] = list(be.efforts)
        known = be.models() if with_models and row["available"] else []
        if known:
            row["models"] = known
        rows.append(row)
    return rows


def labels() -> dict[str, str]:
    """``{backend: what people call it}``, for display."""
    return {b.name: b.label or b.name for b in HARNESSES}


__all__ = ["BACKENDS", "HARNESSES", "PROMPT_ARG", "SERVER_NAME", "AgyBackend", "Backend", "ClaudeBackend", "PiBackend",
           "CodexBackend", "DshBackend", "Launch", "TurnResult", "catalog", "default_backend", "labels", "worker_access", "worker_mode"]
