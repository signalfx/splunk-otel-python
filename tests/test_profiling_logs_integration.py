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
from time import sleep

import pytest
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest


@pytest.fixture
def logs_receiver():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            request_type = ExportTraceServiceRequest if self.path == "/traces" else ExportLogsServiceRequest
            request = request_type.FromString(body)
            requests.append((self.path, self.headers.get("X-Test-Logs"), request))
            if self.path == "/slow-profiling":
                sleep(1.2)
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
    ("interval", "snapshot_enabled", "override", "profile_source", "check"),
    [
        pytest.param("10", "false", True, "continuous", "exit", id="continuous"),
        pytest.param("0", "false", True, None, "exit", id="invalid-interval"),
        pytest.param("0", "true", True, "snapshot", "exit", id="snapshot-with-invalid-continuous-interval"),
        pytest.param("10", "false", False, "continuous", "exit", id="shared-exporter"),
        pytest.param("10", "false", True, "continuous", "flush", id="force-flush"),
        pytest.param("10", "false", True, "continuous", "slow-profile", id="force-flush-application-first"),
        pytest.param("10", "false", True, "continuous", "slow-exit", id="shutdown-application-first"),
        pytest.param("10", "false", True, "continuous", "sdk-provider", id="sdk-logger-provider-from-environment"),
        pytest.param("10", "true", True, "snapshot", "snapshot-shutdown", id="selected-span-after-provider-shutdown"),
    ],
)
def test_environment_profile_logs_use_the_configured_endpoint(
    logs_receiver, interval, snapshot_enabled, override, profile_source, check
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
        SPLUNK_PROFILER_ENABLED=str(check != "snapshot-shutdown").lower(),
        SPLUNK_PROFILER_CALL_STACK_INTERVAL=interval,
        SPLUNK_SNAPSHOT_PROFILER_ENABLED=snapshot_enabled,
    )
    slow_profiling = check in {"slow-profile", "slow-exit"}
    profile_path = "/slow-profiling" if slow_profiling else "/profiling"
    if override:
        env["SPLUNK_PROFILER_LOGS_ENDPOINT"] = f"{endpoint}{profile_path}"
    if check == "sdk-provider":
        env["OTEL_PYTHON_LOGGER_PROVIDER"] = "sdk_logger_provider"

    script = dedent("""\
        import os
        import sys
        from threading import Event
        from time import sleep
        from opentelemetry import baggage, trace
        from opentelemetry.logs import LogRecord, get_logger, get_logger_provider
        from opentelemetry.instrumentation.auto_instrumentation import initialize
        from splunk_otel import profile

        check = sys.argv[1]
        if check in {"flush", "slow-profile"}:
            sample_buffered = Event()
            tick = profile._ProfileScraper.tick

            def _record_profile_sample(scraper):
                if not sample_buffered.is_set():
                    tick(scraper)
                    sample_buffered.set()

            profile._ProfileScraper.tick = _record_profile_sample

        initialize()
        get_logger("application").emit(LogRecord(body="application event"))
        if check in {"flush", "slow-profile"}:
            assert sample_buffered.wait(timeout=5)
            if check == "slow-profile":
                get_logger_provider().force_flush(timeout_millis=1000)
            else:
                assert get_logger_provider().force_flush()
            # Verify the flush before any process-exit callbacks can export the sample.
            os._exit(0)
        context = baggage.set_baggage("splunk.trace.snapshot.volume", "highest")
        tracer = trace.get_tracer("test")
        with tracer.start_as_current_span("profile work", context=context) as span:
            sleep(0.12)
        if check == "snapshot-shutdown":
            assert span.attributes["splunk.snapshot.profiling"] is True
            get_logger_provider().shutdown()
            with tracer.start_as_current_span("after profiler shutdown", context=context) as later_span:
                assert "splunk.snapshot.profiling" not in later_span.attributes
        """)
    result = subprocess.run(
        [sys.executable, "-c", script, check],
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
    if slow_profiling:
        assert [path for path, _, _ in requests] == ["/application", profile_path]

    source_by_path = {
        (path, attr.value.string_value)
        for path, scope, record in records
        if scope == "otel.profiling"
        for attr in record.attributes
        if attr.key == "profiling.instrumentation.source"
    }
    expected_path = profile_path if override else "/application"
    assert source_by_path == ({(expected_path, profile_source)} if profile_source else set())


@pytest.mark.parametrize(
    ("logs_exporter", "profiles_enabled", "preinstalled_provider"),
    [
        pytest.param("otlp", True, False, id="exporter-arguments"),
        pytest.param("otlp", False, False, id="disabled-profile-logger"),
        pytest.param("otlp_proto_http", True, False, id="explicit-http-without-protocol"),
        pytest.param("none", True, False, id="programmatic-exporter-selection"),
        pytest.param("otlp", True, True, id="preinstalled-logger-provider"),
        pytest.param("otlp,console", True, False, id="console-with-dedicated-profiler"),
        pytest.param("console", True, False, id="console-profiles-stay-local"),
        pytest.param("custom_http", True, False, id="custom-exporter-keeps-profile-logs"),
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
        OTEL_EXPORTER_OTLP_PROTOCOL="grpc",
        OTEL_EXPORTER_OTLP_LOGS_PROTOCOL="http/protobuf",
        OTEL_EXPORTER_OTLP_LOGS_ENDPOINT=f"{endpoint}/from-environment",
        OTEL_EXPORTER_OTLP_LOGS_HEADERS="x-test-logs=from-environment",
        OTEL_BLRP_SCHEDULE_DELAY="60000",
        OTEL_PYTHON_DISABLED_INSTRUMENTATIONS="system_metrics,logging",
        SPLUNK_PROFILER_ENABLED="true",
        SPLUNK_PROFILER_CALL_STACK_INTERVAL="10",
        SPLUNK_PROFILER_LOGS_ENDPOINT=f"{endpoint}/profiling",
    )
    if logs_exporter == "console":
        del env["OTEL_EXPORTER_OTLP_LOGS_PROTOCOL"]
        env["OTEL_EXPORTER_OTLP_PROTOCOL"] = "http/protobuf"
    elif logs_exporter == "otlp_proto_http":
        del env["OTEL_EXPORTER_OTLP_LOGS_PROTOCOL"]
        del env["OTEL_EXPORTER_OTLP_PROTOCOL"]
        env["OTEL_EXPORTER_OTLP_LOGS_TIMEOUT"] = "1"
    elif logs_exporter == "none":
        env["OTEL_EXPORTER_OTLP_LOGS_PROTOCOL"] = "grpc"
        env["OTEL_EXPORTER_OTLP_LOGS_TIMEOUT"] = "1"
    script = dedent("""\
        import sys
        from time import sleep
        from types import SimpleNamespace
        from opentelemetry.logs import LogRecord, get_logger, set_logger_provider
        from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
        from opentelemetry.sdk import _configuration
        from opentelemetry.sdk.logs import LoggerProvider
        from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
        from opentelemetry.sdk.logs._internal import _LoggerConfig
        from splunk_otel.configurator import SplunkConfigurator
        from splunk_otel.distro import SplunkDistro

        endpoint, logs_exporter, profiles_enabled, preinstalled_provider = sys.argv[1:]

        def configure_logger(scope):
            return _LoggerConfig(is_enabled=scope.name != "otel.profiling" or profiles_enabled == "true")

        exporter_type = OTLPLogExporter
        if logs_exporter.startswith("custom_http"):
            class CustomHttpExporter(OTLPLogExporter):
                pass

            class NoArgumentHttpExporter(OTLPLogExporter):
                def __init__(self):
                    super().__init__()

            exporter_type = NoArgumentHttpExporter if logs_exporter == "custom_http_no_args" else CustomHttpExporter
            sdk_entry_points = _configuration.entry_points

            def _fake_log_exporter_entry_points(**filters):
                if filters == {"group": "opentelemetry_logs_exporter", "name": logs_exporter}:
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
    if logs_exporter != "console":
        application_path, header = (
            ("/from-environment", "from-environment")
            if logs_exporter == "custom_http_no_args"
            else ("/application", "from-sdk")
        )
        expected.add((application_path, header, "application"))
        if profiles_enabled and not preinstalled_provider:
            profile_path = application_path if logs_exporter.startswith("custom_http") else "/profiling"
            expected.add((profile_path, header, "otel.profiling"))
    assert scopes == expected
    if "console" in logs_exporter:
        assert "application event" in result.stdout
        assert ("profiling.instrumentation.source" in result.stdout) == (logs_exporter == "console")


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
        from opentelemetry.logs import get_logger, get_logger_provider
        from opentelemetry.sdk.logs import LogRecordProcessor
        from opentelemetry.sdk.logs.export import SimpleLogRecordProcessor
        from opentelemetry.sdk.util.instrumentation import InstrumentationScope
        from splunk_otel import profile
        from splunk_otel.configurator import SplunkConfigurator
        from splunk_otel.distro import SplunkDistro

        timers = []
        start_timer = profile._IntervalTimer.start

        def _track_sampler(timer):
            start_timer(timer)
            timers.append(timer)

        profile._IntervalTimer.start = _track_sampler

        class LogNormalizer(LogRecordProcessor):
            def on_emit(self, record):
                if record.instrumentation_scope.name == "otel.profiling":
                    record.log_record.body = "[redacted]"
                    record.instrumentation_scope = InstrumentationScope("normalized.profiling")
                elif record.instrumentation_scope.name == "application":
                    record.instrumentation_scope = InstrumentationScope("otel.profiling")

            def force_flush(self, timeout_millis=30000):
                return True

            def shutdown(self, timeout_millis=30_000):
                assert timers and all(not timer.thread.is_alive() for timer in timers)

        SplunkDistro().configure()
        SplunkConfigurator().configure(
            log_record_processors=[LogNormalizer()],
            export_log_record_processor=SimpleLogRecordProcessor,
        )
        get_logger("application").emit(body="application event")
        sleep(0.12)
        get_logger_provider().shutdown()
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
    "override", [pytest.param(True, id="dedicated-export"), pytest.param(False, id="shared-export")]
)
@pytest.mark.parametrize("processor_option", ["export_log_record_processor", "log_record_processors"])
def test_profile_export_with_custom_export_processor(logs_receiver, override, processor_option):
    endpoint, requests = logs_receiver
    env = {key: value for key, value in os.environ.items() if not key.startswith(("OTEL_", "SPLUNK_"))}
    env.update(
        PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
        NO_PROXY="127.0.0.1",
        OTEL_SERVICE_NAME="profiling-custom-processor-test",
        OTEL_TRACES_EXPORTER="none",
        OTEL_METRICS_EXPORTER="none",
        OTEL_EXPORTER_OTLP_LOGS_PROTOCOL="http/protobuf",
        OTEL_EXPORTER_OTLP_LOGS_ENDPOINT=f"{endpoint}/application",
        OTEL_PYTHON_DISABLED_INSTRUMENTATIONS="system_metrics,logging",
        SPLUNK_PROFILER_ENABLED="true",
        SPLUNK_PROFILER_CALL_STACK_INTERVAL="10",
    )
    if override:
        env["SPLUNK_PROFILER_LOGS_ENDPOINT"] = f"{endpoint}/profiling"

    script = dedent("""\
        import sys
        from time import sleep
        from opentelemetry.logs import get_logger
        from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
        from opentelemetry.sdk.logs.export import SimpleLogRecordProcessor
        from splunk_otel.configurator import SplunkConfigurator
        from splunk_otel.distro import SplunkDistro

        class RedactingExportProcessor(SimpleLogRecordProcessor):
            def on_emit(self, record):
                if record.instrumentation_scope.name == "otel.profiling":
                    record.log_record.body = "[redacted]"
                super().on_emit(record)

        SplunkDistro().configure()
        processor_option, endpoint = sys.argv[1:]
        if processor_option == "log_record_processors":
            extra_exporter = OTLPLogExporter(endpoint=f"{endpoint}/extra-application")
            SplunkConfigurator().configure(log_record_processors=[RedactingExportProcessor(extra_exporter)])
        else:
            SplunkConfigurator().configure(export_log_record_processor=RedactingExportProcessor)
        get_logger("application").emit(body="application event")
        sleep(0.12)
        """)
    result = subprocess.run(
        [sys.executable, "-c", script, processor_option, endpoint],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr

    records = {
        (path, scope_logs.scope.name, record.body.string_value)
        for path, _, request in requests
        for resource_logs in request.resource_logs
        for scope_logs in resource_logs.scope_logs
        for record in scope_logs.log_records
    }
    application_paths = {"/application"}
    if processor_option == "log_record_processors":
        application_paths.add("/extra-application")
    expected = {(path, "application", "application event") for path in application_paths}
    diagnostic = "Skipping automatic profiling through SPLUNK_PROFILER_LOGS_ENDPOINT"
    if override:
        assert {(path, scope) for path, scope, _ in records} == {(path, "application") for path in application_paths}
        assert diagnostic in result.stderr
        assert processor_option in result.stderr
    else:
        expected.update((path, "otel.profiling", "[redacted]") for path in application_paths)
        assert diagnostic not in result.stderr
    assert records == expected


@pytest.mark.parametrize(
    "transport",
    [
        pytest.param("standard", id="dedicated-standard-session"),
        pytest.param("session", id="custom-session"),
        pytest.param("_transport", id="custom-transport"),
        pytest.param("OTEL_PYTHON_EXPORTER_OTLP_HTTP_CREDENTIAL_PROVIDER", id="http-credential-provider"),
        pytest.param("OTEL_PYTHON_EXPORTER_OTLP_HTTP_LOGS_CREDENTIAL_PROVIDER", id="logs-credential-provider"),
    ],
)
def test_http_profiling_override_uses_only_a_standard_session(logs_receiver, transport):
    endpoint, requests = logs_receiver
    env = {key: value for key, value in os.environ.items() if not key.startswith(("OTEL_", "SPLUNK_"))}
    env.update(
        PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
        NO_PROXY="127.0.0.1",
        OTEL_SERVICE_NAME="profiling-transport-test",
        OTEL_TRACES_EXPORTER="none",
        OTEL_METRICS_EXPORTER="none",
        OTEL_EXPORTER_OTLP_LOGS_PROTOCOL="http/protobuf",
        OTEL_PYTHON_DISABLED_INSTRUMENTATIONS="system_metrics,logging",
        SPLUNK_PROFILER_ENABLED="true",
        SPLUNK_PROFILER_CALL_STACK_INTERVAL="10",
        SPLUNK_PROFILER_LOGS_ENDPOINT=f"{endpoint}/profiling",
    )
    script = dedent("""\
        import os
        import sys
        from time import sleep
        from types import SimpleNamespace

        from opentelemetry import trace
        from opentelemetry.logs import get_logger, get_logger_provider
        from opentelemetry.exporter.http.transport._requests import RequestsHTTPTransport
        from opentelemetry.exporter.otlp.proto.http import _common
        from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.trace import SynchronousMultiSpanProcessor
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from requests import Session
        from splunk_otel.configurator import SplunkConfigurator
        from splunk_otel.distro import SplunkDistro

        class ApplicationSession(Session):
            closed = False

            def close(self):
                self.closed = True
                super().close()

        endpoint, transport = sys.argv[1:]
        session = ApplicationSession()
        session.headers["X-Test-Logs"] = "from-application-session"
        nested = SynchronousMultiSpanProcessor()
        nested.add_span_processor(SimpleSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint}/traces", session=session)))

        log_arguments = {"endpoint": f"{endpoint}/application"}
        uses_credential_provider = transport.startswith("OTEL_")
        credential_calls = []

        if uses_credential_provider:
            def _provide_application_session():
                credential_calls.append(session)
                return session

            def _fake_credential_entry_points(*, group, name):
                assert group == "opentelemetry_otlp_credential_provider" and name == "test-session"
                return [SimpleNamespace(load=lambda: _provide_application_session)]

            os.environ[transport] = "test-session"
            _common.entry_points = _fake_credential_entry_points
        elif transport == "session":
            log_arguments["session"] = session
        elif transport == "_transport":
            log_arguments["_transport"] = RequestsHTTPTransport(session=session)

        SplunkDistro().configure()
        SplunkConfigurator().configure(
            exporter_args_map={OTLPLogExporter: log_arguments},
            span_processors=[nested],
        )
        assert credential_calls == ([session] if uses_credential_provider else [])
        assert not session.closed
        with trace.get_tracer("application").start_as_current_span("application span"):
            pass
        assert trace.get_tracer_provider().force_flush()
        get_logger("application").emit(body="application event")
        sleep(0.12)
        assert get_logger_provider().force_flush()
        """)
    result = subprocess.run(
        [sys.executable, "-c", script, endpoint, transport],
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
        if isinstance(request, ExportLogsServiceRequest)
        for resource_logs in request.resource_logs
        for scope_logs in resource_logs.scope_logs
    }
    expected = {
        ("/application", None if transport == "standard" else "from-application-session", "application"),
    }
    if transport == "standard":
        expected.add(("/profiling", None, "otel.profiling"))
    else:
        reason = transport if transport.startswith("OTEL_") else "custom HTTP session or transport"
        assert "SPLUNK_PROFILER_LOGS_ENDPOINT" in result.stderr
        assert reason in result.stderr
    assert scopes == expected, result.stderr
    assert any(path == "/traces" for path, _, _ in requests), result.stderr


@pytest.mark.parametrize("automatic_enabled", [False, True], ids=["manual-only", "with-automatic-profiler"])
def test_manual_profiling_uses_application_logs_with_profile_endpoint_override(logs_receiver, automatic_enabled):
    endpoint, requests = logs_receiver
    env = {key: value for key, value in os.environ.items() if not key.startswith(("OTEL_", "SPLUNK_"))}
    env.update(
        PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
        NO_PROXY="127.0.0.1",
        OTEL_SERVICE_NAME="automatic-profiler",
        OTEL_TRACES_EXPORTER="none",
        OTEL_METRICS_EXPORTER="none",
        OTEL_EXPORTER_OTLP_LOGS_PROTOCOL="http/protobuf",
        OTEL_EXPORTER_OTLP_LOGS_ENDPOINT=f"{endpoint}/application",
        OTEL_PYTHON_DISABLED_INSTRUMENTATIONS="system_metrics,logging",
        SPLUNK_PROFILER_ENABLED=str(automatic_enabled).lower(),
        SPLUNK_PROFILER_CALL_STACK_INTERVAL="10",
        SPLUNK_PROFILER_LOGS_ENDPOINT=f"{endpoint}/profiling",
    )
    script = dedent("""\
        import os
        from threading import Event
        from opentelemetry.logs import get_logger_provider
        from opentelemetry.instrumentation.auto_instrumentation import initialize
        from splunk_otel import profile
        from splunk_otel.env import Env

        automatic_sample = Event()
        manual_sample = Event()
        tick = profile._ProfileScraper.tick

        def _record_sample(scraper):
            tick(scraper)
            sample = manual_sample if scraper.interval_millis == 11 else automatic_sample
            sample.set()

        profile._ProfileScraper.tick = _record_sample
        initialize(swallow_exceptions=False)
        manual = profile.start_profiling(Env({
            "OTEL_SERVICE_NAME": "manual-profiler", "SPLUNK_PROFILER_CALL_STACK_INTERVAL": "11"
        }))
        assert manual is not None and manual_sample.wait(timeout=5)
        manual.stop()
        if os.environ["SPLUNK_PROFILER_ENABLED"] == "true":
            assert automatic_sample.wait(timeout=5)
        assert get_logger_provider().force_flush()
        """)
    result = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=15, check=False
    )
    assert result.returncode == 0, result.stderr

    profiles = {
        (path, attribute.value.string_value)
        for path, _, request in requests
        for resource_logs in request.resource_logs
        if any(scope_logs.scope.name == "otel.profiling" for scope_logs in resource_logs.scope_logs)
        for attribute in resource_logs.resource.attributes
        if attribute.key == "service.name"
    }
    expected = {("/application", "manual-profiler")}
    if automatic_enabled:
        expected.add(("/profiling", "automatic-profiler"))
    assert profiles == expected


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
