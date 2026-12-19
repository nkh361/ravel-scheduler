import re

import pytest

from ravel import accounts, permissions, store
from ravel.permissions import (
    CANCEL,
    COMMAND,
    JOB_ACTIONS,
    RECIPE,
    REMOVE,
    RERUN,
    RESTORE,
    STOP,
    UNDO_CANCEL,
)

PASSWORD = "correct horse battery"
ADMIN = {"username": "root", "role": accounts.ADMIN}
POWER = {"username": "priya", "role": accounts.POWER_USER}
MEMBER = {"username": "maya", "role": accounts.MEMBER}
OWNER_ACTIONS = [STOP, CANCEL, UNDO_CANCEL, RERUN, REMOVE]


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setattr("ravel.accounts.getpass.getuser", lambda: "nathan")
    return tmp_path


# --- The rules ------------------------------------------------------------------------

@pytest.mark.parametrize("actor", [ADMIN, POWER, MEMBER])
def test_everyone_can_start_recipes(actor):
    assert permissions.start_problem(actor, RECIPE) is None


def test_only_power_users_and_admins_can_type_commands():
    assert permissions.start_problem(ADMIN, COMMAND) is None
    assert permissions.start_problem(POWER, COMMAND) is None
    assert permissions.start_problem(MEMBER, COMMAND) == permissions.COMMAND_REFUSED_MESSAGE
    assert "Pick a recipe instead" in permissions.COMMAND_REFUSED_MESSAGE


@pytest.mark.parametrize("action", OWNER_ACTIONS)
@pytest.mark.parametrize("actor", [POWER, MEMBER])
def test_owners_can_manage_their_own_jobs(actor, action):
    job = {"owner": actor["username"].upper()}  # matched ignoring case
    assert permissions.job_action_problem(actor, job, action) is None


@pytest.mark.parametrize(
    "action, verb",
    [(STOP, "stop"), (CANCEL, "cancel"), (UNDO_CANCEL, "undo the cancel of"), (RERUN, "rerun"), (REMOVE, "remove")],
)
@pytest.mark.parametrize("actor", [POWER, MEMBER])
def test_others_jobs_are_refused_with_owner_named(actor, action, verb):
    problem = permissions.job_action_problem(actor, {"owner": "sam"}, action)
    assert problem == f"Only sam or an admin can {verb} this job."


@pytest.mark.parametrize("action", list(JOB_ACTIONS))
def test_admins_can_act_on_any_job(action):
    for owner in ("sam", "cli", "earlier jobs", None):
        assert permissions.job_action_problem(ADMIN, {"owner": owner}, action) is None


@pytest.mark.parametrize("actor", [POWER, MEMBER])
def test_only_admins_restore(actor):
    problem = permissions.job_action_problem(actor, {"owner": actor["username"]}, RESTORE)
    assert problem == "Only an admin can restore jobs."


@pytest.mark.parametrize(
    "owner, reason",
    [
        ("cli", "it was started from the command line without a ravel account"),
        ("earlier jobs", "it was started before ravel recorded who starts jobs"),
        (None, "nobody owns it"),
    ],
)
def test_jobs_without_an_account_are_admin_only(owner, reason):
    problem = permissions.job_action_problem(MEMBER, {"owner": owner}, STOP)
    assert problem == f"Only an admin can stop this job, because {reason}."


@pytest.mark.parametrize("actor", [None, {}, {"role": accounts.ADMIN}])
def test_no_actor_is_refused(actor):
    assert permissions.start_problem(actor, RECIPE) == "Please sign in again."
    assert permissions.job_action_problem(actor, {"owner": "x"}, STOP) == "Please sign in again."


def test_unknown_role_is_refused_even_for_own_job():
    odd = {"username": "maya", "role": "superuser"}
    assert "role ravel doesn't recognise" in permissions.job_action_problem(odd, {"owner": "maya"}, STOP)
    assert "role ravel doesn't recognise" in permissions.start_problem(odd, RECIPE)


def test_check_functions_raise_with_the_reason():
    with pytest.raises(permissions.PermissionDenied, match="Only sam or an admin can stop this job."):
        permissions.check_job_action(MEMBER, {"owner": "sam"}, STOP)
    with pytest.raises(permissions.PermissionDenied, match="Only power users"):
        permissions.check_start(MEMBER, COMMAND)
    permissions.check_start(POWER, COMMAND)  # allowed: no exception


def test_unknown_action_or_kind_is_a_programming_error():
    with pytest.raises(ValueError):
        permissions.job_action_problem(ADMIN, {}, "explode")
    with pytest.raises(ValueError):
        permissions.start_problem(ADMIN, "script")


# --- Every endpoint, every role -------------------------------------------------------------

def _account(username, role):
    if role == accounts.ADMIN:
        accounts.create_admin(username, PASSWORD)
    else:
        token = accounts.invite_user(username, role)
        accounts.accept_link(token, PASSWORD, PASSWORD)


@pytest.fixture
def team():
    _account("root", accounts.ADMIN)
    _account("priya", accounts.POWER_USER)
    _account("maya", accounts.MEMBER)
    return {
        "root": store.add_job(["echo", "root"], owner="root"),
        "priya": store.add_job(["echo", "priya"], owner="priya"),
        "maya": store.add_job(["echo", "maya"], owner="maya"),
        "cli": store.add_job(["echo", "cli"], owner="cli"),
    }


