#!/usr/bin/env bash
set -euo pipefail

# With --tag, pull the published operator image by digest. Copy its payload
# into a shared volume and mount it in a stock Python container, as the
# Kubernetes OpenTelemetry Operator does. Run SQLite queries to generate spans.
# By default, send the spans to Splunk Observability Cloud in SPLUNK_REALM (us1).
# Set OTEL_EXPORTER_OTLP_TRACES_ENDPOINT to use a different receiver and
# OTEL_EXPORTER_OTLP_TRACES_PROTOCOL to select its protocol.
# Confirm that the spans appear at the receiver to complete the smoke test.
# With --secureapp, also check that the copied SecureApp package imports.

usage() {
    echo "Usage: $0 (--tag vX.Y.Z | --image IMAGE)"
    echo "       [--secureapp] [--platform linux/amd64|linux/arm64] [--python-version 3.11]"
    echo "Set SPLUNK_ACCESS_TOKEN for the default Splunk ingest endpoint."
}

REPOSITORY="quay.io/signalfx/splunk-otel-instrumentation-python"
RELEASE_TAG=""
IMAGE=""
PLATFORM="linux/amd64"
VERIFY_SECUREAPP=false
PYTHON_VERSION="3.11"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --tag=*) RELEASE_TAG="${1#--tag=}"; shift ;;
        --tag) RELEASE_TAG="${2:?--tag requires a value}"; shift 2 ;;
        --image=*) IMAGE="${1#--image=}"; shift ;;
        --image) IMAGE="${2:?--image requires a value}"; shift 2 ;;
        --secureapp) VERIFY_SECUREAPP=true; shift ;;
        --platform=*) PLATFORM="${1#--platform=}"; shift ;;
        --platform) PLATFORM="${2:?--platform requires a value}"; shift 2 ;;
        --python-version=*) PYTHON_VERSION="${1#--python-version=}"; shift ;;
        --python-version) PYTHON_VERSION="${2:?--python-version requires a value}"; shift 2 ;;
        --help|-h) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done

EXPECTED_VERSION=""
if [[ -n "$RELEASE_TAG" ]]; then
    tag_pattern='^v[0-9]+\.[0-9]+\.[0-9]+(-(alpha|beta|rc)\.(0|[1-9][0-9]*))?$'
    if [[ -n "$IMAGE" || ! "$RELEASE_TAG" =~ $tag_pattern ]]; then
        usage >&2
        exit 2
    fi
    EXPECTED_VERSION="${RELEASE_TAG#v}"
    EXPECTED_VERSION="${EXPECTED_VERSION/-alpha./a}"
    EXPECTED_VERSION="${EXPECTED_VERSION/-beta./b}"
    EXPECTED_VERSION="${EXPECTED_VERSION/-rc./rc}"

    IMAGE_TAG="$REPOSITORY:$RELEASE_TAG"
    if [[ "$VERIFY_SECUREAPP" == true ]]; then
        IMAGE_TAG="$IMAGE_TAG-secureapp"
    fi
elif [[ -z "$IMAGE" || "$IMAGE" == -* ]]; then
    usage >&2
    exit 2
fi

REALM="${SPLUNK_REALM:-us1}"
TRACE_ENV=(-e "SPLUNK_REALM=$REALM")
if [[ -n "${OTEL_EXPORTER_OTLP_TRACES_ENDPOINT:-}" ]]; then
    unset SPLUNK_ACCESS_TOKEN
    TRACE_ENV+=(
        -e OTEL_EXPORTER_OTLP_TRACES_ENDPOINT
        -e OTEL_EXPORTER_OTLP_TRACES_PROTOCOL
        -e OTEL_EXPORTER_OTLP_PROTOCOL
    )
else
    if [[ ! "$REALM" =~ ^[[:space:]]*[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?[[:space:]]*$ ]]; then
        echo "Set SPLUNK_REALM to a valid realm for the default Splunk ingest endpoint." >&2
        exit 2
    fi
    : "${SPLUNK_ACCESS_TOKEN:?required for the default Splunk ingest endpoint}"
    TRACE_ENV+=(-e SPLUNK_ACCESS_TOKEN)
fi

if [[ -n "$RELEASE_TAG" ]]; then
    DIGEST=$(docker buildx imagetools inspect --format '{{.Manifest.Digest}}' "$IMAGE_TAG")
    if [[ ! "$DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]]; then
        echo "Could not resolve a manifest digest for $IMAGE_TAG." >&2
        exit 1
    fi
    echo "==> $IMAGE_TAG resolved to $DIGEST"
    IMAGE="$REPOSITORY@$DIGEST"
fi

SERVICE_NAME="sop-smoke-docker-image-$(date +%Y%m%d%H%M%S)"

echo "==> Pulling $IMAGE for $PLATFORM"
docker pull --platform "$PLATFORM" "$IMAGE"

VOLUME=$(docker volume create)
trap 'docker volume rm "$VOLUME" >/dev/null 2>&1 || true' EXIT

echo "==> Copying the operator image payload"
docker run --rm --platform "$PLATFORM" \
    -v "${VOLUME}:/dest" \
    --entrypoint cp \
    "$IMAGE" \
    -r /autoinstrumentation/. /dest/

echo "==> Exporting traces from the copied payload"
docker run --rm -i --platform "$PLATFORM" \
    -v "${VOLUME}:/autoinstrumentation:ro" \
    -e PYTHONPATH=/autoinstrumentation/opentelemetry/instrumentation/auto_instrumentation:/autoinstrumentation \
    -e OTEL_SERVICE_NAME="$SERVICE_NAME" \
    "${TRACE_ENV[@]}" \
    -e OTEL_METRICS_EXPORTER=none \
    -e OTEL_LOGS_EXPORTER=none \
    "python:$PYTHON_VERSION-slim-bookworm" \
    python - "$EXPECTED_VERSION" "$VERIFY_SECUREAPP" <<'PY'
from contextlib import closing
from importlib.metadata import version
import sqlite3
import sys

from opentelemetry import trace

expected_version, verify_secureapp = sys.argv[1:]
installed_version = version("splunk-opentelemetry")
if expected_version and installed_version != expected_version:
    raise SystemExit(f"Expected splunk-opentelemetry {expected_version}, found {installed_version}.")
print("splunk-opentelemetry", installed_version)

if verify_secureapp == "true":
    import splunk_secureapp_opentelemetry_extension

    print("secureapp-python-agent", version("secureapp-python-agent"))

with closing(sqlite3.connect(":memory:")) as connection:
    # SQLite instrumentation wraps cursor.execute.
    cursor = connection.cursor()
    for value in range(12):
        cursor.execute("SELECT ?", (value,)).fetchone()

if not trace.get_tracer_provider().force_flush():
    raise SystemExit("Timed out while flushing smoke test spans.")
PY

if [[ -z "${OTEL_EXPORTER_OTLP_TRACES_ENDPOINT:-}" ]]; then
    echo "Complete the smoke test by confirming traces in APM in $REALM for service '$SERVICE_NAME'."
else
    echo "Complete the smoke test by confirming traces for service '$SERVICE_NAME' at the configured receiver."
fi
