"""M1 hardening (H1: #81, #82): rollback protection, ordering floor, provenance, remote refs,
checksum canonical form, serialization and CLI robustness. Offline only, synthetic data."""

import hashlib
import json
import subprocess
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app.contracts.gold_snapshot import SnapshotError, verify_snapshot_bytes
from app.services import gold_snapshot as gs
from scripts import publish_gold_snapshot as publisher
from scripts import rollback_gold_snapshot as rollbacker
from scripts import stage_gold_snapshot as stager
from tests.test_gold_snapshot import (  # noqa: F401 (repo is a pytest fixture)
    PUBLISH_NOW,
    REFRESHED,
    WATERMARK,
    built,
    encoded,
    head,
    make_payload,
    repo,
    run,
)
from tests.test_gold_snapshot_corrections import read, refresh_on_branch, tamper
from tests.test_gold_snapshot_notebook import nb

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "frontend" / "tests" / "fixtures" / "gold"


def release(name, *, watermark_h, refreshed_h, source_version=278):
    return make_payload(
        refresh_id=f"{hashlib.sha256(name.encode()).hexdigest()[:8]}-69d4-4316-86f3-e759fde9af25",
        watermark=WATERMARK + timedelta(hours=watermark_h),
        refreshed=REFRESHED + timedelta(hours=refreshed_h),
        source_version=source_version,
    )


R1 = release("r1", watermark_h=1, refreshed_h=1)
R2 = release("r2", watermark_h=2, refreshed_h=2, source_version=279)
R3 = release("r3", watermark_h=2, refreshed_h=3, source_version=279)  # same feed as R2
R4 = release("r4", watermark_h=4, refreshed_h=4, source_version=281)


def publish(work, payload, **kwargs):
    return publisher.publish(encoded(payload), repo=str(work), now=PUBLISH_NOW, **kwargs)


def meta(remote):
    return json.loads(read(remote, "PUBLICATION.json"))


def rid(payload):
    return payload["manifest"]["refresh_id"]


LEGACY_KEYS = ("sequence", "refresh_id", "refreshed_at", "source_watermark", "sha256")


def legacy_meta(remote, **extra):
    """PUBLICATION.json exactly as the first publisher (PR #78) wrote it."""
    return {**{k: meta(remote)[k] for k in LEGACY_KEYS}, **extra}


def write_meta(remote, tmp_path, content, name="m"):
    (tmp_path / name).mkdir()
    tamper(remote, tmp_path / name, name="PUBLICATION.json", content=json.dumps(content))


def expect(code, function, *args, **kwargs):
    with pytest.raises(SnapshotError) as error:
        function(*args, **kwargs)
    assert error.value.code == code


# ---- F-01 rollback protection -------------------------------------------------------------


def test_rolled_back_release_is_never_republished_but_a_correction_on_the_same_feed_is(repo):  # noqa: F811
    work, remote = repo
    assert publish(work, R1)["status"] == "published"
    assert publish(work, R2)["status"] == "published"
    rolled = rollbacker.rollback(repo=str(work), now=PUBLISH_NOW)
    assert rolled["refresh_id"] == rid(R1) and rolled["replaced_refresh_id"] == rid(R2)
    recorded = meta(remote)
    assert recorded["replaced_refresh_id"] == rid(R2)
    assert recorded["replaced_source_watermark"] == (WATERMARK + timedelta(hours=2)).isoformat()
    assert recorded["replaced_refreshed_at"] == (REFRESHED + timedelta(hours=2)).isoformat()
    assert recorded["replaced_source_version"] == 279
    assert [r["refresh_id"] for r in recorded["rolled_back_releases"]] == [rid(R2)]
    tip = head(remote)
    expect("ROLLED_BACK_RELEASE_REJECTED", publish, work, R2)  # replayed dispatch of R2
    assert head(remote) == tip and refresh_on_branch(remote) == rid(R1)
    # R3: newer refresh on the same feed (same watermark/source_version as R2) is a correction
    assert publish(work, R3)["status"] == "published"
    assert refresh_on_branch(remote) == rid(R3)
    # accepting the correction keeps every protection
    assert [r["refresh_id"] for r in meta(remote)["rolled_back_releases"]] == [rid(R2)]
    expect("ROLLED_BACK_RELEASE_REJECTED", publish, work, R2)


def test_intermediate_release_not_ahead_of_the_rollback_floor_is_rejected(repo):  # noqa: F811
    work, remote = repo
    publish(work, R1)
    publish(work, R2)
    rollbacker.rollback(repo=str(work), now=PUBLISH_NOW)
    between = release("mid", watermark_h=1.5, refreshed_h=1.5)  # newer than R1, older than R2
    tied = release("tie", watermark_h=2, refreshed_h=2, source_version=279)  # equal to R2
    for payload in (between, tied):
        result = publish(work, payload)
        assert result["status"] == "rejected_out_of_order"
        assert result["reason"] == "ROLLBACK_FLOOR" and result["deploy_needed"] is False
    assert refresh_on_branch(remote) == rid(R1)


