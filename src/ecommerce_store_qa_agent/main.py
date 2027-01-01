import logging
from asyncio import Event, run
from collections.abc import AsyncIterator
from os import environ, getenv
from re import fullmatch
from time import monotonic
from uuid import UUID

from azure.ai.agentserver.core import configure_observability
from azure.ai.agentserver.responses import (
    CreateResponse,
    ResponseContext,
    ResponseEventStream,
    ResponsesAgentServerHost,
    ResponsesServerOptions,
    TextResponse,
)
from azure.ai.agentserver.responses.models import ResponseObject, ResponseStreamEvent
from azure.ai.projects.aio import AIProjectClient
from azure.identity.aio import DefaultAzureCredential
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, field_validator

from .workflow import MODEL_TIMEOUT_SECONDS, PlanError, PlanWorkflow

logger = logging.getLogger(__name__)


def _failure_metadata(error: PlanError) -> dict[str, str]:
    fields = {"qa_error_code": error.code}
    if error.mismatch:
        fields.update(qa_rule=error.mismatch.rule, qa_criterion_index=str(error.mismatch.index))
        if error.mismatch.reason:
            fields["qa_binding_reason"] = error.mismatch.reason
    if error.validation_kind in (
        "missing",
        "extra_forbidden",
        "json_invalid",
        "invalid_json",
        "value_error",
        "literal_error",
        "string_type",
        "int_type",
        "too_short",
        "too_long",
    ):
        fields["qa_validation_kind"] = error.validation_kind
    if error.provider_status is not None and 400 <= error.provider_status <= 599:
        fields["qa_provider_status"] = str(error.provider_status)
    return fields


class Settings(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True, str_strip_whitespace=True)

    project_endpoint: AnyHttpUrl
    model_deployment: str = Field(min_length=1)
    max_output_tokens: int = Field(ge=256, le=16000)

    @field_validator("project_endpoint")
    @classmethod
    def validate_project_endpoint(cls, url: AnyHttpUrl) -> AnyHttpUrl:
        if (
            url.scheme != "https"
            or not (url.host or "").endswith(".services.ai.azure.com")
            or not fullmatch(r"/api/projects/[A-Za-z0-9_-]+/?", url.path or "")
            or url.username is not None
            or url.password is not None
            or url.query is not None
            or url.fragment is not None
        ):
            raise ValueError("FOUNDRY_PROJECT_ENDPOINT must be a Foundry project URL.")
        return url


def _run_id(context: ResponseContext) -> str | None:
    header = context.client_headers.get("x-client-run-id")
    if not header:
        return None
    try:
        return str(UUID(header))
    except ValueError:
        return None


async def _user_payload(context: ResponseContext) -> str:
    chunks: list[str] = []
    for item in await context.get_input_items(resolve_references=False):
        if item.get("type") != "message" or item.get("role") != "user":
            continue
        for part in item["content"]:
            if part.get("type") == "input_text":
                chunks.append(part["text"])
    return "\n".join(chunks)


async def _failed_response(
    request: CreateResponse, context: ResponseContext, error: PlanError, model: str
) -> AsyncIterator[ResponseStreamEvent]:
    stream = ResponseEventStream(response_id=context.response_id, request=request)
    stream.response["model"] = model
    yield stream.emit_created()
    yield stream.emit_in_progress()
    if error.code == "model_incomplete":
        yield stream.emit_incomplete(reason=error.incomplete_reason)
    else:
        yield stream.emit_failed(
            message="The agent could not generate a validated QA plan.",
            metadata=_failure_metadata(error),
        )


def create_app(workflow: PlanWorkflow, *, export_telemetry: bool = False) -> ResponsesAgentServerHost:
    app = ResponsesAgentServerHost(
        options=ResponsesServerOptions(default_model=workflow.model),
        configure_observability=configure_observability if export_telemetry else None,
    )

    @app.response_handler
    async def respond(
        request: CreateResponse, context: ResponseContext, _cancelled: Event
    ) -> TextResponse | AsyncIterator[ResponseStreamEvent]:
        started = monotonic()
        run_id = _run_id(context)
        payload = await _user_payload(context)
        try:
            result = await workflow.generate(payload, run_id)
        except PlanError as error:
            fields = _failure_metadata(error)
            logger.warning(
                "qa.agent.failed planId=%s durationMs=%d reason=%s %s",
                run_id,
                (monotonic() - started) * 1000,
                error.incomplete_reason or "-",
                " ".join(f"{key}={value}" for key, value in fields.items()),
            )
            return _failed_response(request, context, error, workflow.model)

        logger.info(
            "qa.agent.completed planId=%s durationMs=%d criteria=%d",
            run_id,
            (monotonic() - started) * 1000,
            len(result.plan.criteria),
        )

        def set_model(response: ResponseObject) -> None:
            response["model"] = result.model

        return TextResponse(context, request, text=result.plan.model_dump_json(by_alias=True), configure=set_model)

    return app


async def serve() -> None:
    logger.setLevel(logging.INFO)
    logger.addHandler(logging.StreamHandler())
    logger.propagate = False
    settings = Settings.model_validate(
        {
            "project_endpoint": getenv("FOUNDRY_PROJECT_ENDPOINT", ""),
            "model_deployment": getenv("MODEL_DEPLOYMENT_NAME", "gpt-6-luna"),
            "max_output_tokens": getenv("QA_MAX_OUTPUT_TOKENS", "6000"),
        }
    )
    environ["OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"] = "false"
    async with (
        DefaultAzureCredential() as credential,
        AIProjectClient(endpoint=str(settings.project_endpoint).rstrip("/"), credential=credential) as project,
        project.get_openai_client(timeout=MODEL_TIMEOUT_SECONDS, max_retries=0) as client,
    ):
        workflow = PlanWorkflow(client, settings.model_deployment, settings.max_output_tokens)
        app = create_app(workflow, export_telemetry=bool(getenv("APPLICATIONINSIGHTS_CONNECTION_STRING")))
        await app.run_async(host="0.0.0.0", port=8088)


if __name__ == "__main__":
    run(serve())
