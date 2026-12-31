"""Products browse planning wire format, aligned with QA API a9b34e7."""

from collections import Counter
from json import dumps, loads
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, computed_field, field_validator, model_validator

from .contracts import (
    Cited,
    CriterionFields,
    E2EModel,
    PlanFields,
    PlanningInput,
    PlanRequestEnvelope,
    PreparedInput,
    ScenarioFields,
    Text,
)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def _invalid_constant(_: str) -> None:
    raise ValueError("Non-finite JSON value")


def _parse(text: str) -> object:
    return loads(text, object_pairs_hook=_unique, parse_constant=_invalid_constant)


def _canonical(value: object) -> str:
    return dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


type Amount = Annotated[int, Field(ge=-(2**31), le=2**31 - 1)]


class Parameter(E2EModel):
    name: Literal["amount"]
    location: Literal["query"] = Field(alias="in")
    required: bool
    type: Literal["integer"]
    format: Literal["int32"]


class SchemaField(E2EModel):
    pointer: str
    type: Literal["array", "object", "integer", "string"]
    format: str | None
    required: bool


class Reply(E2EModel):
    status: int
    media_type: Text
    fields: list[SchemaField] = Field(min_length=1)


class Rule(Cited):
    field: Text
    description: Text


class Fact(E2EModel):
    key: Text
    value: Text


class Case(Cited):
    criterion_index: int = Field(ge=0)
    kind: Literal["bdd", "allure"]
    amount: Amount
    status: int
    execution_status: Literal["passed"] | None
    facts: list[Fact]


class Gap(E2EModel):
    criterion_index: int = Field(ge=0)
    code: Literal["unlinked_case", "conflicting_case"]
    detail: Text


class TechnicalEvidence(E2EModel):
    schema_version: Literal[1]
    profile: Literal["products.browse.v1"]
    exchange_id: UUID
    snapshot_id: Text
    contract_source_id: Text
    parameters: list[Parameter] = Field(min_length=1, max_length=1)
    responses: list[Reply]
    rules: list[Rule]
    cases: list[Case]
    gaps: list[Gap]

    @field_validator("schema_version", mode="before")
    @classmethod
    def exact_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("Invalid technical evidence version")
        return value

    @model_validator(mode="after")
    def check_schema(self) -> Self:
        if not self.parameters[0].required or sorted(r.status for r in self.responses) != [200, 400, 500]:
            raise ValueError("Invalid browse contract")
        for reply in self.responses:
            fields = {f.pointer: f for f in reply.fields}
            if len(fields) != len(reply.fields):
                raise ValueError("Duplicate response field")
            if reply.status == 200:
                media = "application/json"
                expected = {
                    "": "array",
                    "/*": "object",
                    "/*/id": "string",
                    "/*/name": "string",
                    "/*/mainPhoto": "string",
                }
            else:
                media = "application/problem+json"
                expected = {
                    "": "object",
                    "/code": "string",
                    "/status": "integer",
                    "/errors": "array",
                    "/errors/*": "object",
                    "/errors/*/entity": "string",
                    "/errors/*/message": "string",
                    "/errors/*/name": "string",
                    "/missingProperties": "array",
                    "/missingProperties/*": "string",
                    "/title": "string",
                    "/detail": "string",
                    "/traceId": "string",
                }
            if reply.media_type != media or {p: f.type for p, f in fields.items()} != expected:
                raise ValueError("Unexpected response schema")
            if reply.status == 200 and fields["/*/id"].format != "uuid":
                raise ValueError("Expected UUID identifier")
        if len(_canonical(self.model_dump(mode="json", by_alias=True)).encode()) > 64 * 1024:
            raise ValueError("Oversized technical evidence")
        return self


