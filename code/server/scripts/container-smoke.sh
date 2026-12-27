#!/usr/bin/env bash
set -euo pipefail

IMAGE_NAME="${IMAGE_NAME:-phylo-lens-service:local}"
CONTAINER_NAME="${CONTAINER_NAME:-phylo-lens-service-smoke}"
PORT="${PORT:-18080}"
SKIP_BUILD="${SKIP_BUILD:-0}"
DOCKER_PLATFORM="${DOCKER_PLATFORM:-}"
PHYLOLIB_JAR_SHA256_FILE="${PHYLOLIB_JAR_SHA256_FILE:-src/phylo_lens_server/data/phylolib.jar.sha256}"
PHYLOLIB_JAR_SHA256="${PHYLOLIB_JAR_SHA256:-}"
export PORT

if [ -z "$PHYLOLIB_JAR_SHA256" ]; then
  PHYLOLIB_JAR_SHA256="$(tr -d '[:space:]' < "$PHYLOLIB_JAR_SHA256_FILE")"
fi

cleanup() {
  docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
}

cleanup
if [ "$SKIP_BUILD" != "1" ]; then
  if [ -n "$DOCKER_PLATFORM" ]; then
    docker build --platform "$DOCKER_PLATFORM" -t "$IMAGE_NAME" .
  else
    docker build -t "$IMAGE_NAME" .
  fi
fi

if [ -n "$DOCKER_PLATFORM" ]; then
  docker run -d \
    --platform "$DOCKER_PLATFORM" \
    --name "$CONTAINER_NAME" \
    -p "127.0.0.1:${PORT}:8000" \
    -e PHYLO_LENS_DATA_DIR=/data \
    "$IMAGE_NAME" >/dev/null
else
  docker run -d \
    --name "$CONTAINER_NAME" \
    -p "127.0.0.1:${PORT}:8000" \
    -e PHYLO_LENS_DATA_DIR=/data \
    "$IMAGE_NAME" >/dev/null
fi

trap cleanup EXIT

python3 - <<'PY'
import json
import os
import time
import urllib.error
import urllib.request

port = os.environ.get("PORT", "8000")
base_url = f"http://127.0.0.1:{port}"
request_timeout_seconds = int(os.environ.get("SMOKE_REQUEST_TIMEOUT_SECONDS", "60"))
poll_timeout_seconds = float(os.environ.get("SMOKE_POLL_TIMEOUT_SECONDS", "10"))

for _ in range(60):
    try:
        with urllib.request.urlopen(f"{base_url}/health", timeout=2) as response:
            body = json.load(response)
        if (
            body.get("status") == "ok"
            and body.get("api_version") == "1"
            and isinstance(body.get("service_version"), str)
        ):
            break
    except (OSError, urllib.error.URLError):
        pass
    time.sleep(1)
else:
    raise SystemExit("Timed out waiting for /health")

def prepare(payload):
    request = urllib.request.Request(
        f"{base_url}/api/graph/prepare",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        response = urllib.request.urlopen(request, timeout=request_timeout_seconds)
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")
        raise SystemExit(
            f"Prepare failed for {payload['format']} with HTTP {error.code}: {body}"
        ) from error

    with response:
        if response.status != 202:
            raise SystemExit(f"Expected prepare status 202, got {response.status}")
        job = json.load(response)

    for _ in range(120):
        with urllib.request.urlopen(
            f"{base_url}/api/graph/prepare/{job['job_id']}", timeout=poll_timeout_seconds
        ) as response:
            status = json.load(response)
        if status["status"] != "pending":
            break
        time.sleep(0.25)
    else:
        raise SystemExit("Prepare job did not finish")

    if status["status"] != "ready":
        raise SystemExit(f"Prepare failed: {status}")

    return status["result"]


def post(path, payload):
    request = urllib.request.Request(
        f"{base_url}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=request_timeout_seconds) as response:
        return json.load(response)


result = prepare(
    {
        "format": "newick",
        "dataset_name": "container-smoke",
        "content": "(((d:4)c:2)b:1)a;",
    }
)

# All loci reach PhyloLib. A-B differs at L1 and at the missing L2,
# A-C differs only at L2, and B-C differs at both loci.
typing_content = "ID\t1\t2\t3\nA\t0\tN\t4\nB\t1\t-\t4\nC\t0\t5\t4\n"
typing_result = prepare(
    {
        "format": "typing_data",
        "dataset_name": "container-smoke-typing",
        "content": typing_content,
    }
)

viewport_payload = {
    "dataset_id": result["dataset_id"],
    "layout_version": result["layout_version"],
    "lod_level": 0,
    "max_nodes": 50,
}
viewport = post("/api/graph/viewport", viewport_payload)
if not viewport.get("nodes"):
    raise SystemExit(f"Viewport smoke returned no nodes: {viewport}")

if (typing_result["node_count"], typing_result["edge_count"]) != (3, 2):
    raise SystemExit(f"Unexpected typing tree size: {typing_result}")


typing_layout = {
    "dataset_id": typing_result["dataset_id"],
    "layout_version": typing_result["layout_version"],
}
tree = post("/api/graph/viewport", {**typing_layout, "lod_level": 0, "max_nodes": 50})
if sorted(edge["distance"] for edge in tree["edges"]) != [1, 2]:
    raise SystemExit(f"Unexpected PhyloLib tree distances: {tree['edges']}")
connection_path = "/api/graph/connections"
connection_query = {
    **typing_layout,
    "format": "typing_data",
    "content": typing_content,
    "threshold": 2,
}
overlay = post(connection_path, connection_query)
if [edge["distance"] for edge in overlay["edges"]] != [2]:
    raise SystemExit(f"Unexpected PhyloLib overlay distances: {overlay['edges']}")

changed_profiles = typing_content.replace("A\t0", "A\t6")
try:
    post(connection_path, {**connection_query, "content": changed_profiles})
except urllib.error.HTTPError as error:
    if error.code != 422:
        raise
    with error:
        detail = json.load(error)["detail"]
    if "does not match this prepared layout" not in detail:
        raise
else:
    raise SystemExit("Expected the overlay to reject changed profiles with the same IDs")

print("container smoke ok")
PY

docker exec "$CONTAINER_NAME" sfdp -V
docker exec "$CONTAINER_NAME" /usr/local/bin/graphviz-capability-smoke
docker exec "$CONTAINER_NAME" java -version
docker exec "$CONTAINER_NAME" python -c 'import psycopg'
docker exec "$CONTAINER_NAME" sh -c 'test -r "$PHYLO_LENS_PHYLOLIB_JAR"'
docker exec "$CONTAINER_NAME" sh -c "echo '$PHYLOLIB_JAR_SHA256  '\$PHYLO_LENS_PHYLOLIB_JAR | sha256sum -c -"
docker exec "$CONTAINER_NAME" sh -c 'java -jar "$PHYLO_LENS_PHYLOLIB_JAR" 2>&1 | grep -q "No command has been specified"'
