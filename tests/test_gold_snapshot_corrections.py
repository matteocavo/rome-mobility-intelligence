"""F3 review corrections (P1-01..P1-05, P2, capacity): offline tests."""

import hashlib
import json
import subprocess
import types
from datetime import timedelta
from pathlib import Path

import pytest

from app.contracts.gold_snapshot import SnapshotError
from app.services import gold_snapshot as gs
from scripts import publish_gold_snapshot as publisher
from scripts import rollback_gold_snapshot as rollbacker
from scripts import stage_gold_snapshot as stager
from tests.test_gold_snapshot import (  # noqa: F401 (repo is a pytest fixture)
    FIXED_NOW,
    PUBLISH_NOW,
    REFRESH,
    REFRESHED,
    WATERMARK,
    encoded,
    head,
    later,
    make_payload,
    repo,
    run,
)
from tests.test_gold_snapshot_notebook import FakeSpark, load, make_dbutils, nb
from tests.test_gold_snapshot_publish_mode import Opener, high_entropy, tokens

ROOT = Path(__file__).resolve().parents[1]


def read(remote, name):
    out = subprocess.run(
        ["git", "cat-file", "-p", f"refs/heads/gold-snapshot:{name}"],
        cwd=remote,
        capture_output=True,
        check=False,
    )
    return out.stdout if out.returncode == 0 else None


def refresh_on_branch(remote, prefix=""):
    data = read(remote, prefix + "observed.json")
    return json.loads(data)["refresh_id"] if data else None


# ---- P1-01 idempotence ------------------------------------------------------------------


def test_duplicate_with_different_execution_time_reports_the_branch_checksum(repo):  # noqa: F811
    work, remote = repo
    first = publisher.publish(encoded(make_payload()), repo=str(work), now=PUBLISH_NOW)
    served = hashlib.sha256(read(remote, "observed.json")).hexdigest()
    assert first["sha256"] == served
    # same payload, later execution: a new snapshot would carry another generated_at
    probe_new = {}
    again = publisher.publish(
        encoded(make_payload()),
        repo=str(work),
        now=PUBLISH_NOW + timedelta(hours=1),
        pages_probe=lambda: f"{served}  observed.json\n",
    )
    assert again["status"] == "unchanged" and again["sha256"] == served
    assert again["deploy_needed"] is False  # Pages serves exactly what the branch holds
    assert head(remote)
    # Pages serving anything else (including the checksum of a freshly rebuilt snapshot) => deploy
    fresh = gs.serialize(
        gs.build_snapshot(
            gs.decode_payload(
                **{
                    "payload_b64": encoded(make_payload())["GOLD_PAYLOAD"],
                    "payload_sha256": encoded(make_payload())["GOLD_PAYLOAD_SHA256"],
                }
            ),
            encoded(make_payload())["GOLD_PAYLOAD_SHA256"],
            now=PUBLISH_NOW + timedelta(hours=2),
        )
    )[1]
    assert fresh != served  # the rebuilt snapshot differs only by generated_at
    stale = publisher.publish(
        encoded(make_payload()),
        repo=str(work),
        now=PUBLISH_NOW + timedelta(hours=2),
        pages_probe=lambda: f"{fresh}  observed.json\n",
    )
    assert stale["deploy_needed"] is True and stale["sha256"] == served
    del probe_new


def test_rerun_with_another_job_run_id_is_still_the_same_release(repo):  # noqa: F811
    work, _ = repo
    publisher.publish(encoded(make_payload(run_id="111")), repo=str(work), now=PUBLISH_NOW)
    again = publisher.publish(
        encoded(make_payload(run_id="222")), repo=str(work), now=PUBLISH_NOW + timedelta(hours=1)
    )
    assert again["status"] == "unchanged"


