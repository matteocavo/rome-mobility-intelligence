"""Publish a validated Gold snapshot to the data branch with one atomic ref update.

Inputs come ONLY from environment variables (never interpolated into shell text):
GOLD_PAYLOAD, GOLD_PAYLOAD_SHA256, GOLD_SOURCE_RUN_ID. The previous snapshot stays
available on any failure: the branch ref moves only after full validation, by
fast-forward (or by a force-with-lease orphan reset for bounded retention).

PUBLICATION.json carries the ordering floor of the release at the branch root and the
persistent rollback protections (`rollback_floor`, `rolled_back_releases`). Every write,
including compaction, carries the protections forward unchanged.
"""

import hashlib
import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from types import SimpleNamespace

from app.contracts.gold_snapshot import (
    CHECKSUM_FILE,
    CHECKSUM_LINE,
    DIGITS,
    SHA256,
    SNAPSHOT_FILE,
    SnapshotError,
    checksum_line,
    parse_checksum,
    verify_snapshot_bytes,
)
from app.services.gold_snapshot import (
    build_snapshot,
    capacity_report,
    compare_order,
    decode_payload,
    future_timestamps,
    is_strictly_ahead,
    ordering_pairs,
    serialize,
)

BRANCH = "gold-snapshot"
MAX_ROLLED_BACK = 100  # explicit denylist bound; the rollback floor still covers older entries
META_VERSION = 2  # internal contract of PUBLICATION.json (independent of payload_version)
ROOT_IDENTITY = ("refresh_id", "refreshed_at", "source_watermark", "source_table", "source_version")
LEGACY_FIELDS = frozenset({"sequence", "refresh_id", "refreshed_at", "source_watermark", "sha256"})
LEGACY_ROLLBACK_FIELDS = frozenset({"restored", "replaced_refresh_id"})
V2_FIELDS = frozenset(
    {
        *ROOT_IDENTITY,
        "meta_version",
        "sequence",
        "sha256",
        "content_digest",
        "rollback_floor",
        "rolled_back_releases",
        "restored",
        "replaced_refresh_id",
        "replaced_refreshed_at",
        "replaced_source_watermark",
        "replaced_source_version",
    }
)
PUBLICATION_FILE = "PUBLICATION.json"
DEFAULT_MAX_PUBLICATIONS = 400  # ~50 days at 8 cycles/day; then history is compacted
BOT = {
    "GIT_AUTHOR_NAME": "github-actions[bot]",
    "GIT_COMMITTER_NAME": "github-actions[bot]",
    "GIT_AUTHOR_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
    "GIT_COMMITTER_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
}


def git(args, *, cwd, input=None, env=None, check=True):
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        input=input,
        capture_output=True,
        env={**os.environ, **(env or {})},
        check=False,
    )
    if check and result.returncode:
        raise subprocess.CalledProcessError(
            result.returncode, args[:1], result.stdout, result.stderr
        )
    return result


PREVIOUS_DIR = "previous"
IGNORED_FOR_SAMENESS = {"generated_at", "producer_job_run_id", "payload_sha256"}


def remote_head(repo, remote, branch):
    """Exact `refs/heads/<branch>` on the remote: (True, sha) present, (False, None) absent.

    `ls-remote` patterns match by suffix, so `refs/heads/backup/gold-snapshot` would also match
    a bare name: only an exact ref name counts. Any listing failure is REMOTE_UNAVAILABLE.
    """
    full = f"refs/heads/{branch}"
    listing = git(["ls-remote", "--heads", remote, full], cwd=repo, check=False)
    if listing.returncode:
        raise SnapshotError("REMOTE_UNAVAILABLE", "cannot list the data branch; nothing changed")
    for line in listing.stdout.decode("utf-8", "replace").splitlines():
        sha, _, name = line.partition("\t")
        if name.strip() == full:
            return True, sha.strip()
    return False, None


