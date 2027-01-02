"""Exercise the hosted Responses boundary with QA API's synthetic v2 envelope."""

from hashlib import sha256
from importlib.resources import files
from json import dumps, loads
from unittest.mock import Mock

import pytest
from test_hosted_agent import EVIDENCE, FIXTURES, RUN_ID, agent, model_response, post_plan

REQUEST = (FIXTURES / "request-v2.json").read_text(encoding="utf-8")
CANDIDATE = (FIXTURES / "model-plan-v2.json").read_text(encoding="utf-8")


def _rehash(payload):
    prepared = payload["preparedInput"]
    data = dumps(prepared["context"], sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    prepared["inputSha256"] = sha256(data.encode()).hexdigest()


def test_version_is_per_request_and_schema_is_closed():
    def respond(request):
        body = loads(request.content)
        envelope = loads(body["input"][0]["content"])
        v2 = "planningVersion" in envelope["preparedInput"]["context"]
        assert envelope == loads(REQUEST if v2 else EVIDENCE)
        assert not body["store"] and not body.get("stream") and "tools" not in body
        prompt = "planner-v2.md" if v2 else "planner.md"
        assert (
            body["instructions"]
            == files("ecommerce_store_qa_agent").joinpath(prompt).read_text(encoding="utf-8").strip()
        )
        fmt = body["text"]["format"]
        assert fmt["type"] == "json_schema" and fmt["strict"] is True
        schema = fmt["schema"]
        assert schema["required"] == ["criteria"]
        for node in [schema, *schema["$defs"].values()]:
            if node["type"] == "object":
                assert node["additionalProperties"] is False
                assert set(node["required"]) == set(node["properties"])
        if not v2:
            assert "ModelScenarioV2" not in schema["$defs"]
            return model_response(loads((FIXTURES / "model-plan.json").read_text(encoding="utf-8")))
        scenario = schema["$defs"]["ModelScenarioV2"]["properties"]
        assert {"checks", "amount", "readiness"} <= scenario.keys()
        assert "sourceIds" not in dumps(schema)
        assert "technicalSourceIds" not in dumps(schema)
        assert "assertions" not in scenario
        assert set(schema["$defs"]["Check"]["required"]) == {"field", "check", "expectedJson"}
        for keyword in ["maxItems", "minItems", "pattern", "minimum", "maximum", "minLength"]:
            assert f'"{keyword}"' not in dumps(schema)
        return model_response(loads(CANDIDATE))

    upstream = Mock(side_effect=respond)
    with agent(upstream) as server:
        for i, payload in enumerate([REQUEST, EVIDENCE, REQUEST], 1):
            result = post_plan(server, payload).json()
            assert result["status"] == "completed"
            assert upstream.call_count == i
            output = loads(result["output"][0]["content"][0]["text"])
            assert output["inputSha256"] == loads(payload)["preparedInput"]["inputSha256"]
            if payload == REQUEST:
                assert output["planningVersion"] == 2
                for scenario in output["criteria"][0]["scenarios"]:
                    assert scenario["sourceIds"] == [f"result{scenario['amount']}"]
                    assert scenario["technicalSourceIds"] == ["contract", f"bdd{scenario['amount']}", "rule"]
                    assert scenario["assertions"] == [
                        f"{c['field']} {c['check']} {c['expectedJson']}" for c in scenario["checks"]
                    ]
            else:
                assert "planningVersion" not in output


@pytest.mark.parametrize(
    ("path", "bad"),
    [
        ("planningVersion", None),
        ("planningVersion", 1),
        ("planningVersion", "2"),
        ("planningVersion", 2.0),
        ("service", "other"),
        ("technicalEvidence.schemaVersion", True),
        ("technicalEvidence.profile", "unknown"),
        ("technicalEvidence.exchangeId", "00000000-0000-0000-0000-000000000005"),
        ("technicalEvidence.snapshotId", "stale"),
        ("technicalEvidence.extra", "unexpected"),
        ("technicalEvidence.contractSourceId", "rule"),
        ("technicalEvidence.rules.0.sourceIds", ["contract"]),
        ("technicalEvidence.cases.0.criterionIndex", 1),
        ("technicalEvidence.cases.0.sourceIds", ["unknown"]),
        ("technicalEvidence.cases.1.sourceIds", ["result0"]),
        ("technicalEvidence.cases.1.amount", 0),
        ("technicalEvidence.cases.0.executionStatus", "failed"),
        ("technicalEvidence.cases.1.status", 200),
        ("technicalEvidence.cases.1.amount", "-1"),
        ("technicalEvidence.cases.1.sourceIds", ["bdd0"]),
        ("technicalEvidence.responses.0.fields.2.type", "integer"),
        ("technicalEvidence.responses.0.fields.2.format", None),
        ("technicalEvidence.responses.0.fields.2.pointer", "/*/name"),
        ("technicalEvidence.parameters.0.required", False),
        ("technicalEvidence.cases", []),
        ("draft.sources.0.bundleSha256", "d" * 64),
    ],
)
def test_inconsistent_v2_input_is_rejected_even_with_matching_hash(path, bad):
    payload = loads(REQUEST)
    node = payload["preparedInput"]["context"]
    *parents, last = path.split(".")
    for key in parents:
        node = node[int(key) if key.isdigit() else key]
    node[last] = bad
    _rehash(payload)
    upstream = Mock()
    with agent(upstream) as server:
        result = post_plan(server, dumps(payload)).json()
    assert result["metadata"]["qa_error_code"] == "invalid_input"
    assert not result["output"]
    upstream.assert_not_called()


def test_reject_duplicate_keys_unpinned_evidence_and_file_edits():
    upstream = Mock()
    with agent(upstream) as server:
        for payload in [
            REQUEST.replace('"planningVersion": 2', '"planningVersion": 1, "planningVersion": 2'),
            REQUEST.replace('"profile":', '"profile":"other","profile":'),
            REQUEST.replace("Positive amount", "Negative amount"),
            REQUEST.replace("Version: 1.1.0", "Version: 1.1.1"),
        ]:
            assert payload != REQUEST
            result = post_plan(server, payload).json()
            assert result["metadata"]["qa_error_code"] == "invalid_input"
    upstream.assert_not_called()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("readiness", "ready"),
        ("technicalSourceIds", ["contract", "bdd0"]),
        ("sourceIds", ["bdd-1"]),
        ("assertions", ["forged"]),
        ("amount", True),
        ("checks", []),
    ],
)
def test_invalid_v2_result_never_returns_a_partial_document(field, value):
    candidate = loads(CANDIDATE)
    candidate["criteria"][0]["scenarios"][0][field] = value
    upstream = Mock(return_value=model_response(candidate))
    with agent(upstream) as server:
        result = post_plan(server, REQUEST).json()
    upstream.assert_called_once()
    assert result["metadata"]["qa_error_code"] in {"plan_mismatch", "invalid_schema"}
    assert not result["output"]


