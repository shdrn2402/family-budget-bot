"""The Lambda: an S3 event for a raw statement -> an anonymized Parquet copy, against a fake S3."""

import io
import json
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import boto3
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from moto import mock_aws

from budget_core.parsers import bit, isracard, leumi
from bot.config import SENDER_METADATA
from ingestion import handler
from ingestion.anonymize import UnknownCardError
from ingestion.copy import EmptyStatementError

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "statements"
BUCKET = "test-landing"
ISRACARD = "isracard/1111_08_2026_with_undated_row.xlsx"
LEUMI = "leumi/FibiSave0000_06.xls"
BIT = "bit/bit_transactions_2026.csv"


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-central-1")
    monkeypatch.setenv("CARD_OWNERS", json.dumps({"Анна": ["1111", "2222"]}))
    handler.get_client.cache_clear()
    with mock_aws():
        client = boto3.client("s3", region_name="eu-central-1")
        client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "eu-central-1"})
        yield client
    handler.get_client.cache_clear()


def _event(key: str) -> dict[str, Any]:
    return {"Records": [{"s3": {"bucket": {"name": BUCKET}, "object": {"key": quote_plus(key, safe="/")}}}]}


def _run(client: Any, key: str, data: bytes) -> None:
    client.put_object(Bucket=BUCKET, Key=key, Body=data)
    handler.handler(_event(key), None)


def _keys(client: Any) -> set[str]:
    return {o["Key"] for o in client.list_objects_v2(Bucket=BUCKET).get("Contents", [])}


def _table(client: Any, key: str) -> pa.Table:
    return pq.read_table(io.BytesIO(client.get_object(Bucket=BUCKET, Key=key)["Body"].read()))


@pytest.mark.parametrize(
    ("fixture", "parse", "copy_key"),
    [
        (ISRACARD, isracard.parse, "anonymized/source=isracard/Анна_08_2026_with_undated_row.parquet"),
        (LEUMI, leumi.parse, "anonymized/source=leumi/FibiSave0000_06.parquet"),
        (BIT, bit.parse, "anonymized/source=bit/bit_transactions_2026.parquet"),
    ],
)
def test_the_copy_has_every_row_and_value_but_no_card_number(s3: Any, fixture: str, parse: Any, copy_key: str) -> None:
    data = (FIXTURES / fixture).read_bytes()
    raw_key = f"source={fixture}"
    _run(s3, raw_key, data)

    assert _keys(s3) == {raw_key, copy_key}
    assert s3.get_object(Bucket=BUCKET, Key=raw_key)["Body"].read() == data
    copied = _table(s3, copy_key).to_pylist()
    expected = [row.model_dump() for row in parse(data).rows]
    for row in expected:
        if "description" in row:
            row["description"] = row["description"].replace("ISRACARD - 1111", "ISRACARD - Анна")
    assert [{k: row[k] for k in expected[0]} for row in copied] == expected
    assert [row["row_number"] for row in copied] == list(range(1, len(expected) + 1))
    assert "1111" not in str(copied)


def test_the_copy_names_the_owner_and_keeps_the_statement_fields(s3: Any) -> None:
    data = (FIXTURES / ISRACARD).read_bytes()
    _run(s3, "source=isracard/2222_08_2026.xlsx", data)

    table = _table(s3, "anonymized/source=isracard/Анна-2_08_2026.parquet")
    row = table.to_pylist()[0]
    statement = isracard.parse(data)
    assert (row["card_owner"], row["file_name"]) == ("Анна", "Анна-2_08_2026")
    assert row["statement_billing_date"] == statement.billing_date
    assert row["statement_total"] == statement.statement_total
    assert isinstance(row["charge_amount"], Decimal)


def test_a_replaced_statement_replaces_its_copy(s3: Any) -> None:
    key = f"source={BIT}"
    data = (FIXTURES / BIT).read_bytes()
    _run(s3, key, data)
    copy_key = "anonymized/source=bit/bit_transactions_2026.parquet"
    before = _table(s3, copy_key).num_rows
    _run(s3, key, b"Date,Status,Amount\n01.06.26,Done,5\n")
    assert (before > 1, _table(s3, copy_key).num_rows) == (True, 1)


@pytest.mark.parametrize(("metadata", "copied"), [
    ({"sender-id": "1002", "origin": "chat"}, {"sender-id": "1002"}),
    ({}, {}),  # from the computer
])
def test_the_copy_keeps_who_sent_the_file(s3: Any, metadata: dict[str, str], copied: dict[str, str]) -> None:
    key = f"source={BIT}"
    s3.put_object(Bucket=BUCKET, Key=key, Body=(FIXTURES / BIT).read_bytes(), Metadata=metadata)
    handler.handler(_event(key), None)
    copy = s3.head_object(Bucket=BUCKET, Key="anonymized/source=bit/bit_transactions_2026.parquet")
    assert copy["Metadata"] == copied
    assert handler.SENDER_METADATA == SENDER_METADATA  # the packages do not share the name


def test_an_unknown_card_leaves_no_copy_and_no_number_in_the_logs(s3: Any, caplog: pytest.LogCaptureFixture) -> None:
    key = "source=isracard/9876_08_2026.xlsx"
    with pytest.raises(UnknownCardError):
        _run(s3, key, (FIXTURES / ISRACARD).read_bytes())
    assert _keys(s3) == {key}
    own = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("ingestion"))
    assert own == "No copy written for isracard/****_08_2026.xlsx"


def test_a_file_without_rows_is_an_error(s3: Any) -> None:
    with pytest.raises(EmptyStatementError):
        _run(s3, f"source={BIT}", b"Date,Status,Amount\n")
    assert _keys(s3) == {f"source={BIT}"}


def test_a_broken_file_is_an_error_that_does_not_quote_it(s3: Any) -> None:
    with pytest.raises(handler.UnreadableStatementError) as error:
        _run(s3, "source=leumi/FibiSave_2026_06.xls", b"1111 secret")
    assert "secret" not in str(error.value) and "1111" not in str(error.value)
    assert error.value.__suppress_context__


def test_a_copy_does_not_start_another_copy(s3: Any) -> None:
    key = "anonymized/source=bit/bit_transactions_2026.parquet"
    _run(s3, key, b"copy")
    assert _keys(s3) == {key}
