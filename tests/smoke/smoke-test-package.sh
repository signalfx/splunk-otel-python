#!/usr/bin/env bash
set -euo pipefail

# Install the local checkout or a pinned PyPI version in a temporary environment.
# Run trace_loop.py under auto-instrumentation and send its synthetic spans to
# Splunk Observability Cloud by default. SPLUNK_REALM defaults to us1.
# Set OTEL_EXPORTER_OTLP_TRACES_ENDPOINT to use a different receiver.
# The test checks the export result and requires the receiver to accept all spans.

usage() {
    echo "Usage: $0 [--pypi VERSION]"
    echo "Omit --pypi to test the local checkout."
    echo "Set SPLUNK_ACCESS_TOKEN for the default Splunk ingest endpoint."
}

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REQUIREMENT="$SCRIPT_DIR/../.."
PYPI_VERSION=""

if [[ ${1:-} == --help || ${1:-} == -h ]]; then
    usage
    exit 0
fi
if [[ $# -ne 0 ]]; then
    version_pattern='^[0-9]+\.[0-9]+\.[0-9]+((a|b|rc)(0|[1-9][0-9]*))?$'
    if [[ $# -ne 2 || $1 != --pypi || ! ${2:-} =~ $version_pattern ]]; then
        usage >&2
        exit 2
    fi
    PYPI_VERSION="$2"
    REQUIREMENT="splunk-opentelemetry==$PYPI_VERSION"
fi

USE_SPLUNK_INGEST=false
if [[ -z "${OTEL_EXPORTER_OTLP_TRACES_ENDPOINT:-}" &&
      -z "${OTEL_EXPORTER_OTLP_ENDPOINT:-}" &&
      -z "${OTEL_CONFIG_FILE:-}" ]]; then
    export SPLUNK_REALM="${SPLUNK_REALM:-us1}"
    if [[ ! "$SPLUNK_REALM" =~ ^[[:space:]]*[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?[[:space:]]*$ ]]; then
        echo "Set SPLUNK_REALM to a valid realm for the default Splunk ingest endpoint." >&2
        exit 2
    fi
    : "${SPLUNK_ACCESS_TOKEN:?required for the default Splunk ingest endpoint}"
    unset OTEL_EXPORTER_OTLP_TRACES_ENDPOINT
    USE_SPLUNK_INGEST=true
else
    unset SPLUNK_ACCESS_TOKEN SPLUNK_REALM
    export OTEL_EXPORTER_OTLP_PROTOCOL="${OTEL_EXPORTER_OTLP_PROTOCOL:-http/protobuf}"
fi

SMOKE_VENV=$(mktemp -d)
trap 'rm -rf -- "$SMOKE_VENV"' EXIT
python -m venv "$SMOKE_VENV"
"$SMOKE_VENV/bin/python" -m pip install --quiet "$REQUIREMENT"
"$SMOKE_VENV/bin/python" -m pip check

export OTEL_SERVICE_NAME="sop-smoke-package-$(date +%Y%m%d%H%M%S)"
export OTEL_METRICS_EXPORTER=none
export OTEL_LOGS_EXPORTER=none

"$SMOKE_VENV/bin/opentelemetry-instrument" \
    "$SMOKE_VENV/bin/python" "$SCRIPT_DIR/export_traces.py" \
    --expected-version "$PYPI_VERSION" --trace-loop "$SCRIPT_DIR/../integration/trace_loop.py"

if [[ "$USE_SPLUNK_INGEST" == true ]]; then
    echo "To confirm the traces are visible, check APM in $SPLUNK_REALM for service '$OTEL_SERVICE_NAME'."
else
    echo "Smoke test service: $OTEL_SERVICE_NAME"
fi