def test_consecutive_rollbacks_accumulate_protections(repo):  # noqa: F811
    work, remote = repo
    publish(work, R1)
    publish(work, R2)
    rollbacker.rollback(repo=str(work), now=PUBLISH_NOW)
    publish(work, R3)
    rollbacker.rollback(repo=str(work), now=PUBLISH_NOW)  # removes R3, restores R1
    recorded = meta(remote)
    assert refresh_on_branch(remote) == rid(R1)
    assert [r["refresh_id"] for r in recorded["rolled_back_releases"]] == [rid(R2), rid(R3)]
    assert (
        recorded["rollback_floor"]["refreshed_at"] == (REFRESHED + timedelta(hours=3)).isoformat()
    )
    # no previous is kept after a rollback: a second immediate rollback has nothing to promote
    expect("NO_VALID_PREVIOUS", rollbacker.rollback, repo=str(work), now=PUBLISH_NOW)
    for payload in (R2, R3):
        expect("ROLLED_BACK_RELEASE_REJECTED", publish, work, payload)
    assert publish(work, R4)["status"] == "published"


def test_protections_survive_compaction_and_later_publications(repo):  # noqa: F811
    work, remote = repo
    publish(work, R1)
    publish(work, R2)
    rollbacker.rollback(repo=str(work), now=PUBLISH_NOW)  # sequence 3
    compacted = publish(work, R4, max_publications=3)
    assert compacted["compacted"] is True and compacted["sequence"] == 1
    after = meta(remote)
    assert [r["refresh_id"] for r in after["rolled_back_releases"]] == [rid(R2)]
    later5 = release("r5", watermark_h=5, refreshed_h=5, source_version=282)
    publish(work, later5)
    assert [r["refresh_id"] for r in meta(remote)["rolled_back_releases"]] == [rid(R2)]
    expect("ROLLED_BACK_RELEASE_REJECTED", publish, work, R2)


def test_rollback_with_a_corrupt_current_records_the_floor_from_metadata(repo, tmp_path):  # noqa: F811
    work, remote = repo
    publish(work, R1)
    publish(work, R2)
    tamper(remote, tmp_path, content="corrupt")  # current R2 unreadable; PUBLICATION.json intact
    rolled = rollbacker.rollback(repo=str(work), now=PUBLISH_NOW)
    assert rolled["refresh_id"] == rid(R1) and rolled["replaced_refresh_id"] == rid(R2)
    assert meta(remote)["replaced_source_version"] == 279
    expect("ROLLED_BACK_RELEASE_REJECTED", publish, work, R2)


def test_rollback_without_any_identity_for_the_replaced_release_fails_closed(repo, tmp_path):  # noqa: F811
    work, remote = repo
    publish(work, R1)
    publish(work, R2)
    tamper(remote, tmp_path, content="corrupt")
    broken = {"sequence": 2, "refresh_id": rid(R2)}  # no usable floor
    tamper(remote, tmp_path, name="PUBLICATION.json", content=json.dumps(broken))
    before = head(remote)
    # incomplete metadata is refused before the replaced identity is even looked up
    expect("PUBLICATION_META_INVALID", rollbacker.rollback, repo=str(work), now=PUBLISH_NOW)
    assert head(remote) == before


@pytest.mark.parametrize(
    "corruption",
    [
        {"rolled_back_releases": "r2"},
        {"rolled_back_releases": [{"refresh_id": "x"}]},
        {"rollback_floor": {"refreshed_at": "yesterday"}},
        {
            "rollback_floor": None,
            "rolled_back_releases": [
                {
                    "refresh_id": "x",
                    "refreshed_at": "2026-12-03T12:00:00+00:00",
                    "source_watermark": "2026-12-03T12:00:00+00:00",
                }
            ],
        },
    ],
)
def test_corrupt_rollback_state_fails_closed(repo, tmp_path, corruption):  # noqa: F811
    work, remote = repo
    publish(work, R1)
    publish(work, R2)
    rollbacker.rollback(repo=str(work), now=PUBLISH_NOW)
    tamper(
        remote,
        tmp_path,
        name="PUBLICATION.json",
        content=json.dumps({**meta(remote), **corruption}),
    )
    before = head(remote)
    expect("ROLLBACK_STATE_INVALID", publish, work, R4)
    assert head(remote) == before


# ---- F-08 ordering floor ------------------------------------------------------------------


def test_publication_metadata_records_source_version(repo):  # noqa: F811
    work, remote = repo
    publish(work, R1)
    recorded = meta(remote)
    assert recorded["source_version"] == 278
    assert recorded["source_table"] == "rome_transport.silver.realtime_enriched_observations"


def test_different_releases_with_identical_ordering_are_not_both_newer(repo):  # noqa: F811
    work, remote = repo
    publish(work, R2)
    twin = release("twin", watermark_h=2, refreshed_h=2, source_version=279)
    result = publish(work, twin)
    assert result["status"] == "rejected_out_of_order" and refresh_on_branch(remote) == rid(R2)
    assert gs.compare_order(built(twin)[0], built(R2)[0]) == "NOT_NEWER"
    assert gs.compare_order(built(R2)[0], built(twin)[0]) == "NOT_NEWER"