def _client(username=None):
    from ravel_web.app import create_app

    client = create_app().test_client()
    if username:
        page = client.get("/login")
        token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        response = client.post("/login", data={"username": username, "password": PASSWORD, "csrf_token": token})
        assert response.status_code == 302
    token = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text)
    client.csrf = token.group(1) if token else None
    return client


def _post(client, path, body=None):
    return client.post(path, json={} if body is None else body, headers={"X-CSRF-Token": client.csrf})


ALLOWED = "allowed"


def _passed_permission_check(response):
    """Allowed actions answer 200, or 409 when the job isn't in a state for them
    (stopping a queued job, say); never 403."""
    return response.status_code in (200, 409)


@pytest.fixture
def hello_recipe(_state):
    (_state / "recipes").mkdir()
    (_state / "recipes" / "hello.yaml").write_text("name: Hello\ncommand: echo hello\n")


@pytest.mark.parametrize(
    "username, body, status",
    [
        ("root", {"command": "echo hi"}, 201),
        ("priya", {"command": "echo hi"}, 201),
        ("maya", {"command": "echo hi"}, 403),
        ("root", {"recipe": "hello"}, 201),
        ("priya", {"recipe": "hello"}, 201),
        ("maya", {"recipe": "hello"}, 201),
    ],
)
def test_start_endpoint_by_role(team, hello_recipe, username, body, status):
    before = len(store.list_jobs())
    response = _post(_client(username), "/api/jobs", body)
    assert response.status_code == status
    if status == 403:
        assert response.get_json()["error"] == permissions.COMMAND_REFUSED_MESSAGE
        assert len(store.list_jobs()) == before  # nothing queued
    else:
        assert response.get_json()["job"]["owner"] == username


@pytest.mark.parametrize("action", OWNER_ACTIONS)
@pytest.mark.parametrize(
    "username, job, allowed",
    [
        ("root", "maya", True),
        ("root", "cli", True),
        ("priya", "priya", True),
        ("priya", "maya", False),
        ("priya", "cli", False),
        ("maya", "maya", True),
        ("maya", "priya", False),
        ("maya", "root", False),
    ],
)
def test_job_action_endpoints_by_role(team, username, job, allowed, action):
    response = _post(_client(username), f"/api/jobs/{team[job]}/{action}")
    if allowed:
        assert _passed_permission_check(response), response.get_json()
    else:
        assert response.status_code == 403
        expected = permissions.job_action_problem({"username": username, "role": "member"}, {"owner": job}, action)
        assert response.get_json()["error"] == expected


@pytest.mark.parametrize("username, status", [("root", ALLOWED), ("priya", 403), ("maya", 403)])
def test_restore_endpoint_is_admin_only(team, username, status):
    response = _post(_client(username), f"/api/jobs/{team[username]}/restore")
    if status == ALLOWED:
        assert response.status_code == 409  # allowed, but the job isn't removed
        assert response.get_json()["error"].endswith("isn't removed, so there's nothing to restore.")
    else:
        assert response.status_code == status
        assert response.get_json()["error"] == "Only an admin can restore jobs."


def test_refusal_names_the_owner(team):
    response = _post(_client("maya"), f"/api/jobs/{team['priya']}/stop")
    assert response.get_json() == {"error": "Only priya or an admin can stop this job."}


def test_signed_out_requests_never_reach_the_checks(team):
    client = _client()
    login = client.get("/login").text  # a CSRF token from before sign-in
    client.csrf = re.search(r'name="csrf_token" value="([^"]+)"', login).group(1)
    assert _post(client, "/api/jobs", {"recipe": "train"}).status_code == 401
    assert _post(client, f"/api/jobs/{team['maya']}/stop").status_code == 401


def test_job_endpoints_still_need_csrf_token(team):
    client = _client("root")
    response = client.post(f"/api/jobs/{team['maya']}/stop", json={})
    assert response.status_code == 403
    assert "Only" not in response.get_json()["error"]


def test_unknown_job_action_and_bad_body(team):
    client = _client("root")
    assert _post(client, "/api/jobs/nope1234/stop").status_code == 404
    assert "There's no job nope1234" in _post(client, "/api/jobs/nope1234/stop").get_json()["error"]
    assert _post(client, f"/api/jobs/{team['root']}/explode").status_code == 404
    bad = client.post("/api/jobs", data="not json", headers={"X-CSRF-Token": client.csrf})
    assert bad.status_code == 400


def test_single_user_install_can_do_everything():
    job = store.add_job(["echo", "x"], owner="someone-else")
    client = _client()
    assert _post(client, "/api/jobs", {"command": "echo hi"}).status_code == 201
    for action in JOB_ACTIONS:
        assert _passed_permission_check(_post(client, f"/api/jobs/{job}/{action}"))


def test_network_mode_without_accounts_refuses():
    from ravel_web.app import create_app

    client = create_app(require_sign_in=True).test_client()
    assert client.post("/api/jobs", json={"command": "echo"}).status_code in (401, 403)
