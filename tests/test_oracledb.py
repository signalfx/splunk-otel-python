import logging
import sys
from importlib.metadata import EntryPoint, PackageNotFoundError
from types import SimpleNamespace

import pytest
from opentelemetry import trace
from opentelemetry.instrumentation import dependencies
from opentelemetry.instrumentation.dependencies import DependencyConflictError
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from splunk_otel import oracledb as oracle_instrumentation
from splunk_otel.env import Env
from splunk_otel.oracledb import OracleDBInstrumentor


@pytest.fixture(autouse=True)
def fresh_oracle_instrumentor(monkeypatch):
    monkeypatch.setattr(OracleDBInstrumentor, "_instance", None)


@pytest.mark.parametrize(
    ("version", "active"),
    [(None, False), ("3.4.1", False), ("26.1.0", True), ("26.2.0", True)],
)
def test_oracledb_activation(monkeypatch, version, active):
    plugin = install_fake_oracle_plugin(monkeypatch, version)

    instrumentor = OracleDBInstrumentor()
    instrumentor.instrument()

    assert plugin.require_parent_span is (False if active else None)
    assert instrumentor.is_instrumented_by_opentelemetry is active


@pytest.mark.parametrize("version", [None, "3.4.1"])
def test_startup_reports_missing_or_older_driver(monkeypatch, version):
    plugin = install_fake_oracle_plugin(monkeypatch, version)
    instrumentor = OracleDBInstrumentor()

    with pytest.raises(DependencyConflictError):
        instrumentor.instrument(skip_dep_check=True, env=Env({}))

    assert not instrumentor.is_instrumented_by_opentelemetry
    assert plugin.require_parent_span is None


def test_programmatic_instrumentation_can_be_configured_and_restarted(monkeypatch):
    plugin = install_fake_oracle_plugin(monkeypatch, "26.1.0")
    instrumentor = OracleDBInstrumentor()

    instrumentor.instrument(require_parent_span=True)
    OracleDBInstrumentor().instrument(require_parent_span=False)
    assert instrumentor.is_instrumented_by_opentelemetry
    assert plugin.require_parent_span is True

    OracleDBInstrumentor().uninstrument()
    assert not instrumentor.is_instrumented_by_opentelemetry
    assert plugin.require_parent_span is None

    instrumentor.instrument()
    assert instrumentor.is_instrumented_by_opentelemetry
    assert plugin.require_parent_span is False


def test_removing_instrumentation_through_oracle_clears_instrumentor_state(monkeypatch):
    plugin = install_fake_oracle_plugin(monkeypatch, "26.1.0")
    instrumentor = OracleDBInstrumentor()

    instrumentor.instrument()
    plugin.uninstrument()
    assert not instrumentor.is_instrumented_by_opentelemetry
    assert plugin.require_parent_span is None

    instrumentor.instrument(require_parent_span=True)
    assert instrumentor.is_instrumented_by_opentelemetry
    assert plugin.require_parent_span is True


@pytest.mark.parametrize(
    ("startup", "env_store", "options", "expect_sql"),
    [
        pytest.param(True, {}, {}, False, id="startup-default"),
        pytest.param(True, {"SPLUNK_ORACLEDB_SQL_TEXT_ENABLED": "false"}, {}, False, id="startup-disabled"),
        pytest.param(True, {"SPLUNK_ORACLEDB_SQL_TEXT_ENABLED": "true"}, {}, True, id="startup-enabled"),
        pytest.param(False, {"SPLUNK_ORACLEDB_SQL_TEXT_ENABLED": "true"}, {}, False, id="programmatic-default"),
        pytest.param(False, {}, {"db_statement_dump": True}, True, id="programmatic-enabled"),
    ],
)
def test_sql_text_requires_explicit_opt_in(monkeypatch, startup, env_store, options, expect_sql):
    plugin = install_fake_oracle_plugin(monkeypatch, "26.1.0")
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    OracleDBInstrumentor().instrument(tracer_provider=provider, skip_dep_check=startup, env=Env(env_store), **options)
    query = "select :value, 'inline literal' from dual"
    tracer = plugin.connection_handler().tracer
    tracer.start_span("SELECT", attributes={"db.query.text": query, "db.operation.name": "SELECT"}).end()

    (span,) = exporter.get_finished_spans()
    assert span.attributes.get("db.query.text") == (query if expect_sql else None)
    assert span.attributes["db.operation.name"] == "SELECT"


def test_startup_skips_splunk_instrumentation_when_another_oracle_entry_point_exists(monkeypatch):
    plugin = install_fake_oracle_plugin(monkeypatch, "26.1.0")

    def fake_entry_points(*, group, name):
        assert group == "opentelemetry_instrumentor"
        assert name == "oracledb"
        return [
            EntryPoint(name, "splunk_otel.oracledb:OracleDBInstrumentor", group),
            EntryPoint(name, "opentelemetry.instrumentation.oracledb:OracleDBInstrumentor", group),
        ]

    monkeypatch.setattr(oracle_instrumentation, "entry_points", fake_entry_points)
    instrumentor = OracleDBInstrumentor()
    instrumentor.instrument(skip_dep_check=True)

    assert not instrumentor.is_instrumented_by_opentelemetry
    assert plugin.require_parent_span is None