def test_regressive_source_version_is_rejected_even_with_newer_timestamps(repo):  # noqa: F811
    work, remote = repo
    publish(work, R2)  # source_version 279
    regressive = release("reg", watermark_h=3, refreshed_h=3, source_version=270)
    assert publish(work, regressive)["status"] == "rejected_out_of_order"
    # timestamps unchanged but the Delta version advances: a legitimate newer release
    advanced = release("adv", watermark_h=2, refreshed_h=2, source_version=280)
    assert publish(work, advanced)["status"] == "published"


def test_legacy_metadata_without_source_version_still_orders_on_timestamps(repo, tmp_path):  # noqa: F811
    work, remote = repo
    publish(work, R2)
    tamper(remote, tmp_path, name="PUBLICATION.json", content=json.dumps(legacy_meta(remote)))
    (tmp_path / "c").mkdir()
    tamper(remote, tmp_path / "c", content="corrupt")  # force ordering against the floor
    floor = publisher._floor(json.loads(read(remote, "PUBLICATION.json")))
    assert floor is not None and floor.source_version is None  # never invented
    # timestamps equal, version would regress: not comparable, so the tie is NOT newer
    assert (
        publish(work, release("x", watermark_h=2, refreshed_h=2, source_version=1))["status"]
        == "rejected_out_of_order"
    )
    # legacy metadata has no content identity: same-release repair is refused (documented)
    expect("RECOVERY_IDENTITY_UNAVAILABLE", publish, work, R2)
    assert publish(work, R4)["status"] == "published"
    assert meta(remote)["meta_version"] == 2  # upgraded by the next publication


def test_malformed_source_version_in_metadata_is_not_a_reliable_floor(repo, tmp_path):  # noqa: F811
    work, remote = repo
    publish(work, R2)
    tamper(
        remote,
        tmp_path,
        name="PUBLICATION.json",
        content=json.dumps({**meta(remote), "source_version": True}),
    )
    (tmp_path / "c").mkdir()
    tamper(remote, tmp_path / "c", content="corrupt")
    expect("ORDERING_FLOOR_UNAVAILABLE", publish, work, R4)


def test_missing_metadata_with_a_valid_current_fails_closed(repo, tmp_path):  # noqa: F811
    work, remote = repo
    publish(work, R1)
    tamper(remote, tmp_path, name="PUBLICATION.json", delete=True)
    before = head(remote)
    expect("PUBLICATION_META_INVALID", publish, work, R4)
    assert head(remote) == before


# ---- temporal anomalies (approved: publisher refuses future timestamps) ------------------


def test_publisher_refuses_releases_from_the_future_before_touching_the_branch(repo):  # noqa: F811
    work, remote = repo
    publish(work, R1)
    tip = head(remote)
    reference = REFRESHED + timedelta(hours=2)  # deterministic publisher clock
    future_watermark = release("fw", watermark_h=3, refreshed_h=1.5)
    future_refresh = release("fr", watermark_h=1.5, refreshed_h=2.5)
    for payload in (future_watermark, future_refresh):
        with pytest.raises(SnapshotError) as error:
            publisher.publish(encoded(payload), repo=str(work), now=reference)
        assert error.value.code == "FUTURE_TIMESTAMP"
    assert head(remote) == tip
    # exactly at the reference instant is not the future
    exact = release("ex", watermark_h=1.5, refreshed_h=2)
    assert publisher.publish(encoded(exact), repo=str(work), now=reference)["status"] == "published"


def test_rollback_refuses_to_promote_a_previous_snapshot_from_the_future(repo):  # noqa: F811
    work, remote = repo
    publish(work, R1)
    publish(work, R2)
    before = head(remote)
    expect("FUTURE_TIMESTAMP", rollbacker.rollback, repo=str(work), now=REFRESHED)
    assert head(remote) == before


# ---- F-05 remote resolution ---------------------------------------------------------------


def push_backup_branch(work, remote, tmp_path):
    publish(work, R1)
    clone = tmp_path / "backup"
    run("clone", "-q", "-b", "gold-snapshot", str(remote), str(clone), cwd=tmp_path)
    run("push", "-q", "origin", "gold-snapshot:refs/heads/backup/gold-snapshot", cwd=clone)
    run("push", "-q", "origin", "--delete", "gold-snapshot", cwd=clone)


def test_suffix_branch_is_not_the_data_branch(repo, tmp_path):  # noqa: F811
    work, remote = repo
    push_backup_branch(work, remote, tmp_path)
    assert publisher.remote_head(str(work), "origin", "gold-snapshot") == (False, None)
    assert stager.fetch_and_stage(str(remote), "gold-snapshot", tmp_path / "o", repo=str(work)) == {
        "status": "missing"
    }
    assert publish(work, R4)["branch_state"] == "absent"  # backup/ never read as current


