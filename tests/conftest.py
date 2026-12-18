import pytest


@pytest.fixture(autouse=True)
def _web_never_starts_a_real_daemon(monkeypatch):
    """Submitting through the web API starts the daemon if it isn't running.

    In tests that would leave real daemon processes behind, running test jobs,
    so record the calls instead.
    """
    import ravel_web.app

    started = []
    monkeypatch.setattr(ravel_web.app, "_ensure_daemon", lambda: started.append(True))
    return started
