"""/backup calls the backup function; alarms about the nightly copy and dbt become a Telegram message (no database)."""
import io
import json
import logging
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError, ReadTimeoutError
from moto import mock_aws

from bot.config import Config
from bot.services import backup as service
from bot.services.backup import BackupResult, make_backup
from bot.texts import get_text
from maintenance import alert

TOKEN = "123456:very-secret"


# --- /backup ---------------------------------------------------------------------------

class FakeLambda:
    def __init__(self, answer: Any) -> None:
        self.answer, self.calls = answer, []

    def invoke(self, **call: Any) -> dict[str, Any]:
        self.calls.append(call)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _payload(value: Any, **more: str) -> dict[str, Any]:
    return {"Payload": io.BytesIO(json.dumps(value).encode()), **more}


@pytest.mark.parametrize(("answer", "result"), [
    (_payload({"ok": True}), BackupResult.DONE),
    (_payload({"ok": False}), BackupResult.FAILED),
    (_payload({"errorType": "Sandbox.Timedout"}, FunctionError="Unhandled"), BackupResult.FAILED),
    (ClientError({"Error": {"Code": "AccessDeniedException"}}, "Invoke"), BackupResult.FAILED),
    (ReadTimeoutError(endpoint_url="x"), BackupResult.UNKNOWN),
])
def test_the_function_is_called_once_and_its_answer_passed_on(
    monkeypatch: pytest.MonkeyPatch, answer: Any, result: BackupResult
) -> None:
    client, configs = FakeLambda(answer), []
    monkeypatch.setattr(Config, "BACKUP_FUNCTION", "the-backup")
    monkeypatch.setattr(service.boto3, "client", lambda name, config: configs.append(config) or client)
    assert make_backup() is result
    assert client.calls == [{"FunctionName": "the-backup", "Payload": '{"manual": true}'}]
    assert configs[0].retries == {"total_max_attempts": 1}  # a retry would be a second copy
    assert configs[0].read_timeout < 60  # the bot's own limit


def test_outside_aws_there_is_no_backup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Config, "BACKUP_FUNCTION", None)
    monkeypatch.setattr(service.boto3, "client", lambda *_, **__: pytest.fail("AWS was called"))
    assert make_backup() is BackupResult.NOT_AVAILABLE


# --- Alarms ----------------------------------------------------------------------------

@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[urllib.request.Request]]:
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-central-1")
    monkeypatch.setenv("BOT_PARAMETERS_PREFIX", "/p")
    sent: list[urllib.request.Request] = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout: sent.append(request) or io.BytesIO())
    with mock_aws():
        ssm = boto3.client("ssm")
        ssm.put_parameter(Name="/p/telegram-token", Value=TOKEN, Type="SecureString")
        ssm.put_parameter(Name="/p/allowed-user-ids", Value="1001,1002", Type="SecureString")
        yield sent


def _alarm(name: str, previous: str = "OK", direct: bool = False) -> dict[str, Any]:
    alarm = {
        "alarmName": f"family-budget-{name}-prod", "state": {"value": "ALARM"}, "previousState": {"value": previous},
    }
    if direct:  # how CloudWatch itself calls a function
        return {"source": "aws.cloudwatch", "alarmData": alarm}
    return {"source": "aws.cloudwatch", "detail-type": "CloudWatch Alarm State Change", "detail": alarm}


@pytest.mark.parametrize("direct", [True, False])
@pytest.mark.parametrize(("name", "previous", "text"), [
    ("backup-bot-failed", "OK", "backup_alert_failed"),
    ("backup-bot-failed", "INSUFFICIENT_DATA", "backup_alert_failed"),
    ("backup-bot-missing", "OK", "backup_alert_missing"),
    ("dbt-missing", "OK", "dbt_alert_missing"),
])
def test_an_alarm_is_a_message_to_the_admin_only(
    requests: list[urllib.request.Request], name: str, previous: str, text: str, direct: bool
) -> None:
    assert alert.handler(_alarm(name, previous, direct), None) == {"sent": True}
    [request] = requests
    assert request.full_url == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    assert json.loads(request.data) == {"chat_id": 1001, "text": get_text(text, "ru")}


@pytest.mark.parametrize("direct", [True, False])
@pytest.mark.parametrize("name", ["backup-bot-missing", "dbt-missing"])
def test_a_new_alarm_that_has_not_seen_a_run_yet_is_silent(
    requests: list[urllib.request.Request], name: str, direct: bool
) -> None:
    assert alert.handler(_alarm(name, "INSUFFICIENT_DATA", direct), None) == {"sent": False}
    assert requests == []


@pytest.mark.parametrize("error", [
    urllib.error.HTTPError(f"https://api.telegram.org/bot{TOKEN}/sendMessage", 401, "Unauthorized", None, None),
    ValueError(f"unknown url: bot{TOKEN}"),
])
def test_a_message_that_was_not_sent_fails_without_the_token(
    requests: list[urllib.request.Request], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    def fail(*_: Any, **__: Any) -> None:
        raise error

    monkeypatch.setattr(urllib.request, "urlopen", fail)
    with caplog.at_level(logging.INFO), pytest.raises(alert.AlertError) as raised:
        alert.handler(_alarm("backup-bot-failed"), None)
    assert "very-secret" not in str(raised.value)
    assert raised.value.__suppress_context__
    assert not any("very-secret" in r.getMessage() for r in caplog.records)
