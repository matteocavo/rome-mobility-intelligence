"""Pages deployment cannot publish a feature branch or leak backend build inputs."""

import re
from pathlib import Path

from tests.workflow_utils import run_scripts, unquote

WORKFLOW = Path(".github/workflows/pages.yml").read_text()


def test_pages_only_main_and_explicit_dispatch_with_job_level_ref_guards():
    assert re.search(
        r"(?m)^on:\n  push:\n    branches: \[main\]\n  workflow_dispatch:\s*$", WORKFLOW
    )
    assert re.search(r"(?m)^permissions: \{\}\s*$", WORKFLOW)
    assert WORKFLOW.count("if: github.ref == 'refs/heads/main'") == 2
    assert re.search(r"(?m)^    needs: build\s*$", WORKFLOW)
    assert re.search(r"(?m)^      name: github-pages\s*$", WORKFLOW)


def test_pages_build_and_deploy_permissions_are_separate_and_minimal():
    assert re.search(r"(?ms)^    permissions:\n      contents: read\n      pages: read\n", WORKFLOW)
    assert re.search(
        r"(?ms)^    permissions:\n      pages: write\n      id-token: write\n", WORKFLOW
    )
    assert re.search(
        r"(?m)^      VITE_PUBLIC_API_URL: "
        r"https://rome-mobility-intelligence-matteocavo\.onrender\.com\s*$",
        WORKFLOW,
    )
    runs = [unquote(run) for run in re.findall(r"(?m)^      - run: (.+)$", WORKFLOW)]
    gold_install = (
        "python -m pip install --no-cache-dir --no-deps --only-binary=:all: "
        "-r requirements-gold-snapshot.txt && python -m pip check"
    )
    assert runs == [
        gold_install,
        "npm ci",
        "npm run lint",
        "npm run typecheck",
        "npm test",
        "npm run build",
    ]
    # the Gold install and staging steps exist only behind the licence-gate variable
    assert WORKFLOW.count("vars.RMI_GOLD_SNAPSHOT_ENABLED == 'true'") == 3
    assert re.search(
        r"(?ms)^      - uses: actions/upload-pages-artifact@[a-f0-9]{40}[^\n]*\n"
        r"        with:\n          path: frontend/dist$",
        WORKFLOW,
    )
    for action in re.findall(r"(?m)^      - uses: ([^\s]+)", WORKFLOW):
        assert re.fullmatch(r"actions/[a-z-]+@[a-f0-9]{40}", action)
    assert "secrets." not in WORKFLOW and "pull_request_target" not in WORKFLOW


def test_no_expression_is_interpolated_into_any_run_script_including_multiline_blocks():
    workflows = Path(".github/workflows")
    for name in ("pages.yml", "gold-snapshot.yml"):
        scripts = run_scripts((workflows / name).read_text())
        assert scripts, name
        assert not any("${{" in script for script in scripts), name
    staged = [s for s in run_scripts(WORKFLOW) if "stage_gold_snapshot" in s]
    assert len(staged) == 1 and '"$GOLD_REPOSITORY_URL"' in staged[0]  # multi-line body is seen


def test_run_script_parser_sees_multiline_injection():
    sample = (
        "jobs:\n  x:\n    steps:\n      - name: a\n        run: |\n          echo ok\n"
        "          echo ${{ inputs.payload }}\n      - run: echo done\n"
        "      - name: b\n        run: >-\n          folded ${{ github.event.x }}\n"
        "        env:\n          A: ${{ inputs.a }}\n"
    )
    scripts = run_scripts(sample)
    assert len(scripts) == 3
    assert "${{ inputs.payload }}" in scripts[0] and scripts[1] == "echo done"
    assert "${{ github.event.x }}" in scripts[2] and "inputs.a" not in scripts[2]
