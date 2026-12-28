"""Every address the web app answers, for every role, signed out and without a CSRF token.

EXPECTED has to list each one: adding an endpoint without deciding who may use
it fails test_every_endpoint_is_listed. What each action does is tested elsewhere.
"""
import re

import pytest

from ravel import accounts, store
from ravel_web import app as web_app
from ravel_web.auth import NO_CSRF_ENDPOINTS, OPEN_ENDPOINTS, SAFE_METHODS

PASSWORD = "correct horse battery"
ROLES = {"maya": accounts.MEMBER, "priya": accounts.POWER_USER, "root": accounts.ADMIN}

EVERYONE = {"maya": 200, "priya": 200, "root": 200}
ADMINS = {"maya": 403, "priya": 403, "root": 200}
OWN_JOBS = {"maya": 200, "priya": 403, "root": 200}  # the job in each request is maya's

# (method, rule): (body, what each person gets). None: not about roles; see OPEN below.
EXPECTED = {
    ("GET", "/"): (None, EVERYONE),
    ("GET", "/new"): (None, EVERYONE),
    ("GET", "/people"): (None, ADMINS),
    ("GET", "/jobs/<job_id>"): (None, EVERYONE),
    ("GET", "/api/jobs"): (None, EVERYONE),
    ("GET", "/api/jobs/<job_id>"): (None, EVERYONE),
    ("GET", "/api/jobs/<job_id>/history"): (None, EVERYONE),
    ("GET", "/api/jobs/<job_id>/log"): (None, EVERYONE),
    ("GET", "/api/jobs/<job_id>/log/download"): (None, EVERYONE),
    ("GET", "/api/people"): (None, ADMINS),
    ("GET", "/api/recipes"): (None, EVERYONE),
    ("GET", "/api/resources"): (None, EVERYONE),
    ("GET", "/api/summary"): (None, EVERYONE),
    ("POST", "/api/jobs"): ({"command": "echo hi"}, {"maya": 403, "priya": 201, "root": 201}),
    ("POST", "/api/jobs/check"): ({"command": "echo hi"}, {"maya": 403, "priya": 200, "root": 200}),
    ("POST", "/api/jobs/<job_id>/<action>"): ({}, OWN_JOBS),
    ("POST", "/api/people/<username>/gpu-limit"): ({"limit": 2}, ADMINS),
    ("POST", "/logout"): ({}, {"maya": 302, "priya": 302, "root": 302}),
}
OPEN = {
    ("GET", "/login"),
    ("POST", "/login"),
    ("GET", "/account/<token>"),
    ("POST", "/account/<token>"),
    ("GET", "/docs"),
    ("GET", "/docs/<slug>"),
    ("GET", "/static/<path:filename>"),
}
CHANGES = [key for key in EXPECTED if key[0] not in SAFE_METHODS]


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("RAVEL_DB_PATH", raising=False)
    monkeypatch.setattr(web_app, "_ensure_daemon", lambda: None)


@pytest.fixture
def job():
    accounts.create_admin("root", PASSWORD)
    for name in ("maya", "priya"):
        accounts.accept_link(accounts.invite_user(name, ROLES[name]), PASSWORD, PASSWORD)
    job_id = store.add_job(["echo", "maya"], owner="maya")
    store.try_claim_job(job_id, [])
    store.set_job_finished(job_id, "done", 0, "hello\n", "")
    return job_id


def _rules(app):
    return {(method, rule.rule): rule for rule in app.url_map.iter_rules() for method in rule.methods - {"HEAD", "OPTIONS"}}


def _path(rule, job_id):
    return rule.replace("<job_id>", job_id).replace("<action>", "rerun").replace("<username>", "maya")


def _signed_in(username):
    client = web_app.create_app().test_client()
    token = _token(client)
    answer = client.post("/login", data={"username": username, "password": PASSWORD, "csrf_token": token})
    assert answer.status_code == 302
    client.token = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text).group(1)
    return client


def _token(client):
    return re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text).group(1)


def test_every_endpoint_is_listed():
    assert set(_rules(web_app.create_app())) == set(EXPECTED) | OPEN


def test_only_these_are_open_without_signing_in():
    rules = _rules(web_app.create_app())
    assert {rules[key].endpoint for key in OPEN} == OPEN_ENDPOINTS
    # The secret in an account link's own address is what authorises it.
    assert NO_CSRF_ENDPOINTS == {"account_link"}


@pytest.mark.parametrize("username", ROLES)
@pytest.mark.parametrize("key", EXPECTED, ids=" ".join)
def test_each_role(job, username, key):
    method, rule = key
    body, expected = EXPECTED[key]
    client = _signed_in(username)
    headers = {} if method in SAFE_METHODS else {"X-CSRF-Token": client.token}
    answer = client.open(_path(rule, job), method=method, json=body, headers=headers)
    assert answer.status_code == expected[username], answer.text[:300]
    answer.close()


@pytest.mark.parametrize("key", EXPECTED, ids=" ".join)
def test_signed_out(job, key):
    method, rule = key
    client = web_app.create_app().test_client()
    answer = client.open(_path(rule, job), method=method, json=EXPECTED[key][0], headers={"X-CSRF-Token": _token(client)})
    if rule.startswith("/api/"):
        assert answer.status_code == 401
    else:
        assert answer.status_code == 302 and answer.location.startswith("/login")


@pytest.mark.parametrize("token", [None, "wrong"])
@pytest.mark.parametrize("key", CHANGES, ids=" ".join)
def test_changes_need_a_csrf_token(job, key, token):
    client = _signed_in("root")  # an admin, so only the token can be what's wrong
    before = _everything()
    answer = client.open(_path(key[1], job), method=key[0], json=EXPECTED[key][0], headers={"X-CSRF-Token": token} if token else {})
    assert answer.status_code == 403
    assert _everything() == before
    assert client.get("/").status_code == 200  # still signed in


def _everything():
    return store.list_jobs(), [(u["username"], u["gpu_limit"]) for u in accounts.list_users()], store.list_job_events(store.list_jobs()[0]["id"]) if store.list_jobs() else []


@pytest.mark.parametrize("key", EXPECTED, ids=" ".join)
def test_one_person_on_their_own_computer_never_signs_in(key):
    job_id = store.add_job(["echo", "hi"])
    store.try_claim_job(job_id, [])
    store.set_job_finished(job_id, "done", 0, "hello\n", "")
    client = web_app.create_app().test_client()
    token = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text).group(1)
    answer = client.open(_path(key[1], job_id), method=key[0], json=EXPECTED[key][0], headers={"X-CSRF-Token": token})
    if key[1].endswith("/gpu-limit"):
        assert answer.status_code == 404  # there are no accounts to limit
    else:
        assert answer.status_code in (200, 201, 302), answer.text[:300]
    answer.close()
