"""The results of the statement functions become a Telegram message to who sent the file (no database, #119)."""
import io
import json
import logging
import urllib.request
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote_plus

import boto3
import pytest
from moto import mock_aws

from ingestion.anonymize import UnknownCardError
from ingestion.copy import EmptyStatementError
from ingestion.handler import UnreadableStatementError
from ingestion.load import LoadError
from maintenance import alert

BUCKET = "test-landing"
RAW = "source=isracard/1111_2026_12.xlsx"
COPY = "anonymized/source=isracard/Анна_2026_12.parquet"
ADMIN, OTHER, STRANGER = 1001, 1002, 1003
FAILED = "❌ Выписка 1111_2026_12 не загружена: "


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[dict[str, Any]]]:
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-central-1")
    monkeypatch.setenv("BOT_PARAMETERS_PREFIX", "/p")
    messages: list[dict[str, Any]] = []
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda request, timeout: messages.append(json.loads(request.data)) or io.BytesIO()
    )
    with mock_aws():
        ssm = boto3.client("ssm")
        ssm.put_parameter(Name="/p/telegram-token", Value="123456:very-secret", Type="SecureString")
        ssm.put_parameter(Name="/p/allowed-user-ids", Value=f"{ADMIN},{OTHER}", Type="SecureString")
        boto3.client("s3").create_bucket(
            Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "eu-central-1"}
        )
        yield messages


def _store(key: str, sender: Any = None) -> None:
    metadata = {} if sender is None else {"sender-id": str(sender)}
    boto3.client("s3").put_object(Bucket=BUCKET, Key=key, Body=b"x", Metadata=metadata)


def _result(key: str, condition: str = "Success", **response: Any) -> dict[str, Any]:
    """What Lambda passes to a destination."""
    record = {"s3": {"bucket": {"name": BUCKET}, "object": {"key": quote_plus(key, safe="/")}}}
    return {
        "version": "1.0",
        "requestContext": {"condition": condition, "approximateInvokeCount": 1},
        "requestPayload": {"Records": [record]},
        **response,
    }


def _failure(key: str, error: str) -> dict[str, Any]:
    payload = {"errorType": error, "errorMessage": "quotes 1111"}
    return _result(key, "RetriesExhausted", responseContext={"functionError": "Unhandled"}, responsePayload=payload)


def test_a_loaded_statement_is_told_to_who_sent_it(sent: list[dict[str, Any]]) -> None:
    _store(COPY, OTHER)
    assert alert.handler(_result(COPY, responsePayload={COPY: 57}), None) == {"sent": True}
    assert sent == [{"chat_id": OTHER, "text": "✅ Выписка Анна_2026_12 загружена, строк: 57."}]


@pytest.mark.parametrize("sender", [None, STRANGER, "not a number"])
def test_without_a_known_sender_the_admin_is_told(sent: list[dict[str, Any]], sender: Any) -> None:
    _store(COPY, sender)
    alert.handler(_result(COPY, responsePayload={COPY: 1}), None)
    assert [message["chat_id"] for message in sent] == [ADMIN]


def test_metadata_that_cannot_be_read_does_not_lose_the_message(sent: list[dict[str, Any]]) -> None:
    assert alert.handler(_result(COPY, responsePayload={COPY: 1}), None) == {"sent": True}  # no such object
    assert [message["chat_id"] for message in sent] == [ADMIN]


@pytest.mark.parametrize(("error", "reason"), [
    (UnknownCardError.__name__, "в ней карта, которой нет в списке владельцев."),
    (EmptyStatementError.__name__, "в файле нет операций."),
    (UnreadableStatementError.__name__, "не удалось прочитать файл."),
    (LoadError.__name__, "не удалось записать в базу."),
    ("Sandbox.Timedout", "непредвиденная ошибка, подробности в журнале функции."),
])
def test_a_failure_gives_the_reason_without_the_error_text(
    sent: list[dict[str, Any]], caplog: pytest.LogCaptureFixture, error: str, reason: str
) -> None:
    _store(RAW, OTHER)
    with caplog.at_level(logging.INFO):
        assert alert.handler(_failure(RAW, error), None) == {"sent": True}
    assert sent == [{"chat_id": OTHER, "text": FAILED + reason}]
    own = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("maintenance"))
    assert own == "Sent a message about a statement, loaded: False"


@pytest.mark.parametrize("response", [{}, {"responsePayload": None}])
def test_a_failure_without_an_answer_is_told_too(sent: list[dict[str, Any]], response: dict[str, Any]) -> None:
    _store(RAW, OTHER)
    alert.handler(_result(RAW, "EventAgeExceeded", **response), None)
    assert [message["text"] for message in sent] == [FAILED + "непредвиденная ошибка, подробности в журнале функции."]


@pytest.mark.parametrize("event", [
    _result("anonymized/other.txt", responsePayload={}),
    _result(COPY, "RetriesExhausted") | {"requestPayload": {"Event": "s3:TestEvent"}},  # S3 checks a new notification
])
def test_what_is_not_a_statement_is_silent(sent: list[dict[str, Any]], event: dict[str, Any]) -> None:
    assert alert.handler(event, None) == {"sent": False}
    assert sent == []
