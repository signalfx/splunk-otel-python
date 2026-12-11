# Copyright Splunk Inc.
# SPDX-License-Identifier: Apache-2.0

import atexit
import logging

from opentelemetry import trace
from opentelemetry._logs import Logger
from opentelemetry.environment_variables import OTEL_LOGS_EXPORTER
from opentelemetry.instrumentation.version import __version__ as version
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.environment_variables import (
    OTEL_EXPORTER_OTLP_LOGS_PROTOCOL,
    OTEL_EXPORTER_OTLP_PROTOCOL,
    OTEL_SERVICE_NAME,
)
from opentelemetry.sdk.resources import Resource

from splunk_otel._logging import log_exception
from splunk_otel.callgraphs.span_processor import CallgraphsSpanProcessor, _DEFAULT_CALLGRAPHS_SAMPLING_INTERVAL_MILLIS
from splunk_otel.env import (
    DEFAULTS,
    Env,
    SPLUNK_PROFILER_ENABLED,
    SPLUNK_PROFILER_CALL_STACK_INTERVAL,
    SPLUNK_PROFILER_LOGS_ENDPOINT,
    SPLUNK_SNAPSHOT_PROFILER_ENABLED,
    SPLUNK_SNAPSHOT_SAMPLING_INTERVAL,
    SPLUNK_SNAPSHOT_SELECTION_PROBABILITY,
)
from splunk_otel.profile import (
    ProfilingContext,
    ProfilingStartupResult,
    _DEFAULT_PROF_CALL_STACK_INTERVAL_MILLIS,
    _get_profiling_logger,
    _start_continuous_profiling,
)
from splunk_otel.propagator import (
    _DEFAULT_CALLGRAPHS_SELECTION_PROBABILITY,
    _set_global_snapshot_selector,
    CallgraphsPropagator,
)


_logger = logging.getLogger(__name__)


def configure_environment_profiling(env: Env) -> ProfilingStartupResult:
    continuous, snapshot_interval = _start_environment_profilers(
        env,
        continuous_enabled=env.is_true(SPLUNK_PROFILER_ENABLED),
        snapshot_enabled=env.is_true(SPLUNK_SNAPSHOT_PROFILER_ENABLED),
    )
    if snapshot_interval is None:
        try:
            _set_global_snapshot_selector(None)
        except Exception:  # noqa: BLE001
            log_exception(_logger, "Failed to clear snapshot selection")
    return ProfilingStartupResult(
        continuous_interval_millis=continuous[1] if continuous is not None else None,
        snapshot_interval_millis=snapshot_interval,
    )


def start_continuous_profiling_from_env(env: Env) -> tuple[ProfilingContext, int] | None:
    continuous, _ = _start_environment_profilers(env, continuous_enabled=True, snapshot_enabled=False)
    return continuous


def _start_environment_profilers(
    env: Env, *, continuous_enabled: bool, snapshot_enabled: bool
) -> tuple[tuple[ProfilingContext, int] | None, int | None]:
    if not (continuous_enabled or snapshot_enabled):
        return None, None

    provider = None
    try:
        resource = _mk_resource(env.getval(OTEL_SERVICE_NAME))
        provider = _create_profiling_logger_provider(env, resource)
        logger = _get_profiling_logger(provider)
    except Exception:  # noqa: BLE001
        log_exception(_logger, "Failed to configure profiling logs from environment settings")
        if provider is not None:
            _shutdown_profiling_logger_provider(provider)
        return None, None

    continuous = _start_continuous_from_env(env, resource, logger) if continuous_enabled else None
    snapshot = _start_snapshot_from_env(env, resource, logger) if snapshot_enabled else None
    if provider is not None:
        if snapshot is not None:
            # The tracer provider registered shutdown before the profiling logger provider.
            atexit.register(snapshot[0].shutdown)
        elif continuous is None:
            _shutdown_profiling_logger_provider(provider)
    return continuous, snapshot[1] if snapshot is not None else None