def test_exact_ref_is_used_when_a_suffix_branch_also_exists(repo, tmp_path):  # noqa: F811
    work, remote = repo
    push_backup_branch(work, remote, tmp_path)
    publish(work, R4)
    present, sha = publisher.remote_head(str(work), "origin", "gold-snapshot")
    assert present and sha == head(remote)
    staged = stager.fetch_and_stage(str(remote), "gold-snapshot", tmp_path / "o", repo=str(work))
    assert staged["status"] == "staged" and staged["refresh_id"] == rid(R4)


def test_fetch_failure_is_remote_unavailable_and_changes_nothing(repo, monkeypatch):  # noqa: F811
    work, remote = repo
    publish(work, R1)
    tip = head(remote)
    real = publisher.git

    def failing(args, **kwargs):
        if args[0] == "fetch":
            return subprocess.CompletedProcess(args, 128, b"", b"fatal: early EOF")
        return real(args, **kwargs)

    monkeypatch.setattr(publisher, "git", failing)
    expect("REMOTE_UNAVAILABLE", publish, work, R4)
    assert head(remote) == tip


# ---- F-06 provenance ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("run_id", "code"),
    [
        (None, "SOURCE_RUN_MISSING"),
        ("", "SOURCE_RUN_MISSING"),
        ("0", "SOURCE_RUN_INVALID"),
        ("12a", "SOURCE_RUN_INVALID"),
        (" 12", "SOURCE_RUN_INVALID"),
        ("1" * 21, "SOURCE_RUN_INVALID"),
        ("424242", "SOURCE_RUN_MISMATCH"),
    ],
)
def test_source_run_id_is_mandatory_and_checked_before_the_remote(run_id, code, monkeypatch):
    env = encoded(make_payload())
    if run_id is None:
        env.pop("GOLD_SOURCE_RUN_ID")
    else:
        env["GOLD_SOURCE_RUN_ID"] = run_id

    def never(*args, **kwargs):
        raise AssertionError("the remote must not be contacted")

    monkeypatch.setattr(publisher, "read_branch", never)
    expect(code, publisher.publish, env, repo=".", now=PUBLISH_NOW)


# ---- F-07 serialization ---------------------------------------------------------------------


def test_non_finite_decimals_follow_the_float_policy():
    assert nb.plain(Decimal("NaN")) is None
    assert nb.plain(Decimal("sNaN")) is None
    for value in (Decimal("Infinity"), Decimal("-Infinity"), Decimal("1" + "0" * 400 + ".5")):
        with pytest.raises(nb.SnapshotAbort) as error:
            nb.plain(value)
        assert "NON_FINITE_VALUE" in str(error.value)
    assert nb.plain(Decimal("1e400")) == 10**400  # integral: exact int, unchanged policy
    assert nb.plain(Decimal("12")) == 12 and isinstance(nb.plain(Decimal("12")), int)
    assert nb.plain(Decimal("12.25")) == 12.25
    assert nb.plain(Decimal("-0.1")) == -0.1


# ---- F-09 sequence and CLI ----------------------------------------------------------------


@pytest.mark.parametrize("sequence", [True, -1, "3", 1.5, None])
def test_corrupt_sequence_is_rejected_by_rollback_and_publisher(repo, tmp_path, sequence):  # noqa: F811
    work, remote = repo
    publish(work, R1)
    publish(work, R2)
    tamper(
        remote,
        tmp_path,
        name="PUBLICATION.json",
        content=json.dumps({**meta(remote), "sequence": sequence}),
    )
    before = head(remote)
    expect("SEQUENCE_INVALID", rollbacker.rollback, repo=str(work), now=PUBLISH_NOW)
    expect("SEQUENCE_INVALID", publish, work, R4)
    assert head(remote) == before


def test_rollback_cli_reports_structured_codes(repo, monkeypatch, capsys):  # noqa: F811
    work, _ = repo
    monkeypatch.chdir(work)
    assert rollbacker.main() == 2
    assert json.loads(capsys.readouterr().out) == {
        "status": "failed",
        "error_code": "BRANCH_ABSENT",
    }

    def boom(**kwargs):
        raise subprocess.CalledProcessError(1, ["git"], b"", b"secret path")

    monkeypatch.setattr(rollbacker, "rollback", boom)
    assert rollbacker.main() == 2
    out = capsys.readouterr().out
    assert json.loads(out)["error_code"] == "GIT_ERROR" and "secret" not in out


def test_gold_fixtures_are_pinned_to_lf():
    attributes = (ROOT / ".gitattributes").read_text()
    assert "frontend/tests/fixtures/gold/* text eol=lf" in attributes.splitlines()
    for name in ("observed.json", "observed.json.sha256"):
        assert b"\r" not in (FIXTURE / name).read_bytes()


# ---- F-02 canonical checksum (shared cases with the browser reader) -----------------------


