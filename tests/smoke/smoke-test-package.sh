#!/usr/bin/env bash
set -euo pipefail

# Install the local checkout or a pinned PyPI version in a temporary environment.
# Run trace_loop.py under auto-instrumentation and send its synthetic spans to
# Splunk Observability Cloud by default. SPLUNK_REALM defaults to us1.
# Set OTEL_EXPORTER_OTLP_TRACES_ENDPOINT to use a different receiver.
# The test passes when the OTLP exporter reports a successful trace export.

usage() {
    echo "Usage: SPLUNK_ACCESS_TOKEN=<token> $0 [--pypi VERSION]"
    echo "Omit --pypi to test the local checkout."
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

: "${SPLUNK_ACCESS_TOKEN:?must be set}"

SMOKE_VENV=$(mktemp -d)
trap 'rm -rf -- "$SMOKE_VENV"' EXIT
python -m venv "$SMOKE_VENV"
"$SMOKE_VENV/bin/python" -m pip install --quiet "$REQUIREMENT"
"$SMOKE_VENV/bin/python" -m pip check

export SPLUNK_REALM="${SPLUNK_REALM:-us1}"
export OTEL_SERVICE_NAME="sop-smoke-package-$(date +%Y%m%d%H%M%S)"
export OTEL_METRICS_EXPORTER=none
export OTEL_LOGS_EXPORTER=none

"$SMOKE_VENV/bin/opentelemetry-instrument" \
    "$SMOKE_VENV/bin/python" "$SCRIPT_DIR/export_traces.py" \
    --expected-version "$PYPI_VERSION" --trace-loop "$SCRIPT_DIR/../integration/trace_loop.py"

echo "Smoke test service: $OTEL_SERVICE_NAME"
