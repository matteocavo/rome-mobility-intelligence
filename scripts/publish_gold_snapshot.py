"""Publish a validated Gold snapshot to the data branch with one atomic ref update.

Inputs come ONLY from environment variables (never interpolated into shell text):
GOLD_PAYLOAD, GOLD_PAYLOAD_SHA256, GOLD_SOURCE_RUN_ID. The previous snapshot stays
available on any failure: the branch ref moves only after full validation, by
fast-forward (or by a force-with-lease orphan reset for bounded retention).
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
    DIGITS,
    SNAPSHOT_FILE,
    SnapshotError,
    checksum_line,
    verify_snapshot_bytes,
)
from app.services.gold_snapshot import (
    build_snapshot,
    capacity_report,
    compare_order,
    decode_payload,
    serialize,
)

BRANCH = "gold-snapshot"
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


def read_branch(repo, remote, branch):
    """Distinguish an ABSENT branch (None) from an unreachable remote (error) and read its blobs."""
    listing = git(["ls-remote", "--heads", remote, branch], cwd=repo, check=False)
    if listing.returncode:
        raise SnapshotError("REMOTE_UNAVAILABLE", "cannot list the data branch; nothing changed")
    if not listing.stdout.strip():
        return None  # positively absent
    ref = f"refs/remotes/{remote}/{branch}"
    git(["fetch", "--no-tags", "--depth=1", remote, f"+refs/heads/{branch}:{ref}"], cwd=repo)
    commit = git(["rev-parse", ref], cwd=repo).stdout.decode().strip()

    def blob(name):
        out = git(["cat-file", "-p", f"{ref}:{name}"], cwd=repo, check=False)
        return out.stdout if out.returncode == 0 else None

    meta = {}
    raw = blob(PUBLICATION_FILE)
    try:
        meta = json.loads(raw) if raw else {}
        meta = meta if isinstance(meta, dict) else {}
    except ValueError:
        meta = {}
    return {
        "commit": commit,
        "data": blob(SNAPSHOT_FILE),
        "checksum": blob(CHECKSUM_FILE),
        "meta": meta,
        "previous_data": blob(f"{PREVIOUS_DIR}/{SNAPSHOT_FILE}"),
        "previous_checksum": blob(f"{PREVIOUS_DIR}/{CHECKSUM_FILE}"),
    }


def _valid(data, checksum):
    """Return the verified snapshot or None (never raises for a bad/missing pair)."""
    if data is None or checksum is None:
        return None
    try:
        return verify_snapshot_bytes(data, checksum.decode("utf-8", "ignore"))
    except SnapshotError:
        return None


def _floor(meta):
    """Ordering floor recorded in PUBLICATION.json; used when the current snapshot is unreadable."""
    try:
        return SimpleNamespace(
            refresh_id=str(meta["refresh_id"]),
            refreshed_at=datetime.fromisoformat(meta["refreshed_at"]),
            source_watermark=datetime.fromisoformat(meta["source_watermark"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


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
                "sha256": digest,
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
    parts = (text or "").split()
    return bool(parts) and parts[0] == digest


def probe_pages(url):
    """Bounded GET of the public checksum file. Any problem => None (treated as out of sync)."""
    if not url.startswith("https://"):
        return None

    def probe():
        request = urllib.request.Request(url, headers={"User-Agent": "rmi-gold-snapshot"})
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 (https only)
            return response.read(512).decode("utf-8", "ignore")

    return probe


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
    run_id = env.get("GOLD_SOURCE_RUN_ID", "")
    if run_id and not DIGITS.fullmatch(run_id):
        raise SnapshotError("SOURCE_RUN_INVALID")
    payload = decode_payload(env.get("GOLD_PAYLOAD", ""), env.get("GOLD_PAYLOAD_SHA256", ""))
    if run_id and payload["producer"]["job_run_id"] != run_id:
        raise SnapshotError("SOURCE_RUN_MISMATCH")
    snapshot = build_snapshot(payload, env["GOLD_PAYLOAD_SHA256"], now=now)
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
    else:
        floor = _floor(meta)
        if existing and floor is None:
            # branch exists, current snapshot unreadable and no usable floor: ordering cannot be
            # guaranteed, so refuse and leave the branch untouched (first publication unaffected)
            raise SnapshotError(
                "ORDERING_FLOOR_UNAVAILABLE",
                "current snapshot unreadable and PUBLICATION.json has no valid ordering floor",
            )
        # unreadable current snapshot: never move backwards past the recorded ordering floor
        if floor is not None and compare_order(snapshot, floor) == "OLDER":
            return {
                **base,
                "status": "rejected_out_of_order",
                "deploy_needed": False,
                "warning": warning,
            }
        order = "NEWER"
    if order == "OLDER":
        return {**base, "status": "rejected_out_of_order", "deploy_needed": False}

    sequence = int(meta.get("sequence", 0)) if isinstance(meta.get("sequence", 0), int) else 0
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
            PUBLICATION_FILE: publication_meta(snapshot, digest, new_sequence),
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
