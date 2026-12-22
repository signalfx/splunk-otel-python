from contextlib import nullcontext
from http import HTTPStatus
import os
from pathlib import Path
import subprocess

import pytest
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from requests import Response, Session

from tests.smoke.export_traces import require_successful_trace_export


@pytest.mark.parametrize("status", [HTTPStatus.OK, HTTPStatus.CREATED, HTTPStatus.FOUND])
def test_http_trace_export_requires_ok_status(monkeypatch, status):
    follow_redirects = []

    def fake_receiver(_session, _request, **kwargs):
        follow_redirects.append(kwargs["allow_redirects"])
        response = Response()
        response.status_code = int(status)
        return response

    monkeypatch.setattr(Session, "send", fake_receiver)
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(OTLPSpanExporter(endpoint="http://127.0.0.1:4318/v1/traces")))
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)
    expected = (
        nullcontext()
        if status == HTTPStatus.OK
        else pytest.raises(RuntimeError, match=rf"Final response codes were \[{status.value}\]")
    )

    try:
        with expected, require_successful_trace_export(), provider.get_tracer(__name__).start_as_current_span("smoke"):
            pass
    finally:
        provider.shutdown()

    assert follow_redirects == [False]


@pytest.mark.skipif(os.name == "nt", reason="The Docker smoke script requires Bash")
@pytest.mark.parametrize(
    ("endpoint", "token"),
    [
        ("", "dummy-token"),
        ("http://127.0.0.1:4318/v1/traces", ""),
        ("http://127.0.0.1:4318/v1/traces", "dummy-token"),
    ],
)
def test_docker_smoke_passes_splunk_token_only_for_default_ingest(tmp_path, endpoint, token):
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1 $2" == "volume create" ]]; then echo smoke-volume; fi\n'
        'if [[ "$1" == "run" && "$3" == "-i" ]]; then\n'
        '    printf "container argument: %s\\n" "$@"\n'
        '    printf "token present: %s\\n" "${SPLUNK_ACCESS_TOKEN:+yes}"\n'
        "fi\n"
    )
    docker.chmod(0o755)
    smoke_script = Path(__file__).parent / "smoke" / "smoke-test-docker-image.sh"
    environment = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "SPLUNK_ACCESS_TOKEN": token,
        "SPLUNK_REALM": "us1",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": endpoint,
    }

    output = subprocess.check_output(
        ["bash", str(smoke_script), "--image", "example:image"], env=environment, text=True
    )

    assert ("container argument: SPLUNK_ACCESS_TOKEN\n" in output) == (not endpoint)
    assert ("token present: yes\n" in output) == (not endpoint)
    assert ("check APM in us1" in output) == (not endpoint)
