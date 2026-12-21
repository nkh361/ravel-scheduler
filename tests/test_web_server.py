import errno
import json
import os
import socket
import threading
import urllib.request

import pytest
from click.testing import CliRunner

from ravel import accounts, store
from ravel.cli import main as cli_main
from ravel_web import server as web_server
from ravel_web.app import create_app

PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setattr("ravel.accounts.getpass.getuser", lambda: "nathan")
    return tmp_path


@pytest.fixture
def fake_server(monkeypatch):
    """Record what `ravel web` would serve, without serving it."""
    made = []

    class FakeServer:
        error = None
        on_run = None

        def __init__(self, app, host, port, threads):
            if FakeServer.error:
                raise FakeServer.error
            self.closed = False
            made.append({"app": app, "host": host, "port": port, "threads": threads, "server": self})

        def run(self):
            if FakeServer.on_run:
                FakeServer.on_run()

        def close(self):
            self.closed = True

    monkeypatch.setattr("ravel_web.server.make_server", FakeServer)
    FakeServer.made = made
    return FakeServer


def _web(*args, code=0):
    result = CliRunner().invoke(cli_main, ["web", *args])
    assert result.exit_code == code, result.output
    return " ".join(result.output.split())


# --- ravel web ------------------------------------------------------------------------

def test_serves_with_waitress_and_enough_threads_by_default(fake_server, _state):
    output = _web()
    made = fake_server.made[0]
    assert (made["host"], made["port"], made["threads"]) == ("127.0.0.1", 8000, 16)
    assert "ravel web is running at http://127.0.0.1:8000 (Ctrl+C to stop)" in output
    assert f"Jobs, accounts and recipes: {_state}" in output
    assert "there are no accounts yet, so there's no sign-in" in output
    assert made["server"].closed
    assert output.endswith("Stopped ravel web.")


def test_threads_can_be_raised_but_not_below_four(fake_server):
    _web("--threads", "40")
    assert fake_server.made[0]["threads"] == 40
    assert "4" in _web("--threads", "2", code=2)
    assert len(fake_server.made) == 1


def test_says_everyone_signs_in_once_accounts_exist(fake_server):
    accounts.create_admin("root", PASSWORD)
    assert "Everyone signs in." in _web()
    assert "Everyone signs in." in _web("--host", "10.0.0.5")


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_this_computer_only_needs_no_accounts(fake_server, host):
    _web("--host", host)
    assert fake_server.made[0]["app"].config["RAVEL_REQUIRE_SIGN_IN"] is False


@pytest.mark.parametrize("host", ["0.0.0.0", "10.0.0.5", "::", "gpu-box"])
def test_anywhere_else_needs_an_admin_first(fake_server, monkeypatch, host):
    monkeypatch.setattr("ravel.cli._stdin_is_terminal", lambda: False)
    output = _web("--host", host, code=1)
    assert f"won't listen on {host} until an admin account exists" in output
    assert "Create one with: ravel user create-admin <username>" in output
    assert fake_server.made == []


def test_a_taken_port_says_what_to_do(fake_server):
    fake_server.error = OSError(errno.EADDRINUSE, "Address already in use")
    output = _web(code=1)
    assert output == (
        "Port 8000 on 127.0.0.1 is already in use. Is ravel web already running? "
        "Stop it, or pick another port with --port."
    )
    assert store.get_meta("web_url") is None  # nothing recorded for an address we never served


@pytest.mark.skipif(os.name != "nt", reason="only Windows reports a taken port as access denied")
def test_a_port_windows_refuses_says_what_to_do(fake_server):
    fake_server.error = OSError(errno.EACCES, "access denied")
    output = _web(code=1)
    assert "already in use, or reserved by Windows" in output
    assert "pick another port with --port" in output


def test_other_listen_errors_are_reported(fake_server):
    fake_server.error = OSError(errno.EADDRNOTAVAIL, "Can't assign requested address")
    assert "ravel web can't listen on 127.0.0.1:8000" in _web(code=1)


def test_ctrl_c_stops_it_cleanly(fake_server):
    def interrupted():
        raise KeyboardInterrupt

    fake_server.on_run = interrupted
    output = _web()
    assert output.endswith("Stopped ravel web.")
    assert fake_server.made[0]["server"].closed


# --- The real server -----------------------------------------------------------------

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_waitress_serves_the_app_and_streams_logs(_state):
    (_state / "logs").mkdir()
    job_id = store.add_job(["echo"], gpus=0, owner="maya")
    store.try_claim_job(job_id, [])
    store.set_job_finished(job_id, "done", 0, "", "")
    (_state / "logs" / f"{job_id}.log").write_text("hello\n")

    port = _free_port()
    server = web_server.make_server(create_app(), "127.0.0.1", port, threads=4)

    def run():
        try:
            server.run()
        except OSError:
            pass  # closing from the test's thread pulls the socket out from under select()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/summary", timeout=5) as response:
            assert response.headers["Server"] == "ravel"
            assert json.load(response)["counts"]["done"] == 1
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/jobs/{job_id}/log", timeout=5) as response:
            assert response.headers["Content-Type"].startswith("text/event-stream")
            assert response.headers["X-Accel-Buffering"] == "no"
            body = response.read().decode()
        assert '"text": "hello\\n"' in body
        assert "event: end" in body
    finally:
        server.close()
        thread.join(timeout=5)


def test_a_real_taken_port_fails_before_serving():
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        with pytest.raises(OSError) as raised:
            web_server.make_server(create_app(), "127.0.0.1", port)
        # Windows reports a port another program holds as "access denied".
        assert raised.value.errno in ((errno.EACCES, errno.EADDRINUSE) if os.name == "nt" else (errno.EADDRINUSE,))


def test_sigterm_stops_it_like_ctrl_c_and_is_put_back_after(fake_server):
    import signal

    before = signal.getsignal(signal.SIGTERM)
    fake_server.on_run = lambda: signal.raise_signal(signal.SIGTERM)  # os.kill would end this process on Windows
    output = _web()
    assert output.endswith("Stopped ravel web.")
    assert fake_server.made[0]["server"].closed
    assert signal.getsignal(signal.SIGTERM) == before
