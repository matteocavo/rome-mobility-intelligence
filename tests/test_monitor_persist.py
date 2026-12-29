"""External Persist monitor, against an in-memory GitHub fed with real run metadata.

RUNS are public metadata of real Persist runs (December 2026): run number, id, start, conclusion.
Synthetic runs are added explicitly by the single tests.
"""

import io
import json
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from scripts import monitor_persist as monitor

WORKFLOW = Path(".github/workflows/persist-monitor.yml")
RUNS = [
    (144, 47957666640, "2026-12-08T00:52:31Z", "success"),
    (145, 47982350060, "2026-12-08T03:53:48Z", "failure"),
    (146, 48012147440, "2026-12-08T07:36:52Z", "success"),
    (191, 49290712787, "2026-12-14T12:53:20Z", "success"),
    (192, 49327440965, "2026-12-14T15:52:55Z", "success"),
    (193, 51323771527, "2026-12-23T11:43:20Z", "success"),
    (222, 52043240085, "2026-12-27T02:16:54Z", "success"),
    (223, 52061736933, "2026-12-27T05:17:16Z", "success"),
    (224, 52143776807, "2026-12-27T17:17:31Z", "success"),
]


def at(text):
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def make_run(number, run_id, start, conclusion, status="completed", jobs=None):
    """`jobs` defaults to what the real workflow returns for that conclusion."""
    return {
        "jobs": make_jobs(conclusion, conclusion) if jobs is None else jobs,
        "id": run_id, "run_number": number, "created_at": start, "run_started_at": start,
        "status": status, "conclusion": conclusion,
        "html_url": f"https://github.com/{monitor.REPO}/actions/runs/{run_id}",
    }


def make_jobs(job, step, *, name=monitor.PERSIST_JOB, step_name=monitor.PERSIST_STEP):
    """Shape of the real Jobs API answer (run 52143776807); step=None means no steps at all."""
    steps = [] if step is None else [
        {"name": "Set up job", "conclusion": "success"},
        {"name": step_name, "conclusion": step},
        {"name": "Refresh retained public snapshot (non-blocking)", "conclusion": "skipped"},
        {"name": "Complete job", "conclusion": "success"},
    ]
    return [{"name": name, "status": "completed", "conclusion": job, "steps": steps}]


# Green workflow runs that did not persist anything.
FALSE_SUCCESSES = {
    "job_skipped": make_jobs("skipped", None),
    "step_skipped": make_jobs("success", "skipped"),
    "step_failed_but_tolerated": make_jobs("success", "failure"),
    "step_missing": make_jobs("success", None),
    "step_renamed": make_jobs("success", "success", step_name="Something else"),
    "other_job_only": make_jobs("success", "success", name="other"),
}


class FakeGitHub:
    """Serves only what existed at `now`; records every write."""

    def __init__(self, runs=RUNS):
        self.runs = [make_run(*run) for run in runs]
        self.issues, self.comments, self.writes = [], {}, []
        self.now, self.fail_on, self.job_reads = None, None, 0

    def visible(self):
        return [r for r in self.runs if monitor.parse_time(r["created_at"]) <= self.now]

    def call(self, method, path, body=None):
        if method != "GET":
            if self.fail_on == (method, path.rsplit("/", 1)[-1]):
                self.fail_on = None
                raise monitor.MonitorError("github_http_502")
            self.writes.append((self.now, method, path, body))
        if path.startswith(monitor.RUNS_PATH):
            runs = sorted(self.visible(), key=lambda r: r["created_at"], reverse=True)
            if "status=success" in path:
                return {"workflow_runs": [r for r in runs if r["conclusion"] == "success"][:100]}
            return {"workflow_runs": runs[:100]}
        if path.startswith("/actions/runs/"):
            run_id, tail = path.removeprefix("/actions/runs/").split("/", 1)
            assert tail == "jobs?filter=latest&per_page=100"
            self.job_reads += 1
            return {"jobs": next(r for r in self.runs if r["id"] == int(run_id))["jobs"]}
        if path == monitor.ISSUES_PATH:
            return list(reversed(self.issues))
        if (method, path) == ("POST", "/issues"):
            self.add_issue(body["title"], body["body"])
            return self.issues[-1]
        number = int(path.split("/")[2])
        if path.endswith("/comments"):
            self.comments[number].append({"user": {"login": monitor.BOT}, "body": body["body"]})
        elif "/comments" in path:
            return self.comments[number]
        else:
            assert method == "PATCH"
            next(i for i in self.issues if i["number"] == number).update(body)

    def add_issue(self, title, body, login=monitor.BOT):
        number = len(self.issues) + 1
        self.issues.append({"number": number, "title": title, "body": body, "state": "open",
                            "user": {"login": login}})
        self.comments[number] = []

    def check(self, now, **options):
        self.now = now if isinstance(now, datetime) else at(now)
        return monitor.check(self, self.now, **options)

    def notifying(self):
        """Issue creation and comments notify; body edits do not."""
        return [w for w in self.writes if w[1] == "POST"]


