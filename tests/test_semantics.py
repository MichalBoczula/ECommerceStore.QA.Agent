"""Synthetic cross-repository conformance cases. Indices intentionally differ from the demo."""

from copy import deepcopy
from json import dumps, loads
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from ecommerce_store_qa_agent.contracts_v2 import FunctionalPlanV2, PlanningInputV2

FIXTURES = Path(__file__).parent / "fixtures"
type Document = dict[str, Any]


def catalogue() -> tuple[Document, Document]:
    context = loads((FIXTURES / "request-v2.json").read_text())["preparedInput"]["context"]
    candidate = loads((FIXTURES / "model-plan-v2.json").read_text())
    for scenario in candidate["criteria"][0]["scenarios"]:
        scenario["sourceIds"] = [f"result{scenario['amount']}"]
        scenario["technicalSourceIds"] = ["contract", f"bdd{scenario['amount']}", "rule"]
    draft = context["draft"]
    criteria = draft["process"]["acceptanceCriteria"]
    cases = context["technicalEvidence"]["cases"]
    for i, outcome in enumerate(["safe error", "empty list", "phones in order"], 1):
        status = 500 if i == 1 else 200
        ref = f"history{i}"
        bdd = f"example{i}"
        criteria.append({**criteria[0], "sourceIds": [ref], "then": outcome})
        for original, key, path in [
            (2, ref, f"allure-results/{ref}-result.json"),
            (3, bdd, f"bdd/test.feature#case-{i}"),
        ]:
            draft["sources"].append({**draft["sources"][original], "id": key, "path": path})
        facts = (
            [
                {"key": k, "value": v}
                for k, v in [
                    ("StatusCode", "500"),
                    ("ContentType", "application/problem+json"),
                    ("Code", "internal_error"),
                ]
            ]
            if i == 1
            else []
        )
        for j, key in enumerate([ref, bdd]):
            cases.append(
                {
                    **cases[j],
                    "criterionIndex": i,
                    "amount": 2,
                    "status": status,
                    "sourceIds": [key],
                    "facts": facts if j else [],
                }
            )
        if i == 1:
            candidate["criteria"].append(
                {
                    "criterionIndex": i,
                    "status": "blocked",
                    "scenarios": [],
                    "gaps": ["500 application/problem+json internal_error requires a test double and history observer"],
                }
            )
            continue
        scenario = deepcopy(candidate["criteria"][0]["scenarios"][0])
        checks: list[tuple[str, str, object]] = [("status", "equals", 200), ("mediaType", "equals", "application/json")]
        if i == 2:
            checks.append(("body", "equals", list[str]()))
        else:
            rows = [[name, str(UUID(int=n)), f"{n}.jpg"] for n, name in enumerate(["A", "A", "B"], 1)]
            checks.extend(
                [
                    ("body", "length", 3),
                    ("body", "sequence", {"fields": ["/name", "/id", "/mainPhoto"], "rows": rows}),
                    ("/0/id", "uuid", None),
                    ("/1/name", "non-empty", None),
                ]
            )
        scenario.update(
            scenarioId=f"case{i}",
            title=outcome,
            then=outcome,
            amount=3,
            expectedStatus=200,
            given="Empty isolated catalogue" if i == 2 else "Seed four active phones and one earlier inactive phone",
            when="GET /mobile-phones?amount=3",
            sourceIds=[ref],
            technicalSourceIds=["contract", bdd],
            checks=[
                dict(field=f, check=op, expectedJson=dumps(v, sort_keys=True, separators=(",", ":")))
                for f, op, v in checks
            ],
        )
        candidate["criteria"].append(dict(criterionIndex=i, status="proposed", scenarios=[scenario], gaps=[]))
    return context, candidate


