"""Offline KAN-70 regression using synthetic BA, BDD and historical Allure IDs."""

from json import dumps, loads
from unittest.mock import Mock

import pytest
from test_hosted_agent import agent, model_response, post_plan
from test_planning_v2 import REQUEST, _rehash
from test_semantics import catalogue

from ecommerce_store_qa_agent.contracts_v2 import FunctionalPlanV2, PlanningInputV2
from ecommerce_store_qa_agent.semantics import Mismatch


def kan70():
    context, candidate = catalogue()
    context["jiraIssueKey"] = "KAN-70"
    process = context["draft"]["process"]
    # Reorder the shared semantic fixture to the BA order. Keep the candidate
    # in a different order to catch positional binding.
    order = [3, 2, 0, 1]
    criteria = [process["acceptanceCriteria"][i] for i in order]
    process["acceptanceCriteria"] = criteria
    criteria[0]["sourceIds"].insert(0, "contract")
    criteria[0]["then"] = "Return active phones in name and ID order, including each main photo."
    criteria[1]["then"] = "Return HTTP 200 with an empty list."
    criteria[2]["then"] = "Return a 400 validation problem and leave catalogue and history unchanged."
    criteria[3]["then"] = "Return a safe HTTP 500 problem and leave catalogue and history unchanged."
    cases = context["technicalEvidence"]["cases"]
    for case in cases:
        index = order.index(case["criterionIndex"])
        case["criterionIndex"] = index
        if index != 2:
            case["amount"] = {0: 2, 1: 3, 3: 1}[index]
    for item in candidate["criteria"]:
        item["criterionIndex"] = order.index(item["criterionIndex"])
        for scenario in item["scenarios"]:
            del scenario["sourceIds"]
            del scenario["technicalSourceIds"]
    payload = loads(REQUEST)
    payload["preparedInput"]["context"] = context
    _rehash(payload)
    return payload, candidate


def generate(payload, candidate):
    upstream = Mock(return_value=model_response(candidate))
    with agent(upstream) as server:
        result = post_plan(server, dumps(payload)).json()
    upstream.assert_called_once()
    return result


@pytest.mark.parametrize("reverse", [False, True])
def test_kan70_all_four_criteria(reverse):
    payload, candidate = kan70()
    context = payload["preparedInput"]["context"]
    if reverse:
        context["technicalEvidence"]["cases"].reverse()
        for criterion in context["draft"]["process"]["acceptanceCriteria"]:
            criterion["sourceIds"].reverse()
        candidate["criteria"].reverse()
        _rehash(payload)
    result = generate(payload, candidate)
    assert result["status"] == "completed"
    plan = loads(result["output"][0]["content"][0]["text"])
    assert plan["inputSha256"] == payload["preparedInput"]["inputSha256"]
    assert plan["planningVersion"] == 2
    items = {item["criterionIndex"]: item for item in plan["criteria"]}
    assert sorted(items) == [0, 1, 2, 3]
    for index, bdd in [(0, "example3"), (1, "example2")]:
        (scenario,) = items[index]["scenarios"]
        assert scenario["amount"] == 3 and scenario["expectedStatus"] == 200
        assert scenario["sourceIds"] == [f"history{3 - index}"]
        assert scenario["technicalSourceIds"] == ["contract", bdd]
    assert items[2]["status"] == "partial"
    assert {s["amount"]: s["sourceIds"] for s in items[2]["scenarios"]} == {-1: ["result-1"], 0: ["result0"]}
    assert {s["amount"]: s["technicalSourceIds"] for s in items[2]["scenarios"]} == {
        -1: ["contract", "bdd-1", "rule"],
        0: ["contract", "bdd0", "rule"],
    }
    assert items[3]["status"] == "blocked" and not items[3]["scenarios"]
    assert "internal_error" in items[3]["gaps"][0]


@pytest.mark.parametrize(
    ("index", "rule"),
    [
        (0, "case_variant"),
        (1, "empty_body"),
        (2, "case_variant"),
        (3, "failure_gap"),
    ],
)
def test_kan70_never_repairs_invalid_model_choices(index, rule, caplog):
    payload, candidate = kan70()
    item = next(i for i in candidate["criteria"] if i["criterionIndex"] == index)
    if index == 0:
        item["scenarios"][0]["expectedStatus"] = 400
    elif index == 1:
        item["scenarios"][0]["checks"][-1]["expectedJson"] = "[1]"
    elif index == 2:
        item["scenarios"][0]["expectedStatus"] = 200
    else:
        item["gaps"] = ["PRIVATE_DETAIL"]
    result = generate(payload, candidate)
    assert result["status"] == "failed" and not result["output"]
    meta = result["metadata"]
    assert meta["qa_rule"] == rule and meta["qa_criterion_index"] == str(index)
    if index in (0, 2):
        reason = "no_match"
        assert meta["qa_binding_reason"] == reason
        assert f"qa_binding_reason={reason}" in caplog.text
    assert "PRIVATE_DETAIL" not in dumps(result) + caplog.text


