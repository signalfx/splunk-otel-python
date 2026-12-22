from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from http import HTTPStatus
from io import BytesIO
import os
from pathlib import Path
import subprocess

import grpc
import pytest
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter as GrpcSpanExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter as HttpSpanExporter
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTracePartialSuccess,
    ExportTraceServiceResponse,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2_grpc import (
    add_TraceServiceServicer_to_server,
    TraceServiceServicer,
)
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from requests import Response, Session

from tests.smoke.export_traces import require_successful_trace_export


def _export_smoke_span(monkeypatch, exporter):
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)
    try:
        with require_successful_trace_export(), provider.get_tracer(__name__).start_as_current_span("smoke"):
            pass
    finally:
        provider.shutdown()


@pytest.mark.parametrize(
    ("status", "content_type", "body", "error"),
    [
        (HTTPStatus.OK, "application/x-protobuf", b"", None),
        (
            HTTPStatus.OK,
            "application/x-protobuf",
            ExportTraceServiceResponse(
                partial_success=ExportTracePartialSuccess(error_message="Warning")
            ).SerializeToString(),
            None,
        ),
        (HTTPStatus.CREATED, "application/x-protobuf", b"", "Received 201"),
        (HTTPStatus.FOUND, "application/x-protobuf", b"", "Received 302"),
        (HTTPStatus.OK, "text/html", b"<html></html>", "requires an application/x-protobuf response"),
        (HTTPStatus.OK, "application/x-protobuf", b"\xff", "Could not decode the OTLP HTTP trace response"),
        (
            HTTPStatus.OK,
            "application/x-protobuf",
            ExportTraceServiceResponse(partial_success=ExportTracePartialSuccess(rejected_spans=1)).SerializeToString(),
            "rejected 1 span",
        ),
    ],
)
def test_http_trace_export_requires_successful_otlp_response(monkeypatch, status, content_type, body, error):
    follow_redirects = []

    def fake_receiver(_session, _request, **kwargs):
        follow_redirects.append(kwargs["allow_redirects"])
        response = Response()
        response.status_code = int(status)
        response.headers["Content-Type"] = content_type
        response.raw = BytesIO(body)
        return response

    monkeypatch.setattr(Session, "send", fake_receiver)
    with pytest.raises(RuntimeError, match=error) if error else nullcontext():
        _export_smoke_span(monkeypatch, HttpSpanExporter(endpoint="http://127.0.0.1:4318/v1/traces"))

    assert follow_redirects == [False]


@pytest.mark.parametrize(
    ("endpoint", "receipt", "error"),
    [
        ("https://ingest.us1.observability.splunkcloud.com/v2/trace/otlp", b'{"valid":1}', None),
        ("https://ingest.us1.observability.splunkcloud.com/v2/trace/otlp", b'{"valid":0}', "accepted 0 of 1 spans"),
        (
            "https://ingest.us1.observability.splunkcloud.com/v2/trace/otlp",
            b'{"valid":true}',
            "invalid accepted span count",
        ),
        ("http://127.0.0.1:4318/v1/traces", b'{"valid":1}', "requires an application/x-protobuf response"),
    ],
)
def test_json_receipts_require_splunk_ingest_and_accepted_spans(monkeypatch, endpoint, receipt, error):
    def fake_receiver(_session, request, **_kwargs):
        response = Response()
        response.status_code = HTTPStatus.OK
        response.headers["Content-Type"] = "application/json; charset=UTF-8"
        response.url = request.url
        response.raw = BytesIO(receipt)
        return response

    monkeypatch.setenv("SPLUNK_REALM", "us1")
    monkeypatch.setattr(Session, "send", fake_receiver)
    with pytest.raises((RuntimeError, TypeError), match=error) if error else nullcontext():
        _export_smoke_span(monkeypatch, HttpSpanExporter(endpoint=endpoint))


@pytest.mark.parametrize("rejected_spans", [0, 1])
@pytest.mark.parametrize("retry", [False, True])
def test_grpc_trace_export_checks_receiver_response(monkeypatch, rejected_spans, retry):
    class Receiver(TraceServiceServicer):
        def __init__(self):
            self.calls = 0

        def Export(self, request, context):  # noqa: N802
            self.calls += 1
            if retry and self.calls == 1:
                context.abort(grpc.StatusCode.UNAVAILABLE, "Retry the batch")
            return ExportTraceServiceResponse(partial_success=ExportTracePartialSuccess(rejected_spans=rejected_spans))

    receiver = Receiver()
    with ThreadPoolExecutor(max_workers=1) as executor:
        server = grpc.server(executor)
        add_TraceServiceServicer_to_server(receiver, server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        try:
            expected = pytest.raises(RuntimeError, match="rejected 1 span") if rejected_spans else nullcontext()
            with expected:
                _export_smoke_span(
                    monkeypatch, GrpcSpanExporter(endpoint=f"127.0.0.1:{port}", insecure=True, timeout=5)
                )
        finally:
            server.stop(0).wait()
    assert receiver.calls == (2 if retry else 1)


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
