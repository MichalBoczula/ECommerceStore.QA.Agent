"""Deterministic products.browse.v1 checks. No external lookups or model retries."""

import re
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

from .contracts_v2 import parse_unique_json

if TYPE_CHECKING:
    from .contracts_v2 import Case, CriterionPlanV2, FunctionalPlanV2, PlanningInputV2, Reply, ScenarioV2


class Mismatch(ValueError):
    def __init__(self, rule: str, index: int):
        self.rule = rule
        self.index = index
        super().__init__(rule)


class Sequence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    fields: list[str]
    rows: list[list[str]]


type Checks = dict[tuple[str, str], object]
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_FACTS = {
    "StatusCode": ("/status", "equals"),
    "Code": ("/code", "equals"),
    "ErrorCount": ("/errors", "length"),
    "MissingPropertiesCount": ("/missingProperties", "length"),
    "ErrorEntity": ("/errors/0/entity", "equals"),
    "ErrorName": ("/errors/0/name", "equals"),
    "ErrorMessage": ("/errors/0/message", "equals"),
    "Title": ("/title", "equals"),
    "Detail": ("/detail", "equals"),
}


def _sequence(raw: object, reply: Reply, amount: int, index: int) -> Sequence:
    try:
        seq = Sequence.model_validate(raw)
    except ValueError:
        raise Mismatch("sequence_shape", index) from None
    if (
        len(seq.fields) != 3
        or set(seq.fields) != {"/id", "/name", "/mainPhoto"}
        or len(seq.rows) != amount
        or amount < 3
        or any(len(row) != 3 for row in seq.rows)
    ):
        raise Mismatch("sequence_shape", index)
    schema = {f.pointer: f for f in reply.fields}
    for path in seq.fields:
        field = schema.get("/*" + path)
        if not field or field.type != "string" or (path == "/id" and field.format != "uuid"):
            raise Mismatch("sequence_schema", index)
    names = [row[seq.fields.index("/name")] for row in seq.rows]
    photos = [row[seq.fields.index("/mainPhoto")] for row in seq.rows]
    ids = [row[seq.fields.index("/id")].lower() for row in seq.rows]
    if (
        any(not _UUID.fullmatch(uid) for uid in ids)
        or len(set(ids)) != amount
        or len(set(photos)) != amount
        or any(not v.strip() for v in names + photos)
        or not 1 < len(set(names)) < amount
        or names != sorted(names)
    ):
        raise Mismatch("ordered_fixture", index)
    # Compare only the controlled suffix of same-prefix UUIDs within a name tie.
    for i in range(1, amount):
        if names[i] == names[i - 1] and (ids[i][:-12] != ids[i - 1][:-12] or ids[i] <= ids[i - 1]):
            raise Mismatch("tie_order", index)
    return seq


def _ordered(checks: Checks, reply: Reply, amount: int, index: int) -> None:
    if checks.pop(("body", "length"), None) != amount:
        raise Mismatch("page_length", index)
    seq = _sequence(checks.pop(("body", "sequence"), None), reply, amount, index)
    for (field, op), value in checks.items():
        if (field, op) == ("body", "max-length") and value == amount:
            continue
        match = re.fullmatch(r"/(0|[1-9][0-9]*)(/id|/name|/mainPhoto)", field)
        if not match or len(match[1]) > 10 or int(match[1]) >= amount:
            raise Mismatch("item_pointer", index)
        cell = seq.rows[int(match[1])][seq.fields.index(match[2])]
        if (
            (op == "equals" and value == cell)
            or (op == "uuid" and value is None and match[2] == "/id")
            or (op == "non-empty" and value is None and cell)
        ):
            continue
        raise Mismatch("item_check", index)


def _problem(checks: Checks, reply: Reply, case: Case, index: int) -> None:
    schema = {f.pointer: f for f in reply.fields}
    for fact in case.facts:
        if fact.key not in _FACTS:
            continue
        key = _FACTS[fact.key]
        field = schema.get(key[0].replace("/0/", "/*/"))
        if not field or field.type != (
            "array" if key[1] == "length" else "integer" if fact.key == "StatusCode" else "string"
        ):
            raise Mismatch("problem_schema", index)
        value = checks.pop(key, None)
        if field.type == "string":
            if value != fact.value:
                raise Mismatch("problem_value", index)
        elif type(value) is not int or value < 0 or str(value) != fact.value:
            raise Mismatch("problem_count", index)
    if checks:
        raise Mismatch("unsupported_problem_check", index)