def test_same_refresh_id_with_different_data_or_provenance_is_a_conflict(repo):  # noqa: F811
    work, remote = repo
    publisher.publish(encoded(make_payload()), repo=str(work), now=PUBLISH_NOW)
    tip = head(remote)
    other_data = make_payload()
    other_data["tables"]["routes"]["rows"][0][2] += 1
    other_data["tables"]["routes"]["rows"][0][3] += 1  # still internally consistent
    other_provenance = make_payload(watermark=WATERMARK - timedelta(hours=1))
    for payload in (other_data, other_provenance):
        with pytest.raises(SnapshotError) as error:
            publisher.publish(encoded(payload), repo=str(work), now=PUBLISH_NOW)
        assert error.value.code == "REFRESH_ID_CONFLICT"
    assert head(remote) == tip


# ---- P2 publisher robustness --------------------------------------------------------------


def tamper(remote, tmp_path, name="observed.json", content=None, delete=False):
    clone = tmp_path / f"t_{name.replace('/', '_')}"
    run("clone", "-q", "-b", "gold-snapshot", str(remote), str(clone), cwd=tmp_path)
    if delete:
        (clone / name).unlink()
    else:
        (clone / name).write_text(content)
    run("-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-qam", "x", cwd=clone)
    run("push", "-q", "origin", "gold-snapshot", cwd=clone)


def test_corrupt_current_snapshot_cannot_cause_a_temporal_regression(repo, tmp_path):  # noqa: F811
    work, remote = repo
    publisher.publish(encoded(later(6)), repo=str(work), now=PUBLISH_NOW)
    tamper(remote, tmp_path, content="corrupt")
    older = publisher.publish(encoded(later(3)), repo=str(work), now=PUBLISH_NOW)
    assert older["status"] == "rejected_out_of_order" and older["warning"] == "CURRENT_INVALID"
    assert older["branch_state"] == "invalid"
    newer = publisher.publish(encoded(later(9)), repo=str(work), now=PUBLISH_NOW)
    assert newer["status"] == "published" and newer["warning"] == "CURRENT_INVALID"
    assert refresh_on_branch(remote) == later(9)["manifest"]["refresh_id"]


def test_same_refresh_id_repairs_a_corrupt_current_snapshot(repo, tmp_path):  # noqa: F811
    # really the SAME refresh_id as the corrupt snapshot (the floor recorded with it)
    work, remote = repo
    publisher.publish(encoded(later(6)), repo=str(work), now=PUBLISH_NOW)
    tamper(remote, tmp_path, content="corrupt")
    repair = publisher.publish(encoded(later(6)), repo=str(work), now=PUBLISH_NOW)
    assert repair["status"] == "published" and repair["warning"] == "CURRENT_INVALID"
    assert refresh_on_branch(remote) == later(6)["manifest"]["refresh_id"]
    # same refresh_id with a regressive ordering identity is a conflict, never a repair
    (tmp_path / "again").mkdir()
    tamper(remote, tmp_path / "again", content="corrupt")
    regressive = later(6)
    regressive["manifest"]["refresh_timestamp"] -= 60
    before = head(remote)
    with pytest.raises(SnapshotError) as error:
        publisher.publish(encoded(regressive), repo=str(work), now=PUBLISH_NOW)
    assert error.value.code == "REFRESH_ID_CONFLICT" and head(remote) == before


def test_incomplete_branch_is_distinguished_from_an_absent_one(repo, tmp_path):  # noqa: F811
    work, remote = repo
    absent = publisher.publish(encoded(make_payload()), repo=str(work), now=PUBLISH_NOW)
    assert absent["branch_state"] == "absent"
    tamper(remote, tmp_path, name="observed.json.sha256", delete=True)
    incomplete = publisher.publish(encoded(later(3)), repo=str(work), now=PUBLISH_NOW)
    assert incomplete["branch_state"] == "incomplete"
    assert incomplete["status"] == "published" and incomplete["warning"] == "CURRENT_INCOMPLETE"


# ---- R2 ordering floor ------------------------------------------------------------------


