# Copyright Splunk Inc.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from os import getenv
from threading import Lock
from typing import TYPE_CHECKING

from opentelemetry.sdk._logs import LoggerProvider, LogRecordProcessor
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor, SimpleLogRecordProcessor
from opentelemetry.sdk.environment_variables import OTEL_EXPORTER_OTLP_LOGS_PROTOCOL, OTEL_EXPORTER_OTLP_PROTOCOL

from splunk_otel._logging import log_exception

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from opentelemetry.sdk._configuration import ExporterArgsMap, _ConfigurationExporterLogRecordProcessorT
    from opentelemetry.sdk._logs import ReadWriteLogRecord
    from opentelemetry.sdk._logs.export import LogRecordExporter
    from opentelemetry.sdk.resources import Resource


_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ProfileLogging:
    provider: LoggerProvider
    stop_samplers: tuple[Callable[[], None], ...]

    def shutdown(self) -> None:
        for stop in self.stop_samplers:
            try:
                stop()
            except Exception:  # noqa: BLE001
                log_exception(_logger, "Failed to stop sampling before closing the profiling exporter")
        try:
            self.provider.shutdown()
        except Exception:  # noqa: BLE001
            log_exception(_logger, "Failed to close the profiling logger provider")


class _ProfileLoggingLifecycle(LogRecordProcessor):
    """Connect the application logger's flush and shutdown to profile logging."""

    def __init__(self) -> None:
        self._logging: _ProfileLogging | None = None
        self._closed = False
        self._lock = Lock()

    def attach(self, profile_logging: _ProfileLogging) -> bool:
        with self._lock:
            if self._closed or self._logging is not None:
                return False
            self._logging = profile_logging
            return True

    def on_emit(self, log_record: ReadWriteLogRecord) -> None:
        pass

    def enabled(self, **kwargs) -> bool:
        return False

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        profile_logging = self._logging
        return profile_logging is None or profile_logging.provider.force_flush(timeout_millis)

    def shutdown(self) -> None:
        with self._lock:
            profile_logging = self._logging
            self._logging = None
            self._closed = True
        if profile_logging is not None:
            profile_logging.shutdown()


class _ProfileLogProcessing(LogRecordProcessor):
    def __init__(self, processors: Sequence[LogRecordProcessor]) -> None:
        self._processors = tuple(
            processor
            for processor in processors
            if not isinstance(processor, (BatchLogRecordProcessor, SimpleLogRecordProcessor))
        )

    def on_emit(self, log_record: ReadWriteLogRecord) -> None:
        for processor in self._processors:
            processor.on_emit(log_record)

    # The application logger provider owns the shared processors' lifecycle.
    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True

    def shutdown(self) -> None:
        pass


@dataclass
class _ProfilingExport:
    arguments: ExporterArgsMap
    processor_factory: _ConfigurationExporterLogRecordProcessorT
    log_record_processors: Sequence[LogRecordProcessor]
    lifecycle: _ProfileLoggingLifecycle = field(default_factory=_ProfileLoggingLifecycle, init=False)

    def create_profiling_provider(self, endpoint: str, resource: Resource) -> LoggerProvider | None:
        protocol = (getenv(OTEL_EXPORTER_OTLP_LOGS_PROTOCOL) or getenv(OTEL_EXPORTER_OTLP_PROTOCOL) or "grpc").strip()
        if protocol == "http/protobuf":
            exporter = _create_http_exporter(self.arguments, endpoint)
        elif protocol == "grpc":
            from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter as GrpcLogExporter

            exporter = GrpcLogExporter(**{**self.arguments.get(GrpcLogExporter, {}), "endpoint": endpoint})
        else:
            _logger.warning("Unsupported OTLP logs protocol %r for SPLUNK_PROFILER_LOGS_ENDPOINT", protocol)
            return None
        if exporter is None:
            return None
        try:
            provider = LoggerProvider(resource=resource, shutdown_on_exit=False)
            if self.log_record_processors:
                provider.add_log_record_processor(_ProfileLogProcessing(self.log_record_processors))
            provider.add_log_record_processor(self.processor_factory(exporter))
        except Exception:
            exporter.shutdown()
            raise
        return provider


def _create_http_exporter(arguments: ExporterArgsMap, endpoint: str) -> LogRecordExporter | None:
    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    from opentelemetry.sdk.environment_variables import (
        _OTEL_PYTHON_EXPORTER_OTLP_HTTP_CREDENTIAL_PROVIDER,
        _OTEL_PYTHON_EXPORTER_OTLP_HTTP_LOGS_CREDENTIAL_PROVIDER,
    )
    from requests import Session

    for setting in (
        _OTEL_PYTHON_EXPORTER_OTLP_HTTP_CREDENTIAL_PROVIDER,
        _OTEL_PYTHON_EXPORTER_OTLP_HTTP_LOGS_CREDENTIAL_PROVIDER,
    ):
        if getenv(setting):
            _logger.warning(
                "Skipping automatic profiling through SPLUNK_PROFILER_LOGS_ENDPOINT because %s configures an HTTP credential provider",
                setting,
            )
            return None
    options = arguments.get(OTLPLogExporter, {})
    if options.get("session") is not None or options.get("_transport") is not None:
        _logger.warning(
            "Skipping automatic profiling through SPLUNK_PROFILER_LOGS_ENDPOINT because application logs use a custom HTTP session or transport"
        )
        return None
    session = Session()
    try:
        return OTLPLogExporter(**{**options, "endpoint": endpoint, "session": session})
    except Exception:
        session.close()
        raise
