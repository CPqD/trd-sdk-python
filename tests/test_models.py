"""Models against the real v3 responses (tests/fixtures/v3, recorded by the monorepo
API)."""

from typing import Any

import pytest
from pydantic import BaseModel

from cpqd.trd.sdk.models import (
    FINAL_STATUSES,
    CreatedJob,
    Job,
    JobPage,
    JobResult,
    JobStatus,
    JobStatusResult,
    ResultPage,
    Segment,
    WebhookPayload,
    WebhookTestResult,
    WebhookValidateResult,
)
from tests.conftest import fixture

# scenario -> response model
SUCCESSES: dict[str, type[BaseModel]] = {
    "create_upload": CreatedJob,
    "create_url": CreatedJob,
    "status_completed": JobStatusResult,
    "status_failed": JobStatusResult,
    "stop": JobStatusResult,
    "retry": JobStatusResult,
    "delete_ok": JobStatusResult,
    "result_completed": JobResult,
    "result_in_progress": JobResult,
    "list_page": JobPage,
    "query_status_page": JobPage,
    "query_result_page": ResultPage,
    "webhook_validate": WebhookValidateResult,
    "webhook_test": WebhookTestResult,
    "webhook_payload": WebhookPayload,
}


@pytest.mark.parametrize("name", sorted(SUCCESSES))
def test_parse_fixture(name):
    SUCCESSES[name].model_validate(fixture(name)["body"])


def test_parse_result_completed():
    result = JobResult.model_validate(fixture("result_completed")["body"])
    assert result.job.status is JobStatus.COMPLETED
    first, no_match, no_speech = result.segments
    assert first.alternatives[0].text == "nasceu"
    assert first.alternatives[0].text_recasepunc == "Nasceu."
    assert first.alternatives[0].words[0].start_time == 0.2
    assert first.task_results["gender"]["label"] == "female"
    assert no_match.alternatives[0].text is None
    assert no_match.alternatives[0].words == []
    assert no_speech.alternatives == []
    assert result.job.diarized_at is not None


def test_parse_status_failed():
    job = JobStatusResult.model_validate(fixture("status_failed")["body"]).job
    assert job.status is JobStatus.FAILED
    assert job.failure_reason == "audio sem fala"
    assert job.failure_code == "EMPTY_AUDIO"


def test_parse_page():
    page = JobPage.model_validate(fixture("list_page")["body"])
    assert page.page == 1 and page.limit == 2
    assert all(isinstance(item.job, Job) for item in page.results)
    results = ResultPage.model_validate(fixture("query_result_page")["body"])
    assert all(isinstance(item, JobResult) for item in results.results)


def test_webhook_payload_has_the_token():
    payload = WebhookPayload.model_validate(fixture("webhook_payload")["body"])
    assert payload.token == "TOKEN-DO-WEBHOOK"
    assert len(payload.segments) == 3


def test_parse_tolerates_new_field():
    body = fixture("result_completed")["body"]
    body["job"]["new_field"] = 1
    body["segments"][0]["other_field"] = {"x": 1}
    body["root_field"] = []
    result = JobResult.model_validate(body)
    assert result.job.model_extra == {"new_field": 1}


def test_parse_tolerates_nulls():
    segment = Segment.model_validate(
        {
            "channel": 1,
            "start": 0.0,
            "end": 1.0,
            "speaker": None,
            "status": None,
            "alternatives": [{"text": None, "score": None, "words": None}],
            "task_results": None,
        }
    )
    assert segment.alternatives[0].score is None
    assert segment.alternatives[0].words == []
    assert segment.task_results == {}


def test_unknown_status_becomes_str():
    job = Job.model_validate({"id": "x", "status": "NEW_STATUS"})
    assert job.status == "NEW_STATUS"
    assert not isinstance(job.status, JobStatus)


def test_final_states():
    assert {
        JobStatus.COMPLETED,
        JobStatus.FAILED,
        JobStatus.STOPPED,
        JobStatus.DELETED,
    } == FINAL_STATUSES


def _extras(model: BaseModel, path: str) -> list[str]:
    out = [f"{path}.{k}" for k in model.model_extra or {}]
    for name in type(model).model_fields:
        value: Any = getattr(model, name)
        items = value if isinstance(value, list) else [value]
        for i, item in enumerate(items):
            if isinstance(item, BaseModel):
                out += _extras(
                    item, f"{path}.{name}[{i}]" if isinstance(value, list) else f"{path}.{name}"
                )
    return out


@pytest.mark.parametrize("name", sorted(SUCCESSES))
def test_every_fixture_field_has_a_place(name):
    """A new API field lands in `extra` without breaking; this test flags it so the
    model gains the field when the fixtures are re-recorded."""
    model = SUCCESSES[name].model_validate(fixture(name)["body"])
    assert _extras(model, name) == []


def test_job_status_has_only_the_api_statuses():
    # RECOGNITION, GENDER, AGE and EMOTION are speech tasks, never a job status
    assert {s.value for s in JobStatus} == {
        "QUEUED",
        "IN_PROGRESS",
        "COMPLETED",
        "FAILED",
        "STOPPED",
        "DELETED",
    }
