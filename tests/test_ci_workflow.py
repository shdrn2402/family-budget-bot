from pathlib import Path
from typing import Any

import yaml

WORKFLOW_PATH: Path = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "deploy.yaml"


def _workflow() -> dict[Any, Any]:
    with open(WORKFLOW_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _triggers() -> dict[str, Any]:
    workflow = _workflow()
    # PyYAML (YAML 1.1) parses the bare key `on` as boolean True.
    return workflow.get("on", workflow.get(True))


def test_workflow_runs_on_pull_requests_to_main() -> None:
    assert _triggers()["pull_request"]["branches"] == ["main"]


def test_workflow_still_runs_on_push_to_main() -> None:
    assert _triggers()["push"]["branches"] == ["main"]


def test_tests_run_for_every_trigger() -> None:
    assert "if" not in _workflow()["jobs"]["test"]


def test_workflow_only_runs_the_tests() -> None:
    """The bot runs on Lambda. A deploy to the server would start the old bot, and its polling switches the webhook off."""
    assert list(_workflow()["jobs"]) == ["test"]
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "SERVER_HOST" not in text
    assert "SSH_PRIVATE_KEY" not in text


def test_workflow_permissions_are_read_only_by_default() -> None:
    assert _workflow()["permissions"] == {"contents": "read"}


def test_outdated_runs_are_cancelled_only_for_pull_requests() -> None:
    """Every push to main keeps its own test result."""
    concurrency = _workflow()["concurrency"]
    assert "github.ref" in concurrency["group"]
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"


def test_the_whole_repo_is_linted_before_pytest_runs() -> None:
    steps = [step.get("run", "") for step in _workflow()["jobs"]["test"]["steps"]]
    lint = steps.index("uv run ruff check .")
    pytest_step = next(i for i, run in enumerate(steps) if run.startswith("uv run pytest"))
    assert lint < pytest_step


def _test_steps() -> list[dict[str, Any]]:
    return _workflow()["jobs"]["test"]["steps"]


def _step(name: str) -> dict[str, Any]:
    return next(step for step in _test_steps() if step.get("name") == name)


def test_test_job_checks_out_full_history_for_the_secret_scan() -> None:
    assert _test_steps()[0]["with"]["fetch-depth"] == 0


def test_gitleaks_install_is_pinned_and_checksum_verified() -> None:
    install = _step("Install gitleaks")
    assert install["env"]["GITLEAKS_VERSION"] == "8.30.1"
    assert len(install["env"]["GITLEAKS_SHA256"]) == 64
    assert "sha256sum -c" in install["run"]


def test_secret_scan_uses_the_private_patterns_secret_and_scans_only_new_commits() -> None:
    scan = _step("Scan new commits for secrets")
    assert scan["env"]["GITLEAKS_PRIVATE_CONFIG"] == "${{ secrets.GITLEAKS_PRIVATE_CONFIG }}"
    assert "github.event.pull_request.base.sha" in scan["env"]["SCAN_BASE"]
    assert "github.event.before" in scan["env"]["SCAN_BASE"]
    assert '.github/scripts/secret_scan.sh range "$SCAN_BASE" "$SCAN_HEAD"' in scan["run"]
    assert "rm -f .gitleaks.private.toml" in scan["run"]


def test_secret_scan_runs_before_dependencies_and_tests() -> None:
    names = [step.get("name") for step in _test_steps()]
    assert names.index("Scan new commits for secrets") < names.index("Install dependencies")