def hourly(github, start, end, minute=27):
    moment = at(start).replace(minute=minute)
    while moment <= at(end):
        yield moment, github.check(moment)
        moment += timedelta(hours=1)


# --- real timelines ---


def test_real_stop_of_27_december_gives_one_notice_in_37_hours():
    github = FakeGitHub()
    results = list(hourly(github, "2026-12-27T17:00", "2026-12-29T06:00"))
    opened = [moment for moment, result in results if "open_issue" in result["actions"]]
    assert opened == [at("2026-12-27T21:27")]
    assert len(github.writes) == 1
    issue = github.issues[0]
    assert issue["title"] == (
        "Persist fermo: ultimo aggiornamento riuscito il 27/12/2026 18:17 ora italiana "
        "(27/12 17:17 UTC)"
    )
    assert "Nessun dispatch ricevuto" in issue["body"] and "skipped_stale_source" in issue["body"]
    assert "la causa non è nota" in issue["body"]
    assert github.writes[0][3]["assignees"] == ["matteocavo"]
    assert results[-1][1]["estimated_missed_cycles"] == 12


def test_real_gap_of_27_december_is_opened_and_recovered_once():
    github = FakeGitHub()
    list(hourly(github, "2026-12-27T05:00", "2026-12-27T20:59"))
    assert [(w[0], w[1], w[2]) for w in github.writes] == [
        (at("2026-12-27T09:27"), "POST", "/issues"),
        (at("2026-12-27T17:27"), "POST", "/issues/1/comments"),
        (at("2026-12-27T17:27"), "PATCH", "/issues/1"),
    ]
    assert github.issues[0]["state"] == "closed"
    comment = github.comments[1][0]["body"]
    assert "Persist ripristinato" in comment and "52143776807" in comment
    assert "12 h 00 min" in comment


def test_real_stop_of_14_december_lasting_nine_days_gives_two_notices():
    github = FakeGitHub()
    list(hourly(github, "2026-12-14T16:00", "2026-12-23T12:59"))
    assert len(github.notifying()) == 2
    assert "211 h 50 min" in github.comments[1][0]["body"]


def test_real_persist_failure_of_8_december_is_distinguished():
    github = FakeGitHub()
    results = list(hourly(github, "2026-12-08T01:00", "2026-12-08T08:59"))
    categories = {r["category"] for _, r in results if r["status"] == "stale"}
    assert categories == {"failed"}
    assert len(github.notifying()) == 2  # opening and recovery


# --- threshold ---


def test_threshold_is_strictly_over_four_hours():
    github = FakeGitHub()
    assert github.check("2026-12-27T21:17:31")["status"] == "ok"
    assert github.check("2026-12-27T21:17:32")["status"] == "stale"


def test_regular_three_hour_cadence_never_writes():
    first = at("2026-12-20T02:17")
    runs = [
        (i, 1000 + i, (first + timedelta(hours=3 * i)).strftime("%Y-%m-%dT%H:%M:%SZ"), "success")
        for i in range(24)
    ]
    github = FakeGitHub(runs)
    for _ in hourly(github, "2026-12-20T03:00", "2026-12-23T00:00"):
        pass
    assert github.writes == []


# --- what GitHub can and cannot show ---