class PlanningInputV2(PlanningInput):
    planning_version: Literal[2]
    technical_evidence: TechnicalEvidence

    @model_validator(mode="after")
    def check_evidence(self) -> Self:
        ev = self.technical_evidence
        if (
            (self.service, self.method, self.path) != ("products", "GET", "/mobile-phones")
            or ev.snapshot_id != self.draft.snapshot_id
            or ev.exchange_id != self.draft.evidence_exchange_id
        ):
            raise ValueError("Invalid operation pins")
        sources = {s.id: s.path for s in self.draft.sources}
        if (
            sources.get(ev.contract_source_id) != "sources/openapi.json#/paths/~1mobile-phones/get"
            or len({(s.commit_sha, s.bundle_sha256) for s in self.draft.sources}) != 1
        ):
            raise ValueError("Invalid contract provenance")
        for rule in ev.rules:
            if (
                rule.field.casefold() != "amount"
                or len(set(rule.source_ids)) != len(rule.source_ids)
                or any(not sources.get(r, "").startswith("sources/validation-policies.json#") for r in rule.source_ids)
            ):
                raise ValueError("Invalid rule reference")
        criteria = self.draft.process.acceptance_criteria
        if any(g.criterion_index >= len(criteria) for g in ev.gaps):
            raise ValueError("Unknown gap criterion")
        pairs = Counter()
        used = set()
        for case in ev.cases:
            idx = case.criterion_index
            if idx >= len(criteria) or len(case.source_ids) != 1:
                raise ValueError("Invalid case reference")
            ref = case.source_ids[0]
            path = sources.get(ref, "")
            if (idx, ref) in used or case.status not in ({400} if case.amount <= 0 else {200, 500}):
                raise ValueError("Duplicate case or inconsistent status")
            used.add((idx, ref))
            if case.kind == "allure":
                if (
                    ref not in criteria[idx].source_ids
                    or not path.startswith("allure-results/")
                    or not path.endswith("-result.json")
                    or case.execution_status != "passed"
                    or case.facts
                ):
                    raise ValueError("Unrelated historical result")
            else:
                if not path.startswith("bdd/") or ".feature#case-" not in path or case.execution_status is not None:
                    raise ValueError("Invalid BDD reference")
                facts = {f.key: f.value for f in case.facts}
                if len(facts) != len(case.facts) or (case.status == 200 and facts):
                    raise ValueError("Invalid BDD facts")
                if case.status != 200 and (
                    facts.get("StatusCode") != str(case.status)
                    or facts.get("ContentType") != "application/problem+json"
                ):
                    raise ValueError("Inconsistent problem evidence")
            pairs[idx, case.amount, case.status] += 1 if case.kind == "allure" else -1
        if any(pairs.values()):
            raise ValueError("Unpaired BDD and historical evidence")
        if {c.criterion_index for c in ev.cases} | {g.criterion_index for g in ev.gaps} != set(range(len(criteria))):
            raise ValueError("Missing evidence or gap")
        return self


class PreparedInputV2(PreparedInput):
    context: PlanningInputV2


class PlanRequestEnvelopeV2(PlanRequestEnvelope):
    prepared_input: PreparedInputV2


def parse_request(payload: str) -> PlanRequestEnvelope:
    # Preserve strict JSON parsing of UUIDs and tuples while rejecting duplicate keys at every depth.
    raw = _parse(payload)
    if not isinstance(raw, dict) or not isinstance(raw.get("preparedInput"), dict):
        raise ValueError("Missing prepared input")
    context = raw["preparedInput"].get("context")
    if not isinstance(context, dict):
        raise ValueError("Missing planning context")
    if "planningVersion" not in context:
        return PlanRequestEnvelope.model_validate_json(payload)
    if type(context["planningVersion"]) is not int or context["planningVersion"] != 2:
        raise ValueError("Unsupported planning version")
    return PlanRequestEnvelopeV2.model_validate_json(payload)


class Check(E2EModel):
    field: Text
    check: Literal["equals", "uuid", "non-empty", "length", "max-length", "sequence"]
    expected_json: Text

    @field_validator("expected_json")
    @classmethod
    def normalize(cls, value: str) -> str:
        if len(value.encode()) > 4096:
            raise ValueError("Expected JSON too large")
        canonical = _canonical(_parse(value))
        if len(canonical.encode()) > 4096:
            raise ValueError("Canonical expected JSON too large")
        return canonical


class ScenarioV2(ScenarioFields):
    amount: Amount
    technical_source_ids: list[Text] = Field(min_length=1)
    readiness: Literal["ready", "requires_fixture"]
    checks: list[Check] = Field(min_length=1, max_length=32)

    @computed_field
    @property
    def assertions(self) -> list[str]:
        return [f"{c.field} {c.check} {c.expected_json}" for c in self.checks]


class CriterionPlanV2(CriterionFields[ScenarioV2]):
    pass


class ModelPlanV2(E2EModel):
    criteria: list[CriterionPlanV2] = Field(min_length=1)

    @classmethod
    def parse_candidate(cls, text: str) -> Self:
        return cls.model_validate(_parse(text))


class FunctionalPlanV2(PlanFields[CriterionPlanV2]):
    planning_version: Literal[2]

    def validate_against(self, context: PlanningInput) -> None:
        super().validate_against(context)
        if not isinstance(context, PlanningInputV2):
            raise ValueError("Missing technical evidence")
        ev = context.technical_evidence
        for item in self.criteria:
            for scenario in item.scenarios:
                allowed = {ev.contract_source_id}
                for case in ev.cases:
                    if case.criterion_index != item.criterion_index or case.status != scenario.expected_status:
                        continue
                    if case.status == 200 or case.amount == scenario.amount:
                        allowed.update(case.source_ids)
                if scenario.expected_status == 400:
                    for rule in ev.rules:
                        allowed.update(rule.source_ids)
                refs = set(scenario.technical_source_ids)
                if (
                    len(refs) != len(scenario.technical_source_ids)
                    or ev.contract_source_id not in refs
                    or not refs <= allowed
                    or scenario.readiness != "requires_fixture"
                    or not scenario.fixtures
                ):
                    raise ValueError("Invalid technical references or fixture readiness")