def read_branch(repo, remote, branch):
    """Distinguish an ABSENT branch (None) from an unreachable remote (error) and read its blobs."""
    present, _ = remote_head(repo, remote, branch)
    if not present:
        return None  # positively absent
    ref = f"refs/remotes/{remote}/{branch}"
    fetched = git(
        ["fetch", "--no-tags", "--depth=1", remote, f"+refs/heads/{branch}:{ref}"],
        cwd=repo,
        check=False,
    )
    if fetched.returncode:
        raise SnapshotError("REMOTE_UNAVAILABLE", "cannot fetch the data branch; nothing changed")
    resolved = git(["rev-parse", "--verify", "-q", ref], cwd=repo, check=False)
    if resolved.returncode:
        raise SnapshotError("REMOTE_UNAVAILABLE", "fetched data branch is unreadable")
    commit = resolved.stdout.decode().strip()

    def blob(name):
        out = git(["cat-file", "-p", f"{ref}:{name}"], cwd=repo, check=False)
        return out.stdout if out.returncode == 0 else None

    raw = blob(PUBLICATION_FILE)
    try:
        meta = json.loads(raw) if raw else None
    except ValueError:
        meta = None
    return {
        "commit": commit,
        "data": blob(SNAPSHOT_FILE),
        "checksum": blob(CHECKSUM_FILE),
        "meta": meta if isinstance(meta, dict) else {},
        "meta_valid": isinstance(meta, dict),
        "previous_data": blob(f"{PREVIOUS_DIR}/{SNAPSHOT_FILE}"),
        "previous_checksum": blob(f"{PREVIOUS_DIR}/{CHECKSUM_FILE}"),
    }


def _valid(data, checksum):
    """Return the verified snapshot or None (never raises for a bad/missing pair)."""
    text = parse_checksum(checksum)
    if data is None or text is None:
        return None
    try:
        return verify_snapshot_bytes(data, text)
    except SnapshotError:
        return None


