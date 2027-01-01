"""The settings of the bot's Lambda function and its package (no database)."""
import os
import subprocess
import sys
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from moto import mock_aws

from botocore.exceptions import ClientError

from bot import parameters, webhook
from bot.config import Config, ConnectionStringError, without_pooler
from maintenance import backup, migrate

PREFIX = "/family-budget/prod/bot"
URL_PARAMETER = "/family-budget/prod/neon/url"
UNREACHABLE = "postgresql://someone:hidden@localhost:1/budget"


@pytest.fixture
def ssm(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-central-1")
    monkeypatch.setenv("BOT_PARAMETERS_PREFIX", PREFIX)
    monkeypatch.setattr(Config, "TELEGRAM_TOKEN", None)
    monkeypatch.setattr(Config, "ALLOWED_USER_IDS", [])
    webhook.load_settings.cache_clear()
    parameters.read_parameter.cache_clear()
    with mock_aws():
        yield boto3.client("ssm")
    webhook.load_settings.cache_clear()
    parameters.read_parameter.cache_clear()


def test_the_token_and_the_users_come_from_the_parameter_store(ssm: Any) -> None:
    ssm.put_parameter(Name=f"{PREFIX}/telegram-token", Value="123:abc", Type="SecureString")
    with pytest.raises(RuntimeError, match="allowed-user-ids"):
        webhook.load_settings()

    ssm.put_parameter(Name=f"{PREFIX}/allowed-user-ids", Value="42, 43", Type="SecureString")
    webhook.load_settings()
    assert (Config.TELEGRAM_TOKEN, Config.ALLOWED_USER_IDS) == ("123:abc", [42, 43])


def _put_url(ssm: Any, value: str) -> None:
    ssm.put_parameter(Name=URL_PARAMETER, Value=value, Type="SecureString", Overwrite=True)


def test_the_connection_string_comes_from_the_parameter_store_once(ssm: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Config, "NEON_URL_PARAMETER", URL_PARAMETER)
    monkeypatch.setattr(Config, "NEON_DATABASE_URL", "postgresql://other@elsewhere/other")  # the parameter wins
    with pytest.raises(ClientError, match="ParameterNotFound"):
        Config.db_conninfo()

    # The failed read was not kept, the successful one is.
    _put_url(ssm, "postgresql://me:pw@ep-x-pooler.neon.tech/budget")
    assert "@ep-x-pooler.neon.tech/" in Config.db_conninfo()
    _put_url(ssm, "postgresql://me:pw@changed/budget")
    assert "host=ep-x.neon.tech" in Config.direct_db_conninfo()


def test_without_the_parameters_name_the_parameter_store_is_not_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Config, "NEON_URL_PARAMETER", None)
    monkeypatch.setattr(parameters, "read_parameter", lambda _: pytest.fail("asked"))
    monkeypatch.setattr(Config, "NEON_DATABASE_URL", "postgresql://me:pw@neon/budget")
    assert "@neon/" in Config.db_conninfo()
    monkeypatch.setattr(Config, "NEON_DATABASE_URL", None)
    monkeypatch.setattr(Config, "DB_HOST", "pgdatabase")
    assert "host=pgdatabase" in Config.db_conninfo()


@pytest.mark.parametrize(("value", "failure"), [
    (None, "ClientError|ParameterNotFound"), (UNREACHABLE, "OperationalError"),
    ("someone:hidden@localhost", "ConnectionStringError"),
])
def test_a_failed_read_or_connection_names_no_details(
    value: str | None, failure: str, ssm: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(Config, "NEON_URL_PARAMETER", URL_PARAMETER)
    monkeypatch.setattr("bot.db_migrate.time.sleep", lambda _: None)
    if value:
        _put_url(ssm, value)

    with pytest.raises(migrate.MigrationError, match=failure) as migration:
        migrate.handler({}, None)
    with pytest.raises((backup.BackupError, ClientError, ConnectionStringError)) as nightly:
        backup.handler({}, None)
    assert backup.handler({"manual": True}, None) == {"ok": False}

    text = f"{migration.value} {nightly.value} {caplog.text}"
    assert "someone" not in text and "hidden" not in text and "localhost" not in text


def test_the_webhook_secret_depends_on_the_token_and_fits_telegrams_rules() -> None:
    secret = webhook.webhook_secret("123:abc")
    assert len(secret) == 64 and secret.isalnum()
    assert secret != webhook.webhook_secret("123:abd")


@pytest.mark.parametrize(("module", "forbidden"), [
    ("bot.webhook", ["pandas", "openpyxl", "alembic", "sqlalchemy", "budget_core.parsers", "pyarrow"]),
    ("maintenance.backup", ["pandas", "telegram", "budget_core"]),
    ("maintenance.migrate", ["pandas", "telegram", "budget_core"]),
    ("maintenance.alert", ["pandas", "telegram", "budget_core", "db", "psycopg_pool", "bot.webhook"]),
])
def test_a_function_imports_nothing_its_package_does_not_have(module: str, forbidden: list[str]) -> None:
    code = f"import sys, {module}; print([m for m in {forbidden} if m in sys.modules])"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "[]"


def test_the_settings_do_not_need_boto3() -> None:
    code = "import sys; from bot.config import Config; Config.db_conninfo(); print('boto3' in sys.modules)"
    env = os.environ | {"NEON_URL_PARAMETER": "", "NEON_DATABASE_URL": "postgresql://me@localhost/budget"}
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, env=env)
    assert result.stdout.strip() == "False"


@pytest.mark.parametrize("conninfo", [
    "postgresql://me:pw@ep-cool-name-123-pooler.eu-central-1.aws.neon.tech/budget?sslmode=require&channel_binding=require",
    "postgres://me:pw@ep-cool-name-123.eu-central-1.aws.neon.tech/budget?sslmode=require",
    "host=ep-cool-name-123-pooler.eu-central-1.aws.neon.tech dbname=budget user=me password=pw sslmode=require",
])
def test_every_form_of_the_neon_address_gives_the_direct_one(
    conninfo: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bot.db_migrate import build_database_url

    monkeypatch.setattr(Config, "NEON_DATABASE_URL", conninfo)
    url = build_database_url()
    assert (url.host, url.database, url.username, url.password) == (
        "ep-cool-name-123.eu-central-1.aws.neon.tech", "budget", "me", "pw"
    )
    assert url.query["sslmode"] == "require"


def test_other_addresses_stay_as_they_are() -> None:
    assert "host=pgdatabase" in without_pooler("host=pgdatabase dbname=x")
    assert without_pooler("dbname=x") == "dbname=x"
