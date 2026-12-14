# Copyright Splunk Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import atexit
import math
import os
import subprocess
import sys
from dataclasses import dataclass
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from queue import Empty, Queue
from textwrap import dedent
from threading import Event, Thread, TIMEOUT_MAX
from uuid import UUID

import pytest
import yaml
from opentelemetry._opamp.agent import OpAMPAgent
from opentelemetry._opamp.proto import opamp_pb2

import splunk_otel
from splunk_otel.env import Env
from splunk_otel.opamp import (
    _build_client,
    _start_agent,
    build_effective_config_report,
)
from splunk_otel.profile import ProfilingStartupResult


@dataclass(frozen=True)
class _ReceivedRequest:
    message: opamp_pb2.AgentToServer
    instance_uid_header: str | None
    body: bytes


class _OpAMPServer:
    def __init__(self):
        self._requests = Queue()
        self._responses = Queue()
        self._finishing = Event()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                status, response = server.handle_request(
                    _ReceivedRequest(
                        opamp_pb2.AgentToServer.FromString(body),
                        self.headers.get("OpAMP-Instance-UID"),
                        body,
                    )
                )
                response_body = response.SerializeToString()
                self.send_response(status)
                self.send_header("Content-Type", "application/x-protobuf")
                self.send_header("Content-Length", str(len(response_body)))
                self.end_headers()
                self.wfile.write(response_body)

            def log_message(self, *_args):
                pass

        self._http_server = HTTPServer(("127.0.0.1", 0), Handler)
        self.endpoint = f"http://127.0.0.1:{self._http_server.server_port}/v1/opamp"
        self._thread = Thread(target=partial(self._http_server.serve_forever, poll_interval=0.01), daemon=True)

    def start(self):
        self._thread.start()

    def handle_request(self, request):
        self._requests.put(request)
        while not self._finishing.is_set():
            try:
                return self._responses.get(timeout=0.05)
            except Empty:
                continue
        return 200, opamp_pb2.ServerToAgent()

    def next_request(self):
        try:
            return self._requests.get(timeout=5)
        except Empty:
            pytest.fail("No OpAMP HTTP request received within 5 seconds")

    def respond(self, message=None, *, status=200):
        self._responses.put((status, message if message is not None else opamp_pb2.ServerToAgent()))

    def finish_requests(self):
        # Let pending requests and the disconnect complete even when a test fails.
        self._finishing.set()

    def close(self):
        self.finish_requests()
        self._http_server.shutdown()
        self._http_server.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def opamp_server(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    server = _OpAMPServer()
    server.start()
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def opamp_agent_factory(opamp_server):
    agents = []

    def start_agent(*, polling_interval_ms=60000):
        client = _build_client(opamp_server.endpoint, {"service.name": "opamp-integration-test"})
        agent = _start_agent(
            polling_interval_ms,
            build_effective_config_report(Env({}), ProfilingStartupResult()),
            client,
            # Use public constructor options to test retry exhaustion without long backoffs.
            agent_factory=partial(OpAMPAgent, max_retries=1, initial_backoff=0),
        )
        agents.append(agent)
        return agent, client

    try:
        yield start_agent
    finally:
        opamp_server.finish_requests()
        for agent in agents:
            try:
                agent.stop(timeout=5)
            finally:
                atexit.unregister(agent.stop)


def _finish_instrumented_process(process: subprocess.Popen[str], opamp_server: _OpAMPServer) -> str:
    opamp_server.finish_requests()
    try:
        stdout, stderr = process.communicate(input="\n", timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        raise
    assert process.returncode == 0, f"{stdout}\n{stderr}"
    return stderr


_OVERSIZED_PROFILING_INTERVAL = (math.ceil(TIMEOUT_MAX) + 1) * 1000
_OTLP_PROVIDERS_YAML = dedent("""\
    tracer_provider:
      processors:
        - simple: {exporter: {otlp_http: {}}}
    meter_provider:
      readers:
        - periodic: {exporter: {otlp_http: {}}}
    logger_provider:
      processors:
        - batch: {exporter: {otlp_http: {}}}
""")


@pytest.mark.parametrize(
    ("config_yaml", "report_yaml", "expect_interval_warning", "env_overrides"),
    [
        pytest.param("", "", False, {}, id="no-exporters"),
        pytest.param(
            """\
            distribution:
              splunk:
                profiling:
                  exporter:
                    otlp_log_http:
                      endpoint: http://127.0.0.1:1/v1/profiles
                  callgraphs: {}
            """,
            """\
            distribution:
              splunk:
                profiling:
                  exporter:
                    otlp_log_http:
                      endpoint: http://127.0.0.1:1/v1/profiles
                  callgraphs:
                    sampling_interval: 10
                    selection_probability: 0.01
            """,
            False,
            {},
            id="profiling-only",
        ),
        pytest.param(
            """\
            distribution:
              splunk:
                profiling:
                  exporter:
                    otlp_log_http:
                      endpoint: http://127.0.0.1:1/v1/profiles
                      timeout: 100
                  always_on:
                    cpu_profiler:
                      sampling_interval: 425
            """,
            """\
            distribution:
              splunk:
                profiling:
                  exporter:
                    otlp_log_http:
                      endpoint: http://127.0.0.1:1/v1/profiles
                  always_on:
                    cpu_profiler:
                      sampling_interval: 425
            """,
            False,
            {},
            id="continuous-profiling",
        ),
        pytest.param(
            f"""\
            distribution:
              splunk:
                profiling:
                  callgraphs:
                    sampling_interval: {_OVERSIZED_PROFILING_INTERVAL}
            """,
            "",
            True,
            {},
            id="oversized-callgraphs",
        ),
        pytest.param(
            _OTLP_PROVIDERS_YAML + "distribution: {splunk: {profiling: {callgraphs: {}}}}\n",
            """\
            distribution:
              splunk:
                profiling:
                  callgraphs:
                    sampling_interval: 10
                    selection_probability: 0.01
            """,
            False,
            {"OTEL_SDK_DISABLED": "true"},
            id="disabled-sdk",
        ),
        pytest.param(
            _OTLP_PROVIDERS_YAML,
            "",
            False,
            {"SPLUNK_TEST_PREINSTALL_APP_PROVIDERS": "true"},
            id="application-providers",
        ),
        pytest.param(
            f"""\
            tracer_provider:
              processors:
                - simple:
                    exporter:
                      otlp_http:
                        endpoint: ${{TRACE_ENDPOINT}}
                        headers:
                          - name: authorization
                            value: private-header
                - simple:
                    exporter:
                      otlp_http:
                        endpoint: http://localhost:/v1/trace path
                - batch:
                    exporter:
                      otlp_grpc: {{}}
                - batch:
                    exporter:
                      otlp_grpc:
                        endpoint: unix:/var/run/otlp.sock
                - simple:
                    exporter:
                      otlp_http:
                        endpoint: ${{INVALID_TRACE_ENDPOINT}}
            meter_provider:
              readers:
                - periodic:
                    exporter:
                      otlp_http: {{}}
            logger_provider:
              processors:
                - batch:
                    exporter:
                      otlp_http: {{}}
                - simple:
                    exporter:
                      console: {{}}
            distribution:
              splunk:
                profiling:
                  always_on:
                    cpu_profiler:
                      sampling_interval: {_OVERSIZED_PROFILING_INTERVAL}
                  callgraphs: {{}}
            """,
            """\
            tracer_provider:
              processors:
                - simple:
                    exporter:
                      otlp_http:
                        endpoint: http://127.0.0.1:1/v1/traces
                - simple:
                    exporter:
                      otlp_http:
                        endpoint: http://localhost/v1/trace%20path
                - batch:
                    exporter:
                      otlp_grpc:
                        endpoint: http://localhost:4317
                - batch:
                    exporter:
                      otlp_grpc:
                        endpoint: unix:/var/run/otlp.sock
            meter_provider:
              readers:
                - periodic:
                    exporter:
                      otlp_http:
                        endpoint: http://localhost:4318/v1/metrics
            logger_provider:
              processors:
                - batch:
                    exporter:
                      otlp_http:
                        endpoint: http://localhost:4318/v1/logs
            distribution:
              splunk:
                profiling:
                  exporter:
                    otlp_log_http:
                      endpoint: http://localhost:4318/v1/logs
                  callgraphs:
                    sampling_interval: 10
                    selection_probability: 0.01
            """,
            True,
            {},
            id="all-exporters",
        ),
    ],
)
def test_declarative_startup_sends_effective_yaml(
    opamp_server, tmp_path, config_yaml, report_yaml, expect_interval_warning, env_overrides
):
    config_file = "agent.yaml"
    config = yaml.safe_load(dedent(config_yaml)) or {}
    config.update(
        file_format="1.0",
        resource={"attributes": [{"name": "service.name", "value": "yaml-opamp-test"}]},
    )
    splunk = config.setdefault("distribution", {}).setdefault("splunk", {})
    splunk["opamp/development"] = {"endpoint": opamp_server.endpoint, "polling_interval": 50}
    expected_report = {"otel_config_file": config_file, **(yaml.safe_load(dedent(report_yaml)) or {})}

    (tmp_path / config_file).write_text(yaml.safe_dump(config), encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith(("OTEL_", "SPLUNK_"))}
    env.update(
        PYTHONPATH=str(Path(splunk_otel.__file__).resolve().parents[1]),
        OTEL_CONFIG_FILE=config_file,
        OTEL_PYTHON_DISABLED_INSTRUMENTATIONS="system_metrics,logging",
        SPLUNK_OPAMP_ENABLED="false",
        SPLUNK_OPAMP_ENDPOINT="http://127.0.0.1:1/v1/opamp",
        TRACE_ENDPOINT="http://alice:secret@%31%32%37.0.0.1:1/v1/traces?token=private value#fragment",
        INVALID_TRACE_ENDPOINT="fixture-user:placeholder@localhost:1/v1/traces",
    )
    env.update(env_overrides)
    script = dedent("""\
        import os

        from opentelemetry.instrumentation.auto_instrumentation import initialize

        if os.environ.get("SPLUNK_TEST_PREINSTALL_APP_PROVIDERS") == "true":
            from opentelemetry.configuration import load_config_file
            from opentelemetry.configuration._logger_provider import configure_logger_provider
            from opentelemetry.configuration._meter_provider import configure_meter_provider
            from opentelemetry.configuration._tracer_provider import configure_tracer_provider
            from opentelemetry.sdk.resources import Resource

            app_config = load_config_file(os.environ["OTEL_CONFIG_FILE"])
            app_resource = Resource({"service.name": "application-service"})
            configure_tracer_provider(app_config.tracer_provider, app_resource)
            configure_meter_provider(app_config.meter_provider, app_resource)
            configure_logger_provider(app_config.logger_provider, app_resource)

        initialize(swallow_exceptions=False)
        input()
    """)
    with subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            initial = opamp_server.next_request().message
            identity = {
                attribute.key: attribute.value.string_value
                for attribute in initial.agent_description.identifying_attributes
            }
            assert identity["service.name"] == "yaml-opamp-test"
            files = initial.effective_config.config_map.config_map
            assert list(files) == [config_file]
            assert files[config_file].content_type == "application/yaml; vendor=splunk; v=1.0.0"
            assert yaml.safe_load(files[config_file].body) == expected_report

            opamp_server.respond()
            heartbeat = opamp_server.next_request().message
            assert heartbeat.sequence_num == initial.sequence_num + 1
            assert not heartbeat.HasField("effective_config")
        finally:
            stderr = _finish_instrumented_process(process, opamp_server)

    if expect_interval_warning:
        assert "Profiling sampling interval exceeds the platform timeout limit" in stderr


@pytest.mark.parametrize(
    ("profilers_enabled", "configured_intervals", "expected_intervals", "logs_exporter", "expected_snapshot_enabled"),
    [
        pytest.param("false", ("750", "17"), ("750", "17"), "otlp", "false", id="disabled"),
        pytest.param("true", ("0", "0"), ("1000", "10"), "otlp", "false", id="zero-intervals"),
        pytest.param("true", ("0", "17"), ("1000", "17"), "otlp", "true", id="dedicated-exporter"),
        pytest.param("true", ("0", "17"), ("1000", "17"), "none", "false", id="otlp-disabled"),
    ],
)
def test_environment_startup_reports_effective_profiling_settings(
    opamp_server, profilers_enabled, configured_intervals, expected_intervals, logs_exporter, expected_snapshot_enabled
):
    continuous_interval, snapshot_interval = configured_intervals
    env = {key: value for key, value in os.environ.items() if not key.startswith(("OTEL_", "SPLUNK_"))}
    env.update(
        PYTHONPATH=str(Path(splunk_otel.__file__).resolve().parents[1]),
        OTEL_TRACES_EXPORTER="none",
        OTEL_METRICS_EXPORTER="none",
        OTEL_LOGS_EXPORTER=logs_exporter,
        OTEL_EXPORTER_OTLP_LOGS_PROTOCOL="http/protobuf",
        OTEL_EXPORTER_OTLP_LOGS_ENDPOINT="http://127.0.0.1:1/application",
        OTEL_PYTHON_LOGGING_AUTO_INSTRUMENTATION_ENABLED="false",
        OTEL_PYTHON_DISABLED_INSTRUMENTATIONS="system_metrics,logging",
        SPLUNK_OPAMP_ENABLED="true",
        SPLUNK_OPAMP_ENDPOINT=opamp_server.endpoint,
        SPLUNK_PROFILER_ENABLED=profilers_enabled,
        SPLUNK_PROFILER_CALL_STACK_INTERVAL=continuous_interval,
        SPLUNK_PROFILER_LOGS_ENDPOINT="http://user:example@127.0.0.1:2/profiling?key=example#fragment",
        SPLUNK_SNAPSHOT_PROFILER_ENABLED=profilers_enabled,
        SPLUNK_SNAPSHOT_SAMPLING_INTERVAL=snapshot_interval,
    )
    script = dedent("""\
        from opentelemetry.instrumentation.auto_instrumentation import initialize

        initialize(swallow_exceptions=False)
        input()
    """)
    with subprocess.Popen(
        [sys.executable, "-c", script],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            initial = opamp_server.next_request().message
        finally:
            _finish_instrumented_process(process, opamp_server)

    config_file = initial.effective_config.config_map.config_map["environment"]
    report = dict(line.split("=", 1) for line in config_file.body.decode().splitlines())
    assert report["SPLUNK_PROFILER_ENABLED"] == "false"
    assert report["SPLUNK_SNAPSHOT_PROFILER_ENABLED"] == expected_snapshot_enabled
    assert (
        report["SPLUNK_PROFILER_CALL_STACK_INTERVAL"],
        report["SPLUNK_SNAPSHOT_PROFILER_SAMPLING_INTERVAL"],
    ) == expected_intervals
    assert report["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"] == "http://127.0.0.1:1/application"
    if expected_snapshot_enabled == "true" and logs_exporter == "otlp":
        assert report["SPLUNK_PROFILER_LOGS_ENDPOINT"] == "http://127.0.0.1:2/profiling"
    else:
        assert "SPLUNK_PROFILER_LOGS_ENDPOINT" not in report


def test_initial_state_retries_beyond_retry_limit_before_sending_heartbeats(opamp_server, opamp_agent_factory):
    opamp_agent_factory(polling_interval_ms=10)
    initial = opamp_server.next_request()
    assert initial.message.HasField("agent_description")
    config_file = initial.message.effective_config.config_map.config_map["environment"]
    assert config_file.content_type == "text/plain; format=properties; vendor=splunk; v=1.0.0"
    assert config_file.body.decode() == build_effective_config_report(Env({}), ProfilingStartupResult()).body

    # Exceed max_retries=1: every failed attempt must still send the initial state.
    for _ in range(3):
        opamp_server.respond(status=503)
        retry = opamp_server.next_request()
        assert retry.body == initial.body

    opamp_server.respond()
    heartbeat = opamp_server.next_request()
    assert not heartbeat.message.HasField("agent_description")
    assert not heartbeat.message.HasField("effective_config")
    assert heartbeat.message.sequence_num == initial.message.sequence_num + 1


def test_queued_messages_use_server_assigned_instance_id_in_body_and_header(opamp_server, opamp_agent_factory):
    agent, client = opamp_agent_factory()
    initial = opamp_server.next_request()
    assigned_uid = UUID("12345678-1234-4234-8234-123456789abc")
    assert initial.message.instance_uid != assigned_uid.bytes
    assert initial.instance_uid_header == str(UUID(bytes=initial.message.instance_uid))

    agent.send(client.build_heartbeat_message())
    agent.send(client.build_full_state_message())
    opamp_server.respond(
        opamp_pb2.ServerToAgent(agent_identification=opamp_pb2.AgentIdentification(new_instance_uid=assigned_uid.bytes))
    )

    for sequence_num in (1, 2):
        request = opamp_server.next_request()
        assert request.message.instance_uid == assigned_uid.bytes
        assert request.instance_uid_header == str(assigned_uid)
        assert request.message.sequence_num == sequence_num
        opamp_server.respond()


def test_retries_reuse_sequence_number_and_queued_messages_get_consecutive_numbers(opamp_server, opamp_agent_factory):
    agent, client = opamp_agent_factory()
    initial = opamp_server.next_request()
    assert initial.message.sequence_num == 0

    for _ in range(3):
        agent.send(client.build_heartbeat_message())
    opamp_server.respond()
    first = opamp_server.next_request()
    assert first.message.sequence_num == 1

    opamp_server.respond(status=503)
    retry = opamp_server.next_request()
    assert retry.body == first.body
    assert retry.instance_uid_header == first.instance_uid_header
    opamp_server.respond()

    for sequence_num in (2, 3):
        request = opamp_server.next_request()
        assert request.message.sequence_num == sequence_num
        opamp_server.respond()
