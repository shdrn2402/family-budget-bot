import importlib
import re
from pathlib import Path
from typing import Any

import yaml

from bot.parameters import TOKEN_PARAMETER, USER_IDS_PARAMETER
from maintenance.alert import BATCH_LOG_GROUP, DBT_MISSING_ALARM, LOG_END, MISSING_ALARM
from maintenance.backup import DAILY_KEY, MANUAL_KEY, WEEKLY_KEY

ROOT: Path = Path(__file__).resolve().parent.parent
WORKFLOW_PATH: Path = ROOT / ".github" / "workflows" / "deploy_lambda.yaml"
BOT_STEP = "Store the settings, migrate the database and update the functions"


def _workflow() -> dict[Any, Any]:
    with open(WORKFLOW_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _job(name: str = "deploy-lambda") -> dict[str, Any]:
    return _workflow()["jobs"][name]


def _commands(name: str = "deploy-lambda") -> str:
    return "\n".join(step.get("run", "") for step in _job(name)["steps"])


def _step(job: str, name: str) -> dict[str, Any]:
    return next(step for step in _job(job)["steps"] if step.get("name") == name)


def test_only_package_changes_on_main_start_a_deploy() -> None:
    workflow = _workflow()
    # PyYAML (YAML 1.1) parses the bare key `on` as boolean True.
    triggers = workflow.get("on", workflow.get(True))
    assert set(triggers) == {"push"}
    assert triggers["push"] == {
        "branches": ["main"],
        "paths": [
            "ingestion/**", "budget_core/**", "bot/**", "db/**", "storage/**", "maintenance/**", "migrations/**",
            "alembic.ini", "uv.lock", ".github/scripts/deploy_bot.sh", ".github/workflows/deploy_lambda.yaml",
        ],
    }


def test_everything_in_the_packages_starts_a_deploy() -> None:
    workflow = _workflow()
    paths = workflow.get("on", workflow.get(True))["push"]["paths"]
    for script in ("ingestion/build_lambda.sh", "bot/build_lambda.sh", "maintenance/build_lambda.sh"):
        copied = re.search(r'^cp -r (.+) "\$build/package/"$', (ROOT / script).read_text(encoding="utf-8"), re.M)
        for name in copied.group(1).split():
            assert (name if (ROOT / name).is_file() else f"{name}/**") in paths


def test_the_role_trusts_the_branch_that_deploys() -> None:
    workflow = _workflow()
    branch = workflow.get("on", workflow.get(True))["push"]["branches"][0]
    main = (ROOT / "terraform" / "main.tf").read_text(encoding="utf-8")
    assert f":ref:refs/heads/{branch}\"]" in main


def test_package_code_is_tested_before_the_deploy() -> None:
    commands = _commands()
    assert commands.index("pytest tests/ingestion tests/core") < commands.index("build_lambda.sh")
    commands = _commands("deploy-bot")
    order = ["pytest tests ", "bot/build_lambda.sh", "maintenance/build_lambda.sh", "deploy_bot.sh"]
    assert sorted(order, key=commands.index) == order


def test_without_the_role_secret_nothing_is_deployed_and_the_run_does_not_fail() -> None:
    steps = {step.get("name"): step for step in _job()["steps"]}
    for name in ("Sign in to AWS", "Upload the package and update the functions"):
        assert steps[name]["if"] == "env.ROLE_ARN != ''"
    for name in ("Sign in to AWS", BOT_STEP):
        assert _step("deploy-bot", name)["if"] == "env.ROLE_ARN != ''"


def test_only_the_deploy_jobs_can_ask_for_an_oidc_token() -> None:
    assert _workflow()["permissions"] == {"contents": "read"}
    for job in _workflow()["jobs"].values():
        assert job["permissions"] == {"contents": "read", "id-token": "write"}


def test_the_bots_secrets_reach_only_the_step_that_stores_them() -> None:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    env = _step("deploy-bot", BOT_STEP)["env"]
    for name in ("TELEGRAM_TOKEN", "ALLOWED_USER_IDS"):
        assert env[name] == f"${{{{ secrets.{name} }}}}"
        assert text.count(f"secrets.{name}") == 1


def test_a_running_deploy_is_never_cancelled() -> None:
    assert _workflow()["concurrency"] == {"group": "deploy-lambda", "cancel-in-progress": False}


def test_aws_access_is_a_role_without_keys_and_the_account_stays_hidden() -> None:
    for job in _workflow()["jobs"]:
        sign_in = _step(job, "Sign in to AWS")
        assert "configure-aws-credentials" in sign_in["uses"]
        assert _job(job)["env"]["ROLE_ARN"] == "${{ secrets.AWS_LAMBDA_DEPLOY_ROLE_ARN }}"
        assert sign_in["with"]["role-to-assume"] == "${{ env.ROLE_ARN }}"
        assert sign_in["with"]["mask-aws-account-id"] is True
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "access-key" not in text
    assert not re.search(r"\b\d{12}\b", text)


def test_function_settings_do_not_reach_the_public_logs() -> None:
    """update-function-code returns the environment variables, the names of the card owners among them."""
    calls = re.findall(r"aws lambda .*", _commands().replace("\\\n", " "))
    assert calls
    for call in calls:
        assert "--query FunctionName --output text" in call


def test_names_match_terraform() -> None:
    names = (ROOT / "terraform" / "locals.tf").read_text(encoding="utf-8")
    main = (ROOT / "terraform" / "main.tf").read_text(encoding="utf-8")
    env = _job()["env"]
    bot = _step("deploy-bot", BOT_STEP)["env"]
    functions = [bot["BOT_FUNCTION"], bot["MIGRATE_FUNCTION"], bot["BACKUP_FUNCTION"], bot["ALERT_FUNCTION"]]
    for name in [env["BUCKET"], bot["BUCKET"], *env["FUNCTIONS"].split(), *functions]:
        middle = name.removeprefix("family-budget-").removesuffix("-prod")
        assert f'"${{var.project_name}}-{middle}-${{var.environment}}"' in names
    assert bot["PARAMETERS_PREFIX"] == "/family-budget/prod/bot"
    assert 'ssm_bot_prefix = "/${var.project_name}/${var.environment}/bot"' in names
    assert f'["{TOKEN_PARAMETER}", "{USER_IDS_PARAMETER}"]' in names
    # The connection string: only the parameter's name is in the settings.
    assert "NEON_DATABASE_URL" not in main
    assert len(re.findall(r"NEON_URL_PARAMETER += aws_ssm_parameter\.neon_url\.name", main)) == 4
    for package in ("bot.zip", "maintenance.zip"):
        assert f'"lambda/{package}"' in main
    for prefix, key in (("daily", DAILY_KEY), ("weekly", WEEKLY_KEY), ("manual", MANUAL_KEY)):
        assert key.startswith(re.search(rf's3_backup_{prefix}_prefix +?= "(.+)"', names).group(1))
    for alarm in (MISSING_ALARM, DBT_MISSING_ALARM):
        assert f'"${{var.project_name}}-{alarm}-${{var.environment}}"' in names
    assert DBT_MISSING_ALARM not in MISSING_ALARM and MISSING_ALARM not in DBT_MISSING_ALARM
    assert f'"\\"{LOG_END}\\""' in main
    # maintenance/alert.py finds the log of a dbt job by the name of its queue.
    assert f'"{BATCH_LOG_GROUP.format(queue="${local.batch_dbt_name}")}"' in main
    assert re.search(r'"aws_batch_job_queue" "dbt" {\n  name +?= local\.batch_dbt_name\n', main)
    assert '"\\"Wrote ${local.s3_backup_daily_prefix}\\""' in main  # the log line of maintenance/backup.py
    assert "\"Wrote %s:" in (ROOT / "maintenance" / "backup.py").read_text(encoding="utf-8")
    functions = ("bot.webhook", "maintenance.migrate", "maintenance.backup", "maintenance.alert")
    for handler in (f"{module}.handler" for module in functions):
        module, name = handler.rsplit(".", 1)
        assert callable(getattr(importlib.import_module(module), name))
        assert f'"{handler}"' in main
    assert f'"{env["PACKAGE_KEY"]}"' in main