def branch_commit(remote):
    return subprocess.run(
        ["git", "rev-parse", "refs/heads/gold-snapshot"],
        cwd=remote,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.mark.parametrize(
    "meta_change",
    [{"delete": True}, {"content": "not json"}, {"content": json.dumps({"refresh_id": "x"})}],
    ids=["metadata-absent", "metadata-unparseable", "metadata-without-floor"],
)
def test_corrupt_snapshot_without_a_usable_floor_stops_and_leaves_the_branch_alone(
    repo,  # noqa: F811
    tmp_path,
    meta_change,
):
    work, remote = repo
    publisher.publish(encoded(later(6)), repo=str(work), now=PUBLISH_NOW)
    tamper(remote, tmp_path, content="corrupt")
    tamper(remote, tmp_path, name="PUBLICATION.json", **meta_change)
    before = branch_commit(remote)
    for payload in (later(3), later(9)):  # neither older nor newer may be published blindly
        with pytest.raises(SnapshotError) as error:
            publisher.publish(encoded(payload), repo=str(work), now=PUBLISH_NOW)
        assert error.value.code == "ORDERING_FLOOR_UNAVAILABLE"
    assert branch_commit(remote) == before


def test_first_publication_is_unaffected_when_the_branch_is_positively_absent(repo):  # noqa: F811
    work, remote = repo
    result = publisher.publish(encoded(make_payload()), repo=str(work), now=PUBLISH_NOW)
    assert result["branch_state"] == "absent" and result["status"] == "published"


def test_recovery_proceeds_when_the_floor_is_available(repo, tmp_path):  # noqa: F811
    work, remote = repo
    publisher.publish(encoded(later(6)), repo=str(work), now=PUBLISH_NOW)
    tamper(remote, tmp_path, content="corrupt")  # PUBLICATION.json still carries the floor
    result = publisher.publish(encoded(later(9)), repo=str(work), now=PUBLISH_NOW)
    assert result["status"] == "published" and result["branch_state"] == "invalid"
    assert refresh_on_branch(remote) == later(9)["manifest"]["refresh_id"]


def test_unreachable_remote_is_an_error_not_an_absent_branch(tmp_path):
    work = tmp_path / "w"
    run("init", "-q", str(work), cwd=tmp_path)
    run("remote", "add", "origin", str(tmp_path / "does-not-exist.git"), cwd=work)
    with pytest.raises(SnapshotError) as error:
        publisher.publish(encoded(make_payload()), repo=str(work), now=PUBLISH_NOW)
    assert error.value.code == "REMOTE_UNAVAILABLE"


# ---- P1-02 staging ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("fatal: unable to access: Could not resolve host: github.com", "NETWORK_ERROR"),
        ("fatal: unable to access: Connection timed out", "NETWORK_ERROR"),
        ("remote: Permission denied", "ACCESS_ERROR"),
        ("fatal: Authentication failed", "ACCESS_ERROR"),
        ("fatal: repository not found", "ACCESS_ERROR"),
        ("error: RPC failed; HTTP 502", "GITHUB_ERROR"),
        ("something else", "REMOTE_ERROR"),
    ],
)
def test_remote_errors_are_classified(text, code):
    assert stager.classify_remote_error(text) == code


def test_stage_fails_closed_on_every_non_absent_condition(repo, tmp_path):  # noqa: F811
    work, remote = repo
    out = tmp_path / "out"
    url = str(remote)
    # remote exists, branch positively absent => nothing shipped (not an error)
    assert stager.fetch_and_stage(url, "gold-snapshot", out, repo=str(work)) == {
        "status": "missing"
    }
    # unreachable remote => failure, never "missing"
    with pytest.raises(SnapshotError) as error:
        stager.fetch_and_stage(str(tmp_path / "nowhere.git"), "gold-snapshot", out, repo=str(work))
    assert error.value.code in {"REMOTE_ERROR", "ACCESS_ERROR", "NETWORK_ERROR", "GITHUB_ERROR"}
    publisher.publish(encoded(make_payload()), repo=str(work), now=PUBLISH_NOW)
    ok = stager.fetch_and_stage(url, "gold-snapshot", out, repo=str(work))
    assert ok["status"] == "staged" and (out / "observed.json").exists()
    # branch exists but a required file is missing => invalid (build fails), not "missing"
    tamper(remote, tmp_path, name="observed.json.sha256", delete=True)
    with pytest.raises(SnapshotError) as error:
        stager.fetch_and_stage(url, "gold-snapshot", tmp_path / "o2", repo=str(work))
    assert error.value.code == "BRANCH_INCOMPLETE" and not (tmp_path / "o2").exists()