def _instant(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("naive timestamp")
    return parsed


def _version(record):
    """Optional source_version: absent (legacy) -> None; present but malformed -> ValueError."""
    if "source_version" not in record or record["source_version"] is None:
        return None
    value = record["source_version"]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("source_version")
    return value


def _release(record, *, with_id=True):
    """Ordering identity of a recorded release; ValueError/KeyError/TypeError when unusable."""
    table = record.get("source_table")
    if table is not None and not isinstance(table, str):
        raise ValueError("source_table")
    return SimpleNamespace(
        refresh_id=str(record["refresh_id"]) if with_id else None,
        refreshed_at=_instant(record["refreshed_at"]),
        source_watermark=_instant(record["source_watermark"]),
        source_table=table,
        source_version=_version(record),
    )


def _floor(meta):
    """Ordering floor recorded in PUBLICATION.json; used when the current snapshot is unreadable.

    Metadata written before source_version was recorded yields a floor without it: the
    version is then simply not compared, never invented.
    """
    try:
        return _release(meta)
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def _record(release, *, with_id=True):
    record = {
        "refreshed_at": release.refreshed_at.isoformat(),
        "source_watermark": release.source_watermark.isoformat(),
        "source_table": getattr(release, "source_table", None),
        "source_version": getattr(release, "source_version", None),
    }
    if with_id:
        record["refresh_id"] = release.refresh_id
    return record


def content_digest(snapshot):
    """Deterministic identity of the release content: SHA-256 of the canonical comparable
    form (`_comparable`), i.e. everything except per-execution fields (generated_at,
    producer_job_run_id, payload_sha256, query_generated_at)."""
    text = json.dumps(
        _comparable(snapshot), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _meta_error(message):
    return SnapshotError("PUBLICATION_META_INVALID", message)


def _rollback_error(message):
    return SnapshotError("ROLLBACK_STATE_INVALID", message)


def _sha(value):
    return isinstance(value, str) and SHA256.fullmatch(value) is not None


def _strict_release(record, *, with_id=True):
    """Removed release / floor of a META_VERSION 2 file: every field present; source table and
    version are both set or both null (null only when the removed release came from legacy
    metadata, which never recorded them)."""
    if not isinstance(record, dict):
        raise TypeError("record")
    keys = {"refreshed_at", "source_watermark", "source_table", "source_version"}
    if with_id:
        keys.add("refresh_id")
    if set(record) != keys:
        raise KeyError("record keys")
    if with_id and (not isinstance(record["refresh_id"], str) or not record["refresh_id"]):
        raise ValueError("refresh_id")
    if (record["source_table"] is None) != (record["source_version"] is None):
        raise ValueError("source identity")
    return _release(record, with_id=with_id)


def _not_above(release, floor):
    """Every comparable field of a removed release is <= the floor (floor is their maximum)."""
    return all(r <= f for r, f in ordering_pairs(release, floor))


def _legacy_state(meta):
    """Legacy PUBLICATION.json, exactly as the first publisher (PR #78) wrote it.

    A publication: {sequence, refresh_id, refreshed_at, source_watermark, sha256}, nothing
    else. A PR #78 rollback added {restored, replaced_refresh_id}: that evidence cannot prove a
    floor, so it is refused. Any other key, a missing key or a wrong type is refused.
    """
    keys = set(meta)
    if keys - LEGACY_FIELDS - LEGACY_ROLLBACK_FIELDS:
        raise _meta_error("unexpected keys in legacy metadata")
    if keys & LEGACY_ROLLBACK_FIELDS:
        raise _rollback_error("legacy rollback metadata cannot prove its protections")
    if keys != LEGACY_FIELDS:
        raise _meta_error("incomplete legacy metadata")
    sequence = sequence_of(meta)
    if not isinstance(meta["refresh_id"], str) or not meta["refresh_id"]:
        raise _meta_error("legacy refresh_id")
    if not _sha(meta["sha256"]):
        raise _meta_error("legacy sha256")
    try:
        root = SimpleNamespace(
            refresh_id=meta["refresh_id"],
            refreshed_at=_instant(meta["refreshed_at"]),
            source_watermark=_instant(meta["source_watermark"]),
            source_table=None,
            source_version=None,
        )
    except (TypeError, ValueError):
        raise _meta_error("legacy temporal identity") from None
    return SimpleNamespace(
        version=1,
        root=root,
        sequence=sequence,
        content_digest=None,
        rollback_floor=None,
        removed=[],
    )


def publication_state(meta):
    """Parse PUBLICATION.json of an existing branch; fail closed on anything incomplete.

    META_VERSION 2 (written by this code): every field is mandatory and the rollback
    protections must be coherent. Legacy metadata (no `meta_version`, written by the first
    publisher) is accepted only as it was produced: no protection fields, never a restored
    rollback (its evidence is insufficient), no content identity.
    """
    if "meta_version" not in meta:
        return _legacy_state(meta)
    version = meta["meta_version"]
    # exactly the integer 2: not True, 2.0, "2" or null
    if type(version) is not int or version != META_VERSION:
        raise _meta_error("unknown meta_version")
    if set(meta) - V2_FIELDS:
        raise _meta_error("unexpected keys in metadata")
    sequence = sequence_of(meta)
    if any(k not in meta for k in ROOT_IDENTITY):
        raise _meta_error("incomplete release identity")
    try:
        root = _strict_release({k: meta[k] for k in ROOT_IDENTITY})
        if root.source_version is None:
            raise ValueError("root source identity")
    except (KeyError, TypeError, ValueError):
        raise _meta_error("incomplete release identity") from None
    if not _sha(meta.get("sha256")) or not _sha(meta.get("content_digest")):
        raise _meta_error("missing digests")
    if "rollback_floor" not in meta or "rolled_back_releases" not in meta:
        raise _rollback_error("protection fields missing")
    try:
        raw_floor, raw_list = meta["rollback_floor"], meta["rolled_back_releases"]
        floor = None if raw_floor is None else _strict_release(raw_floor, with_id=False)
        if not isinstance(raw_list, list):
            raise TypeError("rolled_back_releases")
        removed = [_strict_release(item) for item in raw_list]
    except (KeyError, TypeError, ValueError, AttributeError):
        raise _rollback_error("rollback protections are unreadable; nothing changed") from None
    ids = [r.refresh_id for r in removed]
    if bool(removed) != (floor is not None):
        raise _rollback_error("rollback floor and removed releases disagree")
    if len(ids) != len(set(ids)) or len(ids) > MAX_ROLLED_BACK:
        raise _rollback_error("duplicate or excess removed releases")
    if any(not _not_above(r, floor) for r in removed):
        raise _rollback_error("a removed release is above the rollback floor")
    if root.refresh_id in ids:
        raise _rollback_error("the release at the branch root is marked as removed")
    if meta.get("restored") and meta.get("replaced_refresh_id") not in ids:
        raise _rollback_error("restored metadata without its removed release")
    return SimpleNamespace(
        version=2,
        root=root,
        sequence=sequence,
        content_digest=meta["content_digest"],
        rollback_floor=floor,
        removed=removed,
    )


def check_root_matches(meta, state, current, data):
    """The metadata must describe the snapshot actually at the branch root."""
    root = state.root
    mismatch = (
        root.refresh_id != current.refresh_id
        or meta.get("sha256") != hashlib.sha256(data).hexdigest()
        or root.refreshed_at != current.refreshed_at
        or root.source_watermark != current.source_watermark
    )
    if state.version == 2:  # legacy metadata never recorded the source identity
        mismatch = mismatch or (
            root.source_table != current.source_table
            or root.source_version != current.source_version
        )
    if mismatch:
        raise _meta_error("PUBLICATION.json does not describe the current snapshot")
    if state.content_digest is not None and state.content_digest != content_digest(current):
        raise _meta_error("content identity differs from the current snapshot")


def merge_floor(floor, removed):
    """Field-wise maximum of the existing floor and a newly removed release."""
    if floor is None:
        return SimpleNamespace(
            refreshed_at=removed.refreshed_at,
            source_watermark=removed.source_watermark,
            source_table=getattr(removed, "source_table", None),
            source_version=getattr(removed, "source_version", None),
        )
    table, version = floor.source_table, floor.source_version
    new_table = getattr(removed, "source_table", None)
    new_version = getattr(removed, "source_version", None)
    if new_version is not None and (version is None or table == new_table):
        if version is None or new_version > version:
            table, version = new_table, new_version
    return SimpleNamespace(
        refreshed_at=max(floor.refreshed_at, removed.refreshed_at),
        source_watermark=max(floor.source_watermark, removed.source_watermark),
        source_table=table,
        source_version=version,
    )


def protection_fields(floor, removed):
    """Always written (META_VERSION 2). The list keeps the latest MAX_ROLLED_BACK entries; the
    floor, merged before trimming, still covers every entry dropped from it."""
    return {
        "rollback_floor": None if floor is None else _record(floor, with_id=False),
        "rolled_back_releases": [_record(r) for r in removed[-MAX_ROLLED_BACK:]],
    }


def sequence_of(meta):
    """Publication sequence: a non-negative integer (booleans and other types are corrupt)."""
    value = meta.get("sequence")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SnapshotError("SEQUENCE_INVALID", "PUBLICATION.json sequence is corrupt")
    return value


def _comparable(snapshot):
    """Release identity: everything except per-execution fields (clocks, run ids, payload hash)."""
    data = snapshot.model_dump(mode="json")
    for view in data["views"].values():
        view.pop("query_generated_at", None)  # engine clock of this execution, not release data
    return {k: v for k, v in data.items() if k not in IGNORED_FOR_SAMENESS}


def _write_tree(repo, root_blobs, previous_blobs):
    def mktree(entries):
        text = "".join(f"{mode} {kind} {oid}\t{name}\n" for mode, kind, oid, name in entries)
        return git(["mktree"], cwd=repo, input=text.encode()).stdout.decode().strip()

    def hashed(content):
        return (
            git(["hash-object", "-w", "--stdin"], cwd=repo, input=content).stdout.decode().strip()
        )

    entries = [("100644", "blob", hashed(c), n) for n, c in sorted(root_blobs.items())]
    if previous_blobs:
        sub = mktree([("100644", "blob", hashed(c), n) for n, c in sorted(previous_blobs.items())])
        entries.append(("040000", "tree", sub, PREVIOUS_DIR))
    return mktree(sorted(entries, key=lambda e: e[3]))


def commit_branch(repo, remote, branch, *, parent, compact, message, root, previous):
    """One commit, one ref update. Compaction is the only non-fast-forward (leased on `parent`)."""
    tree = _write_tree(repo, root, previous)
    args = ["commit-tree", tree, "-m", message]
    if parent and not compact:
        args += ["-p", parent]
    commit = git(args, cwd=repo, env=BOT).stdout.decode().strip()
    push = ["push", "--porcelain", remote, f"{commit}:refs/heads/{branch}"]
    if compact:
        push.insert(1, f"--force-with-lease=refs/heads/{branch}:{parent}")
    if git(push, cwd=repo, check=False).returncode:
        raise SnapshotError(
            "PUBLISH_CONFLICT", "branch moved or push rejected; previous snapshot kept"
        )
    return commit


def publication_meta(snapshot, digest, sequence, **extra):
    return (
        json.dumps(
            {
                "sequence": sequence,
                "refresh_id": snapshot.refresh_id,
                "refreshed_at": snapshot.refreshed_at.isoformat(),
                "source_watermark": snapshot.source_watermark.isoformat(),
                "source_table": snapshot.source_table,
                "source_version": snapshot.source_version,
                "sha256": digest,
                "content_digest": content_digest(snapshot),
                "meta_version": META_VERSION,
                **extra,
            },
            sort_keys=True,
        ).encode()
        + b"\n"
    )


def _pages_in_sync(probe, digest):
    """True only when Pages positively serves this exact checksum; unknown means deploy."""
    try:
        text = probe() if probe else None
    except Exception:
        return False
    line = CHECKSUM_LINE.fullmatch(text) if isinstance(text, str) else None
    return line is not None and line.group(1) == digest


# The only URL the deploy probe may read: this repository's GitHub Pages checksum file.
PAGES_CHECKSUM_URL = (
    "https://matteocavo.github.io/rome-mobility-intelligence/data/gold/observed.json.sha256"
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is never followed: the probe must read the Pages file it names, or nothing."""

    def redirect_request(self, *args, **kwargs):
        return None


def probe_pages(url):
    """Bounded GET of the public checksum file. Any problem => None (treated as out of sync).

    Only the exact Pages checksum URL of this repository is probed and redirects are refused
    (3xx => error => "not in sync" => deploy), so the probe cannot be steered to another host.
    """
    if url != PAGES_CHECKSUM_URL:
        return None

    def probe():
        request = urllib.request.Request(url, headers={"User-Agent": "rmi-gold-snapshot"})
        opener = urllib.request.build_opener(_NoRedirect())
        with opener.open(request, timeout=10) as response:  # https Pages URL only, no redirect
            return response.read(512).decode("utf-8", "ignore")

    return probe


def validate_run_id(env):
    """GOLD_SOURCE_RUN_ID is mandatory: a positive Databricks job run id (checked offline)."""
    run_id = env.get("GOLD_SOURCE_RUN_ID")
    if not isinstance(run_id, str) or not run_id:
        raise SnapshotError("SOURCE_RUN_MISSING")
    if not DIGITS.fullmatch(run_id) or int(run_id) == 0:
        raise SnapshotError("SOURCE_RUN_INVALID")
    return run_id


def publish(
    env,
    *,
    repo=".",
    remote="origin",
    branch=BRANCH,
    max_publications=DEFAULT_MAX_PUBLICATIONS,
    now=None,
    pages_probe=None,
):
    reference = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    run_id = validate_run_id(env)
    payload = decode_payload(env.get("GOLD_PAYLOAD", ""), env.get("GOLD_PAYLOAD_SHA256", ""))
    if payload["producer"]["job_run_id"] != run_id:
        raise SnapshotError("SOURCE_RUN_MISMATCH")
    snapshot = build_snapshot(payload, env["GOLD_PAYLOAD_SHA256"], now=reference)
    if future_timestamps(snapshot, reference):
        # the publisher's UTC clock is the reference: a release from the future is refused
        raise SnapshotError("FUTURE_TIMESTAMP", "refresh or watermark after the publisher clock")
    data, digest = serialize(snapshot)
    capacity = capacity_report(
        env.get("GOLD_PAYLOAD", ""), env.get("GOLD_PAYLOAD_SHA256", ""), run_id
    )

    existing = read_branch(repo, remote, branch)
    parent = existing["commit"] if existing else None
    meta = existing["meta"] if existing else {}
    current = _valid(existing["data"], existing["checksum"]) if existing else None
    if not existing:
        state = "absent"
    elif current is not None:
        state = "valid"
    elif existing["data"] is None or existing["checksum"] is None:
        state = "incomplete"
    else:
        state = "invalid"
    warning = None if state in {"absent", "valid"} else f"CURRENT_{state.upper()}"
    base = {
        "refresh_id": snapshot.refresh_id,
        "sha256": digest,
        "bytes": len(data),
        "branch_state": state,
        **capacity,
    }

    floor = _floor(meta) if existing else None
    if existing and current is None and floor is None:
        # branch exists, current snapshot unreadable and no usable floor: ordering cannot be
        # guaranteed, so refuse and leave the branch untouched (first publication unaffected)
        raise SnapshotError(
            "ORDERING_FLOOR_UNAVAILABLE",
            "current snapshot unreadable and PUBLICATION.json has no valid ordering floor",
        )
    if existing and not existing["meta_valid"]:
        # the rollback protections live in PUBLICATION.json: without it they are unknown
        raise SnapshotError("PUBLICATION_META_INVALID", "PUBLICATION.json missing or unreadable")
    if existing:
        pub = publication_state(meta)
        if current is not None:
            check_root_matches(meta, pub, current, existing["data"])
    else:
        pub = SimpleNamespace(sequence=0, content_digest=None, rollback_floor=None, removed=[])
    sequence, rollback_floor, removed = pub.sequence, pub.rollback_floor, pub.removed

    if any(r.refresh_id == snapshot.refresh_id for r in removed):
        raise SnapshotError(
            "ROLLED_BACK_RELEASE_REJECTED", "this release was removed by a rollback"
        )

    same_release_recovery = False
    if current is not None:
        order = compare_order(snapshot, current)
        if order == "SAME":
            if _comparable(snapshot) != _comparable(current):
                raise SnapshotError(
                    "REFRESH_ID_CONFLICT", "same refresh_id with different data or provenance"
                )
            # Idempotent: report the digest of the snapshot actually on the branch, and let a
            # duplicate recover a missed Pages deployment by probing what Pages serves.
            branch_digest = hashlib.sha256(existing["data"]).hexdigest()
            return {
                **base,
                "status": "unchanged",
                "sha256": branch_digest,
                "bytes": len(existing["data"]),
                "deploy_needed": not _pages_in_sync(pages_probe, branch_digest),
            }
        if order != "NEWER":
            return {**base, "status": "rejected_out_of_order", "deploy_needed": False}
    elif floor is not None:
        # unreadable current snapshot: never move backwards past the recorded ordering floor
        if snapshot.refresh_id == floor.refresh_id:
            # repair of the release registered at the branch root: ordering identity AND
            # deterministic content identity must match what was published
            if any(new != old for new, old in ordering_pairs(snapshot, floor)):
                raise SnapshotError(
                    "REFRESH_ID_CONFLICT", "same refresh_id with a different ordering identity"
                )
            if pub.content_digest is None:
                raise SnapshotError(
                    "RECOVERY_IDENTITY_UNAVAILABLE",
                    "legacy metadata has no content identity; publish a newer release",
                )
            if pub.content_digest != content_digest(snapshot):
                raise SnapshotError(
                    "REFRESH_ID_CONFLICT", "same refresh_id with different analytical content"
                )
            same_release_recovery = True
        elif not is_strictly_ahead(snapshot, floor):
            return {
                **base,
                "status": "rejected_out_of_order",
                "deploy_needed": False,
                "warning": warning,
            }

    # A verified repair of the release already registered at the root (possibly one restored
    # by a rollback, hence below the floor) is not a new release: it neither needs to pass nor
    # changes the floor. Every other release must be strictly ahead of every removed one.
    if (
        not same_release_recovery
        and rollback_floor is not None
        and not is_strictly_ahead(snapshot, rollback_floor)
    ):
        # previous or intermediate release, not ahead of a release already rolled back
        return {
            **base,
            "status": "rejected_out_of_order",
            "reason": "ROLLBACK_FLOOR",
            "deploy_needed": False,
            "warning": warning,
        }

    compact = bool(parent) and sequence + 1 > max_publications
    new_sequence = 1 if compact or not parent else sequence + 1
    # keep a recoverable previous snapshot, also across compaction
    if current is not None:
        previous = {SNAPSHOT_FILE: existing["data"], CHECKSUM_FILE: existing["checksum"]}
    elif existing and _valid(existing["previous_data"], existing["previous_checksum"]):
        previous = {
            SNAPSHOT_FILE: existing["previous_data"],
            CHECKSUM_FILE: existing["previous_checksum"],
        }
    else:
        previous = None
    commit = commit_branch(
        repo,
        remote,
        branch,
        parent=parent,
        compact=compact,
        message=f"gold snapshot {snapshot.refresh_id} (publication {new_sequence})",
        root={
            PUBLICATION_FILE: publication_meta(
                snapshot, digest, new_sequence, **protection_fields(rollback_floor, removed)
            ),
            SNAPSHOT_FILE: data,
            CHECKSUM_FILE: checksum_line(digest).encode(),
        },
        previous=previous,
    )
    return {
        **base,
        "status": "published",
        "deploy_needed": True,
        "commit": commit,
        "sequence": new_sequence,
        "compacted": compact,
        "has_previous": previous is not None,
        "warning": warning,
    }


def main():
    try:
        max_publications = int(
            os.environ.get("RMI_GOLD_SNAPSHOT_MAX_PUBLICATIONS", DEFAULT_MAX_PUBLICATIONS)
        )
        result = publish(
            os.environ,
            max_publications=max_publications,
            now=datetime.now(timezone.utc),
            pages_probe=probe_pages(os.environ.get("GOLD_PAGES_CHECKSUM_URL", "")),
        )
        code = 0
    except SnapshotError as error:
        result, code = {"status": "failed", "error_code": error.code, "message": error.message}, 2
    except Exception:  # internal detail stays in the Actions log, never the summary
        result, code = {"status": "failed", "error_code": "INTERNAL_ERROR"}, 2
    print(json.dumps(result, sort_keys=True))
    level = result.get("capacity_level")
    if level in {"WARNING", "CRITICAL"}:  # GitHub annotation; fixed text, no payload
        print(f"::warning title=Gold snapshot capacity::{level} {result['capacity_chars']} chars")
    output = os.environ.get("GITHUB_OUTPUT")
    if output:  # status is a closed vocabulary produced by this script, never user input
        with open(output, "a", encoding="utf-8") as handle:
            handle.write("status=" + result["status"] + "\n")
            deploy = "true" if result.get("deploy_needed") else "false"
            handle.write("deploy=" + deploy + "\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(
                "### Gold snapshot publication\n```json\n"
                + json.dumps(result, indent=1)
                + "\n```\n"
            )
    return code


if __name__ == "__main__":
    sys.exit(main())
