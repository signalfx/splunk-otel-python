# Copyright Splunk Inc.
# SPDX-License-Identifier: Apache-2.0

import os
import subprocess
import sys
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from textwrap import dedent
from threading import Thread

import pytest
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest


@pytest.fixture
def logs_receiver():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            request = ExportLogsServiceRequest.FromString(body)
            requests.append((self.path, self.headers.get("X-Test-Logs"), request))
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=partial(server.serve_forever, poll_interval=0.01), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.mark.parametrize(
    ("interval", "snapshot_enabled", "override", "profile_source"),
    [
        pytest.param("10", "false", True, "continuous", id="continuous"),
        pytest.param("0", "false", True, None, id="invalid-interval"),
        pytest.param("0", "true", True, "snapshot", id="snapshot-with-invalid-continuous-interval"),
        pytest.param("10", "false", False, "continuous", id="shared-exporter"),
    ],
)
def test_environment_profile_logs_use_the_configured_endpoint(
    logs_receiver, interval, snapshot_enabled, override, profile_source
):
    endpoint, requests = logs_receiver
    env = {key: value for key, value in os.environ.items() if not key.startswith(("OTEL_", "SPLUNK_"))}
    env.update(
        PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
        NO_PROXY="127.0.0.1",
        OTEL_TRACES_EXPORTER="none",
        OTEL_METRICS_EXPORTER="none",
        OTEL_EXPORTER_OTLP_LOGS_PROTOCOL="http/protobuf",
        OTEL_EXPORTER_OTLP_LOGS_ENDPOINT=f"{endpoint}/application",
        OTEL_EXPORTER_OTLP_LOGS_HEADERS="x-test-logs=enabled",
        OTEL_BLRP_SCHEDULE_DELAY="60000",
        OTEL_PYTHON_DISABLED_INSTRUMENTATIONS="system_metrics,logging",
        SPLUNK_PROFILER_ENABLED="true",
        SPLUNK_PROFILER_CALL_STACK_INTERVAL=interval,
        SPLUNK_SNAPSHOT_PROFILER_ENABLED=snapshot_enabled,
    )
    if override:
        env["SPLUNK_PROFILER_LOGS_ENDPOINT"] = f"{endpoint}/profiling"

    script = dedent("""\
        from time import sleep
        from opentelemetry import baggage, trace
        from opentelemetry._logs import LogRecord, get_logger
        from opentelemetry.instrumentation.auto_instrumentation import initialize

        initialize()
        get_logger("application").emit(LogRecord(body="application event"))
        context = baggage.set_baggage("splunk.trace.snapshot.volume", "highest")
        with trace.get_tracer("test").start_as_current_span("profile work", context=context):
            sleep(0.12)
        """)
    result = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=15, check=False
    )
    assert result.returncode == 0, result.stderr

    records = [
        (path, scope_logs.scope.name, record)
        for path, _, request in requests
        for resource_logs in request.resource_logs
        for scope_logs in resource_logs.scope_logs
        for record in scope_logs.log_records
    ]
    assert [path for path, _, record in records if record.body.string_value == "application event"] == ["/application"]
    assert {header for _, header, _ in requests} == {"enabled"}

    source_by_path = {
        (path, attr.value.string_value)
        for path, scope, record in records
        if scope == "otel.profiling"
        for attr in record.attributes
        if attr.key == "profiling.instrumentation.source"
    }
    expected_path = "/profiling" if override else "/application"
    assert source_by_path == ({(expected_path, profile_source)} if profile_source else set())