def test_stage_cli_exit_codes_drive_the_build(repo, tmp_path, monkeypatch):  # noqa: F811
    work, remote = repo
    monkeypatch.chdir(work)
    base = ["x", "--out", str(tmp_path / "s")]
    assert stager.main([*base, "--remote", str(remote)]) == 0  # absent => ship nothing
    assert stager.main([*base, "--remote", str(tmp_path / "nowhere.git")]) == 2
    publisher.publish(encoded(make_payload()), repo=str(work), now=PUBLISH_NOW)
    assert stager.main([*base, "--remote", str(remote)]) == 0


# ---- P1-04 rollback / retention -------------------------------------------------------------


def test_previous_snapshot_is_kept_and_survives_compaction(repo, tmp_path):  # noqa: F811
    work, remote = repo
    for hours in (0, 3):
        publisher.publish(encoded(later(hours)), repo=str(work), now=PUBLISH_NOW)
    assert refresh_on_branch(remote, "previous/") == later(0)["manifest"]["refresh_id"]
    result = publisher.publish(
        encoded(later(6)), repo=str(work), max_publications=2, now=PUBLISH_NOW
    )
    assert result["compacted"] is True and result["has_previous"] is True
    assert run("rev-list", "--count", "refs/heads/gold-snapshot", cwd=remote).stdout.strip() == "1"
    assert refresh_on_branch(remote) == later(6)["manifest"]["refresh_id"]
    assert refresh_on_branch(remote, "previous/") == later(3)["manifest"]["refresh_id"]
    # the recoverable snapshot is verifiable through the same staging gate
    run("fetch", "-q", "origin", "gold-snapshot:refs/remotes/origin/gold-snapshot", cwd=work)
    staged = stager.stage(
        "refs/remotes/origin/gold-snapshot", tmp_path / "prev", repo=str(work), prefix="previous/"
    )
    assert staged["refresh_id"] == later(3)["manifest"]["refresh_id"]


def test_rollback_promotes_the_verified_previous_snapshot_only(repo, tmp_path):  # noqa: F811
    work, remote = repo
    publisher.publish(encoded(later(0)), repo=str(work), now=PUBLISH_NOW)
    publisher.publish(encoded(later(3)), repo=str(work), now=PUBLISH_NOW)
    result = rollbacker.rollback(repo=str(work))
    assert result["status"] == "rolled_back"
    assert refresh_on_branch(remote) == later(0)["manifest"]["refresh_id"]
    assert read(remote, "previous/observed.json") is None  # the replaced snapshot is not kept
    meta = json.loads(read(remote, "PUBLICATION.json"))
    assert meta["restored"] is True and meta["sequence"] == 3
    with pytest.raises(SnapshotError) as error:  # nothing left to roll back to
        rollbacker.rollback(repo=str(work))
    assert error.value.code == "NO_VALID_PREVIOUS"
    # staging (and therefore Pages) sees the restored snapshot
    out = tmp_path / "site"
    assert (
        stager.fetch_and_stage(str(remote), "gold-snapshot", out, repo=str(work))["status"]
        == "staged"
    )
    # publishing resumes normally with a newer release
    assert (
        publisher.publish(encoded(later(6)), repo=str(work), now=PUBLISH_NOW)["status"]
        == "published"
    )


