import pytest

from openswarm import daemon, member, server, team, user


@pytest.fixture(autouse=True)
def no_background_daemons(monkeypatch):
    """No test starts a real daemon: it would run real agent CLIs on the test's briefs.
    A test that wants to see the call patches ``ensure_daemon`` in the module it tests."""
    for module in (daemon, member, server, team, user):
        monkeypatch.setattr(module, "ensure_daemon", lambda swarm: None)
