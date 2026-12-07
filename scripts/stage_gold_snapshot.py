"""Stage the last valid Gold snapshot into the Pages build, after re-validating it.

Only a POSITIVELY ABSENT branch ships nothing (the build keeps the live source). Any remote,
network, access or GitHub error, an incomplete branch (a required file missing) and an invalid
snapshot all fail the build, so the previously deployed site (and its snapshot) stays online.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from app.contracts.gold_snapshot import (
    CHECKSUM_FILE,
    SNAPSHOT_FILE,
    SnapshotError,
    parse_checksum,
    verify_snapshot_bytes,
)


def atomic_write(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def classify_remote_error(stderr: str) -> str:
    text = (stderr or "").lower()
    if any(k in text for k in ("could not resolve", "timed out", "connection", "network", "tls")):
        return "NETWORK_ERROR"
    if any(k in text for k in ("authentication", "403", "permission", "not found", "denied")):
        return "ACCESS_ERROR"
    if any(k in text for k in ("500", "502", "503", "504", "internal", "unavailable")):
        return "GITHUB_ERROR"
    return "REMOTE_ERROR"


def _git(args, repo, **kwargs):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, check=False, env=env, **kwargs
    )


def stage(ref: str, out: Path, *, repo=".", prefix=""):
    """Stage from a local ref. Absent ref -> missing; ref without BOTH files -> invalid."""
    if _git(["rev-parse", "--verify", "-q", ref], repo).returncode:
        return {"status": "missing"}

    def blob(name):
        res = _git(["cat-file", "-p", f"{ref}:{prefix}{name}"], repo)
        return res.stdout if res.returncode == 0 else None

    data, checksum = blob(SNAPSHOT_FILE), blob(CHECKSUM_FILE)
    if data is None or checksum is None:
        raise SnapshotError("BRANCH_INCOMPLETE", "a required snapshot file is missing")
    text = parse_checksum(checksum)
    if text is None:
        raise SnapshotError("CHECKSUM_INVALID")
    snapshot = verify_snapshot_bytes(data, text)
    atomic_write(out / SNAPSHOT_FILE, data)
    atomic_write(out / CHECKSUM_FILE, checksum)
    return {
        "status": "staged",
        "refresh_id": snapshot.refresh_id,
        "source_watermark": snapshot.source_watermark.isoformat(),
    }


def fetch_and_stage(remote: str, branch: str, out: Path, *, repo=".", prefix=""):
    full = f"refs/heads/{branch}"
    listing = _git(["ls-remote", "--heads", remote, full], repo)
    if listing.returncode:
        raise SnapshotError(classify_remote_error(listing.stderr.decode("utf-8", "ignore")))
    # ls-remote matches patterns by suffix (refs/heads/backup/gold-snapshot would match):
    # only the exact qualified ref counts as present
    names = {
        line.partition("\t")[2].strip()
        for line in listing.stdout.decode("utf-8", "replace").splitlines()
    }
    if full not in names:
        return {"status": "missing"}
    ref = f"refs/remotes/gold-stage/{branch}"
    fetched = _git(["fetch", "--no-tags", "--depth=1", remote, f"+{full}:{ref}"], repo)
    if fetched.returncode:
        raise SnapshotError(classify_remote_error(fetched.stderr.decode("utf-8", "ignore")))
    return stage(ref, out, repo=repo, prefix=prefix)


def main(argv):
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--remote")
    parser.add_argument("--branch", default="gold-snapshot")
    parser.add_argument("--ref")
    parser.add_argument("--prefix", default="")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv[1:])
    try:
        if args.ref:
            result, code = stage(args.ref, Path(args.out), prefix=args.prefix), 0
        else:
            result, code = fetch_and_stage(args.remote, args.branch, Path(args.out)), 0
    except SnapshotError as error:
        result, code = {"status": "failed", "error_code": error.code}, 2
    print(json.dumps(result, sort_keys=True))
    output = os.environ.get("GITHUB_OUTPUT")
    if output:  # closed vocabulary: staged | missing | failed
        with open(output, "a", encoding="utf-8") as handle:
            handle.write("status=" + result["status"] + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