def test_first_application_call_can_replace_startup_settings(monkeypatch):
    plugin = install_fake_oracle_plugin(monkeypatch, "26.1.0")

    instrumentor = OracleDBInstrumentor()
    instrumentor.instrument(skip_dep_check=True)
    instrument = plugin.instrument
    instrument(require_parent_span=True)

    assert not instrumentor.is_instrumented_by_opentelemetry
    instrumentor.uninstrument()
    assert plugin.require_parent_span is True
    with pytest.raises(RuntimeError, match="already enabled"):
        instrument()


def test_invalid_application_options_leave_startup_active(monkeypatch):
    plugin = install_fake_oracle_plugin(monkeypatch, "26.1.0")
    OracleDBInstrumentor().instrument()

    with pytest.raises(TypeError):
        plugin.instrument(unknown=True)

    assert plugin.require_parent_span is False
    plugin.instrument(require_parent_span=True)
    assert plugin.require_parent_span is True


def test_failed_application_settings_leave_existing_and_new_connections_instrumented(monkeypatch):
    plugin = install_fake_oracle_plugin(monkeypatch, "26.1.0")
    instrumentor = OracleDBInstrumentor()
    instrumentor.instrument()
    existing_handler = plugin.connection_handler()

    class FailingMeterProvider:
        def get_meter(self, *args, **kwargs):
            msg = "meter unavailable"
            raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="meter unavailable"):
        plugin.instrument(meter_provider=FailingMeterProvider(), require_parent_span=True)

    assert instrumentor.is_instrumented_by_opentelemetry
    assert existing_handler.active
    assert plugin.connection_handler() is existing_handler
    assert not plugin.connection_handler().require_parent_span


def test_startup_leaves_existing_manual_instrumentation_active(monkeypatch, caplog):
    plugin = install_fake_oracle_plugin(monkeypatch, "26.1.0")
    instrument = plugin.instrument
    uninstrument = plugin.uninstrument
    instrument(require_parent_span=True)

    instrumentor = OracleDBInstrumentor()
    with caplog.at_level(logging.ERROR):
        instrumentor.instrument()

    assert plugin.instrument == instrument
    assert plugin.uninstrument == uninstrument
    assert plugin.require_parent_span is True
    assert not instrumentor.is_instrumented_by_opentelemetry
    assert "Failed to activate Oracle Database instrumentation" in caplog.text


class FakeOracleHandler:
    def __init__(self, require_parent_span, tracer):
        self.require_parent_span = require_parent_span
        self.tracer = tracer
        self.active = True

    def disable(self):
        self.active = False


class FakeOracleParamsHook:
    def __init__(self, handler):
        self.handler = handler

    def __call__(self, params):
        params.handler = self.handler


class FakeOraclePlugin:
    def __init__(self):
        self.base_impl = SimpleNamespace(REGISTERED_PARAMS_HOOKS=[])
        self.instrumentation = SimpleNamespace(
            _build_handler=self.build_handler,
            _global_handler=None,
            _params_hook=None,
            ParamsHook=FakeOracleParamsHook,
        )

    @property
    def hooks(self):
        return self.base_impl.REGISTERED_PARAMS_HOOKS

    @property
    def require_parent_span(self):
        handler = self.instrumentation._global_handler  # noqa: SLF001
        return handler.require_parent_span if handler else None

    def connection_handler(self):
        params = SimpleNamespace()
        for hook in self.hooks:
            hook(params)
        return params.handler

    def build_handler(self, *, require_parent_span, tracer_provider, meter_provider, **kwargs):
        if meter_provider is not None:
            meter_provider.get_meter("oracledb.plugins.opentelemetry")
        tracer = trace.get_tracer("oracledb.plugins.opentelemetry", tracer_provider=tracer_provider)
        return FakeOracleHandler(require_parent_span, tracer)

    def instrument(
        self, *, require_parent_span=False, tracer_provider=None, meter_provider=None, db_statement_dump=False
    ):
        if self.instrumentation._global_handler is not None:  # noqa: SLF001
            msg = "OpenTelemetry instrumentation is already enabled"
            raise RuntimeError(msg)
        handler = self.build_handler(
            require_parent_span=require_parent_span, tracer_provider=tracer_provider, meter_provider=meter_provider
        )
        hook = FakeOracleParamsHook(handler)
        self.hooks.append(hook)
        self.instrumentation._global_handler = handler  # noqa: SLF001
        self.instrumentation._params_hook = hook  # noqa: SLF001

    def uninstrument(self):
        if self.instrumentation._global_handler is not None:  # noqa: SLF001
            self.instrumentation._global_handler.disable()  # noqa: SLF001
            self.hooks.remove(self.instrumentation._params_hook)  # noqa: SLF001
            self.instrumentation._global_handler = None  # noqa: SLF001
            self.instrumentation._params_hook = None  # noqa: SLF001


def install_fake_oracle_plugin(monkeypatch, version):
    def fake_distribution_version(name):
        assert name == "oracledb"
        if version is None:
            raise PackageNotFoundError(name)
        return version

    monkeypatch.setattr(dependencies, "version", fake_distribution_version)
    plugin = FakeOraclePlugin()
    monkeypatch.setitem(sys.modules, "oracledb", SimpleNamespace(base_impl=plugin.base_impl))
    monkeypatch.setitem(sys.modules, "oracledb.plugins", SimpleNamespace(opentelemetry=plugin))
    return plugin
