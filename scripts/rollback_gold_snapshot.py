"""Manual, authorised rollback of the Gold data branch to its recorded previous snapshot.

Run locally by the owner with git credentials, AFTER suspending new publications (see
docs/GOLD_SNAPSHOT_ACTIVATION.md). The previous snapshot is re-verified (checksum + closed
schema + no timestamps after the local UTC clock) and promoted to the branch root by a
fast-forward commit; a bad snapshot is never promoted. Afterwards run the Pages workflow so
the site serves the restored snapshot.

The removed release is recorded persistently in PUBLICATION.json (`rolled_back_releases`) and
raises the `rollback_floor`, so a later dispatch of the same (or an older/intermediate)
release is refused by the publisher, across further publications, rollbacks and compaction.
"""

import hashlib
import json
import subprocess
import sys
from datetime import datetime, timezone

from app.contracts.gold_snapshot import CHECKSUM_FILE, SNAPSHOT_FILE, SnapshotError
from app.services.gold_snapshot import future_timestamps
from scripts.publish_gold_snapshot import (
    BRANCH,
    PUBLICATION_FILE,
    _floor,
    _valid,
    check_root_matches,
    commit_branch,
    merge_floor,
    protection_fields,
    publication_meta,
    publication_state,
    read_branch,
)


def rollback(*, repo=".", remote="origin", branch=BRANCH, now=None):
    reference = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    existing = read_branch(repo, remote, branch)
    if not existing:
        raise SnapshotError("BRANCH_ABSENT", "nothing to roll back")
    if not existing["meta_valid"]:
        raise SnapshotError("PUBLICATION_META_INVALID", "PUBLICATION.json missing or unreadable")
    state = publication_state(existing["meta"])
    sequence, floor, removed = state.sequence + 1, state.rollback_floor, state.removed
    previous = _valid(existing["previous_data"], existing["previous_checksum"])
    if previous is None:
        raise SnapshotError("NO_VALID_PREVIOUS", "no verifiable previous snapshot on the branch")
    if future_timestamps(previous, reference):
        raise SnapshotError("FUTURE_TIMESTAMP", "previous snapshot is after the local clock")
    if any(r.refresh_id == previous.refresh_id for r in removed):
        raise SnapshotError("ROLLED_BACK_RELEASE_REJECTED", "previous was already rolled back")
    current = _valid(existing["data"], existing["checksum"])
    if current is not None:
        check_root_matches(existing["meta"], state, current, existing["data"])
    # identity of the release being removed: the verified snapshot or, when it is corrupt,
    # the ordering floor recorded with it. Without either the protection cannot be recorded.
    replaced = current if current is not None else _floor(existing["meta"])
    if replaced is None:
        raise SnapshotError(
            "ROLLBACK_STATE_UNAVAILABLE", "cannot identify the release being rolled back"
        )
    if replaced.refresh_id == previous.refresh_id:
        raise SnapshotError("NOTHING_TO_ROLL_BACK", "previous equals current")
    removed = [r for r in removed if r.refresh_id != replaced.refresh_id] + [replaced]
    floor = merge_floor(floor, replaced)
    digest = hashlib.sha256(existing["previous_data"]).hexdigest()
    commit = commit_branch(
        repo,
        remote,
        branch,
        parent=existing["commit"],
        compact=False,
        message=f"rollback gold snapshot to {previous.refresh_id} (publication {sequence})",
        root={
            PUBLICATION_FILE: publication_meta(
                previous,
                digest,
                sequence,
                restored=True,
                replaced_refresh_id=replaced.refresh_id,
                replaced_refreshed_at=replaced.refreshed_at.isoformat(),
                replaced_source_watermark=replaced.source_watermark.isoformat(),
                replaced_source_version=getattr(replaced, "source_version", None),
                **protection_fields(floor, removed),
            ),
            SNAPSHOT_FILE: existing["previous_data"],
            CHECKSUM_FILE: existing["previous_checksum"],
        },
        previous=None,  # the replaced snapshot is deliberately not kept as a rollback target
    )
    return {
        "status": "rolled_back",
        "refresh_id": previous.refresh_id,
        "replaced_refresh_id": replaced.refresh_id,
        "sha256": digest,
        "commit": commit,
        "sequence": sequence,
        "next_step": "run the Pages workflow (gh workflow run pages.yml --ref main)",
    }


def main():
    try:
        result, code = rollback(), 0
    except SnapshotError as error:
        result, code = {"status": "failed", "error_code": error.code}, 2
    except subprocess.CalledProcessError:  # local git plumbing failed; branch not moved
        result, code = {"status": "failed", "error_code": "GIT_ERROR"}, 2
    except Exception:  # internal detail stays local, never a partial or misleading success
        result, code = {"status": "failed", "error_code": "INTERNAL_ERROR"}, 2
    print(json.dumps(result, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
