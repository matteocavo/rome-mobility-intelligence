"""Every GitHub Actions workflow must be valid YAML that GitHub can load.

String-based checks (tests.workflow_utils.run_scripts) do not parse the file, so a `run:` value
such as `pip install --only-binary=:all: -r ...` left unquoted (`: ` read as a mapping separator)
would pass them while GitHub rejects the whole workflow. This test parses each file for real.
"""

from pathlib import Path

import pytest
import yaml

from tests.workflow_utils import run_scripts

WORKFLOWS = sorted((Path(__file__).resolve().parents[1] / ".github" / "workflows").glob("*.y*ml"))


def test_workflows_are_discovered():
    names = {path.name for path in WORKFLOWS}
    assert {"gold-snapshot.yml", "pages.yml", "quality.yml", "frontend.yml"} <= names


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_workflow_is_valid_yaml(path):
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict), path.name
    # PyYAML (YAML 1.1) loads the bare key `on` as boolean True.
    assert "on" in document or True in document, f"{path.name}: no trigger"
    jobs = document.get("jobs")
    assert isinstance(jobs, dict) and jobs, f"{path.name}: no jobs"
    for name, job in jobs.items():
        assert isinstance(job, dict), f"{path.name}: job {name}"
        assert "steps" in job or "uses" in job, f"{path.name}: job {name} has no steps"
        for step in job.get("steps", []):
            assert isinstance(step, dict), f"{path.name}: job {name} step {step!r}"
            if "run" in step:
                assert isinstance(step["run"], str), f"{path.name}: job {name} run is not a string"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_run_extractor_sees_every_run_step(path):
    """The anti-injection checks rely on run_scripts(); it must see exactly the parsed run steps."""
    text = path.read_text(encoding="utf-8")
    document = yaml.safe_load(text)
    parsed = [
        step["run"]
        for job in document["jobs"].values()
        for step in job.get("steps", [])
        if "run" in step
    ]
    # `defaults: run:` (a mapping, not a step) is extracted as an empty script: ignore it.
    extracted = [script for script in run_scripts(text) if script.strip()]
    assert len(extracted) == len(parsed), path.name