@pytest.mark.parametrize("conclusion,status,category,text", [
    ("failure", "completed", "failed", "Persist fallito"),
    ("timed_out", "completed", "failed", "Persist fallito"),
    ("skipped", "completed", "gate_closed", "RMI_ORCHESTRATION_ENABLED"),
    ("cancelled", "completed", "cancelled", "Persist annullato"),
    ("neutral", "completed", "other", "esito non previsto"),
    (None, "queued", "stuck", "in coda o in corso"),
])
def test_dispatch_that_arrived_is_not_reported_as_missing(conclusion, status, category, text):
    github = FakeGitHub()
    github.runs.append(make_run(225, 7, "2026-12-27T20:17:00Z", conclusion, status))
    assert github.check("2026-12-27T21:27")["category"] == category
    body = github.issues[0]["body"]
    assert text in body and "/actions/runs/7" in body
    assert "Nessun dispatch ricevuto" not in body


def test_failure_followed_by_silence_updates_the_same_issue_without_notifying():
    github = FakeGitHub()
    github.runs.append(make_run(225, 7, "2026-12-27T20:17:00Z", "failure"))
    list(hourly(github, "2026-12-27T21:00", "2026-12-28T12:00"))
    assert [w[1] for w in github.writes] == ["POST", "PATCH"]
    assert "Persist fallito" in github.issues[0]["body"]
    assert "non sono arrivati altri dispatch" in github.issues[0]["body"]


def test_run_in_progress_defers_the_notice():
    github = FakeGitHub()
    github.runs.append(make_run(225, 7, "2026-12-27T21:20:00Z", None, "in_progress"))
    result = github.check("2026-12-27T21:27")
    assert (result["status"], result["category"]) == ("stale", "active")
    assert github.writes == []


# --- a green workflow is not enough ---


@pytest.mark.parametrize("jobs", FALSE_SUCCESSES.values(), ids=FALSE_SUCCESSES)
def test_green_run_without_persistence_never_recovers_the_incident(jobs):
    github = FakeGitHub()
    github.check("2026-12-27T21:27")
    github.runs.append(make_run(225, 7, "2026-12-27T22:17:00Z", "success", jobs=jobs))
    result = github.check("2026-12-27T22:27")
    assert (result["status"], result["category"]) == ("stale", "not_persisted")
    assert result["last_success_run"] == 224
    assert github.issues[0]["state"] == "open" and github.comments[1] == []
    assert "Persistenza non eseguita" in github.issues[0]["body"]
    assert len(github.notifying()) == 1  # still the opening only

    # The real recovery is then reported once, and points to the valid run.
    github.runs.append(make_run(226, 8, "2026-12-28T01:17:00Z", "success"))
    list(hourly(github, "2026-12-28T01:00", "2026-12-28T04:00"))
    assert github.issues[0]["state"] == "closed"
    assert len(github.issues) == 1 and len(github.comments[1]) == 1
    comment = github.comments[1][0]["body"]
    assert "/actions/runs/8" in comment and "/actions/runs/7" not in comment
    assert "7 h 59 min" in comment


@pytest.mark.parametrize("jobs", FALSE_SUCCESSES.values(), ids=FALSE_SUCCESSES)
def test_green_run_without_persistence_does_not_delay_the_notice(jobs):
    github = FakeGitHub()
    github.runs.append(make_run(225, 7, "2026-12-27T20:17:00Z", "success", jobs=jobs))
    result = github.check("2026-12-27T21:27")
    assert result["actions"] == ["open_issue"] and result["last_success_run"] == 224
    assert "27/12 17:17 UTC" in github.issues[0]["title"]


def test_previous_valid_success_is_found_behind_many_false_ones():
    github = FakeGitHub()
    first = at("2026-12-27T17:30")
    for i in range(120):  # more than one page of runs
        start = (first + timedelta(minutes=10 * i)).strftime("%Y-%m-%dT%H:%M:%SZ")
        github.runs.append(
            make_run(225 + i, 100 + i, start, "success" if i % 2 else "failure",
                     jobs=FALSE_SUCCESSES["job_skipped"])
        )
    result = github.check("2026-12-28T14:00")
    assert result["last_success_run"] == 224 and result["category"] == "not_persisted"


def test_recovery_points_to_the_first_valid_run_not_to_the_first_green_one():
    github = FakeGitHub()
    github.check("2026-12-27T21:27")
    github.runs += [
        make_run(225, 7, "2026-12-27T22:17:00Z", "success", jobs=FALSE_SUCCESSES["job_skipped"]),
        make_run(226, 8, "2026-12-28T01:17:00Z", "success"),
        make_run(227, 9, "2026-12-28T04:17:00Z", "success"),
    ]
    github.check("2026-12-28T04:27")
    assert "/actions/runs/8" in github.comments[1][0]["body"]


