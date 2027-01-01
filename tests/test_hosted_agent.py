from collections.abc import Callable, Iterator
from contextlib import contextmanager
from json import dumps, loads
from pathlib import Path
from time import time
from typing import Any
from unittest.mock import Mock

import pytest
from azure.ai.projects.aio import AIProjectClient
from azure.core.credentials import AccessToken
from httpx2 import AsyncClient, MockTransport, ReadTimeout, Request, Response
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from starlette.testclient import TestClient

from ecommerce_store_qa_agent import workflow
from ecommerce_store_qa_agent.main import create_app
from ecommerce_store_qa_agent.workflow import PlanWorkflow

FIXTURES = Path(__file__).parent / "fixtures"
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
RUN_ID = "2c07fb75-43c7-4cae-8a2f-d5ea18425903"
EVIDENCE = (FIXTURES / "request.json").read_text(encoding="utf-8")


class FixtureCredential:
    async def get_token(self, *scopes: str, **_kwargs: Any) -> AccessToken:
        assert scopes == ("https://ai.azure.com/.default",)
        return AccessToken("test-token", int(time()) + 3600)


@contextmanager
def agent(upstream: Callable[[Request], Response]) -> Iterator[TestClient]:
    project = AIProjectClient(
        endpoint="https://example.services.ai.azure.com/api/projects/store",
        credential=FixtureCredential(),
    )
    client = project.get_openai_client(http_client=AsyncClient(transport=MockTransport(upstream)), max_retries=0)
    with TestClient(create_app(PlanWorkflow(client, "gpt-6-luna", 6000))) as server:
        try:
            yield server
        finally:
            assert server.portal is not None
            server.portal.call(client.close)
            server.portal.call(project.close)


@pytest.fixture
def spans(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemorySpanExporter]:
    provider = TracerProvider(shutdown_on_exit=False)
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(workflow, "tracer", provider.get_tracer("ba-tests"))
    monkeypatch.setenv("FOUNDRY_AGENT_NAME", "ecommerce-quality-assurance-hosted")
    monkeypatch.setenv("FOUNDRY_AGENT_VERSION", "2")
    yield exporter
    provider.shutdown()


@pytest.fixture
def plan() -> dict[str, Any]:
    return loads((FIXTURES / "model-plan.json").read_text(encoding="utf-8"))


def model_response(plan: dict[str, Any]) -> Response:
    return Response(
        200,
        headers={"x-request-id": "provider-request-1"},
        json={
            "id": "resp_model_1",
            "object": "response",
            "created_at": 1,
            "status": "completed",
            "model": "gpt-6-luna-fixture",
            "output": [
                {
                    "type": "message",
                    "id": "msg_model_1",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": dumps(plan), "annotations": []}],
                }
            ],
            "usage": {"input_tokens": 130, "output_tokens": 20, "total_tokens": 150},
        },
    )


def post_plan(server: TestClient, evidence: str | list[dict[str, str]] = EVIDENCE) -> Response:
    return server.post(
        "/responses",
        headers={"x-client-run-id": RUN_ID, "traceparent": f"00-{TRACE_ID}-00f067aa0ba902b7-01"},
        json={"input": evidence, "store": False},
    )


def test_readiness_does_not_call_model() -> None:
    upstream = Mock()
    with agent(upstream) as server:
        assert server.get("/readiness").status_code == 200
    upstream.assert_not_called()


def test_propagates_truncation_status_without_publishing_partial_plan(caplog, spans: InMemorySpanExporter) -> None:
    def incomplete(_request: Request) -> Response:
        return Response(
            200,
            json={
                "id": "resp_model_1",
                "status": "incomplete",
                "model": "gpt-6-luna-fixture",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [],
            },
        )

    with agent(incomplete) as server:
        result = post_plan(server).json()

    assert "reason=max_output_tokens qa_error_code=model_incomplete" in caplog.text
    assert result["status"] == "incomplete"
    assert result["incomplete_details"]["reason"] == "max_output_tokens"
    assert not result["output"]
    assert not any(span.name == "qa.validate_plan" for span in spans.get_finished_spans())


