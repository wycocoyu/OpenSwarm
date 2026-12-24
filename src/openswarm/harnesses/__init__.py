"""The worker harnesses OpenSwarm can run, one module each.

To add a harness, write a ``Backend`` subclass in its own module (see ``base.py`` for
the interface and the existing modules for examples) and list it in ``HARNESSES``.
Nothing outside this package needs to change.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any

from .agy import AgyBackend
from .pi import PiBackend
from .base import (PROMPT_ARG, SERVER_NAME, Backend, Launch, TurnResult, is_quota_error, worker_access,
                   worker_mode)
from .claude import ClaudeBackend
from .codex import CodexBackend
from .dsh import DshBackend

# In this order when nothing else picks one (see ``default_backend``).
HARNESSES: tuple[Backend, ...] = (ClaudeBackend(), CodexBackend(), DshBackend(), AgyBackend(), PiBackend())
BACKENDS: dict[str, Backend] = {b.name: b for b in HARNESSES}

MODEL_TIMEOUT_SECONDS = 8.0  # per harness; OPENSWARM_MODEL_TIMEOUT overrides it
CATALOG_SECONDS = 120        # how long a catalog with its model lists is reused
_catalog_cache: tuple[float, list[dict[str, Any]]] | None = None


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


def _row(be: Backend) -> dict[str, Any]:
    """What is known about a harness without asking its CLI for anything."""
    row: dict[str, Any] = {"backend": be.name, "name": be.label or be.name, "available": be.available(),
                           "fork": be.can_fork, "model_format": be.model_hint}
    if be.effort_hint:
        row["effort"] = be.effort_hint
    if be.efforts:
        row["efforts"] = list(be.efforts)
    return row


def _fill(be: Backend, box: dict[str, Any]) -> None:
    """Ask one harness for its models, in its own thread: a CLI that cannot answer is one
    missing list, not a failed call for every other harness."""
    try:
        box["models"] = be.models() or []
    except Exception as exc:  # noqa: BLE001 - each harness probes a different CLI
        box["error"] = f"models failed: {exc}"[:200]


def model_budget() -> float:
    """Seconds to wait for one harness's model list (``OPENSWARM_MODEL_TIMEOUT``, default 8);
    ``0`` lists no models at all."""
    raw = (os.environ.get("OPENSWARM_MODEL_TIMEOUT") or "").strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        return MODEL_TIMEOUT_SECONDS


def catalog(with_models: bool = True, budget: float | None = None) -> list[dict[str, Any]]:
    """Every harness: whether it is installed here, how to write its models and reasoning
    efforts, and (``with_models``) the models it can list.

    The lists are probed at the same time, each cut off at ``model_budget()``: a harness that
    fetches its CLI on demand (dsh falls back to ``npx``) once held this call for a full
    minute, longer than a coordinator's tool timeout, so the whole ``models`` action failed.
    A harness still listing gets a ``models_note`` instead of a list; its own cache answers
    the next call from memory.
    """
    global _catalog_cache
    wait = model_budget() if budget is None else max(0.0, float(budget))
    # A budget of 0 means "do not probe": that answer is too thin to remember for two minutes.
    reuse = with_models and budget is None and wait > 0
    now = time.time()
    if reuse and _catalog_cache and now - _catalog_cache[0] < CATALOG_SECONDS:
        return [dict(row) for row in _catalog_cache[1]]
    rows = [_row(be) for be in HARNESSES]
    if with_models and wait:
        boxes: dict[str, dict[str, Any]] = {}
        threads: list[threading.Thread] = []
        for be, row in zip(HARNESSES, rows):
            if not row["available"]:
                continue
            box: dict[str, Any] = {}
            boxes[be.name] = box
            threads.append(threading.Thread(target=_fill, args=(be, box), name=f"models-{be.name}", daemon=True))
        for thread in threads:
            thread.start()
        ends = time.monotonic() + wait
        for thread in threads:
            thread.join(max(0.0, ends - time.monotonic()))
        for be, row in zip(HARNESSES, rows):
            box = boxes.get(be.name)
            if box is None:
                continue
            if "error" in box:
                row["models_note"] = box["error"]
            elif "models" in box:
                if box["models"]:
                    row["models"] = list(box["models"])
            else:
                row["models_note"] = f"still listing after {wait:g}s; it answers from its own cache next time"
    out = [{k: (list(v) if isinstance(v, list) else v) for k, v in row.items()} for row in rows]
    if reuse:
        _catalog_cache = (now, out)
    return out


def labels() -> dict[str, str]:
    """``{backend: what people call it}``, for display."""
    return {b.name: b.label or b.name for b in HARNESSES}


__all__ = ["BACKENDS", "HARNESSES", "PROMPT_ARG", "SERVER_NAME", "AgyBackend", "Backend", "ClaudeBackend", "PiBackend",
           "CodexBackend", "DshBackend", "Launch", "TurnResult", "catalog", "default_backend", "labels", "worker_access", "worker_mode"]
