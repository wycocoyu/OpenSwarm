"""How harnesses are listed: probed at once, bounded, and cached.

A coordinator asks `models` to choose engines, and it is a tool call with a timeout, so one
CLI that has to be fetched (dsh falls back to `npx`) must not hold the whole answer.
"""

import time

import pytest

from openswarm import harnesses
from openswarm.harnesses import Backend, catalog, model_budget


class Probe(Backend):
    """A harness whose ``models`` waits ``delay`` seconds, returns ``result``, or raises."""

    def __init__(self, name, delay=0.0, result=(), error=""):
        self.name, self.label, self.binary = name, name, "true"
        self.delay, self.result, self.error = delay, list(result), error
        self.calls = 0

    def available(self):
        return True

    def models(self):
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        if self.error:
            raise RuntimeError(self.error)
        return self.result


@pytest.fixture(autouse=True)
def alone(monkeypatch):
    monkeypatch.setattr(harnesses, "_catalog_cache", None)
    monkeypatch.delenv("OPENSWARM_MODEL_TIMEOUT", raising=False)
    return monkeypatch


def test_a_slow_harness_cannot_hold_the_call(alone, monkeypatch):
    slow, fast = Probe("slow", delay=3, result=["late/x"]), Probe("fast", result=["now/y"])
    monkeypatch.setattr(harnesses, "HARNESSES", (slow, fast))
    started = time.time()
    rows = {row["backend"]: row for row in catalog(budget=0.5)}
    took = time.time() - started
    assert took < 1.5, f"the probes ran in series: {took:.1f}s"
    assert rows["fast"]["models"] == ["now/y"]
    assert "models" not in rows["slow"] and "still listing" in rows["slow"]["models_note"]


def test_a_harness_that_errors_is_only_a_missing_list(monkeypatch):
    broken, fine = Probe("broken", error="cli exploded"), Probe("fine", result=["a/b"])
    monkeypatch.setattr(harnesses, "HARNESSES", (broken, fine))
    rows = {row["backend"]: row for row in catalog()}
    assert "cli exploded" in rows["broken"]["models_note"]
    assert rows["fine"]["models"] == ["a/b"]


def test_results_are_cached_and_a_zero_budget_is_not(monkeypatch):
    counted = Probe("counted", result=["a/b"])
    monkeypatch.setattr(harnesses, "HARNESSES", (counted,))
    catalog()
    catalog()
    assert counted.calls == 1, "the second call should come from the cache"
    monkeypatch.setenv("OPENSWARM_MODEL_TIMEOUT", "0")
    assert model_budget() == 0.0
    assert "models" not in catalog()[0]
    monkeypatch.delenv("OPENSWARM_MODEL_TIMEOUT")
    assert catalog()[0]["models"] == ["a/b"], "a no-probe answer must not replace the cached one"
    assert counted.calls == 1
    monkeypatch.setattr(harnesses, "_catalog_cache", None)
    catalog()
    assert counted.calls == 2, "past the cache the harness is asked again"


def test_model_budget_reads_the_environment(monkeypatch):
    for raw, want in (("", harnesses.MODEL_TIMEOUT_SECONDS), ("5", 5.0), ("-1", 0.0),
                      ("soon", harnesses.MODEL_TIMEOUT_SECONDS)):
        monkeypatch.setenv("OPENSWARM_MODEL_TIMEOUT", raw)
        assert model_budget() == want


def test_rows_hold_what_a_coordinator_needs_without_probing(monkeypatch):
    quiet = Probe("quiet", result=["a/b"])
    quiet.effort_hint, quiet.efforts = "low, high", ("low", "high")
    monkeypatch.setattr(harnesses, "HARNESSES", (quiet,))
    row = catalog(budget=0)[0]
    assert row["backend"] == "quiet" and row["available"] is True and row["fork"] is True
    assert row["effort"] == "low, high" and row["efforts"] == ["low", "high"] and "models" not in row