def test_rollback_refuses_a_corrupt_previous_snapshot(repo, tmp_path):  # noqa: F811
    work, remote = repo
    publisher.publish(encoded(later(0)), repo=str(work), now=PUBLISH_NOW)
    publisher.publish(encoded(later(3)), repo=str(work), now=PUBLISH_NOW)
    tamper(remote, tmp_path, name="previous/observed.json", content="corrupt")
    with pytest.raises(SnapshotError) as error:
        rollbacker.rollback(repo=str(work))
    assert error.value.code == "NO_VALID_PREVIOUS"
    assert refresh_on_branch(remote) == later(3)["manifest"]["refresh_id"]


def test_revocation_is_coherent_with_the_staging_gate():
    pages = (ROOT / ".github/workflows/pages.yml").read_text(encoding="utf-8")
    stage_step = pages.split("Stage verified Gold historical snapshot")[1].split("- run: npm ci")[0]
    assert "vars.RMI_GOLD_SNAPSHOT_ENABLED == 'true'" in stage_step  # gate off => nothing staged
    assert "VITE_GOLD_SOURCE: ${{ steps.gold.outputs.status == 'staged'" in pages  # => live UI
    text = (ROOT / "docs/GOLD_SNAPSHOT_ACTIVATION.md").read_text(encoding="utf-8")
    for heading in (
        "Ordinary suspension of new publications",
        "Keep the last valid snapshot",
        "Roll back to the previous snapshot",
        "Full revocation of public distribution",
        "producer **closed**, GitHub gate **open**",
        "no publisher task",
        "**both gates closed**",
        "does **not** preserve the snapshot",
    ):
        assert heading in text


# ---- P1-03 producer-side licence gate ----------------------------------------------------------


def test_closed_producer_gate_reads_nothing_and_sends_nothing():
    spark, opener, (provider, calls) = FakeSpark(make_payload()), Opener(), tokens()
    for enabled in (None, False):
        kwargs = {} if enabled is None else {"enabled": enabled}
        report = nb.publish(spark, "5", provider, opener, FIXED_NOW, **kwargs)
        assert report["status"] == "PUBLICATION_DISABLED" and report["statements"] == 0
        assert report["github_calls"] == 0 and report["dispatched"] is False
    assert not spark.statements and not opener.requests and not calls


@pytest.mark.parametrize(
    ("value", "sent"),
    [("true", True), (" TRUE ", True), ("false", False), ("", False), ("yes", False), ("1", False)],
)
def test_entrypoint_gate_is_closed_unless_exactly_true(value, sent, monkeypatch):
    opener = Opener()
    monkeypatch.setattr(nb.urllib.request, "build_opener", lambda *a: opener)
    exits = []
    values = {"mode": "publish", "source_run_id": "7", "publication_enabled": value}
    dbutils = make_dbutils(values, exits)
    load(dbutils=dbutils, spark=FakeSpark(make_payload()))
    report = json.loads(exits[0])
    assert (report["status"] == "OK") is sent and bool(opener.requests) is sent
    if not sent:  # a closed gate is an intended state, not a task failure
        assert report["status"] == "PUBLICATION_DISABLED"


def test_default_widget_value_keeps_the_gate_closed(monkeypatch):
    opener, exits = Opener(), []
    monkeypatch.setattr(nb.urllib.request, "build_opener", lambda *a: opener)
    dbutils = make_dbutils({"mode": "publish", "source_run_id": "7"}, exits)
    dbutils.secrets = types.SimpleNamespace(
        get=lambda *a: (_ for _ in ()).throw(AssertionError("token read with closed gate"))
    )
    load(dbutils=dbutils, spark=FakeSpark(make_payload()))
    assert json.loads(exits[0])["status"] == "PUBLICATION_DISABLED" and not opener.requests


