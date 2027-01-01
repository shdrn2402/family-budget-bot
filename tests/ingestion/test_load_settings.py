"""Where the loader takes the connection string from (no database)."""
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from ingestion import load

PARAMETER = "/family-budget/prod/neon/url"
EVENT = {"Records": [{"s3": {"bucket": {"name": "b"}, "object": {"key": "anonymized/source=bit/a.parquet"}}}]}


@pytest.fixture
def ssm(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-central-1")
    monkeypatch.setenv("NEON_URL_PARAMETER", PARAMETER)
    load.read_parameter.cache_clear()
    with mock_aws():
        yield boto3.client("ssm")
    load.read_parameter.cache_clear()


def _put(ssm: Any, value: str) -> None:
    ssm.put_parameter(Name=PARAMETER, Value=value, Type="SecureString", Overwrite=True)


def test_the_connection_string_comes_from_the_parameter_store_once(ssm: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEON_DATABASE_URL", "postgresql://other")  # the parameter wins
    with pytest.raises(ClientError, match="ParameterNotFound"):
        load.get_database_url()

    # The failed read was not kept, the successful one is.
    _put(ssm, "postgresql://first")
    assert load.get_database_url() == "postgresql://first"
    _put(ssm, "postgresql://second")
    assert load.get_database_url() == "postgresql://first"


def test_without_the_parameters_name_the_setting_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NEON_URL_PARAMETER", raising=False)
    monkeypatch.setenv("NEON_DATABASE_URL", "postgresql://local")
    assert load.get_database_url() == "postgresql://local"


@pytest.mark.parametrize("value", [None, "postgresql://someone:hidden@localhost:1/budget", "someone:hidden@localhost"])
def test_a_failed_read_or_connection_names_no_details(
    value: str | None, ssm: Any, caplog: pytest.LogCaptureFixture
) -> None:
    if value:
        _put(ssm, value)
    with pytest.raises(load.LoadError) as error:
        load.handler(EVENT, None)
    assert error.value.__suppress_context__
    text = f"{error.value} {caplog.text}"
    assert "someone" not in text and "hidden" not in text and "localhost" not in text