def checksum_cases():
    data = (FIXTURE / "observed.json").read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    cases = json.loads((FIXTURE / "checksum-cases.json").read_text())["cases"]
    for case in cases:
        text = case["text"].replace("{H}", digest).replace("{U}", digest.upper())
        yield pytest.param(data, text, case["valid"], id=case["name"])


@pytest.mark.parametrize(("data", "text", "valid"), list(checksum_cases()))
def test_checksum_file_must_be_canonical(data, text, valid, tmp_path):
    if valid:
        assert verify_snapshot_bytes(data, text).refresh_id
    else:
        expect("CHECKSUM_INVALID", verify_snapshot_bytes, data, text)
    # staging inherits the same validation
    work = tmp_path / "w"
    run("init", "-q", str(work), cwd=tmp_path)
    (work / "observed.json").write_bytes(data)
    (work / "observed.json.sha256").write_bytes(text.encode())
    run("add", "-A", cwd=work)
    run("-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-qm", "x", cwd=work)
    if valid:
        assert stager.stage("HEAD", tmp_path / "o", repo=str(work))["status"] == "staged"
    else:
        expect("CHECKSUM_INVALID", stager.stage, "HEAD", tmp_path / "o", repo=str(work))


def test_non_utf8_checksum_file_is_invalid(tmp_path):
    data = (FIXTURE / "observed.json").read_bytes()
    raw = hashlib.sha256(data).hexdigest().encode() + b"  observed.json\xff\n"
    assert publisher._valid(data, raw) is None


# ---- F-03 backend view semantics (parity with the browser reader) -------------------------


def forged(mutate):
    doc = json.loads((FIXTURE / "observed.json").read_text())
    mutate(doc)
    data = (json.dumps(doc, sort_keys=True, separators=(",", ":")) + "\n").encode()
    return data, f"{hashlib.sha256(data).hexdigest()}  observed.json\n"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d["views"]["overview"].update(items=[]),
        lambda d: d["views"]["routes"].update(daily=d["views"]["temporal"]["daily"]),
        lambda d: d["views"]["stops"].update(period_from="2026-11-20"),
        lambda d: d["views"]["temporal"].update(items=d["views"]["routes"]["items"]),
        lambda d: d["views"]["temporal"].update(period_from=None),
        lambda d: d["temporal_source"].update(period_to=None),
    ],
    ids=[
        "overview-empty",
        "routes-buckets",
        "stops-period",
        "temporal-items",
        "temporal-no-period",
        "temporal-source-half-period",
    ],
)
def test_view_semantics_are_part_of_the_contract(mutate):
    expect("SNAPSHOT_INVALID", verify_snapshot_bytes, *forged(mutate))


# ==== Review corrections H1-R1 ... H1-R5 ==================================================

# ---- H1-R1 recovery after rollback --------------------------------------------------------


def test_restored_release_can_be_repaired_after_a_rollback_without_weakening_protections(
    repo,  # noqa: F811
    tmp_path,
):
    work, remote = repo
    publish(work, R1)
    publish(work, R2)
    rollbacker.rollback(repo=str(work), now=PUBLISH_NOW)
    protected = {k: meta(remote)[k] for k in ("rollback_floor", "rolled_back_releases")}
    tamper(remote, tmp_path, content="corrupt")  # the restored R1 gets corrupted
    repaired = publish(work, R1)  # legitimate re-dispatch of the registered release
    assert repaired["status"] == "published" and repaired["warning"] == "CURRENT_INVALID"
    assert refresh_on_branch(remote) == rid(R1)
    after = meta(remote)
    assert {k: after[k] for k in protected} == protected  # floor and list unchanged
    expect("ROLLED_BACK_RELEASE_REJECTED", publish, work, R2)
    between = release("mid", watermark_h=1.5, refreshed_h=1.5)
    assert publish(work, between)["reason"] == "ROLLBACK_FLOOR"
    assert publish(work, R3)["status"] == "published"  # correction on R2's feed still allowed


def test_repair_exception_is_limited_to_the_release_registered_at_the_root(repo, tmp_path):  # noqa: F811
    work, remote = repo
    r0 = release("r0", watermark_h=0.5, refreshed_h=0.5, source_version=277)
    publish(work, r0)
    publish(work, R1)
    publish(work, R2)
    rollbacker.rollback(repo=str(work), now=PUBLISH_NOW)  # root R1, floor R2
    tamper(remote, tmp_path, content="corrupt")
    before = head(remote)
    # an older release is not the registered one: the ordering floor still applies
    assert publish(work, r0)["status"] == "rejected_out_of_order"
    assert head(remote) == before


# ---- H1-R2 metadata integrity -------------------------------------------------------------


def rolled_back_meta(work, remote):
    publish(work, R1)
    publish(work, R2)
    rollbacker.rollback(repo=str(work), now=PUBLISH_NOW)
    return meta(remote)


def drop(key):
    return lambda m: {k: v for k, v in m.items() if k != key}


def setting(key, value):
    return lambda m: {**m, key: value}