def test_no_valid_persist_at_all_is_an_error_without_writes():
    github = FakeGitHub([])
    github.runs = [make_run(1, 1, "2026-12-27T17:17:00Z", "success",
                            jobs=FALSE_SUCCESSES["job_skipped"])]
    with pytest.raises(monitor.MonitorError, match="no_valid_persist_found"):
        github.check("2026-12-27T18:00")
    assert github.writes == []


def test_unavailable_jobs_neither_open_nor_recover():
    github = FakeGitHub()
    github.check("2026-12-27T21:27")
    github.runs.append(make_run(225, 7, "2026-12-27T22:17:00Z", "success", jobs=[]))
    with pytest.raises(monitor.MonitorError, match="jobs_not_available"):
        github.check("2026-12-27T22:27")
    assert len(github.writes) == 1 and github.issues[0]["state"] == "open"


def test_regular_check_reads_the_jobs_of_one_run_only():
    github = FakeGitHub()
    github.check("2026-12-27T18:27")
    assert github.job_reads == 1


def test_rerun_of_the_last_success_that_loses_its_result_keeps_one_issue():
    github = FakeGitHub()
    github.check("2026-12-27T21:27")
    rerun = next(r for r in github.runs if r["run_number"] == 224)
    rerun.update(run_started_at="2026-12-27T22:00:00Z", conclusion="failure",
                 jobs=make_jobs("failure", "failure"))
    github.check("2026-12-27T22:27")
    assert len(github.issues) == 1 and github.comments[1] == []
    rerun.update(run_started_at="2026-12-27T23:00:00Z", conclusion="success",
                 jobs=make_jobs("success", "success"))
    github.check("2026-12-27T23:27")
    assert github.issues[0]["state"] == "closed" and len(github.comments[1]) == 1


# --- incident state ---


def test_manually_closed_issue_is_not_reopened_but_recovery_is_reported():
    github = FakeGitHub()
    github.check("2026-12-27T10:27")
    github.issues[0]["state"] = "closed"
    github.check("2026-12-27T11:27")
    assert len(github.writes) == 1 and github.issues[0]["state"] == "closed"
    github.check("2026-12-27T17:27")
    assert len(github.comments[1]) == 1


@pytest.mark.parametrize("failing", [("POST", "comments"), ("PATCH", "1")])
def test_interrupted_recovery_is_completed_without_duplicates(failing):
    github = FakeGitHub()
    github.check("2026-12-27T10:27")
    github.fail_on = failing
    with pytest.raises(monitor.MonitorError):
        github.check("2026-12-27T17:27")
    github.check("2026-12-27T18:27")
    github.check("2026-12-27T19:27")
    assert len(github.comments[1]) == 1 and github.issues[0]["state"] == "closed"


def test_recovery_missed_by_a_late_scheduler_is_reported_before_the_new_stop():
    github = FakeGitHub()
    github.check("2026-12-27T10:27")
    github.check("2026-12-28T03:00")  # no check ran between 10:27 and the next stop
    assert [w[1:3] for w in github.writes[1:]] == [
        ("POST", "/issues/1/comments"), ("PATCH", "/issues/1"), ("POST", "/issues"),
    ]


def test_marker_written_by_someone_else_is_ignored():
    github = FakeGitHub()
    forged = monitor.marker(52143776807, "2026-12-27T17:17:31Z", "open")
    github.add_issue("x", forged, login="someone")
    assert github.check("2026-12-28T00:00")["actions"] == ["open_issue"]


def test_dry_run_never_writes():
    github = FakeGitHub()
    assert github.check("2026-12-28T00:00", dry_run=True)["actions"] == ["open_issue"]
    assert github.writes == [] and github.issues == []


def test_empty_run_list_is_an_error_not_an_incident():
    github = FakeGitHub([])
    with pytest.raises(monitor.MonitorError, match="no_valid_persist_found"):
        github.check("2026-12-28T00:00")
    assert github.writes == []


# --- HTTP client ---


class Opener:
    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    def open(self, request, timeout):
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, int):
            raise urllib.error.HTTPError(request.full_url, answer, "SECRET", {}, io.BytesIO())
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(answer)


