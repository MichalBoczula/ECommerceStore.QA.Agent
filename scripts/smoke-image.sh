#!/usr/bin/env bash
set -euo pipefail

image="${1:?Supply the image to smoke-test}"
container="$(docker run --detach --network none \
  --env FOUNDRY_PROJECT_ENDPOINT=https://example.services.ai.azure.com/api/projects/ci \
  --env MODEL_DEPLOYMENT_NAME=ci-smoke-model \
  "$image")"

cleanup() {
  local status=$?
  if (( status != 0 )); then
    docker logs "$container" >&2 || true
  fi
  docker rm --force "$container" >/dev/null || true
}
trap cleanup EXIT

docker exec --interactive "$container" python - <<'PY'
import json
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

base_url = "http://127.0.0.1:8088"
for _ in range(30):
    try:
        with urlopen(f"{base_url}/readiness", timeout=1) as response:
            assert response.status == 200 and json.load(response)["status"] == "healthy"
        break
    except (URLError, TimeoutError):
        time.sleep(1)
else:
    raise SystemExit("The QA agent did not become ready on port 8088.")

request = Request(
    f"{base_url}/responses",
    data=b'{"input":"Invalid evidence for offline smoke test","store":false}',
    headers={"Content-Type": "application/json"},
)
with urlopen(request, timeout=5) as response:
    assert response.status == 200
    result = json.load(response)

assert result["model"] == "ci-smoke-model"
assert result["status"] == "failed"
assert result["metadata"]["qa_error_code"] == "invalid_input"
print("QA agent image passed readiness and offline Responses smoke checks.")
PY