def test_activation_order_never_transmits_before_authorisation():
    text = (ROOT / "docs/GOLD_SNAPSHOT_ACTIVATION.md").read_text(encoding="utf-8")
    gate = text.index("GitHub gate")
    producer = text.index("publication_enabled=true")
    assert gate < producer  # the GitHub gate opens first, the producer gate last
    assert 'publication_enabled": "false"' in (
        ROOT / "databricks/gold_snapshot_task.example.json"
    ).read_text(encoding="utf-8")


# ---- capacity monitoring ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("chars", "level"),
    [
        (0, "OK"),
        (44_999, "OK"),
        (45_000, "WARNING"),
        (53_999, "WARNING"),
        (54_000, "CRITICAL"),
        (60_000, "CRITICAL"),
        (60_001, "OVER_BUDGET"),
    ],
)
def test_capacity_levels_match_between_backend_and_notebook(chars, level):
    assert gs.capacity_level(chars) == level == nb.capacity_level(chars)
    assert gs.CAPACITY_WARNING == nb.CAPACITY_WARNING == 45_000
    assert gs.CAPACITY_CRITICAL == nb.CAPACITY_CRITICAL == 54_000


def _payload_with_chars(low, high):
    """High-entropy rows tuned so the dispatch inputs land in [low, high]."""
    for rows in range(300, 1000, 10):
        payload = high_entropy(rows)
        try:
            chars = sum(len(k) + len(v) for k, v in gs.encode_payload(payload, "5").items())
        except SnapshotError:
            break
        if low <= chars <= high:
            return payload, chars
    raise AssertionError("no tuning found")


def test_notebook_flags_warning_and_critical_but_still_sends_and_blocks_over_budget(capsys):
    for low, high, level in ((45_000, 53_999, "WARNING"), (54_000, 60_000, "CRITICAL")):
        payload, chars = _payload_with_chars(low, high)
        opener, (provider, _) = Opener(), tokens()
        report = nb.publish(FakeSpark(payload), "5", provider, opener, FIXED_NOW, True)
        assert report["capacity_level"] == level and report["status"] == "OK"
        assert low <= report["dispatch_input_chars"] <= high + 20 and len(opener.requests) == 1
        assert f"CAPACITY_{level}" in capsys.readouterr().out
    over = nb.publish(FakeSpark(high_entropy(1488)), "5", tokens()[0], Opener(), FIXED_NOW, True)
    assert over["capacity_level"] == "OVER_BUDGET" and over["status"] == "OVER_BUDGET"
    assert over["dispatch"] == "NOT_ATTEMPTED"


def test_publisher_reports_capacity_and_emits_an_annotation(repo, monkeypatch, capsys):  # noqa: F811
    work, _ = repo
    payload, chars = _payload_with_chars(45_000, 53_999)
    result = publisher.publish(encoded(payload), repo=str(work), now=PUBLISH_NOW)
    env_chars = sum(
        len(k) + len(v) for k, v in gs.encode_payload(payload, "90339994387009").items()
    )
    assert result["capacity_level"] == "WARNING" and result["capacity_chars"] == env_chars
    # (Windows caps env values at 32,767 chars, so drive main() with the computed result)
    monkeypatch.setattr(publisher, "publish", lambda *a, **k: result)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    publisher.main()
    out = capsys.readouterr().out
    assert "::warning title=Gold snapshot capacity::WARNING" in out
    assert encoded(payload)["GOLD_PAYLOAD"] not in out


# ---- P1-05 operational isolation (static facts about the task config) --------------------------


def test_task_15_is_a_parallel_leaf_isolated_from_persist_and_scoring():
    task = json.loads((ROOT / "databricks/gold_snapshot_task.example.json").read_text())
    assert task["depends_on"] == [{"task_key": "operational_gold_13"}]
    assert task["max_retries"] == 0 and task["timeout_seconds"] == 300
    text = (ROOT / "docs/GOLD_SNAPSHOT_ACTIVATION.md").read_text(encoding="utf-8")
    assert "06a_downstream_mode_preflight" in text and "no code reads" in text