def test_records_provider_http_status_and_request_id(
    spans: InMemorySpanExporter, caplog: pytest.LogCaptureFixture
) -> None:
    def forbidden(_request: Request) -> Response:
        return Response(
            403,
            headers={"x-request-id": "provider-request-403"},
            json={"error": {"message": "private upstream error detail", "code": "Forbidden"}},
        )

    with agent(forbidden) as server:
        response = post_plan(server)

    assert response.json()["metadata"]["qa_error_code"] == "model_http_error"
    model = next(span for span in spans.get_finished_spans() if span.name == "qa.model_call")
    assert model.status.status_code == StatusCode.ERROR
    assert model.attributes and model.attributes["http.response.status_code"] == 403
    assert model.attributes["qa.provider_request_id"] == "provider-request-403"
    assert not model.events
    assert "private upstream error detail" not in response.text + caplog.text


def test_reports_model_timeout_without_retry(spans: InMemorySpanExporter) -> None:
    upstream = Mock(side_effect=ReadTimeout("upstream request expired"))
    with agent(upstream) as server:
        result = post_plan(server).json()

    upstream.assert_called_once()
    assert result["status"] == "failed"
    assert result["metadata"]["qa_error_code"] == "model_timeout"
    assert not result["output"]
    model = next(span for span in spans.get_finished_spans() if span.name == "qa.model_call")
    assert model.attributes and model.attributes["qa.error_code"] == "model_timeout"
    assert model.attributes["qa.model_timeout_seconds"] == 105.0


def test_plan_round_trip(plan, spans):
    def complete(request):
        body = loads(request.content)
        assert body["store"] is False
        fmt = body["text"]["format"]
        assert fmt["type"] == "json_schema" and fmt["strict"] is True
        assert fmt["schema"]["required"] == ["criteria"]
        assert fmt["schema"]["additionalProperties"] is False
        assert body["model"] == "gpt-6-luna"
        assert "template.md" in body["instructions"]
        assert loads(body["input"][0]["content"]) == loads(EVIDENCE)
        return model_response(plan)

    upstream = Mock(side_effect=complete)
    with agent(upstream) as server:
        result = post_plan(server).json()
    upstream.assert_called_once()
    assert result["status"] == "completed"
    assert loads(result["output"][0]["content"][0]["text"]) == {
        **plan,
        "inputSha256": loads(EVIDENCE)["preparedInput"]["inputSha256"],
    }
    trace = {span.name: span for span in spans.get_finished_spans()}
    assert trace["qa.validate_plan"].attributes["qa.criterion_count"] == 4
    assert trace["qa.validate_plan"].attributes["qa.scenario_count"] == 3
    assert trace["qa.generate_plan"].attributes["qa.run_id"] == RUN_ID


@pytest.mark.parametrize("key", ["commitSha", "templateVersion", "file", "input", "bad_json"])
def test_bad_inputs_never_reach_the_model(key):
    payload = loads(EVIDENCE)
    if key == "file":
        payload["authoringContext"]["files"][3]["content"] = "private-injected-content"
    elif key == "input":
        payload["preparedInput"]["context"]["draft"]["process"]["title"] = "changed"
    else:
        payload["authoringContext"][key] = "0" * 40
    upstream = Mock()
    with agent(upstream) as server:
        result = post_plan(server, "bad" if key == "bad_json" else dumps(payload)).json()
    upstream.assert_not_called()
    assert result["metadata"]["qa_error_code"] == "invalid_input"
    assert "private-injected-content" not in dumps(result)


@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        ("missing", "plan_mismatch"),
        ("citation", "plan_mismatch"),
        ("duplicate", "plan_mismatch"),
        ("gap", "invalid_schema"),
        ("digest", "invalid_schema"),
        ("empty", "invalid_schema"),
    ],
)
def test_bad_output_returns_no_partial_plan(plan, fault, expected):
    rows = plan["criteria"]
    first = rows[0]["scenarios"][0]
    if fault == "missing":
        rows.pop()
    elif fault == "citation":
        first["sourceIds"] = ["validation"]
    elif fault == "duplicate":
        rows[1]["scenarios"][0]["scenarioId"] = first["scenarioId"]
    elif fault == "gap":
        rows[2]["gaps"] = []
    elif fault == "digest":
        plan["inputSha256"] = "0" * 64
    else:
        first["assertions"] = []
    first["title"] = "private model text"
    with agent(lambda _: model_response(plan)) as server:
        result = post_plan(server).json()
    assert result["metadata"]["qa_error_code"] == expected
    assert not result["output"]
    assert "private model text" not in dumps(result)
