"""Manual, authorised rollback of the Gold data branch to its recorded previous snapshot.

Run locally by the owner with git credentials, AFTER suspending new publications (see
docs/GOLD_SNAPSHOT_ACTIVATION.md). The previous snapshot is re-verified (checksum + closed
schema) and promoted to the branch root by a fast-forward commit; a bad snapshot is never
promoted. Afterwards run the Pages workflow so the site serves the restored snapshot.
"""

import hashlib
import json
import sys

from app.contracts.gold_snapshot import CHECKSUM_FILE, SNAPSHOT_FILE, SnapshotError
from scripts.publish_gold_snapshot import (
    BRANCH,
    PUBLICATION_FILE,
    _valid,
    commit_branch,
    publication_meta,
    read_branch,
)


def rollback(*, repo=".", remote="origin", branch=BRANCH):
    existing = read_branch(repo, remote, branch)
    if not existing:
        raise SnapshotError("BRANCH_ABSENT", "nothing to roll back")
    previous = _valid(existing["previous_data"], existing["previous_checksum"])
    if previous is None:
        raise SnapshotError("NO_VALID_PREVIOUS", "no verifiable previous snapshot on the branch")
    current = _valid(existing["data"], existing["checksum"])
    if current is not None and current.refresh_id == previous.refresh_id:
        raise SnapshotError("NOTHING_TO_ROLL_BACK", "previous equals current")
    digest = hashlib.sha256(existing["previous_data"]).hexdigest()
    sequence = int(existing["meta"].get("sequence", 0) or 0) + 1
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
                replaced_refresh_id=current.refresh_id if current else None,
            ),
            SNAPSHOT_FILE: existing["previous_data"],
            CHECKSUM_FILE: existing["previous_checksum"],
        },
        previous=None,  # the replaced snapshot is deliberately not kept as a rollback target
    )
    return {
        "status": "rolled_back",
        "refresh_id": previous.refresh_id,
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
    print(json.dumps(result, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
