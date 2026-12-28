"""The job page (C2, #36): the page itself, why buttons are off, the last
lines of a failed job, and downloading a log."""
import re

import pytest

from ravel import accounts, actions, explain, permissions, store
from ravel_web import logstream
from ravel_web.app import create_app

PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setattr("ravel.accounts.getpass.getuser", lambda: "nathan")
    (tmp_path / "logs").mkdir()
    (tmp_path / "recipes").mkdir()
    (tmp_path / "recipes" / "train.yaml").write_text("name: Train a model\ncommand: echo hi\n")
    return tmp_path


@pytest.fixture
def team():
    accounts.create_admin("root", PASSWORD)
    for name in ("maya", "sam"):
        accounts.accept_link(accounts.invite_user(name, accounts.MEMBER), PASSWORD, PASSWORD)


def _client(username=None):
    client = create_app().test_client()
    if username:
        token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text).group(1)
        client.post("/login", data={"username": username, "password": PASSWORD, "csrf_token": token})
    return client


def _job(status="queued", log=None, command=("echo", "x"), recipe="train", returncode=1, stdout=""):
    job_id = store.add_job(list(command), gpus=0, owner="maya", recipe=recipe)
    if status == "canceled":
        actions.cancel(job_id, "maya")
    elif status != "queued":
        assert store.try_claim_job(job_id, [])
        if status != "running":
            assert store.set_job_finished(job_id, status, returncode, stdout, "")
    if log is not None:
        with open(store.job_log_path(job_id), "wb") as f:
            f.write(log)
    return job_id


def _detail(username, job_id):
    return _client(username).get(f"/api/jobs/{job_id}").get_json()


# --- The page ---------------------------------------------------------------------------------

def test_page_names_the_job(team):
    page = _client("sam").get(f"/jobs/{_job()}")
    assert page.status_code == 200
    assert '<h1 id="name">Train a model</h1>' in page.text


def test_page_escapes_the_command(team):
    page = _client("maya").get(f"/jobs/{_job(command=['echo', '</script><script>alert(1)</script>'], recipe=None)}")
    assert "<script>alert(1)" not in page.text


def test_unknown_job_has_a_way_out(team):
    page = _client("maya").get("/jobs/<script>x")
    assert page.status_code == 404
    assert "There&#39;s no job" in page.text or "There's no job" in page.text
    assert "<script>x" not in page.text
    assert 'href="/"' in page.text


def test_page_needs_sign_in_and_comes_back(team):
    job_id = _job()
    response = _client().get(f"/jobs/{job_id}")
    assert response.status_code == 302
    assert response.headers["Location"].startswith("/login?next=/jobs/" + job_id)


def test_page_works_without_accounts():
    assert _client().get(f"/jobs/{_job()}").status_code == 200


def test_other_pages_link_here():
    client = _client()
    assert "/jobs/${encodeURIComponent(job.id)}" in client.get("/").text
    assert "/jobs/${encodeURIComponent(data.job.id)}" in client.get("/new").text


def test_job_names():
    assert explain.job_name({"recipe": "train", "command": ["echo"]}) == "Train a model"
    assert explain.job_name({"recipe": "deleted", "command": ["echo"]}) == "deleted"
    assert explain.job_name({"command": ["python3", "x.py"]}) == "python3 x.py"
    assert len(explain.job_name({"command": ["x" * 500]})) == explain.NAME_CHARS


# --- Why a button is off ------------------------------------------------------------------------

def test_owner_can_stop_a_running_job_and_others_see_why_not(team):
    job_id = _job("running")
    assert not {"stop", "rerun"} & set(_detail("maya", job_id)["why_not"])
    assert not {"stop", "rerun"} & set(_detail("root", job_id)["why_not"])
    why_not = _detail("sam", job_id)["why_not"]
    assert why_not["stop"] == "Only maya or an admin can stop this job."
    assert why_not["rerun"] == "Only maya or an admin can rerun this job."


