#!/usr/bin/env bash
set -euo pipefail

# Smoke test for the splunk-opentelemetry Python package.
# Installs the package (local checkout or PyPI) and sends spans to Splunk O11y to
# verify end-to-end instrumentation works. Run this before a release (local) or
# after a release (--pypi VERSION) to validate the published package.
#
# Usage:
#   SPLUNK_ACCESS_TOKEN=<token> ./tests/smoke/smoke-test-package.sh          # local checkout
#   SPLUNK_ACCESS_TOKEN=<token> ./tests/smoke/smoke-test-package.sh --pypi 3.4.5

INSTALL_TARGET=.
if [[ $# -ne 0 ]]; then
    version_pattern='^[0-9]+\.[0-9]+\.[0-9]+((a|b|rc)(0|[1-9][0-9]*))?$'
    if [[ $# -ne 2 || $1 != --pypi || ! ${2:-} =~ $version_pattern ]]; then
        echo "Usage: $0 [--pypi VERSION]" >&2
        exit 2
    fi
    INSTALL_TARGET="splunk-opentelemetry==$2"
fi

: "${SPLUNK_ACCESS_TOKEN:?must be set}"
SMOKE_VENV=/tmp/smoke-venv

echo "==> Installing $INSTALL_TARGET"
rm -rf "$SMOKE_VENV"
python -m venv "$SMOKE_VENV"
"$SMOKE_VENV/bin/pip" install --quiet "$INSTALL_TARGET"

if [[ "$INSTALL_TARGET" != . ]]; then
    echo "splunk-opentelemetry $("$SMOKE_VENV/bin/pip" show splunk-opentelemetry | grep ^Version | cut -d' ' -f2)"
fi

export SPLUNK_ACCESS_TOKEN
export SPLUNK_REALM="${SPLUNK_REALM:-us1}"
export OTEL_SERVICE_NAME="sop-smoke-package-$(date +%Y%m%d%H%M%S)"

"$SMOKE_VENV/bin/opentelemetry-instrument" \
  "$SMOKE_VENV/bin/python" tests/integration/trace_loop.py

echo "Done. Check APM on ${SPLUNK_REALM} for service '${OTEL_SERVICE_NAME}'."
