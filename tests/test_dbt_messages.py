"""A failed dbt job becomes a Telegram message with the names of what failed (no database, #139)."""
import io
import json
import logging
import urllib.request
from collections.abc import Iterator
from typing import Any

import pytest
from botocore.exceptions import ClientError

from maintenance import alert

ADMIN = 1001
STREAM = "dbt/default/0123456789abcdef"
NO_NAMES = (
    "⚠️ dbt завершился с ошибкой. Причина записана в журнале задания AWS Batch. "
    "Если журнала нет, она в статусе задания."
)
# What dbt 1.12 writes: each line is an event in the log, and only the first line of a text has a time.
LOG = """\
\x1b[0m15:05:43  5 of 8 FAIL 1 not_null_stg_shop_amount ................ [\x1b[31mFAIL 1\x1b[0m in 0.03s]
\x1b[0m15:05:43  6 of 8 SKIP relation staging.skipped_model ............ [\x1b[33mSKIP\x1b[0m]
\x1b[0m15:05:43  \x1b[31mCompleted with 3 errors, 0 partial successes, and 1 warning:\x1b[0m
\x1b[0m15:05:43  [\x1b[31mERROR\x1b[0m]: in model broken_table (models/broken_table.sql)
\x1b[0m15:05:43    Database Error in model broken_table (models/broken_table.sql)
  invalid input syntax for type numeric: "SECRET SHOP 199.90"
  LINE 11:   select secret_column from "neondb"."staging"."stg_shop"
\x1b[0m15:05:43  [\x1b[31mERROR\x1b[0m]: in test not_null_stg_shop_amount (models/stg_shop.yml)
\x1b[0m15:05:43    Got 1 result, configured to fail if != 0
\x1b[0m15:05:43  [\x1b[33mWARNING\x1b[0m]: in test known_warning (tests/known_warning.sql)
\x1b[0m15:05:43  Done. PASS=4 WARN=1 ERROR=2 SKIP=1 NO-OP=0 REUSED=0 TOTAL=8""".splitlines()
NO_CONNECTION = """\
\x1b[0m15:05:53  [\x1b[31mERROR\x1b[0m]: Encountered an error:
Database Error
  connection to server at "secret-host.invalid" (192.0.2.1), port 5432 failed: Connection refused""".splitlines()


class FakeLogs:
    """Each answer is what the log has at the next read."""

    def __init__(self) -> None:
        self.answers: list[Any] = [LOG]
        self.calls: list[dict[str, str]] = []

    def get_log_events(self, **call: str) -> dict[str, Any]:
        self.calls.append(call)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return {"events": [{"message": line} for line in answer]}


@pytest.fixture
def logs(monkeypatch: pytest.MonkeyPatch) -> FakeLogs:
    client, clock = FakeLogs(), [0.0]
    monkeypatch.setattr(alert.boto3, "client", lambda name, config: client)
    monkeypatch.setattr(alert.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(alert.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    return client


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[dict[str, Any]]]:
    messages: list[dict[str, Any]] = []
    monkeypatch.setattr(alert, "read_parameters", lambda: ("123456:very-secret", [ADMIN, 1002]))
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda request, timeout: messages.append(json.loads(request.data)) or io.BytesIO()
    )
    yield messages


def _failed_job(**detail: Any) -> dict[str, Any]:
    queue = "arn:aws:batch:eu-central-1:000000000000:job-queue/family-budget-dbt-prod"
    return {
        "source": "aws.batch", "detail-type": "Batch Job State Change",
        "detail": {"status": "FAILED", "jobQueue": queue, "attempts": [], **detail},
    }


def _text(names: str) -> str:
    return f"⚠️ dbt завершился с ошибкой. Не прошли: {names}. Подробности в журнале задания AWS Batch."


@pytest.mark.parametrize("detail", [
    {"container": {"logStreamName": STREAM}},
    {"container": {}, "attempts": [{"container": {"logStreamName": "old"}}, {"container": {"logStreamName": STREAM}}]},
])
def test_the_admin_gets_only_the_names_of_what_failed(
    logs: FakeLogs, sent: list[dict[str, Any]], caplog: pytest.LogCaptureFixture, detail: dict[str, Any]
) -> None:
    with caplog.at_level(logging.INFO):
        assert alert.handler(_failed_job(**detail), None) == {"sent": True}
    assert sent == [{"chat_id": ADMIN, "text": _text("broken_table, not_null_stg_shop_amount")}]
    assert logs.calls == [{"logGroupName": "/aws/batch/family-budget-dbt-prod", "logStreamName": STREAM}]
    assert [r.getMessage() for r in caplog.records] == ["Sent a message about a failed dbt job, names: 2"]


def test_a_long_list_is_cut(logs: FakeLogs, sent: list[dict[str, Any]]) -> None:
    logs.answers = [[f"15:05:43  [ERROR]: in test check_{i} (tests/check_{i}.sql)" for i in range(7)] + LOG[-1:]]
    alert.handler(_failed_job(container={"logStreamName": STREAM}), None)
    assert sent[0]["text"] == _text("check_0, check_1, check_2, check_3, check_4 и ещё 2")


def test_the_end_of_the_log_is_waited_for(logs: FakeLogs, sent: list[dict[str, Any]]) -> None:
    logs.answers = [[], LOG[:4], LOG]
    alert.handler(_failed_job(container={"logStreamName": STREAM}), None)
    assert sent[0]["text"] == _text("broken_table, not_null_stg_shop_amount")
    assert len(logs.calls) == 3


def test_a_log_without_an_end_is_waited_for_only_a_little(logs: FakeLogs, sent: list[dict[str, Any]]) -> None:
    logs.answers = [NO_CONNECTION]
    alert.handler(_failed_job(container={"logStreamName": STREAM}), None)
    assert sent == [{"chat_id": ADMIN, "text": NO_NAMES}]
    assert alert.time.monotonic() <= alert.LOG_WAIT_SECONDS


@pytest.mark.parametrize("detail", [
    {}, {"container": {"logStreamName": None}}, {"container": None, "attempts": [{"statusReason": "no image"}]},
])
def test_a_job_that_did_not_start_is_told_too(
    logs: FakeLogs, sent: list[dict[str, Any]], detail: dict[str, Any]
) -> None:
    alert.handler(_failed_job(**detail), None)
    assert sent == [{"chat_id": ADMIN, "text": NO_NAMES}]
    assert logs.calls == []


def test_a_log_that_cannot_be_read_does_not_lose_the_message(
    logs: FakeLogs, sent: list[dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    logs.answers = [ClientError({"Error": {"Code": "AccessDeniedException", "Message": "quotes"}}, "GetLogEvents")]
    alert.handler(_failed_job(container={"logStreamName": STREAM}), None)
    assert sent == [{"chat_id": ADMIN, "text": NO_NAMES}]
    assert "quotes" not in caplog.text
