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

import logging
import os
from pathlib import Path
import subprocess
import sys
from textwrap import dedent
from threading import TIMEOUT_MAX

import pytest
from opentelemetry.configuration import ConfigurationError
from opentelemetry.configuration.models import (
    AttributeNameValue,
    OpenTelemetryConfiguration,
    Resource as ResourceConfig,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider

from splunk_otel.configurator import (
    _create_declarative_resource,
    _declarative_server_timing_enabled,
    SplunkConfigurator,
)


def test_disabled_file_skips_sdk_setup(tmp_path, caplog, monkeypatch):
    config_file = tmp_path / "config.yaml"
    config_file.write_text('file_format: "1.0"\ndisabled: true\n')
    monkeypatch.setenv("OTEL_CONFIG_FILE", str(config_file))
    monkeypatch.setattr(
        "splunk_otel.configurator._configure_declarative_providers",
        lambda *_args: pytest.fail("unexpected SDK setup"),
    )

    with caplog.at_level(logging.WARNING):
        SplunkConfigurator().configure()

    assert "disabled=true" in caplog.text


@pytest.mark.parametrize("enable_profiling", [False, True])
def test_environment_configuration_does_not_import_file_configuration(enable_profiling):
    env = {key: value for key, value in os.environ.items() if not key.startswith(("OTEL_", "SPLUNK_"))}
    env.update(
        PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
        OTEL_SERVICE_NAME="environment-test",
        OTEL_TRACES_EXPORTER="none",
        OTEL_METRICS_EXPORTER="none",
        OTEL_LOGS_EXPORTER="none",
        OTEL_PYTHON_DISABLED_INSTRUMENTATIONS="system_metrics",
        SPLUNK_PROFILER_ENABLED=str(enable_profiling).lower(),
        SPLUNK_SNAPSHOT_PROFILER_ENABLED=str(enable_profiling).lower(),
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys\n"
                "from importlib.abc import MetaPathFinder\n"
                "class BlockFileConfigurationImports(MetaPathFinder):\n"
                "    def find_spec(self, fullname, path, target=None):\n"
                "        if fullname.startswith(('opentelemetry.configuration', 'jsonschema', 'rpds')):\n"
                "            raise ImportError(fullname)\n"
                "sys.meta_path.insert(0, BlockFileConfigurationImports())\n"
                "from splunk_otel.configurator import SplunkConfigurator\n"
                "SplunkConfigurator().configure()\n"
                "assert 'opentelemetry.configuration' not in sys.modules\n"
                "assert 'jsonschema' not in sys.modules\n"
                "assert 'rpds' not in sys.modules\n"
            ),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_invalid_file_fails_configuration(tmp_path, monkeypatch):
    config_file = tmp_path / "config.yaml"
    config_file.write_text('file_format: "1.0"\ndisabled: [\n')
    monkeypatch.setenv("OTEL_CONFIG_FILE", str(config_file))

    with pytest.raises(ConfigurationError):
        SplunkConfigurator().configure()


@pytest.mark.parametrize("mode", ["splunk", "preinstalled", "noop", "custom", "sdk"])
def test_environment_opamp_startup(mode):
    script = dedent("""
        import sys
        from opentelemetry import trace
        from opentelemetry.sdk._configuration import _OTelSDKConfigurator
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from splunk_otel import _environment_profiling, opamp
        from splunk_otel.configurator import SplunkConfigurator

        mode = sys.argv[1]
        if mode == "preinstalled":
            trace.set_tracer_provider(TracerProvider(
                resource=Resource({"service.name": "preinstalled", "service.instance.id": "existing-instance"}),
            ))
        elif mode == "noop":
            trace.set_tracer_provider(trace.NoOpTracerProvider())
        elif mode == "custom":
            class CustomProvider(trace.NoOpTracerProvider):
                resource = Resource({"service.name": "custom"})

            trace.set_tracer_provider(CustomProvider())

        def fail_continuous_profiling(**_kwargs):
            raise RuntimeError("profiler failed to start")

        reports = []
        _environment_profiling._start_continuous_profiling = fail_continuous_profiling
        opamp._build_client = lambda _endpoint, attributes: attributes
        opamp._start_agent = lambda _interval, report, attributes: reports.append((report, attributes))

        configurator = _OTelSDKConfigurator() if mode == "sdk" else SplunkConfigurator()
        configurator.configure(
            resource_attributes={"service.name": "configured", "service.instance.id": "configured-instance"},
        )

        if mode in {"sdk", "noop", "custom"}:
            assert reports == []
        else:
            ((report, attributes),) = reports
            if mode == "preinstalled":
                assert attributes["service.name"] == "preinstalled"
                assert attributes["service.instance.id"] == "existing-instance"
            else:
                assert attributes["service.name"] == "configured"
                assert attributes["service.instance.id"] == "configured-instance"
            settings = dict(line.split("=", 1) for line in report.body.splitlines())
            assert settings["SPLUNK_PROFILER_ENABLED"] == "false"
            assert settings["SPLUNK_PROFILER_CALL_STACK_INTERVAL"] == "750"
    """)
    env = {key: value for key, value in os.environ.items() if not key.startswith(("OTEL_", "SPLUNK_"))}
    env.update(
        PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
        OTEL_TRACES_EXPORTER="none",
        OTEL_METRICS_EXPORTER="none",
        OTEL_LOGS_EXPORTER="none",
        OTEL_PYTHON_DISABLED_INSTRUMENTATIONS="logging",
        SPLUNK_OPAMP_ENABLED="true",
        SPLUNK_PROFILER_ENABLED="true",
        SPLUNK_PROFILER_CALL_STACK_INTERVAL="750",
    )
    result = subprocess.run(
        [sys.executable, "-c", script, mode],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    if mode in {"splunk", "preinstalled"}:
        assert "profiler failed to start" in result.stderr


@pytest.mark.parametrize(
    ("enabled", "interval", "probability", "expected_selection"),
    [
        pytest.param("true", "17", "1", "highest", id="enabled"),
        pytest.param("true", "17", "0", "off", id="custom-probability"),
        pytest.param("true", "0", "1", "", id="invalid-interval"),
        pytest.param("true", "17", "1.5", "", id="invalid-probability"),
        pytest.param("false", "17", "1", "", id="disabled"),
    ],
)
def test_environment_snapshot_selection_depends_on_profiler_setup(enabled, interval, probability, expected_selection):
    script = dedent("""
        import sys
        from opentelemetry.instrumentation.auto_instrumentation import initialize
        from opentelemetry.propagate import extract, inject

        initialize(swallow_exceptions=False)
        key = "splunk.trace.snapshot.volume"
        expected_selection = sys.argv[1]

        for incoming in ("", "highest", "off"):
            carrier = {"baggage": f"{key}={incoming}"} if incoming else {}
            outgoing = {}
            inject(outgoing, context=extract(carrier))
            expected = incoming or expected_selection
            assert outgoing.get("baggage") == (f"{key}={expected}" if expected else None), outgoing
    """)
    env = {key: value for key, value in os.environ.items() if not key.startswith(("OTEL_", "SPLUNK_"))}
    env.update(
        PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
        OTEL_SERVICE_NAME="snapshot-selection-test",
        OTEL_PROPAGATORS="tracecontext,baggage",
        OTEL_TRACES_EXPORTER="none",
        OTEL_METRICS_EXPORTER="none",
        OTEL_LOGS_EXPORTER="none",
        OTEL_PYTHON_DISABLED_INSTRUMENTATIONS="system_metrics,logging",
        SPLUNK_SNAPSHOT_PROFILER_ENABLED=enabled,
        SPLUNK_SNAPSHOT_SAMPLING_INTERVAL=interval,
        SPLUNK_SNAPSHOT_SELECTION_PROBABILITY=probability,
    )
    result = subprocess.run(
        [sys.executable, "-c", script, expected_selection],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("existing_provider", ["none", "sdk", "noop"])
def test_callgraphs_uses_the_registered_tracer_provider(tmp_path, existing_provider):
    config_file = tmp_path / "callgraphs.yaml"
    config_file.write_text(
        'file_format: "1.0"\n'
        "resource:\n"
        "  attributes:\n"
        "    - name: service.name\n"
        "      value: yaml-service\n"
        "distribution:\n"
        "  splunk:\n"
        "    profiling:\n"
        "      callgraphs: {}\n"
    )
    script = dedent("""
        import sys
        from unittest.mock import patch
        from opentelemetry import trace
        from opentelemetry.configuration import ConfigurationError
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.sampling import ALWAYS_ON
        from splunk_otel.configurator import SplunkConfigurator

        existing_provider = sys.argv[1]
        original = None
        if existing_provider == "sdk":
            original = TracerProvider(resource=Resource({"service.name": "existing-service"}), sampler=ALWAYS_ON)
        elif existing_provider == "noop":
            original = trace.NoOpTracerProvider()
        if original is not None:
            trace.set_tracer_provider(original)

        if existing_provider == "noop":
            with patch(
                "splunk_otel._declarative_profiling.create_tracer_provider",
                side_effect=AssertionError("Call graphs created a provider despite an incompatible global provider"),
            ):
                try:
                    SplunkConfigurator().configure()
                except ConfigurationError as error:
                    assert "distribution.splunk.profiling.callgraphs" in str(error)
                    assert "already configured" in str(error)
                else:
                    raise AssertionError("Call graphs accepted an incompatible tracer provider")
            assert trace.get_tracer_provider() is original
        else:
            SplunkConfigurator().configure()
            provider = trace.get_tracer_provider()
            assert isinstance(provider, TracerProvider)
            if original is not None:
                assert provider is original
                assert provider.resource.attributes["service.name"] == "existing-service"
            else:
                assert provider.resource.attributes["service.name"] == "yaml-service"
            with trace.get_tracer("test").start_as_current_span("request") as span:
                assert span.is_recording()
            provider.shutdown()
    """)
    env = {key: value for key, value in os.environ.items() if not key.startswith(("OTEL_", "SPLUNK_"))}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    env["OTEL_CONFIG_FILE"] = str(config_file)
    env["OTEL_TRACES_SAMPLER"] = "always_off"
    result = subprocess.run(
        [sys.executable, "-c", script, existing_provider],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_declarative_resource_adds_distro_metadata_and_service_fallback(caplog):
    with caplog.at_level(logging.WARNING):
        resource = _create_declarative_resource(None)

    assert resource.attributes["service.name"] == "unnamed-python-service"
    assert resource.attributes["telemetry.distro.name"] == "splunk-opentelemetry"
    assert resource.attributes["telemetry.distro.version"]
    assert "service.name" in caplog.text


def test_declarative_resource_preserves_explicit_service_name(caplog):
    config = ResourceConfig(attributes=[AttributeNameValue(name="service.name", value="configured-service")])

    with caplog.at_level(logging.WARNING):
        resource = _create_declarative_resource(config)

    assert resource.attributes["service.name"] == "configured-service"
    assert not caplog.text


def test_declarative_server_timing_is_enabled_by_default():
    config = OpenTelemetryConfiguration(file_format="1.0")

    assert _declarative_server_timing_enabled(config)


def test_declarative_server_timing_reads_splunk_http_configuration():
    config = OpenTelemetryConfiguration(
        file_format="1.0",
        distribution={
            "splunk": {
                "instrumentations": {
                    "http": {"trace_response_header_enabled": False},
                },
            },
        },
    )

    assert not _declarative_server_timing_enabled(config)


@pytest.mark.parametrize(
    ("distribution_yaml", "declarative_endpoint"),
    [
        pytest.param(None, None, id="environment"),
        pytest.param("", None, id="declarative-without-opamp"),
        pytest.param(
            "distribution:\n  splunk:\n    opamp/development: {}\n",
            "http://localhost:4320/v1/opamp",
            id="declarative-default-endpoint",
        ),
        pytest.param(
            "distribution:\n  splunk:\n    opamp/development: {endpoint: null}\n",
            None,
            id="declarative-invalid-endpoint",
        ),
        pytest.param(
            "distribution:\n  splunk:\n    opamp/development:\n"
            f"      polling_interval: {int(TIMEOUT_MAX * 1000) + 1}\n",
            None,
            id="declarative-oversized-polling-interval",
        ),
    ],
)
def test_configurator_starts_features_from_active_configuration(
    monkeypatch, tmp_path, distribution_yaml, declarative_endpoint
):
    enable_calls = []
    profiling_calls = []
    environment_opamp_calls = []
    declarative_opamp_endpoints = []
    resource = Resource({"service.name": "test-service"})
    tracer_provider = TracerProvider(resource=resource, shutdown_on_exit=False)
    monkeypatch.setenv("SPLUNK_DB_TRACE_CONTEXT_PROPAGATION_ENABLED", "true")
    monkeypatch.setenv("SPLUNK_OPAMP_ENABLED", "true")
    monkeypatch.setenv("SPLUNK_OPAMP_ENDPOINT", "http://other-collector:4320/v1/opamp")
    if distribution_yaml is not None:
        config_file = tmp_path / "config.yaml"
        config_file.write_text('file_format: "1.0"\n' + distribution_yaml)
        monkeypatch.setenv("OTEL_CONFIG_FILE", str(config_file))
        monkeypatch.setattr("opentelemetry.configuration._propagator.configure_propagator", lambda _config: None)
    else:
        monkeypatch.delenv("OTEL_CONFIG_FILE", raising=False)
    monkeypatch.setattr(
        "opentelemetry.sdk._configuration._OTelSDKConfigurator._configure",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr("splunk_otel.configurator.configure_logging_instrumentation", lambda _env: None)
    monkeypatch.setattr(
        "splunk_otel.configurator.configure_environment_profiling", lambda _env, **_kwargs: profiling_calls.append(True)
    )
    monkeypatch.setattr(
        "splunk_otel.configurator.trace.get_tracer_provider",
        lambda: tracer_provider,
    )
    monkeypatch.setattr(
        "splunk_otel.configurator.start_opamp", lambda resource, **_kwargs: environment_opamp_calls.append(resource)
    )
    monkeypatch.setattr(
        "splunk_otel._declarative_opamp._start_opamp",
        lambda _resource, *, endpoint, **_kwargs: declarative_opamp_endpoints.append(endpoint),
    )
    monkeypatch.setattr(
        "splunk_otel.runtime.enable_postgresql_trace_context_propagation",
        lambda: enable_calls.append(True),
    )

    SplunkConfigurator().configure()

    assert enable_calls == ([True] if distribution_yaml is None else [])
    assert profiling_calls == ([True] if distribution_yaml is None else [])
    assert environment_opamp_calls == ([resource] if distribution_yaml is None else [])
    assert declarative_opamp_endpoints == ([declarative_endpoint] if declarative_endpoint is not None else [])