def client(*answers):
    opener = Opener(*answers)
    return monitor.GitHub("synthetic", opener=opener, sleep=lambda _: None), opener


def test_reads_are_retried_and_writes_are_sent_once():
    github, opener = client(502, urllib.error.URLError("x"), b"[]")
    assert github.call("GET", "/issues") == [] and len(opener.requests) == 3
    github, opener = client(502, b"{}")
    with pytest.raises(monitor.MonitorError, match="^github_http_502$"):
        github.call("POST", "/issues", {})
    assert len(opener.requests) == 1


def test_permission_errors_are_not_retried():
    github, opener = client(403, b"[]")
    with pytest.raises(monitor.MonitorError, match="^github_http_403$"):
        github.call("GET", "/issues")
    assert len(opener.requests) == 1


def test_only_the_repository_api_is_contacted():
    github, opener = client(b"{}")
    github.call("GET", monitor.RUNS_PATH)
    assert opener.requests[0].full_url.startswith(
        "https://api.github.com/repos/matteocavo/rome-mobility-intelligence/actions/workflows/"
    )


def test_main_defaults_to_dry_run_and_hides_exception_text(monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(
        monitor, "check", lambda github, now, dry_run: seen.append(dry_run) or {"status": "ok"}
    )
    for env in ({}, {"MONITOR_DRY_RUN": "true"}, {"MONITOR_DRY_RUN": "false"}):
        monitor.main({"GITHUB_TOKEN": "synthetic", **env})
    assert seen == [True, True, False]
    assert json.loads(capsys.readouterr().out.splitlines()[0]) == {"status": "ok"}

    def broken(*args, **kwargs):
        raise RuntimeError("SECRET")

    monkeypatch.setattr(monitor, "check", broken)
    with pytest.raises(SystemExit, match="^Persist monitor failed: internal_RuntimeError$"):
        monitor.main({"GITHUB_TOKEN": "synthetic"})
    with pytest.raises(SystemExit, match="missing_token"):
        monitor.main({})


# --- workflow and scope ---


def test_workflow_is_gated_hourly_and_least_privilege():
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    triggers, job = document[True], document["jobs"]["monitor"]
    assert triggers["schedule"] == [{"cron": "27 * * * *"}]
    assert triggers["workflow_dispatch"]["inputs"]["dry_run"]["default"] is True
    assert document["permissions"] == {}
    assert job["permissions"] == {"contents": "read", "actions": "read", "issues": "write"}
    assert "vars.RMI_PERSIST_MONITOR_ENABLED == 'true'" in job["if"]
    assert "github.ref == 'refs/heads/main'" in job["if"]
    assert document["concurrency"]["cancel-in-progress"] is False


def test_workflow_run_trigger_names_the_real_persist_workflow():
    persist = yaml.safe_load(
        Path(".github/workflows", monitor.WORKFLOW_FILE).read_text(encoding="utf-8")
    )
    trigger = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))[True]["workflow_run"]
    assert trigger == {
        "workflows": [persist["name"]], "types": ["completed"], "branches": ["main"]
    }


def test_verified_job_and_step_exist_in_the_real_persist_workflow():
    """Renaming either one without updating the monitor would turn every Persist into a stop."""
    persist = yaml.safe_load(
        Path(".github/workflows", monitor.WORKFLOW_FILE).read_text(encoding="utf-8")
    )
    job = persist["jobs"][monitor.PERSIST_JOB]
    assert "name" not in job  # the Jobs API reports the job id only when no name is set
    step = next(s for s in job["steps"] if s.get("name") == monitor.PERSIST_STEP)
    assert step["run"] == "python3 -m scripts.persist_current_predictions"


def test_monitor_cannot_start_jobs_warehouse_or_backend():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    source = Path("scripts/monitor_persist.py").read_text(encoding="utf-8")
    assert "secrets." not in workflow and "RMI_API_BASE_URL" not in workflow + source
    for forbidden in ("/dispatches", "/rerun", "/cancel", "/enable", "repository_dispatch"):
        assert forbidden not in source
    github = FakeGitHub()
    list(hourly(github, "2026-12-14T16:00", "2026-12-29T06:00"))
    assert github.writes and all(w[2].startswith("/issues") for w in github.writes)