def entry(**change):
    def apply(m):
        return {**m, "rolled_back_releases": [{**m["rolled_back_releases"][0], **change}]}

    return apply


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (drop("rollback_floor"), "ROLLBACK_STATE_INVALID"),
        (drop("rolled_back_releases"), "ROLLBACK_STATE_INVALID"),
        (setting("rollback_floor", None), "ROLLBACK_STATE_INVALID"),  # list without floor
        (setting("rolled_back_releases", []), "ROLLBACK_STATE_INVALID"),  # floor without list
        (setting("rolled_back_releases", None), "ROLLBACK_STATE_INVALID"),
        (entry(refresh_id=""), "ROLLBACK_STATE_INVALID"),
        (entry(refresh_id=None), "ROLLBACK_STATE_INVALID"),
        (entry(source_version=None), "ROLLBACK_STATE_INVALID"),  # half identity
        (entry(refreshed_at="2026-12-03T12:00:00"), "ROLLBACK_STATE_INVALID"),  # naive
        (entry(refreshed_at="2099-01-01T00:00:00+00:00"), "ROLLBACK_STATE_INVALID"),  # > floor
        (
            lambda m: {**m, "rolled_back_releases": m["rolled_back_releases"] * 2},
            "ROLLBACK_STATE_INVALID",
        ),  # duplicate
        (
            lambda m: {**m, "rollback_floor": {**m["rollback_floor"], "extra": 1}},
            "ROLLBACK_STATE_INVALID",
        ),
        (lambda m: {**m, "replaced_refresh_id": "someone-else"}, "ROLLBACK_STATE_INVALID"),
        (drop("content_digest"), "PUBLICATION_META_INVALID"),
        (drop("source_version"), "PUBLICATION_META_INVALID"),
        (setting("source_version", None), "PUBLICATION_META_INVALID"),
        (setting("meta_version", 3), "PUBLICATION_META_INVALID"),
        (setting("meta_version", True), "PUBLICATION_META_INVALID"),
        (setting("sha256", "0" * 64), "PUBLICATION_META_INVALID"),  # not the root snapshot
        (setting("content_digest", "0" * 64), "PUBLICATION_META_INVALID"),
        (setting("refresh_id", rid(R4)), "PUBLICATION_META_INVALID"),
    ],
)
def test_incomplete_or_incoherent_v2_metadata_fails_closed(repo, tmp_path, change, code):  # noqa: F811
    work, remote = repo
    write_meta(remote, tmp_path, change(rolled_back_meta(work, remote)))
    before = head(remote)
    expect(code, publish, work, R4)
    assert head(remote) == before


def test_root_release_marked_as_removed_is_incoherent(repo, tmp_path):  # noqa: F811
    work, remote = repo
    m = rolled_back_meta(work, remote)
    root = {
        k: m[k]
        for k in (
            "refresh_id",
            "refreshed_at",
            "source_watermark",
            "source_table",
            "source_version",
        )
    }
    write_meta(remote, tmp_path, {**m, "rolled_back_releases": [*m["rolled_back_releases"], root]})
    expect("ROLLBACK_STATE_INVALID", publish, work, R4)


def test_valid_legacy_metadata_is_accepted_and_upgraded(repo, tmp_path):  # noqa: F811
    work, remote = repo
    publish(work, R1)
    write_meta(remote, tmp_path, legacy_meta(remote))
    assert publish(work, R2)["status"] == "published"
    upgraded = meta(remote)
    assert upgraded["meta_version"] == 2 and upgraded["rolled_back_releases"] == []
    assert upgraded["rollback_floor"] is None and len(upgraded["content_digest"]) == 64


@pytest.mark.parametrize(
    "extra",
    [{"rollback_floor": None}, {"rolled_back_releases": []}, {"content_digest": "0" * 64}],
)
def test_legacy_metadata_carrying_new_fields_is_rejected(repo, tmp_path, extra):  # noqa: F811
    work, remote = repo
    publish(work, R1)
    write_meta(remote, tmp_path, legacy_meta(remote, **extra))
    expect("PUBLICATION_META_INVALID", publish, work, R2)


def test_legacy_rollback_metadata_cannot_prove_its_protection(repo, tmp_path):  # noqa: F811
    work, remote = repo
    publish(work, R1)
    write_meta(remote, tmp_path, legacy_meta(remote, restored=True, replaced_refresh_id=rid(R2)))
    before = head(remote)
    expect("ROLLBACK_STATE_INVALID", publish, work, R4)
    expect("ROLLBACK_STATE_INVALID", rollbacker.rollback, repo=str(work), now=PUBLISH_NOW)
    assert head(remote) == before


# ---- H1-R3 same-release recovery identity -------------------------------------------------


def corrupt_after(work, remote, tmp_path, payload):
    publish(work, payload)
    tamper(remote, tmp_path, content="corrupt")
    return head(remote)


