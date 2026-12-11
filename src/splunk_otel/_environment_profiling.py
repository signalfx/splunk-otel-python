# Copyright Splunk Inc.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import atexit
import logging
from dataclasses import dataclass, field
from os import environ
from typing import TYPE_CHECKING

from opentelemetry import trace
from opentelemetry._logs import get_logger_provider
from opentelemetry.instrumentation.version import __version__ as version
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk.environment_variables import (
    _OTEL_PYTHON_EXPORTER_OTLP_HTTP_CREDENTIAL_PROVIDER,
    _OTEL_PYTHON_EXPORTER_OTLP_HTTP_LOGS_CREDENTIAL_PROVIDER,
    OTEL_SERVICE_NAME,
)
from opentelemetry.sdk.resources import Resource

from splunk_otel._logging import log_exception
from splunk_otel.callgraphs.span_processor import CallgraphsSpanProcessor, _DEFAULT_CALLGRAPHS_SAMPLING_INTERVAL_MILLIS
from splunk_otel.env import (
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

if TYPE_CHECKING:
    from collections.abc import Mapping

    from opentelemetry._logs import Logger
    from opentelemetry.sdk._configuration import ExporterArgsMap, _ConfigurationExporterLogRecordProcessorT
    from opentelemetry.sdk._logs import LogRecordProcessor
    from opentelemetry.sdk._logs.export import LogRecordExporter


_logger = logging.getLogger(__name__)


@dataclass
class _SDKLogExporters:
    arguments: ExporterArgsMap
    processor_factory: _ConfigurationExporterLogRecordProcessorT
    application_exporters: list[tuple[LogRecordProcessor, type[LogRecordExporter]]] = field(
        default_factory=list, init=False
    )

    def create_application_processor(self, exporter: LogRecordExporter) -> LogRecordProcessor:
        processor = self.processor_factory(exporter)
        self.application_exporters.append((processor, type(exporter)))
        return processor


def configure_environment_profiling(
    env: Env, *, sdk_log_exporters: _SDKLogExporters | None = None
) -> ProfilingStartupResult:
    profiling = _start_environment_profilers(env, sdk_log_exporters=sdk_log_exporters)
    if profiling.snapshot_interval_millis is None:
        try:
            _set_global_snapshot_selector(None)
        except Exception:  # noqa: BLE001
            log_exception(_logger, "Failed to clear snapshot selection")
    return profiling


def _start_environment_profilers(env: Env, *, sdk_log_exporters: _SDKLogExporters | None) -> ProfilingStartupResult:
    continuous_enabled = env.is_true(SPLUNK_PROFILER_ENABLED)
    snapshot_enabled = env.is_true(SPLUNK_SNAPSHOT_PROFILER_ENABLED)
    if not (continuous_enabled or snapshot_enabled):
        return ProfilingStartupResult()

    provider = None
    applied_endpoint = None
    try:
        resource = _mk_resource(env.getval(OTEL_SERVICE_NAME))
        endpoint = env.getval(SPLUNK_PROFILER_LOGS_ENDPOINT)
        logger = _get_profiling_logger()
        if endpoint and sdk_log_exporters is not None and logger.enabled():
            provider = _create_profiling_logger_provider(
                resource, endpoint=endpoint, sdk_log_exporters=sdk_log_exporters
            )
            if provider is not None:
                logger = _get_profiling_logger(provider)
                if logger.enabled():
                    applied_endpoint = endpoint
    except Exception:  # noqa: BLE001
        log_exception(_logger, "Failed to configure profiling logs from environment settings")
        if provider is not None:
            _shutdown_profiling_logger_provider(provider)
        return ProfilingStartupResult()

    continuous = (
        start_continuous_profiling_from_env(env, resource=resource, logger=logger) if continuous_enabled else None
    )
    snapshot = _start_snapshot_from_env(env, resource, logger) if snapshot_enabled else None
    if continuous is None and snapshot is None:
        if provider is not None:
            _shutdown_profiling_logger_provider(provider)
        return ProfilingStartupResult()
    if provider is not None and snapshot is not None:
        # Stop snapshot sampling before the dedicated provider flushes at exit.
        atexit.register(snapshot[0].shutdown)
    return ProfilingStartupResult(
        continuous_interval_millis=continuous[1] if continuous is not None else None,
        snapshot_interval_millis=snapshot[1] if snapshot is not None else None,
        profiling_exporter_endpoint=applied_endpoint,
    )


def start_continuous_profiling_from_env(
    env: Env, *, resource: Resource | None = None, logger: Logger | None = None
) -> tuple[ProfilingContext, int] | None:
    try:
        interval_millis = env.getint(SPLUNK_PROFILER_CALL_STACK_INTERVAL, _DEFAULT_PROF_CALL_STACK_INTERVAL_MILLIS)
        context = _start_continuous_profiling(
            resource=resource if resource is not None else _mk_resource(env.getval(OTEL_SERVICE_NAME)),
            interval_millis=interval_millis,
            logger=logger if logger is not None else _get_profiling_logger(),
        )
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


def _create_profiling_logger_provider(
    resource: Resource, *, endpoint: str, sdk_log_exporters: _SDKLogExporters
) -> LoggerProvider | None:
    application_provider = get_logger_provider()
    if not isinstance(application_provider, LoggerProvider) or not sdk_log_exporters.application_exporters:
        return None

    from opentelemetry.exporter.otlp.proto.grpc import _log_exporter as otlp_grpc_logs
    from opentelemetry.exporter.otlp.proto.http import _log_exporter as otlp_http_logs

    # A provider installed earlier can keep control when the SDK configures logging again.
    application_processors = getattr(application_provider._multi_log_record_processor, "_log_record_processors", ())  # noqa: SLF001
    otlp_exporters = {
        exporter_type: {**sdk_log_exporters.arguments.get(exporter_type, {}), "endpoint": endpoint}
        for processor, exporter_type in sdk_log_exporters.application_exporters
        if issubclass(exporter_type, (otlp_grpc_logs.OTLPLogExporter, otlp_http_logs.OTLPLogExporter))
        and any(processor is registered for registered in application_processors)
    }
    if not otlp_exporters:
        return None
    if any(
        issubclass(exporter_type, otlp_http_logs.OTLPLogExporter) and _has_supplied_http_transport(arguments)
        for exporter_type, arguments in otlp_exporters.items()
    ):
        _logger.warning(
            "Using the application logs exporter for profiling because OTLP/HTTP uses a supplied session or transport"
        )
        return None

    provider = LoggerProvider(resource=resource, _logger_configurator=application_provider._logger_configurator)  # noqa: SLF001
    try:
        for exporter_type, arguments in otlp_exporters.items():
            exporter = exporter_type(**arguments)
            try:
                provider.add_log_record_processor(sdk_log_exporters.processor_factory(exporter))
            except Exception:
                exporter.shutdown()
                raise
    except Exception:
        _shutdown_profiling_logger_provider(provider)
        raise
    return provider


def _has_supplied_http_transport(arguments: Mapping[str, object]) -> bool:
    # Each OTLP/HTTP exporter closes its transport, which can own a caller-supplied session.
    return (
        arguments.get("session") is not None
        or arguments.get("_transport") is not None
        or bool(environ.get(_OTEL_PYTHON_EXPORTER_OTLP_HTTP_CREDENTIAL_PROVIDER))
        or bool(environ.get(_OTEL_PYTHON_EXPORTER_OTLP_HTTP_LOGS_CREDENTIAL_PROVIDER))
    )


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
