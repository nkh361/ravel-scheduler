import re
import sqlite3
from datetime import timedelta

import pytest
from click.testing import CliRunner

from ravel import accounts
from ravel.cli import main as cli_main
from ravel.store import get_meta

GOOD_PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.delenv("RAVEL_WEB_URL", raising=False)
    return tmp_path


@pytest.fixture
def client():
    from ravel_web.app import create_app

    return create_app().test_client()


def _expire_links(tmp_path):
    with sqlite3.connect(str(tmp_path / "ravel.db")) as conn:
        conn.execute("UPDATE user_links SET expires_at = '2000-01-01T00:00:00+00:00'")


def _token_from(output):
    return re.search(r"/account/(\S+)", output).group(1)


# --- Passwords ------------------------------------------------------------

def test_password_hash_round_trip():
    stored = accounts.hash_password(GOOD_PASSWORD)
    assert stored.startswith("scrypt$")
    assert GOOD_PASSWORD not in stored
    assert accounts.verify_password(GOOD_PASSWORD, stored)
    assert not accounts.verify_password(GOOD_PASSWORD + "x", stored)


def test_password_hashes_are_salted():
    assert accounts.hash_password(GOOD_PASSWORD) != accounts.hash_password(GOOD_PASSWORD)


@pytest.mark.parametrize("stored", [None, "", "plain", "md5$abc", "scrypt$x$y$z$!!$!!"])
def test_verify_password_rejects_bad_records(stored):
    assert not accounts.verify_password(GOOD_PASSWORD, stored)


@pytest.mark.parametrize(
    "password, confirm, message",
    [
        ("short", None, "at least 10 characters"),
        ("maya.lee", None, "at least 10"),
        ("MAYA.LEE.X", None, None),
        ("x" * 2000, None, "too long"),
        (GOOD_PASSWORD, GOOD_PASSWORD + "!", "don't match"),
    ],
)
def test_check_password(password, confirm, message):
    if message is None:
        accounts.check_password(password, "maya.lee", confirm)
        return
    with pytest.raises(accounts.AccountError, match=message):
        accounts.check_password(password, "maya.lee", confirm)


def test_password_cannot_equal_username():
    with pytest.raises(accounts.AccountError, match="same as your username"):
        accounts.check_password("maya.lee.long", "Maya.Lee.Long")


# --- Usernames and roles ----------------------------------------------------

@pytest.mark.parametrize("name", ["maya", "maya.lee", "m_l-2", "A" * 32, "7up"])
def test_valid_usernames(name):
    assert accounts.check_username(f"  {name} ") == name


@pytest.mark.parametrize("name", ["", "   ", "has space", "-dash", ".dot", "a" * 33, "maya@lab", "ünïcode"])
def test_invalid_usernames(name):
    with pytest.raises(accounts.AccountError):
        accounts.check_username(name)


@pytest.mark.parametrize("value, role", [("member", "member"), ("Power-User", "power_user"), ("power user", "power_user"), ("ADMIN", "admin")])
def test_parse_role(value, role):
    assert accounts.parse_role(value) == role


def test_parse_role_rejects_unknown():
    with pytest.raises(accounts.AccountError, match="isn't a role"):
        accounts.parse_role("superuser")


# --- Invites and links --------------------------------------------------------

def test_invite_creates_account_without_password():
    token = accounts.invite_user("maya", "member", invited_by="root")
    user = accounts.get_user("MAYA")  # usernames are case-insensitive
    assert user["username"] == "maya"
    assert user["role"] == "member"
    assert user["invited_by"] == "root"
    assert not user["has_password"]
    assert accounts.lookup_link(token)["purpose"] == accounts.INVITE


def test_link_token_is_stored_hashed(_state):
    token = accounts.invite_user("maya")
    with sqlite3.connect(str(_state / "ravel.db")) as conn:
        stored = [row[0] for row in conn.execute("SELECT token_hash FROM user_links")]
    assert token not in stored
    assert len(token) >= 40


def test_accept_link_sets_password_once():
    token = accounts.invite_user("maya")
    user = accounts.accept_link(token, GOOD_PASSWORD, GOOD_PASSWORD)
    assert user["has_password"]
    with pytest.raises(accounts.AccountError, match="already been used"):
        accounts.lookup_link(token)
    with pytest.raises(accounts.AccountError, match="already been used"):
        accounts.accept_link(token, "another long password", "another long password")


def test_accept_link_bad_password_leaves_link_usable():
    token = accounts.invite_user("maya")
    with pytest.raises(accounts.AccountError, match="at least 10"):
        accounts.accept_link(token, "short", "short")
    assert not accounts.get_user("maya")["has_password"]
    assert accounts.lookup_link(token)["username"] == "maya"


def test_expired_link_is_refused(_state):
    token = accounts.invite_user("maya")
    _expire_links(_state)
    with pytest.raises(accounts.AccountError, match="expired"):
        accounts.lookup_link(token)
    with pytest.raises(accounts.AccountError, match="expired"):
        accounts.accept_link(token, GOOD_PASSWORD, GOOD_PASSWORD)


