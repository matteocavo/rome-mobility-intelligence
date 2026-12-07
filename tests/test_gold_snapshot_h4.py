"""M1-5 (H4, #85): credential isolation, fixed dispatch destination, workflow hardening.

Static and offline only: no secret is created or read, no network call, no dispatch.
"""

import importlib.util
import json
import re
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from scripts import publish_gold_snapshot as publisher
from tests.test_gold_snapshot import FIXED_NOW, make_payload
from tests.test_gold_snapshot_notebook import TEXT, FakeSpark, load, make_dbutils, nb
from tests.test_gold_snapshot_publish_mode import TOKEN, URL, Opener, tokens
from tests.workflow_utils import run_scripts

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
REPO = "matteocavo/rome-mobility-intelligence"
GUARD = f"github.repository == '{REPO}'"


class Secrets:
    """Records every lookup; returns `value` (or raises it when it is an exception)."""

    def __init__(self, value=TOKEN):
        self.value, self.calls = value, []

    def get(self, scope, key):
        self.calls.append((scope, key))
        if isinstance(self.value, BaseException):
            raise self.value
        return self.value


def entrypoint(values, secrets, spark=None, opener=None, monkeypatch=None):
    dbutils = make_dbutils(values, [])
    dbutils.secrets = secrets
    if opener is not None:
        monkeypatch.setattr(nb.urllib.request, "build_opener", lambda *a: opener)
    return load(dbutils=dbutils, spark=spark or FakeSpark(make_payload()))


# ---- R-02: dedicated credential --------------------------------------------------------


def test_gold_snapshot_has_its_own_secret_distinct_from_persist():
    spec = importlib.util.spec_from_file_location(
        "n14_h4", ROOT / "databricks/14_trigger_persist_workflow.py"
    )
    n14 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(n14)
    assert (nb.SECRET_SCOPE, nb.SECRET_KEY) == ("rmi_github", "gold_snapshot_dispatch_token")
    assert n14.SECRET_KEY == "persist_dispatch_token"  # task 14 unchanged
    assert nb.SECRET_KEY != n14.SECRET_KEY and n14.SECRET_KEY in nb.FORBIDDEN_SECRET_KEYS
    # the Persist key appears in notebook 15 only inside the deny-list, never in a lookup
    lines = [line for line in TEXT.splitlines() if "persist_dispatch_token" in line]
    assert lines == ['FORBIDDEN_SECRET_KEYS = frozenset({"persist_dispatch_token"})']
    lookups = re.findall(r"secrets\.get\(([^)]*)\)", TEXT)
    assert lookups == ["scope, key"]  # one lookup, inside read_dispatch_token only
    assert "lambda: read_dispatch_token(_dbutils.secrets)" in TEXT


def test_reader_uses_only_the_dedicated_key_and_never_falls_back():
    secrets = Secrets()
    assert nb.read_dispatch_token(secrets) == TOKEN
    assert secrets.calls == [("rmi_github", "gold_snapshot_dispatch_token")]
    for scope, key in [
        ("rmi_github", "persist_dispatch_token"),
        ("other", nb.SECRET_KEY),
        ("rmi_github", "anything_else"),
    ]:
        refused = Secrets()
        with pytest.raises(nb.DispatchError, match="credential_not_allowed"):
            nb.read_dispatch_token(refused, scope, key)
        assert refused.calls == []  # refused before any lookup


@pytest.mark.parametrize(
    "value, code",
    [
        (
            RuntimeError(f"Secret does not exist with scope: rmi_github and key: x {TOKEN}"),
            "credential_unavailable",
        ),
        (None, "credential_unavailable"),
        ("", "credential_unavailable"),
        ("   ", "credential_unavailable"),
        ("short", "credential_invalid"),
        (TOKEN + "\r\nX-Injected: 1", "credential_invalid"),
        ("ghp_with space_inside_the_token", "credential_invalid"),
    ],
)
def test_missing_or_malformed_secret_fails_closed_without_leaking(value, code):
    secrets = Secrets(value)
    with pytest.raises(nb.DispatchError) as caught:
        nb.read_dispatch_token(secrets)
    assert str(caught.value) == code and caught.value.__cause__ is None
    assert len(secrets.calls) == 1  # exactly one lookup, no second key tried
    assert TOKEN not in repr(caught.value) and "rmi_github" not in str(caught.value)


def test_no_secret_read_before_both_enablement_checks(monkeypatch):
    # dry_run, producer gate closed, producer gate open but Gold gate not passed: no lookup
    secrets = Secrets(AssertionError("secret read too early"))
    entrypoint({"mode": "dry_run", "source_run_id": "9"}, secrets)
    entrypoint({"mode": "publish", "source_run_id": "9"}, secrets)  # widget default: false
    entrypoint({"mode": "publish", "source_run_id": "9", "publication_enabled": "1"}, secrets)
    entrypoint({"mode": "publish", "source_run_id": "9", "publication_enabled": "yes"}, secrets)
    closed = make_payload()
    closed["manifest"]["dashboard_ready"] = "NO"
    with pytest.raises(Exception, match="GATE_NOT_PASSED"):
        entrypoint(
            {"mode": "publish", "source_run_id": "9", "publication_enabled": "true"},
            secrets,
            spark=FakeSpark(closed),
        )
    assert secrets.calls == []


