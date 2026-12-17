"""CI keeps scanning on a schedule, and pull requests pay only for what they need
(.github/workflows/ci.yml and image.yml)."""

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"
CI = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())
IMAGE = yaml.safe_load((WORKFLOWS / "image.yml").read_text())
TRIGGERS = CI[True]  # YAML 1.1 reads the key `on` as True


def test_the_scans_run_weekly_and_on_demand():
    assert TRIGGERS["schedule"] and "workflow_dispatch" in TRIGGERS
    assert {"push", "pull_request"} <= set(TRIGGERS)
    assert IMAGE[True]["schedule"] and "workflow_dispatch" in IMAGE[True]


def test_a_scheduled_run_scans_and_skips_the_code_checks():
    jobs = CI["jobs"]
    weekly = {"security", "version-matrix"}
    assert "if" not in jobs["security"]
    assert "schedule" in jobs["version-matrix"]["if"]
    for name in set(jobs) - weekly:
        assert jobs[name].get("if") == "github.event_name != 'schedule'", name


def test_pull_requests_skip_the_newer_versions():
    """Each client and connector is checked on its oldest version on every pull request;
    the newer ones only weekly or on demand."""
    assert "pull_request" not in CI["jobs"]["version-matrix"]["if"]
    steps = "\n".join(s.get("run", "") for s in CI["jobs"]["clients-and-connectors"]["steps"])
    assert steps.count("--python 3.10") == 2  # the Python client and the connectors
    for connector in ("gmail", "web", "gdrive"):
        assert connector in steps


def test_the_image_is_built_when_what_goes_into_it_changes():
    paths = IMAGE[True]["pull_request"]["paths"]
    for source in ("Dockerfile", "uv.lock", "src/**", ".github/workflows/image.yml"):
        assert source in paths
    assert IMAGE[True]["push"]["branches"] == ["main"]


def test_a_push_cant_cancel_the_weekly_scan():
    assert "github.event_name" in CI["concurrency"]["group"]
    assert "github.event_name" in IMAGE["concurrency"]["group"]
