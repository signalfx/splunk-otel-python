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


@pytest.mark.parametrize(
    ("logs_exporter", "profiles_enabled", "preinstalled_provider"),
    [
        pytest.param("otlp", True, False, id="exporter-arguments"),
        pytest.param("otlp", False, False, id="disabled-profile-logger"),
        pytest.param("none", True, False, id="programmatic-exporter-selection"),
        pytest.param("otlp", True, True, id="preinstalled-logger-provider"),
    ],
)
def test_dedicated_profile_exporter_uses_sdk_log_configuration(
    logs_receiver, logs_exporter, profiles_enabled, preinstalled_provider
):
    endpoint, requests = logs_receiver
    env = {key: value for key, value in os.environ.items() if not key.startswith(("OTEL_", "SPLUNK_"))}
    env.update(
        PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
        NO_PROXY="127.0.0.1",
        OTEL_SERVICE_NAME="profiling-sdk-settings-test",
        OTEL_TRACES_EXPORTER="none",
        OTEL_METRICS_EXPORTER="none",
        OTEL_LOGS_EXPORTER=logs_exporter,
        OTEL_EXPORTER_OTLP_LOGS_PROTOCOL="http/protobuf",
        OTEL_EXPORTER_OTLP_LOGS_ENDPOINT=f"{endpoint}/from-environment",
        OTEL_EXPORTER_OTLP_LOGS_HEADERS="x-test-logs=from-environment",
        OTEL_BLRP_SCHEDULE_DELAY="60000",
        OTEL_PYTHON_DISABLED_INSTRUMENTATIONS="system_metrics,logging",
        SPLUNK_PROFILER_ENABLED="true",
        SPLUNK_PROFILER_CALL_STACK_INTERVAL="10",
        SPLUNK_PROFILER_LOGS_ENDPOINT=f"{endpoint}/profiling",
    )
    script = dedent("""\
        import sys
        from time import sleep
        from opentelemetry._logs import LogRecord, get_logger, set_logger_provider
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
        from opentelemetry.sdk._logs import LoggerProvider
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
        from opentelemetry.sdk._logs._internal import _LoggerConfig
        from splunk_otel.configurator import SplunkConfigurator
        from splunk_otel.distro import SplunkDistro

        endpoint, logs_exporter, profiles_enabled, preinstalled_provider = sys.argv[1:]

        def configure_logger(scope):
            return _LoggerConfig(is_enabled=scope.name != "otel.profiling" or profiles_enabled == "true")

        SplunkDistro().configure()
        exporter_arguments = {"endpoint": f"{endpoint}/application", "headers": {"x-test-logs": "from-sdk"}}
        if preinstalled_provider == "true":
            provider = LoggerProvider()
            provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter(**exporter_arguments)))
            set_logger_provider(provider)
        SplunkConfigurator().configure(
            log_exporter_names=["otlp_proto_http"] if logs_exporter == "none" else None,
            exporter_args_map={OTLPLogExporter: exporter_arguments},
            logger_configurator=configure_logger,
        )
        get_logger("application").emit(LogRecord(body="application event"))
        sleep(0.12)
        """)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            endpoint,
            logs_exporter,
            str(profiles_enabled).lower(),
            str(preinstalled_provider).lower(),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr

    scopes = {
        (path, header, scope_logs.scope.name)
        for path, header, request in requests
        for resource_logs in request.resource_logs
        for scope_logs in resource_logs.scope_logs
    }
    expected = {("/application", "from-sdk", "application")}
    if profiles_enabled:
        profile_path = "/application" if preinstalled_provider else "/profiling"
        expected.add((profile_path, "from-sdk", "otel.profiling"))
    assert scopes == expected