@pytest.mark.parametrize(
    "value",
    [
        "TRUE",
        "True",
        " true",
        "true ",
        " true ",
        "\ttrue",
        "true\n",
        "",
        " ",
        "1",
        "yes",
        "false",
        "on",
    ],
)
def test_producer_gate_opens_only_on_the_exact_string_true(value, monkeypatch, capsys):
    exits, secrets, opener = [], Secrets(), Opener()
    dbutils = make_dbutils(
        {"mode": "publish", "source_run_id": "9", "publication_enabled": value}, exits
    )
    dbutils.secrets = secrets
    monkeypatch.setattr(nb.urllib.request, "build_opener", lambda *a: opener)
    load(dbutils=dbutils, spark=FakeSpark(make_payload()))
    report = json.loads(exits[0])
    assert report["status"] == "PUBLICATION_DISABLED" and report["github_calls"] == 0
    assert secrets.calls == [] and opener.requests == []  # zero lookups, zero dispatches
    assert '_enabled = _dbutils.widgets.get("publication_enabled") == "true"' in TEXT


def test_open_gate_reads_the_dedicated_secret_once_and_dispatches_once(monkeypatch, capsys):
    secrets, opener = Secrets(), Opener()
    entrypoint(
        {"mode": "publish", "source_run_id": "9", "publication_enabled": "true"},
        secrets,
        opener=opener,
        monkeypatch=monkeypatch,
    )
    assert secrets.calls == [("rmi_github", "gold_snapshot_dispatch_token")]
    assert len(opener.requests) == 1 and opener.requests[0].full_url == URL
    assert TOKEN not in capsys.readouterr().out


def test_missing_secret_fails_the_leaf_task_visibly_without_dispatch(monkeypatch, capsys):
    opener = Opener()
    with pytest.raises(Exception, match="credential_unavailable"):
        entrypoint(
            {"mode": "publish", "source_run_id": "9", "publication_enabled": "true"},
            Secrets(RuntimeError(f"no secret {TOKEN}")),
            opener=opener,
            monkeypatch=monkeypatch,
        )
    out = capsys.readouterr().out
    assert opener.requests == [] and TOKEN not in out
    assert json.loads(out)["error_code"] == "credential_unavailable"


# ---- R-02: fixed destination, no redirects ---------------------------------------------


def test_dispatch_destination_is_fixed_to_the_authorized_repository():
    assert nb.REPO == REPO and nb.DISPATCH_URL == URL and nb.API_HOST == "api.github.com"
    request = nb.build_dispatch_request(
        TOKEN, {"payload": "A", "payload_sha256": "b", "source_run_id": "1"}
    )
    assert request.full_url == URL and request.get_method() == "POST"
    assert request.get_header("Authorization") == f"Bearer {TOKEN}"
    with pytest.raises(nb.DispatchError, match="credential_invalid"):
        nb.build_dispatch_request(
            TOKEN + "\nX: y", {"payload": "A", "payload_sha256": "b", "source_run_id": "1"}
        )


def test_dispatch_refuses_a_tampered_destination_before_any_request(monkeypatch):
    opener = Opener()
    original = nb.build_dispatch_request

    def elsewhere(token, inputs):
        request = original(token, inputs)
        request.full_url = (
            "https://api.github.com/repos/someone/else/actions/workflows/x/dispatches"
        )
        return request

    monkeypatch.setattr(nb, "build_dispatch_request", elsewhere)
    with pytest.raises(nb.DispatchError, match="destination_not_allowed"):
        nb.dispatch(TOKEN, {"payload": "A", "payload_sha256": "b", "source_run_id": "1"}, opener)
    assert opener.requests == []


def test_dispatch_and_pages_probe_never_follow_redirects(monkeypatch):
    for handler in (nb._NoRedirect(), publisher._NoRedirect()):
        assert (
            handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example") is None
        )
    built = []

    def capture(*handlers):
        built.append(handlers)
        return Opener()

    monkeypatch.setattr(nb.urllib.request, "build_opener", capture)
    nb.dispatch(TOKEN, {"payload": "A", "payload_sha256": "b", "source_run_id": "1"})
    assert [type(h) for h in built[0]] == [nb._NoRedirect]
    # a 3xx surfaces as an HTTP error: the dispatch fails visibly, never re-sent elsewhere
    redirected = Opener(error=urllib.error.HTTPError(URL, 302, "Found", {}, None))
    report = nb.publish(FakeSpark(make_payload()), "5", tokens()[0], redirected, FIXED_NOW, True)
    assert report["error_code"] == "github_http_302" and len(redirected.requests) == 1