def _start_continuous_from_env(env: Env, resource: Resource, logger: Logger) -> tuple[ProfilingContext, int] | None:
    try:
        interval_millis = env.getint(SPLUNK_PROFILER_CALL_STACK_INTERVAL, _DEFAULT_PROF_CALL_STACK_INTERVAL_MILLIS)
        context = _start_continuous_profiling(resource=resource, interval_millis=interval_millis, logger=logger)
    except Exception:  # noqa: BLE001
        log_exception(_logger, "Failed to configure continuous profiling from environment settings")
        return None
    return context, interval_millis


def _start_snapshot_from_env(
    env: Env, resource: Resource, logger: Logger
) -> tuple[CallgraphsSpanProcessor, int] | None:
    try:
        interval_millis = env.getint(SPLUNK_SNAPSHOT_SAMPLING_INTERVAL, _DEFAULT_CALLGRAPHS_SAMPLING_INTERVAL_MILLIS)
        selection_probability = env.getfloat(
            SPLUNK_SNAPSHOT_SELECTION_PROBABILITY, _DEFAULT_CALLGRAPHS_SELECTION_PROBABILITY
        )
        selector = CallgraphsPropagator(selection_probability)
        processor = CallgraphsSpanProcessor(resource, logger, interval_millis)
        trace.get_tracer_provider().add_span_processor(processor)
        _set_global_snapshot_selector(selector)
    except Exception:  # noqa: BLE001
        log_exception(_logger, "Failed to configure snapshot profiling from environment settings")
        return None
    return processor, interval_millis


def _create_profiling_logger_provider(env: Env, resource: Resource) -> LoggerProvider | None:
    endpoint = env.getval(SPLUNK_PROFILER_LOGS_ENDPOINT)
    if not endpoint:
        return None

    exporters = {name.strip() for name in env.getval(OTEL_LOGS_EXPORTER, DEFAULTS[OTEL_LOGS_EXPORTER]).split(",")}
    if "otlp" in exporters:
        protocol = env.getval(OTEL_EXPORTER_OTLP_LOGS_PROTOCOL) or env.getval(OTEL_EXPORTER_OTLP_PROTOCOL) or "grpc"
        exporter_name = {"grpc": "otlp_proto_grpc", "http/protobuf": "otlp_proto_http"}.get(protocol.strip())
        if exporter_name is None:
            message = "Unsupported OTLP protocol for profiling logs"
            raise ValueError(message)
        exporters.add(exporter_name)

    otlp_exporter_names = exporters & {"otlp_proto_grpc", "otlp_proto_http"}
    if not otlp_exporter_names:
        return None

    from opentelemetry.exporter.otlp.proto.grpc import _log_exporter as otlp_grpc_logs
    from opentelemetry.exporter.otlp.proto.http import _log_exporter as otlp_http_logs

    otlp_exporters = {
        "otlp_proto_grpc": otlp_grpc_logs.OTLPLogExporter,
        "otlp_proto_http": otlp_http_logs.OTLPLogExporter,
    }
    provider = LoggerProvider(resource=resource)
    try:
        for name in sorted(otlp_exporter_names):
            exporter = otlp_exporters[name](endpoint=endpoint)
            try:
                provider.add_log_record_processor(BatchLogRecordProcessor(exporter))
            except Exception:
                exporter.shutdown()
                raise
    except Exception:
        _shutdown_profiling_logger_provider(provider)
        raise
    return provider


def _shutdown_profiling_logger_provider(provider: LoggerProvider) -> None:
    try:
        provider.shutdown()
    except Exception:  # noqa: BLE001
        log_exception(_logger, "Failed to shut down the profiling logger provider")


def _mk_resource(service_name: str) -> Resource:
    return Resource.create(
        {
            "splunk.distro.version": version,
            "service.name": service_name,
        }
    )
