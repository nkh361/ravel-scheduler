import re
import sqlite3

import pytest

from ravel import accounts

PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    return tmp_path


def _app(require_sign_in=False):
    from ravel_web.app import create_app

    return create_app(require_sign_in=require_sign_in)


@pytest.fixture
def client():
    return _app().test_client()


@pytest.fixture
def maya():
    return accounts.create_admin("maya", PASSWORD)


def _form_csrf(response):
    return re.search(r'name="csrf_token" value="([^"]+)"', response.text).group(1)


def _sign_in(client, username="maya", password=PASSWORD, next_path="/"):
    token = _form_csrf(client.get(f"/login?next={next_path}"))
    return client.post(
        f"/login?next={next_path}",
        data={"username": username, "password": password, "csrf_token": token},
    )


def _page_csrf(client):
    return re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text).group(1)


# --- When sign-in is required ----------------------------------------------------

def test_single_user_install_needs_no_sign_in(client):
    assert client.get("/").status_code == 200
    assert client.get("/api/jobs").status_code == 200
    # /login has nothing to do, so it goes home.
    assert client.get("/login").headers["Location"] == "/"


def test_accounts_existing_requires_sign_in(client, maya):
    home = client.get("/")
    assert home.status_code == 302
    assert home.headers["Location"] == "/login?next=/"
    api = client.get("/api/summary")
    assert api.status_code == 401
    assert api.get_json()["error"] == "Please sign in again."


def test_network_mode_requires_sign_in_even_without_accounts():
    client = _app(require_sign_in=True).test_client()
    assert client.get("/").status_code == 302
    page = client.get("/login")
    assert "No one can sign in yet" in page.text


def test_pending_invites_only_keeps_ui_locked(client):
    accounts.invite_user("sam")
    assert client.get("/").status_code == 302
    assert "No one can sign in yet" in client.get("/login").text


def test_redirect_keeps_query_string(client, maya):
    response = client.get("/?status=running")
    assert response.headers["Location"] == "/login?next=/?status%3Drunning"


# --- Signing in -------------------------------------------------------------------

def test_sign_in_sets_secure_session_cookie(client, maya):
    response = _sign_in(client)
    assert response.status_code == 302
    assert response.headers["Location"] == "/"
    cookie = next(c for c in response.headers.getlist("Set-Cookie") if c.startswith("ravel_session="))
    assert "HttpOnly" in cookie
    assert "SameSite=Lax" in cookie
    assert "Max-Age=1209600" in cookie  # 14 days
    assert "Path=/" in cookie

    home = client.get("/")
    assert home.status_code == 200
    assert "Signed in as <strong>maya</strong> (Admin)" in home.text


def test_session_secret_is_stored_hashed(client, maya, _state):
    _sign_in(client)
    secret = client.get_cookie("ravel_session").value
    with sqlite3.connect(str(_state / "ravel.db")) as conn:
        stored = [row[0] for row in conn.execute("SELECT token_hash FROM sessions")]
    assert len(stored) == 1 and secret not in stored


def test_username_is_case_insensitive(client, maya):
    assert _sign_in(client, username="  MAYA ").status_code == 302


def test_sign_in_returns_to_next_page(client, maya):
    assert _sign_in(client, next_path="/api/summary").headers["Location"] == "/api/summary"


@pytest.mark.parametrize("bad", ["//evil.com", "http://evil.com/", "/\\evil.com", "evil.com", "https:/x"])
def test_sign_in_never_redirects_off_site(client, maya, bad):
    assert _sign_in(client, next_path=bad).headers["Location"] == "/"


def test_signed_in_actor_visiting_login_goes_home(client, maya):
    _sign_in(client)
    assert client.get("/login").headers["Location"] == "/"


def test_wrong_password_and_unknown_user_look_the_same(client, maya):
    wrong = _sign_in(client, password="not the password")
    unknown = _sign_in(client, username="nobody")
    assert wrong.status_code == unknown.status_code == 401
    message = "That username and password don&#39;t match"
    assert message in wrong.text and message in unknown.text
    assert 'value="nobody"' in unknown.text  # username kept, password not