@pytest.mark.parametrize(
    ("path", "bad"),
    [
        ("rows.0.1", 201),
        ("rows.0.1", "201"),
        ("rows.0", ["A"]),
        ("fields.2", "/photoUrl"),
        ("fields.1", "/name"),
        ("rows.2.0", "A"),
        ("rows.1.1", str(UUID(int=1))),
        ("checks.0.expectedJson", "201"),
        ("checks.1.expectedJson", '"text/plain"'),
        ("checks.2.expectedJson", "3.0"),
        ("checks.4.field", "/0/photoUrl"),
        ("checks.4.field", "/3/id"),
        ("checks.4.field", "/0/mainPhoto"),
        ("checks.4.expectedJson", "true"),
        ("checks.5.field", "/*/name"),
        ("checks.5", {"field": "status", "check": "equals", "expectedJson": "200"}),
        ("checks.5", {"field": "/1/name", "check": "equals", "expectedJson": '"B"'}),
    ],
)
def test_ordered_checks(path: str, bad: object) -> None:
    context, candidate = catalogue()
    validate(context, candidate)
    scenario = candidate["criteria"][3]["scenarios"][0]
    seq = loads(scenario["checks"][3]["expectedJson"])
    node = seq if not path.startswith("checks") else scenario
    *parents, last = path.split(".")
    for key in parents:
        node = node[int(key) if key.isdigit() else key]
    node[int(last) if last.isdigit() else last] = bad
    scenario["checks"][3]["expectedJson"] = dumps(seq, sort_keys=True, separators=(",", ":"))
    with pytest.raises(ValueError):
        validate(context, candidate)


def test_missing_fact_requires_partial_without_invented_code() -> None:
    context, candidate = catalogue()
    facts = context["technicalEvidence"]["cases"][1]["facts"]
    facts[:] = [f for f in facts if f["key"] != "Code"]
    with pytest.raises(ValueError):
        validate(context, candidate)
    del candidate["criteria"][0]["scenarios"][0]["checks"][3]
    candidate["criteria"][0]["gaps"].append("No error code evidence")
    validate(context, candidate)


@pytest.mark.parametrize(
    "case", ["blocked", "empty", "failure", "variant", "false_success", "bare", "ready", "rule", "amount"]
)
def test_profile_coverage(case: str) -> None:
    context, candidate = catalogue()
    rejection, failure, empty, _ = candidate["criteria"]
    scenario = rejection["scenarios"][0]
    if case == "blocked":
        for criterion in candidate["criteria"]:
            criterion.update(status="blocked", scenarios=[], gaps=failure["gaps"])
    elif case == "empty":
        empty["scenarios"][0]["checks"][-1]["expectedJson"] = "[1]"
    elif case == "failure":
        failure["gaps"] = ["unknown"]
    elif case == "variant":
        scenario["sourceIds"] = ["result0"]
    elif case == "false_success":
        scenario["expectedStatus"] = 200
    elif case == "bare":
        scenario["checks"] = scenario["checks"][:2]
    elif case == "ready":
        scenario["readiness"] = "ready"
    elif case == "rule":
        scenario["technicalSourceIds"].remove("rule")
    else:
        scenario["when"] = "GET /mobile-phones?amount=0"
    with pytest.raises(ValueError):
        validate(context, candidate)


def validate(context: Document, candidate: Document) -> None:
    plan = FunctionalPlanV2.model_validate(dict(inputSha256="a" * 64, planningVersion=2, **candidate))
    plan.validate_against(PlanningInputV2.model_validate_json(dumps(context)))


def test_missing_table_keeps_only_supported_variant_with_gap() -> None:
    context, candidate = catalogue()
    ev = context["technicalEvidence"]
    ev["cases"] = [c for c in ev["cases"] if c["amount"] != 0]
    ev["gaps"] = [dict(criterionIndex=0, code="unlinked_case", detail="Missing BDD for zero")]
    rejection = candidate["criteria"][0]
    rejection["scenarios"].pop()
    rejection["gaps"].append("No BDD table for zero")
    validate(context, candidate)
    rejection["scenarios"][0]["sourceIds"].append("result0")
    with pytest.raises(ValueError):
        validate(context, candidate)