@pytest.mark.parametrize(
    ("http_transport", "interval"),
    [
        pytest.param("session", "0", id="session-failed-startup"),
        pytest.param("session", "10", id="session-active-profiler"),
        pytest.param("transport", "0", id="custom-transport"),
        pytest.param("credential-provider", "0", id="credential-provider-session"),
    ],
)
def test_profiling_keeps_supplied_http_transport_with_application_exporter(logs_receiver, http_transport, interval):
    endpoint, requests = logs_receiver
    env = {key: value for key, value in os.environ.items() if not key.startswith(("OTEL_", "SPLUNK_"))}
    env.update(
        PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
        NO_PROXY="127.0.0.1",
        OTEL_SERVICE_NAME="profiling-transport-test",
        OTEL_TRACES_EXPORTER="none",
        OTEL_METRICS_EXPORTER="none",
        OTEL_EXPORTER_OTLP_LOGS_PROTOCOL="http/protobuf",
        OTEL_BLRP_SCHEDULE_DELAY="60000",
        OTEL_PYTHON_DISABLED_INSTRUMENTATIONS="system_metrics,logging",
        SPLUNK_PROFILER_ENABLED="true",
        SPLUNK_PROFILER_CALL_STACK_INTERVAL=interval,
        SPLUNK_PROFILER_LOGS_ENDPOINT=f"{endpoint}/profiling",
    )
    script = dedent("""\
        import os
        import sys
        from time import sleep
        from types import SimpleNamespace

        from requests import Session
        from opentelemetry._logs import LogRecord, get_logger
        from opentelemetry.exporter.http.transport._requests import RequestsHTTPTransport
        from opentelemetry.exporter.otlp.proto.http import _common
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
        from splunk_otel.configurator import SplunkConfigurator
        from splunk_otel.distro import SplunkDistro

        class CloseSensitiveSession(Session):
            closed = False

            def close(self):
                self.closed = True
                super().close()

            def send(self, *args, **kwargs):
                assert not self.closed, "Application tried to use a closed HTTP session"
                return super().send(*args, **kwargs)

        endpoint, http_transport = sys.argv[1:]
        session = CloseSensitiveSession()
        arguments = {"endpoint": f"{endpoint}/application"}
        if http_transport == "credential-provider":
            def _fake_credential_entry_points(*, group, name):
                assert group == "opentelemetry_otlp_credential_provider" and name == "test-session"
                return [SimpleNamespace(load=lambda: lambda: session)]

            os.environ["OTEL_PYTHON_EXPORTER_OTLP_HTTP_LOGS_CREDENTIAL_PROVIDER"] = "test-session"
            _common.entry_points = _fake_credential_entry_points
        elif http_transport == "transport":
            arguments["_transport"] = RequestsHTTPTransport(session=session)
        else:
            arguments["session"] = session

        SplunkDistro().configure()
        SplunkConfigurator().configure(exporter_args_map={OTLPLogExporter: arguments})
        get_logger("application").emit(LogRecord(body="application event"))
        sleep(0.12)
        """)
    result = subprocess.run(
        [sys.executable, "-c", script, endpoint, http_transport],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr

    scopes = {
        (path, scope_logs.scope.name)
        for path, _, request in requests
        for resource_logs in request.resource_logs
        for scope_logs in resource_logs.scope_logs
    }
    expected = {("/application", "application")}
    if interval != "0":
        expected.add(("/application", "otel.profiling"))
    assert scopes == expected, result.stderr


def test_stopping_manual_profiling_releases_its_workers():
    env = {key: value for key, value in os.environ.items() if not key.startswith(("OTEL_", "SPLUNK_"))}
    env.update(
        PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
        SPLUNK_PROFILER_LOGS_ENDPOINT="http://127.0.0.1:1/profiling",
        OTEL_EXPORTER_OTLP_LOGS_PROTOCOL="http/protobuf",
    )
    script = dedent("""\
        from threading import enumerate as threads
        from splunk_otel import profile

        # Measure worker lifetime without exporting samples.
        profile._ProfileScraper.tick = lambda _scraper: None
        initial_threads = set(threads())
        for _ in range(3):
            context = profile.start_profiling()
            assert context is not None
            context.stop()
        remaining_threads = set(threads()) - initial_threads
        assert not remaining_threads, [thread.name for thread in remaining_threads]
        """)
    result = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=15, check=False
    )
    assert result.returncode == 0, result.stderr