@pytest.mark.parametrize(
    "status, action, reason",
    [
        ("queued", "stop", "It hasn't started yet. Cancel it instead."),
        ("running", "cancel", "It has already started. Stop it instead."),
        ("done", "stop", "It isn't running any more."),
        ("done", "cancel", "It has already ended."),
        ("running", "remove", "It hasn't ended yet."),
        ("done", "undo-cancel", "It isn't canceled."),
    ],
)
def test_state_reasons(team, status, action, reason):
    assert _detail("maya", _job(status))["why_not"][action] == reason


def test_every_action_is_either_available_or_explained(team):
    for status in ("queued", "running", "done", "failed", "stopped", "canceled"):
        job = store.get_job(_job(status))
        for action in permissions.JOB_ACTIONS:
            assert (action in actions.available(job)) == (actions.unavailable_reason(job, action) is None)


def test_member_sees_why_a_typed_command_cannot_be_run_again(team):
    job_id = _job("done", recipe=None)
    assert _detail("maya", job_id)["why_not"]["rerun"] == permissions.COMMAND_REFUSED_MESSAGE
    assert "rerun" not in _detail("root", job_id)["why_not"]


# --- The last lines of a failed job ----------------------------------------------------------------

def test_failed_job_shows_its_last_20_lines(team):
    job_id = _job("failed", log="".join(f"line {i}\n" for i in range(50)).encode())
    data = _detail("sam", job_id)
    assert data["last_lines"] == [f"line {i}" for i in range(30, 50)]
    assert data["status"]["next_step"]


def test_only_failed_jobs_send_last_lines(team):
    assert _detail("maya", _job("done", log=b"hi\n"))["last_lines"] == []


def test_last_lines_look_like_a_terminal_left_them():
    job = store.get_job(_job("failed", log=b"start\r\n10%\r50%\r100%\r\n\x1b[31mError: no\x1b[0m caf\xc3\xa9\r\n\r\n"))
    assert logstream.last_lines(job) == ["start", "100%", "Error: no café"]


def test_last_lines_of_a_huge_log_are_whole():
    job = store.get_job(_job("failed", log=b"".join(b"%07d %s\n" % (i, b"x" * 2000) for i in range(2000))))
    lines = logstream.last_lines(job)
    assert 1 < len(lines) <= 20
    assert all(re.match(r"^\d{7} x{2000}$", line) for line in lines)
    assert lines[-1].startswith("0001999")


def test_last_lines_without_a_log():
    assert logstream.last_lines(store.get_job(_job("failed"))) == []
    assert logstream.last_lines(store.get_job(_job("failed", log=b"\n\n"))) == []
    assert logstream.last_lines(store.get_job(_job("failed", stdout="a\nb\n"))) == ["a", "b"]


# --- Download -----------------------------------------------------------------------------------------

def test_download_sends_the_whole_log(team):
    log = b"0123456789abcde\n" * 20_000  # more than one chunk, and more than the page shows
    job_id = _job("done", log=log)
    response = _client("sam").get(f"/api/jobs/{job_id}/log/download")
    assert response.status_code == 200
    assert response.data == log
    assert response.headers["Content-Length"] == str(len(log))
    assert response.headers["Content-Disposition"] == f'attachment; filename="ravel-{job_id}.log"'
    assert response.mimetype == "text/plain"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_download_of_a_growing_log_matches_its_length():
    job_id = _job("running", log=b"one\n")
    size, chunks = logstream.whole_log(store.get_job(job_id))
    with open(store.job_log_path(job_id), "ab") as f:
        f.write(b"two\n")
    assert b"".join(chunks) == b"one\n" and size == 4


def test_download_falls_back_to_the_stored_output(team):
    job_id = _job("done", stdout="kept\n")
    assert _client("maya").get(f"/api/jobs/{job_id}/log/download").data == b"kept\n"
    assert _detail("maya", job_id)["log"]["bytes"] == 5


def test_download_with_nothing_to_send(team):
    client = _client("maya")
    for job_id in (_job(), _job("done", log=b"")):
        response = client.get(f"/api/jobs/{job_id}/log/download")
        assert response.status_code == 404
        assert "no output to download" in response.get_json()["error"]
    assert client.get("/api/jobs/nope1234/log/download").status_code == 404
    assert _client().get(f"/api/jobs/{job_id}/log/download").status_code == 401