def test_new_session_on_each_sign_in(client, maya, _state):
    _sign_in(client)
    first = client.get_cookie("ravel_session").value
    # Visiting /login while signed in redirects home, so post directly.
    token = _page_csrf(client)
    client.post("/login", data={"username": "maya", "password": PASSWORD, "csrf_token": token})
    assert client.get_cookie("ravel_session").value != first
    with sqlite3.connect(str(_state / "ravel.db")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1


# --- Throttling -------------------------------------------------------------------

def test_five_wrong_passwords_pause_sign_in(client, maya):
    for _ in range(4):
        assert "don&#39;t match" in _sign_in(client, password="wrong password!").text
    fifth = _sign_in(client, password="wrong password!")
    assert "paused for a minute" in fifth.text
    # Even the right password is refused while paused.
    assert "paused for a minute" in _sign_in(client).text


def test_pause_ends_after_a_minute(client, maya, _state):
    for _ in range(5):
        _sign_in(client, password="wrong password!")
    with sqlite3.connect(str(_state / "ravel.db")) as conn:
        conn.execute("UPDATE login_failures SET paused_until = '2000-01-01T00:00:00+00:00'")
    assert _sign_in(client).status_code == 302


def test_unknown_usernames_pause_the_same_way(client):
    accounts.create_admin("root", PASSWORD)
    for _ in range(5):
        response = _sign_in(client, username="ghost", password="wrong password!")
    assert "paused for a minute" in response.text


def test_success_resets_the_count(client, maya):
    for _ in range(4):
        _sign_in(client, password="wrong password!")
    assert _sign_in(client).status_code == 302
    client.post("/logout", data={"csrf_token": _page_csrf(client)})
    for _ in range(4):
        assert "don&#39;t match" in _sign_in(client, password="wrong password!").text


def test_authenticate_pending_account_fails_like_wrong_password():
    accounts.invite_user("sam")
    with pytest.raises(accounts.AccountError, match="don't match"):
        accounts.authenticate("sam", "anything at all")


# --- CSRF and cross-site requests ----------------------------------------------------

def test_sign_in_without_csrf_token_is_refused(client, maya):
    client.get("/login")
    response = client.post("/login", data={"username": "maya", "password": PASSWORD})
    assert response.status_code == 403
    assert "open for a while" in response.text
    assert client.get_cookie("ravel_session") is None


def test_sign_out_needs_the_session_csrf_token(client, maya):
    _sign_in(client)
    assert client.post("/logout", data={"csrf_token": "forged"}).status_code == 403
    assert client.get("/").status_code == 200  # still signed in
    header = client.post("/logout", headers={"X-CSRF-Token": _page_csrf(client)})
    assert header.status_code == 302


def test_cross_site_requests_are_refused(client, maya):
    _sign_in(client)
    token = _page_csrf(client)
    by_origin = client.post("/logout", data={"csrf_token": token}, headers={"Origin": "https://evil.com"})
    by_fetch = client.post("/logout", data={"csrf_token": token}, headers={"Sec-Fetch-Site": "cross-site"})
    assert by_origin.status_code == by_fetch.status_code == 403
    same = client.post("/logout", data={"csrf_token": token}, headers={"Origin": "http://localhost"})
    assert same.status_code == 302


def test_api_changes_without_token_get_json_error(client, maya):
    _sign_in(client)
    response = client.post("/api/jobs", json={})
    assert response.status_code == 403
    assert "error" in response.get_json()


def test_account_link_page_needs_no_csrf_token(client):
    token = accounts.invite_user("sam")
    response = client.post(f"/account/{token}", data={"password": PASSWORD, "confirm": PASSWORD})
    assert response.status_code == 200
    assert "Sign in to Ravel" in response.text  # links on to sign-in


# --- Sessions ending -------------------------------------------------------------------

def test_sign_out_ends_session(client, maya, _state):
    _sign_in(client)
    secret = client.get_cookie("ravel_session").value
    response = client.post("/logout", data={"csrf_token": _page_csrf(client)})
    assert response.headers["Location"] == "/login?signed_out=1"
    assert client.get_cookie("ravel_session") is None
    assert accounts.get_session(secret) is None
    assert "You&#39;re signed out." in client.get("/login?signed_out=1").text


def test_expired_session_is_signed_out(client, maya, _state):
    _sign_in(client)
    with sqlite3.connect(str(_state / "ravel.db")) as conn:
        conn.execute("UPDATE sessions SET expires_at = '2000-01-01T00:00:00+00:00'")
    assert client.get("/").status_code == 302
    assert client.get_cookie("ravel_session") is None  # stale cookie cleared


def test_password_reset_ends_sessions(client, maya):
    _sign_in(client)
    accounts.reset_password("maya")
    assert client.get("/api/summary").status_code == 401


def test_end_all_sessions(maya):
    one = accounts.create_session(maya["id"])
    two = accounts.create_session(maya["id"])
    accounts.end_all_sessions(maya["id"])
    assert accounts.get_session(one["token"]) is None
    assert accounts.get_session(two["token"]) is None


def test_garbage_cookie_is_ignored(client, maya):
    client.set_cookie("ravel_session", "garbage")
    assert client.get("/").status_code == 302


# --- ravel web -------------------------------------------------------------------------

def test_ravel_web_requires_sign_in_beyond_localhost(monkeypatch):
    from click.testing import CliRunner

    from ravel.cli import main as cli_main

    accounts.create_admin("root", PASSWORD)
    apps = []
    monkeypatch.setattr(
        "ravel_web.server.make_server",
        lambda app, host, port, threads: apps.append(app) or type("S", (), {"run": lambda s: None, "close": lambda s: None})(),
    )
    CliRunner().invoke(cli_main, ["web", "--host", "10.0.0.5"])
    CliRunner().invoke(cli_main, ["web"])
    assert apps[0].config["RAVEL_REQUIRE_SIGN_IN"] is True
    assert apps[1].config["RAVEL_REQUIRE_SIGN_IN"] is False