def _checks(s: ScenarioV2, reply: Reply, kind: str, case: Case, index: int) -> None:
    checks: Checks = {}
    for c in s.checks:
        key = (c.field, c.check)
        value = parse_unique_json(c.expected_json)
        if key in checks:
            raise Mismatch("duplicate_check", index)
        if c.check in {"length", "max-length"} and (type(value) is not int or value < 0):
            raise Mismatch("length_type", index)
        checks[key] = value
    status = checks.pop(("status", "equals"), None)
    if (
        type(status) is not int
        or status != reply.status
        or checks.pop(("mediaType", "equals"), None) != reply.media_type
    ):
        raise Mismatch("response_contract", index)
    if kind == "reject":
        _problem(checks, reply, case, index)
    elif kind == "ordered":
        _ordered(checks, reply, s.amount, index)
    elif checks != {("body", "equals"): []}:
        raise Mismatch("empty_body", index)


def _kind(context: PlanningInputV2, index: int, cases: list[Case]) -> str:
    statuses = {c.status for c in cases}
    if statuses == {400}:
        return "reject"
    if statuses == {500}:
        return "failure"
    if statuses == {200} and len(cases) == 1:
        # Projected 200 tables contain no rows. Use the linked BA outcome, never the BA index.
        outcome = context.draft.process.acceptance_criteria[index].then.casefold()
        empty = bool(re.search(r"(?<!non-)\bempty\b", outcome))
        ordered = bool(re.search(r"\b(order|ordered|sorted)\b", outcome))
        if empty != ordered:
            return "empty" if empty else "ordered"
    return "ambiguous"


def _criterion(item: CriterionPlanV2, context: PlanningInputV2) -> None:
    index = item.criterion_index
    ev = context.technical_evidence
    cases = [c for c in ev.cases if c.criterion_index == index]
    bdd = [c for c in cases if c.kind == "bdd"]
    kind = _kind(context, index, bdd)
    if kind in {"ambiguous", "failure"}:
        if item.status != "blocked":
            raise Mismatch("blocked_required", index)
        if kind == "failure":
            details = " ".join(item.gaps)
            required = {"500", *(f.value for c in bdd for f in c.facts if f.key in {"ContentType", "Code"})}
            if any(value not in details for value in required):
                raise Mismatch("failure_gap", index)
        return
    if item.status == "blocked" or (
        item.status != "partial" and (kind == "reject" or any(g.criterion_index == index for g in ev.gaps))
    ):
        raise Mismatch("case_coverage", index)
    if kind == "reject" and {s.amount for s in item.scenarios} != {c.amount for c in bdd}:
        raise Mismatch("amount_coverage", index)
    variants = {source.id for source in context.draft.sources if source.path.startswith(("allure-results/", "bdd/"))}
    for s in item.scenarios:
        if s.readiness != "requires_fixture" or not s.fixtures:
            raise Mismatch("fixture_required", index)
        if s.when != f"GET /mobile-phones?amount={s.amount}":
            raise Mismatch("request_amount", index)
        matches = [
            c
            for c in bdd
            if c.status == s.expected_status and (c.amount == s.amount if kind == "reject" else s.amount > 0)
        ]
        if len(matches) != 1:
            raise Mismatch("case_variant", index)
        case = matches[0]
        historical = {
            ref
            for c in cases
            if c.kind == "allure" and c.amount == case.amount and c.status == case.status
            for ref in c.source_ids
        }
        refs = set(s.source_ids)
        if not historical or len(refs) != len(s.source_ids) or refs & variants != historical:
            raise Mismatch("historical_variant", index)
        expected = {ev.contract_source_id, *case.source_ids}
        if kind == "reject":
            expected.update(ref for rule in ev.rules for ref in rule.source_ids)
        if len(s.technical_source_ids) != len(expected) or set(s.technical_source_ids) != expected:
            raise Mismatch("technical_variant", index)
        reply = next((r for r in ev.responses if r.status == case.status), None)
        if not reply:
            raise Mismatch("missing_response", index)
        _checks(s, reply, kind, case, index)


def validate_semantics(plan: FunctionalPlanV2, context: PlanningInputV2) -> None:
    for item in plan.criteria:
        _criterion(item, context)