def test_pages_probe_accepts_only_the_pages_checksum_url_without_redirects(monkeypatch):
    good = "https://matteocavo.github.io/rome-mobility-intelligence/data/gold/observed.json.sha256"
    assert publisher.PAGES_CHECKSUM_URL == good
    for bad in (
        "",
        None,
        "http://matteocavo.github.io/rome-mobility-intelligence/data/gold/observed.json.sha256",
        "https://evil.example/data/gold/observed.json.sha256",
        "https://matteocavo.github.io.evil.example/x/data/gold/observed.json.sha256",
        # another GitHub Pages account (same repository name)
        "https://someone-else.github.io/rome-mobility-intelligence/data/gold/observed.json.sha256",
        "https://matteocavo2.github.io/rome-mobility-intelligence/data/gold/observed.json.sha256",
        # another repository of the same account
        "https://matteocavo.github.io/rome-public-transport-reliability/data/gold/observed.json.sha256",
        "https://matteocavo.github.io/rome-mobility-intelligence-fork/data/gold/observed.json.sha256",
        "https://matteocavo.github.io/data/gold/observed.json.sha256",  # user site, no repository
        "https://MATTEOCAVO.github.io/rome-mobility-intelligence/data/gold/observed.json.sha256",
        "https://matteocavo.github.io/rome-mobility-intelligence/data/gold/observed.json",
        good + "?x=1",
        good + "\n",
        " " + good,
    ):
        assert publisher.probe_pages(bad) is None, bad
    built = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, size):
            return b"0" * 64 + b"  observed.json\n"

    def capture(*handlers):
        built.append(handlers)
        return types.SimpleNamespace(open=lambda request, timeout: Response())

    monkeypatch.setattr(publisher.urllib.request, "build_opener", capture)
    monkeypatch.setattr(
        publisher.urllib.request,
        "urlopen",
        lambda *a, **k: pytest.fail("urlopen follows redirects"),
    )
    assert publisher.probe_pages(good)().startswith("0" * 64)
    assert [type(h) for h in built[0]] == [publisher._NoRedirect]


# ---- R-04: workflows ----------------------------------------------------------------------


def test_gold_snapshot_workflow_guards_repository_and_keeps_minimal_permissions():
    text = (WORKFLOWS / "gold-snapshot.yml").read_text(encoding="utf-8")
    condition = re.search(r"(?m)^    if: (.+)$", text).group(1)
    assert condition == (
        f"github.ref == 'refs/heads/main' && {GUARD} && vars.RMI_GOLD_SNAPSHOT_ENABLED == 'true'"
    )
    perms = re.search(r"(?m)^    permissions:\n((?:      .+\n)+)", text).group(1)
    assert [line.split("#")[0].strip() for line in perms.splitlines()] == [
        "contents: write",
        "actions: write",
    ]
    scripts = run_scripts(text)
    assert (
        "gh workflow run pages.yml --ref main --repo matteocavo/rome-mobility-intelligence"
        in scripts
    )
    assert not any("requirements-runtime.txt" in s for s in scripts)
    assert (
        "python -m pip install --no-cache-dir --no-deps --only-binary=:all: "
        "-r requirements-gold-snapshot.txt"
    ) in scripts
    assert "python -m pip check" in scripts
    assert not any("${{" in s for s in scripts) and "secrets." not in text


def test_pages_workflow_guards_repository_on_both_jobs():
    text = (WORKFLOWS / "pages.yml").read_text(encoding="utf-8")
    assert text.count(f"    if: github.ref == 'refs/heads/main' && {GUARD}\n") == 2
    assert "requirements-runtime.txt" not in text


def test_minimal_requirements_are_pinned_subset_of_runtime_without_heavy_packages():
    def pins(name):
        lines = (ROOT / name).read_text(encoding="utf-8").splitlines()
        return dict(line.split("==") for line in lines if line and not line.startswith("#"))

    minimal, runtime = pins("requirements-gold-snapshot.txt"), pins("requirements-runtime.txt")
    assert all(
        re.fullmatch(r"[a-z0-9.-]+", k) and re.fullmatch(r"[0-9a-z.]+", v)
        for k, v in minimal.items()
    )
    for package, version in minimal.items():
        assert runtime.get(package) == version, package  # same reviewed pins
    heavy = {
        "scikit-learn",
        "scipy",
        "pyarrow",
        "databricks-sql-connector[pyarrow]",
        "fastapi",
        "requests",
        "uvicorn",
        "sqlalchemy",
        "psycopg",
        "psycopg-binary",
    }
    assert not heavy & set(minimal)
    assert len(minimal) == 14
