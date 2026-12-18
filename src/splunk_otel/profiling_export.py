# Copyright Splunk Inc.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from os import getenv
from threading import Lock
from typing import TYPE_CHECKING

from opentelemetry.environment_variables import OTEL_LOGS_EXPORTER
from opentelemetry.sdk.logs import LoggerProvider, LogRecordProcessor
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor, SimpleLogRecordProcessor
from opentelemetry.sdk.environment_variables import OTEL_EXPORTER_OTLP_LOGS_PROTOCOL, OTEL_EXPORTER_OTLP_PROTOCOL

from splunk_otel.error_logging import log_exception

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from opentelemetry.sdk._configuration import ExporterArgsMap
    from opentelemetry.sdk.logs import ReadWriteLogRecord
    from opentelemetry.sdk.logs.export import LogRecordExporter
    from opentelemetry.sdk.resources import Resource


_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ProfileLogging:
    provider: LoggerProvider
    stop_samplers: tuple[Callable[[], None], ...]

    def stop_sampling(self) -> None:
        for stop in self.stop_samplers:
            try:
                stop()
            except Exception:  # noqa: BLE001
                log_exception(_logger, "Failed to stop sampling before closing the profiling exporter")

    def close_provider(self, timeout_millis: float = 30_000) -> None:
        try:
            self.provider.shutdown(timeout_millis=timeout_millis)
        except Exception:  # noqa: BLE001
            log_exception(_logger, "Failed to close the profiling logger provider")

    def shutdown(self) -> None:
        self.stop_sampling()
        self.close_provider()


class _ProfileLoggingLifecycle:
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

    def force_flush(self, timeout_millis: int) -> bool:
        profile_logging = self._logging
        return profile_logging is None or profile_logging.provider.force_flush(timeout_millis)

    def stop_sampling(self, _timeout_millis: float) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._logging is not None:
                self._logging.stop_sampling()

    def close_provider(self, timeout_millis: float) -> None:
        with self._lock:
            profile_logging = self._logging
            self._logging = None
        if profile_logging is not None:
            profile_logging.close_provider(timeout_millis)


class _ProfileLoggingHook(LogRecordProcessor):
    def __init__(
        self, *, on_force_flush: Callable[[int], bool] | None = None, on_shutdown: Callable[[float], None] | None = None
    ) -> None:
        self._on_force_flush = on_force_flush
        self._on_shutdown = on_shutdown

    def on_emit(self, log_record: ReadWriteLogRecord) -> None:
        pass

    def enabled(self, **kwargs) -> bool:
        return False

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._on_force_flush is None or self._on_force_flush(timeout_millis)

    def shutdown(self, timeout_millis: float = 30_000) -> None:
        if self._on_shutdown is not None:
            self._on_shutdown(timeout_millis)


class _ProfileLogProcessing(LogRecordProcessor):
    def __init__(self, processors: Sequence[LogRecordProcessor]) -> None:
        self._processors = tuple(processors)

    def on_emit(self, log_record: ReadWriteLogRecord) -> None:
        for processor in self._processors:
            processor.on_emit(log_record)

    # The application logger provider owns the shared processors' lifecycle.
    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True

    def shutdown(self, timeout_millis: float = 30_000) -> None:
        pass


@dataclass
class _ProfilingExport:
    arguments: ExporterArgsMap
    log_record_processors: Sequence[LogRecordProcessor]
    protocol: str
    export_log_record_processor: Callable[[LogRecordExporter], LogRecordProcessor] | None
    lifecycle: _ProfileLoggingLifecycle = field(default_factory=_ProfileLoggingLifecycle, init=False)

    def create_profiling_provider(self, endpoint: str, resource: Resource) -> LoggerProvider | None:
        # A custom export processor can be the only place that redacts profiles.
        processor_factory = self.export_log_record_processor
        processor_skip_reason = None
        if (
            processor_factory is not None
            and processor_factory is not BatchLogRecordProcessor
            and processor_factory is not SimpleLogRecordProcessor
        ):
            processor_skip_reason = "the SDK uses a custom export_log_record_processor"
        elif any(
            isinstance(processor, (BatchLogRecordProcessor, SimpleLogRecordProcessor))
            for processor in self.log_record_processors
        ):
            processor_skip_reason = "log_record_processors contains an exporting processor"
        if processor_skip_reason is not None:
            _logger.warning(
                "Skipping automatic profiling through SPLUNK_PROFILER_LOGS_ENDPOINT because %s. "
                "Use standalone redaction processors in log_record_processors.",
                processor_skip_reason,
            )
            return None
        if self.protocol == "http/protobuf":
            exporter = _create_http_exporter(self.arguments, endpoint)
        elif self.protocol == "grpc":
            from opentelemetry.exporter.otlp.proto.grpc.log_exporter import OTLPLogExporter as GrpcLogExporter

            exporter = GrpcLogExporter(**{**self.arguments.get(GrpcLogExporter, {}), "endpoint": endpoint})
        else:
            _logger.warning("Unsupported OTLP logs protocol %r for SPLUNK_PROFILER_LOGS_ENDPOINT", self.protocol)
            return None
        if exporter is None:
            return None
        try:
            provider = LoggerProvider(resource=resource, shutdown_on_exit=False)
            if self.log_record_processors:
                provider.add_log_record_processor(_ProfileLogProcessing(self.log_record_processors))
            provider.add_log_record_processor(BatchLogRecordProcessor(exporter))
        except Exception:
            exporter.shutdown()
            raise
        return provider


def _profiling_protocol(log_exporter_names: Sequence[str]) -> str | None:
    configured_names = (*log_exporter_names, *getenv(OTEL_LOGS_EXPORTER, "").split(","))
    explicit_protocols = {"otlp_proto_http": "http/protobuf", "otlp_proto_grpc": "grpc"}
    for name in map(str.strip, configured_names):
        if name == "otlp":
            return (getenv(OTEL_EXPORTER_OTLP_LOGS_PROTOCOL) or getenv(OTEL_EXPORTER_OTLP_PROTOCOL) or "grpc").strip()
        if name in explicit_protocols:
            return explicit_protocols[name]
    return None


def _create_http_exporter(arguments: ExporterArgsMap, endpoint: str) -> LogRecordExporter | None:
    from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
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
