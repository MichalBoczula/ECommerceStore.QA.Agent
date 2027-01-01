from asyncio import timeout
from dataclasses import dataclass
from importlib.resources import files
from os import getenv
from typing import Any, Literal

from azure.core.exceptions import AzureError
from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI, OpenAIError
from openai.types.responses import Response
from opentelemetry.trace import Span, StatusCode, get_tracer
from pydantic import ValidationError

from .contracts import FunctionalPlan, ModelPlan, PlanRequestEnvelope
from .contracts_v2 import FunctionalPlanV2, ModelPlanV2, PlanRequestEnvelopeV2, parse_request
from .semantics import Mismatch, bind_evidence

tracer = get_tracer(__name__)
MODEL_TIMEOUT_SECONDS = 105.0
type IncompleteReason = Literal["max_output_tokens", "content_filter"]


class PlanError(Exception):
    def __init__(
        self,
        code: str,
        *,
        mismatch: Mismatch | None = None,
        incomplete_reason: IncompleteReason | None = None,
        validation_kind: str | None = None,
        provider_status: int | None = None,
    ) -> None:
        self.code = code
        self.validation_kind = validation_kind
        self.provider_status = provider_status
        self.mismatch = mismatch
        self.incomplete_reason = incomplete_reason
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class PlanResult:
    plan: FunctionalPlan | FunctionalPlanV2
    model: str


def _mark_failed(span: Span, code: str) -> None:
    span.set_attribute("qa.error_code", code)
    span.set_status(StatusCode.ERROR)


def _provider_schema(node: dict[str, Any]) -> None:
    # Keep provider constraints portable across Foundry models. Pydantic enforces bounds locally.
    for key in ("pattern", "minLength", "minimum", "maximum", "minItems", "maxItems"):
        node.pop(key, None)
    for child in node.values():
        if isinstance(child, dict):
            _provider_schema(child)


