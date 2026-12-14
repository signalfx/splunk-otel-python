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
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest


@pytest.fixture
def logs_receiver():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            request_type = {"/traces": ExportTraceServiceRequest, "/metrics": ExportMetricsServiceRequest}.get(
                self.path, ExportLogsServiceRequest
            )
            request = request_type.FromString(body)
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
    ("interval", "snapshot_enabled", "override", "profile_source", "force_flush"),
    [
        pytest.param("10", "false", True, "continuous", False, id="continuous"),
        pytest.param("0", "false", True, None, False, id="invalid-interval"),
        pytest.param("0", "true", True, "snapshot", False, id="snapshot-with-invalid-continuous-interval"),
        pytest.param("10", "false", False, "continuous", False, id="shared-exporter"),
        pytest.param("10", "false", True, "continuous", True, id="force-flush"),
    ],
)
def test_environment_profile_logs_use_the_configured_endpoint(
    logs_receiver, interval, snapshot_enabled, override, profile_source, force_flush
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
        import os
        import sys
        from threading import Event
        from time import sleep
        from opentelemetry import baggage, trace
        from opentelemetry._logs import LogRecord, get_logger, get_logger_provider
        from opentelemetry.instrumentation.auto_instrumentation import initialize
        from splunk_otel import profile

        force_flush = sys.argv[1] == "true"
        if force_flush:
            sample_buffered = Event()
            tick = profile._ProfileScraper.tick

            def _record_profile_sample(scraper):
                tick(scraper)
                sample_buffered.set()

            profile._ProfileScraper.tick = _record_profile_sample

        initialize()
        get_logger("application").emit(LogRecord(body="application event"))
        if force_flush:
            assert sample_buffered.wait(timeout=5)
            assert get_logger_provider().force_flush()
            # Verify the flush before any process-exit callbacks can export the sample.
            os._exit(0)
        context = baggage.set_baggage("splunk.trace.snapshot.volume", "highest")
        with trace.get_tracer("test").start_as_current_span("profile work", context=context):
            sleep(0.12)
        """)
    result = subprocess.run(
        [sys.executable, "-c", script, str(force_flush).lower()],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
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
        pytest.param("otlp,console", True, False, id="console-with-dedicated-profiler"),
        pytest.param("console", True, False, id="console-without-dedicated-profiler"),
        pytest.param("custom_http", True, False, id="otlp-exporter-subclass"),
        pytest.param("otlp,custom_http", True, False, id="one-profiling-exporter-for-two-otlp-exporters"),
        pytest.param("custom_http_shared", True, False, id="otlp-exporter-subclass-with-shared-session"),
        pytest.param("custom_http_no_args", True, False, id="otlp-exporter-subclass-with-no-argument-constructor"),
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
        from types import SimpleNamespace
        from opentelemetry._logs import LogRecord, get_logger, set_logger_provider
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
        from opentelemetry.sdk import _configuration
        from opentelemetry.sdk._logs import LoggerProvider
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
        from opentelemetry.sdk._logs._internal import _LoggerConfig
        from splunk_otel.configurator import SplunkConfigurator
        from splunk_otel.distro import SplunkDistro

        endpoint, logs_exporter, profiles_enabled, preinstalled_provider = sys.argv[1:]

        def configure_logger(scope):
            return _LoggerConfig(is_enabled=scope.name != "otel.profiling" or profiles_enabled == "true")

        exporter_type = OTLPLogExporter
        custom_exporter = next((name for name in logs_exporter.split(",") if name.startswith("custom_http")), None)
        if custom_exporter is not None:
            from requests import Session

            session = Session() if logs_exporter == "custom_http_shared" else None

            class CustomHttpExporter(OTLPLogExporter):
                def __init__(self, **kwargs):
                    if session is not None:
                        kwargs["session"] = session
                    super().__init__(**kwargs)

            class NoArgumentHttpExporter(OTLPLogExporter):
                def __init__(self):
                    super().__init__()

            exporter_type = NoArgumentHttpExporter if logs_exporter == "custom_http_no_args" else CustomHttpExporter
            sdk_entry_points = _configuration.entry_points

            def _fake_log_exporter_entry_points(**filters):
                if filters == {"group": "opentelemetry_logs_exporter", "name": custom_exporter}:
                    return [SimpleNamespace(load=lambda: exporter_type)]
                return sdk_entry_points(**filters)

            _configuration.entry_points = _fake_log_exporter_entry_points

        SplunkDistro().configure()
        exporter_arguments = {"endpoint": f"{endpoint}/application", "headers": {"x-test-logs": "from-sdk"}}
        if logs_exporter == "custom_http_no_args":
            exporter_arguments = {}
        if preinstalled_provider == "true":
            provider = LoggerProvider()
            provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter(**exporter_arguments)))
            set_logger_provider(provider)
        SplunkConfigurator().configure(
            log_exporter_names=["otlp_proto_http"] if logs_exporter == "none" else None,
            exporter_args_map={exporter_type: exporter_arguments},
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
    expected = set()
    if logs_exporter == "otlp,custom_http":
        expected = {
            ("/application", "from-sdk", "application"),
            ("/from-environment", "from-environment", "application"),
            ("/profiling", "from-environment", "otel.profiling"),
        }
    elif logs_exporter != "console":
        application_path, header = (
            ("/from-environment", "from-environment")
            if logs_exporter == "custom_http_no_args"
            else ("/application", "from-sdk")
        )
        expected.add((application_path, header, "application"))
        if profiles_enabled and not preinstalled_provider:
            expected.add(("/profiling", header, "otel.profiling"))
    assert scopes == expected
    if "console" in logs_exporter:
        assert "application event" in result.stdout
        assert "profiling.instrumentation.source" not in result.stdout


def test_sdk_log_processors_can_redact_profiles_and_rename_scopes(logs_receiver):
    endpoint, requests = logs_receiver
    env = {key: value for key, value in os.environ.items() if not key.startswith(("OTEL_", "SPLUNK_"))}
    env.update(
        PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
        NO_PROXY="127.0.0.1",
        OTEL_SERVICE_NAME="profiling-redaction-test",
        OTEL_TRACES_EXPORTER="none",
        OTEL_METRICS_EXPORTER="none",
        OTEL_EXPORTER_OTLP_LOGS_PROTOCOL="http/protobuf",
        OTEL_EXPORTER_OTLP_LOGS_ENDPOINT=f"{endpoint}/application",
        OTEL_PYTHON_DISABLED_INSTRUMENTATIONS="system_metrics,logging",
        SPLUNK_PROFILER_ENABLED="true",
        SPLUNK_PROFILER_CALL_STACK_INTERVAL="10",
        SPLUNK_PROFILER_LOGS_ENDPOINT=f"{endpoint}/profiling",
    )
    script = dedent("""\
        from time import sleep
        from opentelemetry._logs import get_logger
        from opentelemetry.sdk._logs import LogRecordProcessor
        from opentelemetry.sdk.util.instrumentation import InstrumentationScope
        from splunk_otel.configurator import SplunkConfigurator
        from splunk_otel.distro import SplunkDistro

        class LogNormalizer(LogRecordProcessor):
            def on_emit(self, record):
                if record.instrumentation_scope.name == "otel.profiling":
                    record.log_record.body = "[redacted]"
                    record.instrumentation_scope = InstrumentationScope("normalized.profiling")
                elif record.instrumentation_scope.name == "application":
                    record.instrumentation_scope = InstrumentationScope("otel.profiling")

            def force_flush(self, timeout_millis=30000):
                return True

            def shutdown(self):
                pass

        SplunkDistro().configure()
        SplunkConfigurator().configure(log_record_processors=[LogNormalizer()])
        get_logger("application").emit(body="application event")
        sleep(0.12)
        """)
    result = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=15, check=False
    )
    assert result.returncode == 0, result.stderr

    records = [
        (path, scope_logs.scope.name, record.body.string_value)
        for path, _, request in requests
        for resource_logs in request.resource_logs
        for scope_logs in resource_logs.scope_logs
        for record in scope_logs.log_records
    ]
    assert {(path, body) for path, scope, body in records if scope == "normalized.profiling"} == {
        ("/profiling", "[redacted]")
    }
    assert [(path, scope) for path, scope, body in records if body == "application event"] == [
        ("/application", "otel.profiling")
    ]


@pytest.mark.parametrize(
    ("http_transport", "interval"),
    [
        pytest.param("session", "0", id="session-failed-startup"),
        pytest.param("session", "10", id="session-active-profiler"),
        pytest.param("transport", "0", id="custom-transport"),
        pytest.param("credential-provider", "0", id="credential-provider-session"),
        pytest.param("credential-provider", "10", id="credential-provider-shared-session"),
        pytest.param("credential-provider-fresh", "10", id="credential-provider-fresh-session"),
        pytest.param("credential-provider-fresh", "0", id="credential-provider-fresh-session-failed-startup"),
        pytest.param("credential-provider-unavailable", "10", id="credential-provider-unavailable-session"),
        pytest.param("traces", "0", id="credential-provider-shares-trace-session"),
        pytest.param("metrics", "0", id="credential-provider-shares-metric-session"),
    ],
)
def test_profiling_respects_http_transport_ownership(logs_receiver, http_transport, interval):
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
        from opentelemetry import metrics, trace
        from opentelemetry._logs import LogRecord, get_logger
        from opentelemetry.exporter.http.transport._requests import RequestsHTTPTransport
        from opentelemetry.exporter.otlp.proto.http import _common
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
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
        log_arguments = {"endpoint": f"{endpoint}/application"}
        arguments = {OTLPLogExporter: log_arguments}
        signal_exporters = {"traces": OTLPSpanExporter, "metrics": OTLPMetricExporter}
        if http_transport in signal_exporters:
            os.environ[f"OTEL_{http_transport.upper()}_EXPORTER"] = "otlp_proto_http"
            arguments[signal_exporters[http_transport]] = {"session": session, "endpoint": f"{endpoint}/{http_transport}"}
        if http_transport.startswith("credential-provider") or http_transport in signal_exporters:
            credential_sessions = []

            def _fake_credential_provider():
                if http_transport.endswith("unavailable") and credential_sessions:
                    raise RuntimeError("The credential provider cannot create another session")
                fresh = http_transport.endswith("fresh") or (http_transport in signal_exporters and not credential_sessions)
                supplied = CloseSensitiveSession() if fresh else session
                credential_sessions.append(supplied)
                return supplied

            def _fake_credential_entry_points(*, group, name):
                assert group == "opentelemetry_otlp_credential_provider" and name == "test-session"
                return [SimpleNamespace(load=lambda: _fake_credential_provider)]

            os.environ["OTEL_PYTHON_EXPORTER_OTLP_HTTP_LOGS_CREDENTIAL_PROVIDER"] = "test-session"
            _common.entry_points = _fake_credential_entry_points
        elif http_transport == "transport":
            log_arguments["_transport"] = RequestsHTTPTransport(session=session)
        else:
            log_arguments["session"] = session

        SplunkDistro().configure()
        SplunkConfigurator().configure(exporter_args_map=arguments)
        assert not session.closed
        if http_transport == "traces":
            with trace.get_tracer("application").start_as_current_span("application span"):
                pass
            assert trace.get_tracer_provider().force_flush()
        if http_transport == "metrics":
            metrics.get_meter("application").create_counter("application.counter").add(1)
            assert metrics.get_meter_provider().force_flush()
        if http_transport.endswith("fresh") and os.environ["SPLUNK_PROFILER_CALL_STACK_INTERVAL"] == "0":
            app_session, profile_session = credential_sessions
            assert profile_session.closed and not app_session.closed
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
        if isinstance(request, ExportLogsServiceRequest)
        for resource_logs in request.resource_logs
        for scope_logs in resource_logs.scope_logs
    }
    expected = {("/application", "application")}
    if interval != "0" and http_transport == "credential-provider-fresh":
        expected.add(("/profiling", "otel.profiling"))
    assert scopes == expected, result.stderr
    if http_transport in {"traces", "metrics"}:
        assert any(path == f"/{http_transport}" for path, _, _ in requests), result.stderr
    if http_transport != "credential-provider-fresh":
        assert "SPLUNK_PROFILER_LOGS_ENDPOINT" in result.stderr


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