def test_ambiguous_positive_evidence_cannot_be_chosen_by_position():
    payload, candidate = kan70()
    context = payload["preparedInput"]["context"]
    cases = context["technicalEvidence"]["cases"]
    # Link a second valid historical/BDD pair to the ordered criterion.
    context["draft"]["process"]["acceptanceCriteria"][0]["sourceIds"].append("history2")
    cases.extend([{**c, "criterionIndex": 0} for c in cases if c["criterionIndex"] == 1])
    _rehash(payload)
    result = generate(payload, candidate)
    assert not result["output"]
    assert result["metadata"]["qa_binding_reason"] == "ambiguous_match"
    assert result["metadata"]["qa_criterion_index"] == "0"


@pytest.mark.parametrize("ids", [["contract"], ["contract", "example3", "rule"], ["example3", "example3"]])
def test_final_plan_still_rejects_tampered_technical_sources(ids):
    context, document = catalogue()
    document["criteria"][3]["scenarios"][0]["technicalSourceIds"] = ids
    plan = FunctionalPlanV2.model_validate(dict(inputSha256="a" * 64, planningVersion=2, **document))
    with pytest.raises(Mismatch, match="technical_variant"):
        plan.validate_against(PlanningInputV2.model_validate_json(dumps(context)))


def test_rejection_rules_are_sorted_unique_and_excluded_from_positive_cases():
    payload, candidate = kan70()
    context = payload["preparedInput"]["context"]
    sources = context["draft"]["sources"]
    sources.append({**sources[1], "id": "another-rule", "path": "sources/validation-policies.json#/1"})
    rules = context["technicalEvidence"]["rules"]
    rules.append({**rules[0], "sourceIds": ["rule", "another-rule"]})
    _rehash(payload)
    result = generate(payload, candidate)
    plan = loads(result["output"][0]["content"][0]["text"])
    for item in plan["criteria"]:
        for scenario in item["scenarios"]:
            expected = ["another-rule", "rule"] if item["criterionIndex"] == 2 else []
            assert scenario["technicalSourceIds"][2:] == expected


def test_model_cannot_supply_even_correct_technical_ids():
    payload, candidate = kan70()
    candidate["criteria"][0]["scenarios"][0]["technicalSourceIds"] = ["contract", "bdd-1", "rule"]
    result = generate(payload, candidate)
    assert not result["output"]
    assert result["metadata"]["qa_error_code"] == "invalid_schema"
    assert result["metadata"]["qa_validation_kind"] == "extra_forbidden"


@pytest.mark.parametrize("ids", [["history3"], ["contract"], ["history2"], ["history3", "history3"]])
def test_model_cannot_supply_ba_citations(ids):
    payload, candidate = kan70()
    ordered = next(i for i in candidate["criteria"] if i["criterionIndex"] == 0)
    ordered["scenarios"][0]["sourceIds"] = ids
    result = generate(payload, candidate)
    assert not result["output"]
    assert result["metadata"]["qa_error_code"] == "invalid_schema"
    assert result["metadata"]["qa_validation_kind"] == "extra_forbidden"


@pytest.mark.parametrize(
    ("refs", "reason"), [(["contract"], "wrong_history"), (["history3", "history3"], "duplicate_source")]
)
def test_ac0_final_plan_checks_history_even_when_ba_allows_contract(refs, reason):
    payload, candidate = kan70()
    result = generate(payload, candidate)
    output = loads(result["output"][0]["content"][0]["text"])
    for item in output["criteria"]:
        for scenario in item["scenarios"]:
            del scenario["assertions"]
            if item["criterionIndex"] == 0:
                scenario["sourceIds"] = refs
    plan = FunctionalPlanV2.model_validate(output)
    with pytest.raises(Mismatch, match="historical_variant") as exc:
        plan.validate_against(PlanningInputV2.model_validate_json(dumps(payload["preparedInput"]["context"])))
    assert exc.value.reason == reason


def test_unpaired_history_fails_before_model_call():
    payload, _ = kan70()
    cases = payload["preparedInput"]["context"]["technicalEvidence"]["cases"]
    cases.remove(next(c for c in cases if c["criterionIndex"] == 0 and c["kind"] == "allure"))
    _rehash(payload)
    upstream = Mock()
    with agent(upstream) as server:
        result = post_plan(server, dumps(payload)).json()
    upstream.assert_not_called()
    assert result["metadata"]["qa_error_code"] == "invalid_input"
    assert not result["output"]