class PlanWorkflow:
    def __init__(self, client: AsyncOpenAI, model: str, max_output_tokens: int) -> None:
        self._client = client
        self.model = model
        self._max_output_tokens = max_output_tokens
        package = files("ecommerce_store_qa_agent")
        self._planners = {}
        for version, filename, model_type in ((1, "planner.md", ModelPlan), (2, "planner-v2.md", ModelPlanV2)):
            schema = model_type.model_json_schema(by_alias=True, mode="validation")
            _provider_schema(schema)
            self._planners[version] = (package.joinpath(filename).read_text(encoding="utf-8").strip(), schema)

    async def generate(self, payload: str, run_id: str | None) -> PlanResult:
        with tracer.start_as_current_span(
            "qa.generate_plan", record_exception=False, set_status_on_exception=False
        ) as span:
            if run_id is not None:
                span.set_attribute("qa.run_id", run_id)
            for attribute, env_var in (
                ("gen_ai.agent.name", "FOUNDRY_AGENT_NAME"),
                ("qa.agent_version", "FOUNDRY_AGENT_VERSION"),
            ):
                if value := getenv(env_var):
                    span.set_attribute(attribute, value)
            span.set_attribute("gen_ai.request.model", self.model)

            try:
                request = parse_request(payload)
            except ValueError, RecursionError:
                _mark_failed(span, "invalid_input")
                raise PlanError("invalid_input") from None
            try:
                response = await self._call_model(request)
                plan = self._validate_plan(response.output_text, request)
            except PlanError as error:
                _mark_failed(span, error.code)
                raise

            span.set_attribute("qa.outcome", "plan_generated")
            span.set_status(StatusCode.OK)
            return PlanResult(plan=plan, model=response.model)

    async def _call_model(self, request: PlanRequestEnvelope) -> Response:
        with tracer.start_as_current_span(
            "qa.model_call", record_exception=False, set_status_on_exception=False
        ) as span:
            span.set_attribute("gen_ai.request.model", self.model)
            version = 2 if isinstance(request, PlanRequestEnvelopeV2) else 1
            instructions, schema = self._planners[version]
            span.set_attribute("qa.planning_version", version)
            span.set_attribute("qa.model_timeout_seconds", MODEL_TIMEOUT_SECONDS)
            try:
                async with timeout(MODEL_TIMEOUT_SECONDS):
                    response = await self._client.responses.create(
                        model=self.model,
                        instructions=instructions,
                        text={
                            "format": {
                                "type": "json_schema",
                                "name": "functional_test_plan_v2" if version == 2 else "functional_test_plan",
                                "strict": True,
                                "schema": schema,
                            }
                        },
                        input=[{"type": "message", "role": "user", "content": request.model_dump_json(by_alias=True)}],
                        max_output_tokens=self._max_output_tokens,
                        store=False,
                    )
            except TimeoutError, APITimeoutError:
                _mark_failed(span, "model_timeout")
                raise PlanError("model_timeout") from None
            except APIStatusError as error:
                span.set_attribute("http.response.status_code", error.status_code)
                if error.request_id:
                    span.set_attribute("qa.provider_request_id", error.request_id)
                _mark_failed(span, "model_http_error")
                raise PlanError("model_http_error", provider_status=error.status_code) from None
            except (AzureError, OpenAIError) as error:
                code = "model_connection_error" if isinstance(error, APIConnectionError) else "model_unavailable"
                _mark_failed(span, code)
                raise PlanError(code) from None

            span.set_attribute("gen_ai.response.id", response.id)
            span.set_attribute("gen_ai.response.model", response.model)
            span.set_attribute("qa.model_status", response.status or "unknown")
            if response._request_id:
                span.set_attribute("qa.provider_request_id", response._request_id)
            if response.usage is not None:
                span.set_attribute("gen_ai.usage.input_tokens", response.usage.input_tokens)
                span.set_attribute("gen_ai.usage.output_tokens", response.usage.output_tokens)

            if response.status == "incomplete":
                reason = response.incomplete_details.reason if response.incomplete_details else None
                _mark_failed(span, "model_incomplete")
                raise PlanError(
                    "model_incomplete",
                    incomplete_reason=reason if reason in ("max_output_tokens", "content_filter") else None,
                )
            if response.status != "completed":
                _mark_failed(span, "model_failed")
                raise PlanError("model_failed")
            if any(
                part.type == "refusal" for item in response.output if item.type == "message" for part in item.content
            ):
                _mark_failed(span, "model_refused")
                raise PlanError("model_refused")

            span.set_status(StatusCode.OK)
            return response

    @staticmethod
    def _validate_plan(text: str, request: PlanRequestEnvelope) -> FunctionalPlan | FunctionalPlanV2:
        with tracer.start_as_current_span(
            "qa.validate_plan", record_exception=False, set_status_on_exception=False
        ) as span:
            try:
                plan = PlanWorkflow._build_plan(text, request)
                plan.validate_against(request.prepared_input.context)
            except PlanError as exc:
                _mark_failed(span, exc.code)
                raise
            except ValidationError as exc:
                span.set_attribute("qa.validation_count", exc.error_count())
                kind = exc.errors(include_input=False, include_context=False)[0]["type"]
                span.set_attribute("qa.validation_kind", kind)
                _mark_failed(span, "invalid_schema")
                raise PlanError("invalid_schema", validation_kind=kind) from None
            except Mismatch as exc:
                _mark_failed(span, "plan_mismatch")
                span.set_attribute("qa.rule", exc.rule)
                if exc.reason:
                    span.set_attribute("qa.binding_reason", exc.reason)
                span.set_attribute("qa.criterion_index", exc.index)
                raise PlanError("plan_mismatch", mismatch=exc) from None
            except ValueError:
                _mark_failed(span, "plan_mismatch")
                raise PlanError("plan_mismatch") from None
            span.set_attribute("qa.criterion_count", len(plan.criteria))
            span.set_attribute("qa.scenario_count", sum(len(c.scenarios) for c in plan.criteria))
            span.set_status(StatusCode.OK)
            return plan

    @staticmethod
    def _build_plan(text: str, request: PlanRequestEnvelope) -> FunctionalPlan | FunctionalPlanV2:
        if isinstance(request, PlanRequestEnvelopeV2):
            try:
                candidate = ModelPlanV2.parse_candidate(text)
            except ValidationError:
                raise
            except ValueError, RecursionError:
                raise PlanError("invalid_schema", validation_kind="invalid_json") from None
            return bind_evidence(candidate, request.prepared_input)
        legacy = ModelPlan.model_validate_json(text)
        return FunctionalPlan(inputSha256=request.prepared_input.input_sha256, criteria=legacy.criteria)