def test_same_release_same_content_recovers_even_from_another_job_run(repo, tmp_path):  # noqa: F811
    work, remote = repo
    corrupt_after(work, remote, tmp_path, R1)
    rerun = release("r1", watermark_h=1, refreshed_h=1)
    rerun["producer"]["job_run_id"] = "777"  # volatile provenance, same analytical content
    result = publisher.publish(
        encoded(rerun), repo=str(work), now=PUBLISH_NOW + timedelta(hours=1)
    )  # later generated_at too
    assert result["status"] == "published" and refresh_on_branch(remote) == rid(R1)


def test_same_release_with_different_analytical_content_is_a_conflict(repo, tmp_path):  # noqa: F811
    work, remote = repo
    before = corrupt_after(work, remote, tmp_path, R1)
    altered = release("r1", watermark_h=1, refreshed_h=1)
    altered["tables"]["routes"]["rows"][0][2] += 1  # total
    altered["tables"]["routes"]["rows"][0][3] += 1  # known: still internally consistent
    expect("REFRESH_ID_CONFLICT", publish, work, altered)
    assert head(remote) == before


@pytest.mark.parametrize("field", ["source_version", "scoring", "refreshed_at"])
def test_same_release_with_incompatible_provenance_is_refused(repo, tmp_path, field):  # noqa: F811
    work, remote = repo
    before = corrupt_after(work, remote, tmp_path, R1)
    other = (
        release("r1", watermark_h=1, refreshed_h=1, source_version=999)
        if (field == "source_version")
        else release("r1", watermark_h=1, refreshed_h=1)
    )
    if field == "scoring":
        other["manifest"]["ops_scoring_version"] = 341
    if field == "refreshed_at":
        other["manifest"]["refresh_timestamp"] += 60
    expect("REFRESH_ID_CONFLICT", publish, work, other)
    assert head(remote) == before


def test_content_digest_ignores_only_volatile_fields():
    base = built(R1)[0]
    rerun = release("r1", watermark_h=1, refreshed_h=1)
    rerun["producer"]["job_run_id"] = "777"
    later_run = gs.build_snapshot(
        rerun, "f" * 64, now=PUBLISH_NOW + timedelta(days=2)
    )  # other run id, payload hash, generated_at and query clocks
    assert publisher.content_digest(base) == publisher.content_digest(later_run)
    changed = built(release("r1", watermark_h=1, refreshed_h=1, source_version=279))[0]
    assert publisher.content_digest(base) != publisher.content_digest(changed)


# ---- H1-R4 bounded rollback retention -----------------------------------------------------


def cycle(work, payload):
    assert publish(work, payload)["status"] == "published"
    return rollbacker.rollback(repo=str(work), now=PUBLISH_NOW)


def test_bounded_list_keeps_expelled_releases_rejected_by_the_floor(repo, monkeypatch):  # noqa: F811
    monkeypatch.setattr(publisher, "MAX_ROLLED_BACK", 2)
    work, remote = repo
    base = release("base", watermark_h=0.5, refreshed_h=0.5, source_version=270)
    publish(work, base)
    removed = [
        release(f"x{i}", watermark_h=1 + i, refreshed_h=1 + i, source_version=271 + i)
        for i in range(3)
    ]
    floors = []
    for payload in removed:
        cycle(work, payload)
        floors.append(meta(remote)["rollback_floor"])
    listed = [r["refresh_id"] for r in meta(remote)["rolled_back_releases"]]
    assert listed == [rid(removed[1]), rid(removed[2])]  # x0 expelled from the list
    # the floor never regresses across rollbacks
    assert [f["refreshed_at"] for f in floors] == sorted(f["refreshed_at"] for f in floors)
    assert floors[-1]["source_version"] == 273
    tip = head(remote)
    # the original payload of the expelled release is still refused (by the floor)
    expelled = publish(work, removed[0])
    assert expelled["status"] == "rejected_out_of_order" and expelled["reason"] == "ROLLBACK_FLOOR"
    for payload in removed[1:]:  # still listed: specific code
        expect("ROLLED_BACK_RELEASE_REJECTED", publish, work, payload)
    assert head(remote) == tip
    # protections survive compaction, then a correction on the last removed feed is accepted
    correction = release("fix", watermark_h=3, refreshed_h=3.5, source_version=273)
    compacted = publish(work, correction, max_publications=1)
    assert compacted["status"] == "published" and compacted["compacted"] is True
    assert [r["refresh_id"] for r in meta(remote)["rolled_back_releases"]] == listed
    assert meta(remote)["rollback_floor"] == floors[-1]
    assert publish(work, removed[0])["status"] == "rejected_out_of_order"
    expect("ROLLED_BACK_RELEASE_REJECTED", publish, work, removed[2])


def test_default_bound_is_100():
    assert publisher.MAX_ROLLED_BACK == 100


# ---- H1-R5 cross-language contract parity (cases shared with the browser test) -----------


def contract_cases():
    cases = json.loads((FIXTURE / "contract-cases.json").read_text())["cases"]
    for case in cases:
        yield pytest.param(case["path"], case["value"], id=case["name"])


def set_path(doc, path, value):
    target = doc
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value


