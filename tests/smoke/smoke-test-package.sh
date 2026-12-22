#!/usr/bin/env bash
set -euo pipefail

# Install the local checkout or a pinned PyPI version in a temporary environment.
# Run trace_loop.py under auto-instrumentation and send its synthetic spans to
# Splunk Observability Cloud by default. SPLUNK_REALM defaults to us1.
# Set OTEL_CONFIG_FILE or an OTLP endpoint to use a different receiver.
# Confirm that the spans appear at the receiver to complete the smoke test.

usage() {
    echo "Usage: $0 [--pypi VERSION]"
    echo "Omit --pypi to test the local checkout."
    echo "Set SPLUNK_ACCESS_TOKEN for Splunk ingest."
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

export SPLUNK_REALM="${SPLUNK_REALM:-us1}"
TRACES_ENDPOINT="${OTEL_EXPORTER_OTLP_TRACES_ENDPOINT:-}"
SPLUNK_TRACES_ENDPOINT=""
if [[ "$SPLUNK_REALM" =~ ^[[:space:]]*([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)[[:space:]]*$ ]]; then
    SPLUNK_TRACES_ENDPOINT="https://ingest.${BASH_REMATCH[1]}.observability.splunkcloud.com/v2/trace/otlp"
fi

USE_SPLUNK_INGEST=false
if [[ -n "${OTEL_CONFIG_FILE:-}" ]]; then
    # The YAML file controls routing and can reference this token in its headers.
    export SPLUNK_ACCESS_TOKEN
elif [[ -z "$TRACES_ENDPOINT" && -z "${OTEL_EXPORTER_OTLP_ENDPOINT:-}" ]] ||
     [[ -n "$TRACES_ENDPOINT" && "$TRACES_ENDPOINT" == "$SPLUNK_TRACES_ENDPOINT" ]]; then
    if [[ -z "$SPLUNK_TRACES_ENDPOINT" ]]; then
        echo "Set SPLUNK_REALM to a valid realm for Splunk ingest." >&2
        exit 2
    fi
    : "${SPLUNK_ACCESS_TOKEN:?required for Splunk ingest}"
    if [[ -z "$TRACES_ENDPOINT" ]]; then
        unset OTEL_EXPORTER_OTLP_TRACES_ENDPOINT OTEL_EXPORTER_OTLP_ENDPOINT
    fi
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
INSTALLED_VERSION=$("$SMOKE_VENV/bin/python" -c 'from importlib.metadata import version; print(version("splunk-opentelemetry"))')
if [[ -n "$PYPI_VERSION" && "$INSTALLED_VERSION" != "$PYPI_VERSION" ]]; then
    echo "Expected splunk-opentelemetry $PYPI_VERSION, found $INSTALLED_VERSION." >&2
    exit 1
fi
echo "splunk-opentelemetry $INSTALLED_VERSION"

export OTEL_SERVICE_NAME="sop-smoke-package-$(date +%Y%m%d%H%M%S)"
export OTEL_METRICS_EXPORTER=none
export OTEL_LOGS_EXPORTER=none

"$SMOKE_VENV/bin/opentelemetry-instrument" \
    "$SMOKE_VENV/bin/python" "$SCRIPT_DIR/../integration/trace_loop.py"

if [[ "$USE_SPLUNK_INGEST" == true ]]; then
    echo "Complete the smoke test by confirming traces in APM in $SPLUNK_REALM for service '$OTEL_SERVICE_NAME'."
elif [[ -n "${OTEL_CONFIG_FILE:-}" ]]; then
    echo "Complete the smoke test by confirming traces at the receiver configured by OTEL_CONFIG_FILE."
else
    echo "Complete the smoke test by confirming traces for service '$OTEL_SERVICE_NAME' at the configured receiver."
fi
