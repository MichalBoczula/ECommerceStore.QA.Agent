# ECommerceStore.QA.Agent

Microsoft Foundry Hosted Agent for single-service functional test planning. The Responses server accepts the two pinned QA API documents and makes one structured model call. It returns a candidate for QA validation and human review. It has no GitHub, Jira or database client and cannot publish or execute tests.

## Contract

The [QA API](https://github.com/MichalBoczula/ECommerceStore.QA/tree/a9b34e720d9580546daa26e2b544a86ff71eb19b) owns BA handoff validation, session storage and the pinned E2E source files. Use the same author session for both calls.

| Input property | Entire JSON response from QA |
| --- | --- |
| `preparedInput` | `PUT /api/v1/sessions/{sessionId}/test-plans/{planId}/input` |
| `authoringContext` | `PUT /api/v1/sessions/{sessionId}/e2e-context` |

Serialize that envelope as the user input string for `POST /responses` with `store: false` and `stream: false`. Use a UUID in `x-client-run-id` for correlation. Send only QA-approved input from an authorized caller. Hash checks detect mismatches but do not authenticate the document issuer.

The runtime verifies the canonical planning input hash, the E2E revision and template pins, all seven file hashes and source references. It selects the packaged instructions and strict provider schema for each request using `preparedInput.context.planningVersion`.

- **Absent** selects [v1](src/ecommerce_store_qa_agent/planner.md). Submit the completed output JSON unchanged to QA's `POST /api/v1/sessions/{sessionId}/test-plans/{planId}/validate` for review.
- **Integer 2** selects [v2](src/ecommerce_store_qa_agent/planner-v2.md) for Products `GET /mobile-phones`. Request this version when preparing the input in QA. The agent checks `technicalEvidence` against the draft, exchange, snapshot, contract and criterion sources before inference. Other explicit versions and duplicate JSON keys fail with `invalid_input`.

The model returns one proposed, partial or blocked entry per criterion. The runtime verifies coverage, unique scenario IDs and criterion-specific citations and adds the verified input digest. In v2 the runtime also adds `planningVersion` and derives display assertions from ordered checks with canonical JSON values. Historical Allure evidence cannot establish fixture readiness.

### Deterministic BA and technical evidence binding

The v2 provider schema excludes both citation lists. Either field supplied by the model fails schema validation.
For each scenario the runtime resolves a unique BDD case and requires one passing Allure result for
the same criterion, recorded amount and status. Its ID must belong to that BA criterion.
Only this historical ID goes into `sourceIds`. The contract stays in `technicalSourceIds` even
if the BA criterion also cites it. An unpaired input fails before inference. No match is guessed.
The final plan still carries both lists for independent QA API validation. V1 keeps model-authored citations.

| KAN-70 case | Required evidence for a scenario |
| --- | --- |
| Ordered page or empty catalogue | Contract followed by the single BDD case for that criterion and HTTP 200. A different positive limit is allowed. |
| Nonpositive amount | Contract, the HTTP 400 BDD case for the exact amount, then sorted unique Amount policy IDs. |
| Repository failure | Blocked with the supported 500 problem details in gaps. No scenario or technical references. |

The historical Allure citation must match the recorded BDD amount, even when the new positive limit differs.
Unresolved or ambiguous matches never select a case by position. The agent reports safe categories such as
`no_match`, `ambiguous_match` or `wrong_history` in `qa_binding_reason` in its failure metadata and console.
The [four-criterion regression](tests/test_binding.py) exercises the Responses endpoint with synthetic evidence.

### V2 semantic validation

The Products browse profile checks actual values against response types, ordered fixture rows, variant-specific BA and BDD citations and problem tables. Positive examples may use another positive limit. Rejections must preserve the exact amount. With the current projection, HTTP 200 cases have no row facts. The linked BA outcome distinguishes an empty list from an ordered page. Ambiguous outcomes require a blocked criterion with a gap.

A semantic failure discards the entire response without retry. Responses metadata exposes `qa_error_code=plan_mismatch` and, for profile rules, `qa_rule` and zero-based `qa_criterion_index`. No model values appear in those diagnostics. The QA API validates independently. Review fixture isolation, database ordering and the meaning of narrative gaps before approval. Keep v2 disabled until the compatible release is smoke-tested.

## Local verification

Use Python 3.14.7 and uv 0.12.18. Run `bash scripts/ci.sh` for the locked install, lint, formatting, offline Responses tests and wheel build. Tests use synthetic [input](tests/fixtures/request.json) and a [model stub](tests/fixtures/model-plan.json). The [synthetic v2 envelope](tests/fixtures/request-v2.json) combines the two QA API responses for amount -1 and 0 with a [stubbed candidate](tests/fixtures/model-plan-v2.json). No real model credentials are needed for tests.

For a real model call, authenticate with Azure locally and set `FOUNDRY_PROJECT_ENDPOINT` to the project URL ending in `/api/projects/<project>`. Foundry provides this endpoint when hosted. The deployment defaults to `gpt-6-luna` and must support Responses structured outputs. Override it with `MODEL_DEPLOYMENT_NAME`. Set `QA_MAX_OUTPUT_TOKENS` to override the default 6000. Start with `uv run --locked python -m ecommerce_store_qa_agent.main`.

```sh
curl -fsS http://localhost:8088/readiness
jq -Rs '{input: ., store: false}' tests/fixtures/request.json | \
  curl -fsS -H 'Content-Type: application/json' --data-binary @- http://localhost:8088/responses
```

Check the response status even for HTTP 200. Discard incomplete responses. Failed responses report `metadata.qa_error_code`. Invalid inputs fail before model invocation. Invalid schemas and coverage mismatches return no candidate. The model timeout is 105 seconds with retries disabled. Application Insights export uses `APPLICATIONINSIGHTS_CONNECTION_STRING` when configured. Keep message content capture disabled.

## Release

Pull requests run the offline suite, build a non-root linux/amd64 image, check readiness and invalid-input handling with networking disabled, and run Trivy. Publication uses the same verified archive on main pushes or manual main runs. Configure `DOCKER_USER` and `DOCKER_TOKEN` in GitHub Actions. Use the digest from the `image-reference` artifact for `docker.io/mb0101/ecommerce-store-qa-agent`.

The intended Foundry name is `ecommerce-quality-assurance-hosted`. Deploy a candidate with Terraform and smoke-test its exact version and digest before pointing QA API at it. CI does not deploy to Azure.

### Console diagnostics

The hosted process emits one `qa.agent.completed` or `qa.agent.failed` line for each handled
planning result, including elapsed milliseconds and the UUID from `x-client-run-id` as
`planId` when available. Repeated attempts can share a plan ID. Use timestamps to distinguish them.
No Application Insights connection is required for console logging.

For failures, inspect `qa_error_code`, the semantic rule and zero-based criterion index when
present, or the incomplete reason. For selected schema errors and provider HTTP failures
the Responses metadata also carries `qa_validation_kind` or `qa_provider_status`.
Incomplete responses retain the native `incomplete_details.reason`. Diagnostics exclude
prompts, model values, field paths and exception messages. No automatic retries are added.