@pytest.mark.parametrize(("path", "value"), list(contract_cases()))
def test_contract_parity_cases_are_rejected(path, value):
    expect("SNAPSHOT_INVALID", verify_snapshot_bytes, *forged(lambda d: set_path(d, path, value)))


def test_unmodified_fixture_passes_the_strict_wire_format():
    data = (FIXTURE / "observed.json").read_bytes()
    assert verify_snapshot_bytes(data, (FIXTURE / "observed.json.sha256").read_text())


# ---- H1 final review: exact legacy format, meta_version type, root identity ---------------


def two_releases(work):
    publish(work, R1)
    publish(work, R2)  # previous/ holds R1, so rollback is possible


def refused_by_publish_and_rollback(work, remote, code):
    before = head(remote)
    expect(code, publish, work, R4)
    expect(code, rollbacker.rollback, repo=str(work), now=PUBLISH_NOW)
    assert head(remote) == before


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (lambda m: {**m, "unexpected": 1}, "PUBLICATION_META_INVALID"),
        (lambda m: {**m, "source_version": 279}, "PUBLICATION_META_INVALID"),
        (lambda m: {**m, "meta_version": None}, "PUBLICATION_META_INVALID"),  # null != absent
        (drop("sha256"), "PUBLICATION_META_INVALID"),
        (drop("source_watermark"), "PUBLICATION_META_INVALID"),
        (setting("sha256", "ABC"), "PUBLICATION_META_INVALID"),
        (setting("refresh_id", ""), "PUBLICATION_META_INVALID"),
        (setting("refresh_id", 5), "PUBLICATION_META_INVALID"),
        (setting("refreshed_at", "2026-12-03T14:51:57"), "PUBLICATION_META_INVALID"),  # naive
        (setting("source_watermark", "yesterday"), "PUBLICATION_META_INVALID"),
        (setting("sequence", "2"), "SEQUENCE_INVALID"),
        (lambda m: {**m, "replaced_refresh_id": "x"}, "ROLLBACK_STATE_INVALID"),
        (lambda m: {**m, "restored": True}, "ROLLBACK_STATE_INVALID"),
    ],
)
def test_legacy_metadata_must_match_the_pr78_format_exactly(repo, tmp_path, change, code):  # noqa: F811
    work, remote = repo
    two_releases(work)
    write_meta(remote, tmp_path, change(legacy_meta(remote)))
    refused_by_publish_and_rollback(work, remote, code)


@pytest.mark.parametrize("version", [True, 2.0, "2", None, 1, 3, [2]])
def test_meta_version_is_exactly_the_integer_2(repo, tmp_path, version):  # noqa: F811
    work, remote = repo
    two_releases(work)
    write_meta(remote, tmp_path, {**meta(remote), "meta_version": version})
    refused_by_publish_and_rollback(work, remote, "PUBLICATION_META_INVALID")


def test_unexpected_keys_in_v2_metadata_are_refused(repo, tmp_path):  # noqa: F811
    work, remote = repo
    two_releases(work)
    write_meta(remote, tmp_path, {**meta(remote), "note": "x"})
    refused_by_publish_and_rollback(work, remote, "PUBLICATION_META_INVALID")


@pytest.mark.parametrize(
    "change",
    [
        setting("refreshed_at", (REFRESHED + timedelta(hours=1, minutes=59)).isoformat()),
        setting("source_watermark", (WATERMARK + timedelta(hours=1, minutes=59)).isoformat()),
        setting("source_table", "rome_transport.silver.other"),
        setting("source_version", 278),
    ],
    ids=["refreshed_at", "source_watermark", "source_table", "source_version"],
)
def test_v2_root_identity_must_match_the_valid_snapshot(repo, tmp_path, change):  # noqa: F811
    work, remote = repo
    two_releases(work)
    write_meta(remote, tmp_path, change(meta(remote)))
    refused_by_publish_and_rollback(work, remote, "PUBLICATION_META_INVALID")


@pytest.mark.parametrize("field", ["refreshed_at", "source_watermark"])
def test_legacy_root_identity_is_checked_on_the_fields_it_has(repo, tmp_path, field):  # noqa: F811
    work, remote = repo
    two_releases(work)
    shifted = (REFRESHED if field == "refreshed_at" else WATERMARK) + timedelta(minutes=5)
    write_meta(remote, tmp_path, legacy_meta(remote, **{field: shifted.isoformat()}))
    refused_by_publish_and_rollback(work, remote, "PUBLICATION_META_INVALID")


def test_matching_legacy_metadata_still_allows_publish_and_rollback(repo, tmp_path):  # noqa: F811
    work, remote = repo
    two_releases(work)
    write_meta(remote, tmp_path, legacy_meta(remote))
    rolled = rollbacker.rollback(repo=str(work), now=PUBLISH_NOW)
    assert rolled["refresh_id"] == rid(R1) and meta(remote)["meta_version"] == 2
    expect("ROLLED_BACK_RELEASE_REJECTED", publish, work, R2)