def test_unknown_link_is_refused():
    with pytest.raises(accounts.AccountError, match="doesn't work"):
        accounts.lookup_link("not-a-real-token")


def test_reinvite_pending_user_replaces_link_and_role():
    old = accounts.invite_user("maya", "member")
    new = accounts.invite_user("Maya", "admin")
    assert accounts.get_user("maya")["role"] == "admin"
    with pytest.raises(accounts.AccountError, match="newer one"):
        accounts.lookup_link(old)
    assert accounts.lookup_link(new)["username"] == "maya"


def test_cannot_invite_active_user():
    token = accounts.invite_user("maya")
    accounts.accept_link(token, GOOD_PASSWORD, GOOD_PASSWORD)
    with pytest.raises(accounts.AccountError, match="reset-password maya"):
        accounts.invite_user("maya")


def test_reset_password_disables_old_password_now():
    token = accounts.invite_user("maya")
    accounts.accept_link(token, GOOD_PASSWORD, GOOD_PASSWORD)

    reset = accounts.reset_password("maya")

    assert not accounts.get_user("maya")["has_password"]
    assert accounts.lookup_link(reset)["purpose"] == accounts.RESET
    accounts.accept_link(reset, "a brand new passphrase", "a brand new passphrase")
    assert accounts.get_user("maya")["has_password"]


def test_reset_password_unknown_user():
    with pytest.raises(accounts.AccountError, match="no account called nobody"):
        accounts.reset_password("nobody")


def test_create_admin_and_has_admin():
    assert not accounts.has_admin()
    accounts.invite_user("pending-admin", "admin")
    assert not accounts.has_admin()  # can't sign in yet
    accounts.create_admin("root", GOOD_PASSWORD, GOOD_PASSWORD)
    assert accounts.has_admin()
    assert accounts.get_user("root")["role"] == "admin"


def test_create_admin_refuses_duplicate():
    accounts.create_admin("root", GOOD_PASSWORD)
    with pytest.raises(accounts.AccountError, match="already an account"):
        accounts.create_admin("ROOT", GOOD_PASSWORD)


def test_describe_status():
    accounts.invite_user("pending")
    accounts.invite_user("expired")
    done = accounts.invite_user("active")
    accounts.accept_link(done, GOOD_PASSWORD, GOOD_PASSWORD)
    accounts.reset_password(accounts.create_admin("root", GOOD_PASSWORD)["username"])

    users = {u["username"]: u for u in accounts.list_users()}
    assert accounts.describe_status(users["pending"]) == "Invite pending (link expires in 7 days)"
    assert accounts.describe_status(users["active"]) == "Active"
    assert accounts.describe_status(users["root"]).startswith("Password reset pending")
    later = accounts._now() + timedelta(days=8)
    assert accounts.describe_status(users["expired"], now=later) == "Invite link expired"


# --- Web URLs -------------------------------------------------------------------

def test_web_url_for():
    assert accounts.web_url_for("10.0.0.5", 8000) == "http://10.0.0.5:8000"
    assert accounts.web_url_for("::1", 80) == "http://[::1]:80"
    assert not accounts.web_url_for("0.0.0.0", 8000).startswith("http://0.0.0.0")


def test_resolve_web_url_order(monkeypatch):
    from ravel.store import set_meta

    assert accounts.resolve_web_url() == accounts.DEFAULT_WEB_URL
    set_meta("web_url", "http://gpu-box:8000")
    assert accounts.resolve_web_url() == "http://gpu-box:8000"
    monkeypatch.setenv("RAVEL_WEB_URL", "http://from-env:9000/")
    assert accounts.resolve_web_url() == "http://from-env:9000"
    assert accounts.resolve_web_url("http://explicit:1") == "http://explicit:1"


# --- CLI ----------------------------------------------------------------------

def test_cli_invite_prints_working_link():
    result = CliRunner().invoke(cli_main, ["user", "invite", "maya", "--role", "power-user", "--url", "http://gpu-box:8000"])
    assert result.exit_code == 0, result.output
    assert "Invite for maya (Power user)" in result.output
    assert "http://gpu-box:8000/account/" in result.output
    assert accounts.lookup_link(_token_from(result.output))["role"] == "power_user"


def test_cli_invite_warns_about_local_link():
    result = CliRunner().invoke(cli_main, ["user", "invite", "maya"])
    assert result.exit_code == 0
    assert "only opens on this computer" in result.output


def test_cli_invite_bad_username_explains():
    result = CliRunner().invoke(cli_main, ["user", "invite", "bad name"])
    assert result.exit_code == 1
    assert "can't be used as a username" in result.output


def test_cli_list_and_reset():
    runner = CliRunner()
    assert "No accounts yet" in runner.invoke(cli_main, ["user", "list"]).output
    token = _token_from(runner.invoke(cli_main, ["user", "invite", "maya"]).output)
    accounts.accept_link(token, GOOD_PASSWORD, GOOD_PASSWORD)
    assert "Active" in runner.invoke(cli_main, ["user", "list"]).output

    result = runner.invoke(cli_main, ["user", "reset-password", "maya"])
    assert result.exit_code == 0
    assert "old password no longer works" in result.output
    assert accounts.lookup_link(_token_from(result.output))["purpose"] == "reset"
    assert "Password reset pending" in runner.invoke(cli_main, ["user", "list"]).output