def test_semantic_failure_exposes_only_rule_and_index(caplog):
    candidate = loads(CANDIDATE)
    candidate["criteria"][0]["scenarios"][0]["checks"][3]["expectedJson"] = '"PRIVATE_MODEL_TEXT"'
    upstream = Mock(return_value=model_response(candidate))
    with agent(upstream) as server:
        result = post_plan(server, REQUEST)
    upstream.assert_called_once()
    assert result.json()["metadata"] == {
        "qa_error_code": "plan_mismatch",
        "qa_rule": "problem_value",
        "qa_criterion_index": "0",
    }
    assert "PRIVATE_MODEL_TEXT" not in result.text
    assert not result.json()["output"]
    assert f"qa.agent.failed planId={RUN_ID}" in caplog.text
    assert "qa_rule=problem_value qa_criterion_index=0" in caplog.text
    assert "PRIVATE_MODEL_TEXT" not in caplog.text


def test_schema_diagnostics_do_not_echo_keys_or_values(caplog):
    candidate = loads(CANDIDATE)
    candidate["PRIVATE_KEY"] = "PRIVATE_VALUE"
    with agent(Mock(return_value=model_response(candidate))) as server:
        result = post_plan(server, REQUEST)
    assert result.json()["metadata"]["qa_validation_kind"] == "extra_forbidden"
    assert "qa_error_code=invalid_schema" in caplog.text
    assert "PRIVATE_" not in result.text + caplog.text
