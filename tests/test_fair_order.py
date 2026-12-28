"""Taking turns between people with equal priority (E2, #45)."""
import pytest
from click.testing import CliRunner

from ravel import accounts, daemon, explain, joblist, queue_order, store
from ravel.cli import main as cli_main


@pytest.fixture(autouse=True)
def started(monkeypatch, tmp_path):
    """The owners of jobs in the order the daemon started them. Jobs keep
    running until _finish_oldest()."""
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RAVEL_DB_PATH", str(tmp_path / "ravel.db"))
    monkeypatch.setenv("RAVEL_NO_GPU", "1")
    monkeypatch.setenv("RAVEL_MAX_WORKERS", "2")
    order = []
    monkeypatch.setattr(daemon, "_run_job", lambda job_id, gpus_assigned: order.append(job_id))
    return order


def _job(owner, priority=0, gpus=0, **kwargs):
    return store.add_job(["echo"], gpus=gpus, owner=owner, priority=priority, **kwargs)


def _owners(job_ids):
    return "".join(store.get_job(j)["owner"][0] for j in job_ids)


def _run_everything(started):
    """Run the queue to the end; the job that started first always finishes first."""
    ended = 0
    while store.list_jobs(["queued", "running"]):
        daemon.run_once(inline=True)
        store.set_job_finished(started[ended], "done", 0, "", "")
        ended += 1


def test_two_peoples_jobs_interleave(started):
    for _ in range(6):
        _job("maya")
    for _ in range(3):
        _job("sam")
    _run_everything(started)
    # sam came last, but doesn't wait for maya's whole sweep.
    assert _owners(started) == "msmsmsmmm"


def test_a_late_arrival_gets_the_next_free_slot(started):
    for _ in range(5):
        _job("maya")
    daemon.run_once(inline=True)
    sams = _job("sam")
    store.set_job_finished(started[0], "done", 0, "", "")
    daemon.run_once(inline=True)
    assert started[-1] == sams


def test_one_person_keeps_oldest_first(started):
    jobs = [_job("maya") for _ in range(5)]
    _run_everything(started)
    assert started == jobs


def test_people_take_turns_one_job_at_a_time(started, monkeypatch):
    monkeypatch.setenv("RAVEL_MAX_WORKERS", "1")  # the default
    for owner in ["maya"] * 6 + ["sam"] * 3 + ["lee"]:
        _job(owner)
    forecast = queue_order.queue()
    _run_everything(started)
    assert _owners(started) == "mslmsmsmmm"
    assert sorted(forecast, key=lambda j: forecast[j].index)[:3] == started[:3]


def test_turns_are_remembered_after_the_jobs_are_cleared(started, monkeypatch):
    monkeypatch.setenv("RAVEL_MAX_WORKERS", "1")
    _job("maya")
    _run_everything(started)
    store.clear_jobs()
    _job("MAYA")
    sams = _job("sam")
    daemon.run_once(inline=True)
    assert started[-1] == sams


def test_a_job_that_wasnt_claimed_doesnt_take_a_turn():
    job_id = _job("maya")
    assert store.try_claim_job(job_id, [])
    before = store.last_turns()
    assert not store.try_claim_job(job_id, [])
    assert store.last_turns() == before == {"maya": 1}


def test_ties_keep_oldest_first(started, monkeypatch):
    monkeypatch.setenv("RAVEL_MAX_WORKERS", "3")
    jobs = [_job("sam"), _job("maya"), _job("lee")]
    daemon.run_once(inline=True)
    assert started == jobs


def test_priority_still_comes_first(started):
    low = _job("sam")
    high = [_job("maya", priority=5) for _ in range(3)]
    _run_everything(started)
    assert started == [*high, low]


def test_owner_names_ignore_case(started):
    first, second, sams = _job("maya"), _job("MAYA"), _job("sam")
    daemon.run_once(inline=True)
    assert started == [first, sams]


def test_a_job_that_cant_start_doesnt_use_up_a_turn(started, monkeypatch):
    monkeypatch.setattr(daemon, "get_free_gpus", lambda n, reserved=None: [] if n else [])
    stuck, sams, mayas = _job("maya", gpus=1), _job("sam"), _job("maya")
    daemon.run_once(inline=True)
    assert sorted(started) == sorted([sams, mayas])
    assert store.get_job(stuck)["status"] == "queued"


def test_works_together_with_gpu_limits(started, monkeypatch):
    monkeypatch.setenv("RAVEL_MAX_WORKERS", "4")
    accounts.invite_user("maya")
    accounts.set_gpu_limit("maya", 1)
    mayas = [_job("maya", gpus=1) for _ in range(5)]
    sams = [_job("sam", gpus=1) for _ in range(5)]
    daemon.run_once(inline=True)
    assert started == [mayas[0], *sams[:3]]


# --- What people see -----------------------------------------------------------------------

def test_the_forecast_matches_what_the_daemon_does(started, monkeypatch):
    monkeypatch.setenv("RAVEL_MAX_WORKERS", "20")
    for owner, priority in [("maya", 0)] * 5 + [("sam", 0)] * 3 + [("lee", 2), ("maya", 2), ("maya", 2), ("sam", -1)]:
        _job(owner, priority)
    spots = queue_order.queue()
    daemon.run_once(inline=True)
    assert sorted(spots, key=lambda j: spots[j].index) == started


def test_a_passed_job_says_why():
    first, second, sams = _job("maya"), _job("maya"), _job("sam")

    def reason(job_id):
        return explain.explain(store.get_job(job_id), daemon_running=True)["reason"]

    assert reason(first) == "It's next in line."
    assert reason(second) == "2 jobs are ahead of it. People take turns, so a newer job can go first."
    assert reason(sams) == "1 job is ahead of it."


@pytest.mark.parametrize("most, running, says", [
    ("1", 1, " ravel runs one job at a time here, so it waits for the running job to end."),
    ("2", 2, " ravel runs up to 2 jobs at a time here, so it waits for one of them to end."),
    ("2", 1, " It needs 1 free GPU."),
    (None, 1, " It needs 1 free GPU."),  # a scheduler from before this was recorded
])
def test_next_in_line_says_when_ravel_is_running_all_it_may(most, running, says):
    if most:
        store.set_meta(store.MAX_WORKERS_META, most)
    for _ in range(running):
        store.try_claim_job(_job("maya"), [])
    waiting = store.add_job(["echo"], gpus=1, owner="sam")
    assert explain.explain(store.get_job(waiting), daemon_running=True)["reason"] == f"It's next in line.{says}"


def test_the_scheduler_records_how_many_jobs_it_runs(monkeypatch):
    class Stop(Exception):
        pass

    def stop(**_):
        raise Stop

    monkeypatch.setenv("RAVEL_MAX_WORKERS", "3")
    monkeypatch.setattr(daemon, "run_once", stop)
    with pytest.raises(Stop):
        daemon.run_daemon_forever()
    assert store.get_meta(store.MAX_WORKERS_META) == "3"


def test_lists_are_in_starting_order():
    first, second, sams = _job("maya"), _job("maya"), _job("sam")
    waiting = _job("lee", depends_on=[first])
    expected = [first, sams, second, waiting]
    assert [j["id"] for j in joblist.job_list("maya", show="waiting")["jobs"]] == expected
    output = CliRunner().invoke(cli_main, ["queue"]).output
    assert sorted(expected, key=output.index) == expected