def _tty(monkeypatch, value=True):
    monkeypatch.setattr("ravel.cli._stdin_is_terminal", lambda: value)


def test_cli_create_admin_prompts_until_valid(monkeypatch):
    _tty(monkeypatch)
    answers = "short\nshort\n" + f"{GOOD_PASSWORD}\n{GOOD_PASSWORD}\n"
    result = CliRunner().invoke(cli_main, ["user", "create-admin", "root"], input=answers)
    assert result.exit_code == 0, result.output
    assert "at least 10 characters" in result.output
    assert "Admin account root created" in result.output
    assert accounts.has_admin()


def test_cli_create_admin_needs_terminal(monkeypatch):
    _tty(monkeypatch, False)
    result = CliRunner().invoke(cli_main, ["user", "create-admin", "root"])
    assert result.exit_code == 1
    assert not accounts.has_admin()


def _fake_server(monkeypatch):
    calls = []
    class FakeServer:
        def __init__(self, app, host, port, threads):
            calls.append({"app": app, "host": host, "port": port, "threads": threads})

        def run(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr("ravel_web.server.make_server", FakeServer)
    return calls


def test_web_on_localhost_needs_no_accounts(monkeypatch):
    calls = _fake_server(monkeypatch)
    result = CliRunner().invoke(cli_main, ["web"])
    assert result.exit_code == 0, result.output
    assert calls and calls[0]["host"] == "127.0.0.1"
    assert get_meta("web_url") == "http://127.0.0.1:8000"


def test_web_on_network_walks_through_admin_setup(monkeypatch):
    calls = _fake_server(monkeypatch)
    _tty(monkeypatch)
    answers = f"root\n{GOOD_PASSWORD}\n{GOOD_PASSWORD}\n"
    result = CliRunner().invoke(cli_main, ["web", "--host", "10.0.0.5", "--port", "9000"], input=answers)
    assert result.exit_code == 0, result.output
    assert "First-time setup" in result.output
    assert accounts.has_admin()
    assert calls and calls[0]["host"] == "10.0.0.5"
    assert get_meta("web_url") == "http://10.0.0.5:9000"

    # Next time there's an admin, so it starts straight away.
    again = CliRunner().invoke(cli_main, ["web", "--host", "10.0.0.5"])
    assert "First-time setup" not in again.output
    assert len(calls) == 2


def test_web_on_network_without_terminal_refuses(monkeypatch):
    calls = _fake_server(monkeypatch)
    _tty(monkeypatch, False)
    result = CliRunner().invoke(cli_main, ["web", "--host", "0.0.0.0"])
    assert result.exit_code == 1
    assert "ravel user create-admin" in result.output
    assert calls == []


# --- Web page -----------------------------------------------------------------

def test_invite_page_flow(client):
    token = accounts.invite_user("maya", "member")
    page = client.get(f"/account/{token}")
    assert page.status_code == 200
    assert "Welcome, maya" in page.text
    assert "Member" in page.text
    assert page.headers["Cache-Control"] == "no-store"
    assert page.headers["Referrer-Policy"] == "no-referrer"

    short = client.post(f"/account/{token}", data={"password": "short", "confirm": "short"})
    assert short.status_code == 400
    assert "at least 10 characters" in short.text

    mismatch = client.post(f"/account/{token}", data={"password": GOOD_PASSWORD, "confirm": "nope nope nope"})
    assert mismatch.status_code == 400
    assert "match" in mismatch.text

    done = client.post(f"/account/{token}", data={"password": GOOD_PASSWORD, "confirm": GOOD_PASSWORD})
    assert done.status_code == 200
    assert "all set, maya" in done.text
    assert accounts.verify_password(GOOD_PASSWORD, _stored_hash("maya"))

    reused = client.get(f"/account/{token}")
    assert reused.status_code == 410
    assert "already been used" in reused.text


def test_reset_page_wording(client):
    accounts.create_admin("root", GOOD_PASSWORD)
    token = accounts.reset_password("root")
    page = client.get(f"/account/{token}")
    assert "Choose a new password" in page.text
    assert "old password no longer works" in page.text


def test_expired_and_unknown_links_explain(client, _state):
    token = accounts.invite_user("maya")
    _expire_links(_state)
    expired = client.get(f"/account/{token}")
    assert expired.status_code == 410
    assert "expired" in expired.text
    assert "Ask your admin" in expired.text

    unknown = client.get("/account/nope")
    assert unknown.status_code == 410
    assert "copied all of it" in unknown.text


def test_page_escapes_usernames(client):
    # Usernames can't contain markup, but error text is escaped anyway.
    token = accounts.invite_user("maya")
    response = client.post(f"/account/{token}", data={"password": "<b>x</b>", "confirm": "<b>x</b>"})
    assert "<b>x</b>" not in response.text


def _stored_hash(username):
    from ravel.store import connect

    with connect() as conn:
        return conn.execute("SELECT password_hash FROM users WHERE username = ?", (username,)).fetchone()[0]
