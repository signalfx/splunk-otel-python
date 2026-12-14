# Copyright Splunk Inc.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
from contextlib import ExitStack
from dataclasses import dataclass, field
from threading import Event, Lock
from time import monotonic_ns
from typing import TYPE_CHECKING

from opentelemetry._logs import get_logger_provider
from opentelemetry.sdk._logs import LoggerProvider, LogRecordProcessor

from splunk_otel._logging import log_exception
from splunk_otel.profile import _SCOPE_NAME, _ProfilingLogRecord

if TYPE_CHECKING:
    from collections.abc import Callable

    from opentelemetry._logs import SeverityNumber
    from opentelemetry.context import Context
    from opentelemetry.exporter.http.transport._base import BaseHTTPTransport
    from opentelemetry.sdk._configuration import ExporterArgsMap, _ConfigurationExporterLogRecordProcessorT
    from opentelemetry.sdk._logs import ReadWriteLogRecord
    from opentelemetry.sdk._logs.export import LogRecordExporter
    from opentelemetry.sdk.util.instrumentation import InstrumentationScope
    from requests import Session


_logger = logging.getLogger(__name__)


class _ProfilingLogProcessor(LogRecordProcessor):
    def __init__(
        self, exporter: LogRecordExporter, processor: LogRecordProcessor, *, dedicated_export_active: Callable[[], bool]
    ) -> None:
        self.application_exporter = exporter
        self._application_processor = processor
        self._dedicated_export_active = dedicated_export_active
        self._profiling_processor: LogRecordProcessor | None = None
        self._closed = False
        self._lock = Lock()

    def set_profiling_processor(self, processor: LogRecordProcessor) -> bool:
        with self._lock:
            if self._closed or self._profiling_processor is not None:
                return False
            self._profiling_processor = processor
            return True

    def stop_profiling_export(self) -> None:
        with self._lock:
            processor = self._profiling_processor
            self._profiling_processor = None
        if processor is not None:
            _shutdown_profiling_processor(processor)

    def _processor_for(self, *, is_profiling: bool) -> LogRecordProcessor | None:
        if is_profiling and self._dedicated_export_active():
            return self._profiling_processor
        return self._application_processor

    def on_emit(self, log_record: ReadWriteLogRecord) -> None:
        processor = self._processor_for(is_profiling=isinstance(log_record, _ProfilingLogRecord))
        if processor is not None:
            processor.on_emit(log_record)

    def enabled(
        self,
        *,
        context: Context | None = None,
        instrumentation_scope: InstrumentationScope | None = None,
        severity_number: SeverityNumber | None = None,
        event_name: str | None = None,
    ) -> bool:
        processor = self._processor_for(
            is_profiling=instrumentation_scope is not None and instrumentation_scope.name == _SCOPE_NAME
        )
        return processor is not None and processor.enabled(
            context=context,
            instrumentation_scope=instrumentation_scope,
            severity_number=severity_number,
            event_name=event_name,
        )

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        profiling_processor = self._profiling_processor
        if profiling_processor is None:
            return self._application_processor.force_flush(timeout_millis)

        deadline = monotonic_ns() + timeout_millis * 1_000_000
        application_flushed = self._application_processor.force_flush(timeout_millis)
        remaining_millis = (deadline - monotonic_ns()) // 1_000_000
        if remaining_millis <= 0:
            return False
        return profiling_processor.force_flush(remaining_millis) and application_flushed

    def shutdown(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._application_processor.shutdown()
        finally:
            self.stop_profiling_export()


@dataclass
class _SDKLogExporters:
    arguments: ExporterArgsMap
    processor_factory: _ConfigurationExporterLogRecordProcessorT
    _routes: list[_ProfilingLogProcessor] = field(default_factory=list, init=False)
    _dedicated_export_active: Event = field(default_factory=Event, init=False)

    def create_application_processor(self, exporter: LogRecordExporter) -> LogRecordProcessor:
        route = _ProfilingLogProcessor(
            exporter, self.processor_factory(exporter), dedicated_export_active=self._dedicated_export_active.is_set
        )
        self._routes.append(route)
        return route

    def start_profiling_export(self, endpoint: str) -> bool:
        application_provider = get_logger_provider()
        if not isinstance(application_provider, LoggerProvider) or not self._routes:
            return False

        from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter as GrpcLogExporter
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter as HttpLogExporter

        # A provider installed earlier can keep control when the SDK configures logging again.
        registered = getattr(application_provider._multi_log_record_processor, "_log_record_processors", ())  # noqa: SLF001
        routes = [
            route
            for route in self._routes
            if isinstance(route.application_exporter, (GrpcLogExporter, HttpLogExporter))
            and any(route is processor for processor in registered)
        ]
        if not routes:
            return False

        http_transports = [
            transport for route in routes if (transport := _http_transport(route.application_exporter)) is not None
        ]
        with ExitStack() as rollback:
            for route in routes:
                processor = self._create_profiling_processor(route.application_exporter, endpoint, http_transports)
                if processor is None:
                    _logger.warning(
                        "Using the application logs exporter for profiling because OTLP/HTTP needs an independent transport"
                    )
                    return False
                if not route.set_profiling_processor(processor):
                    _shutdown_profiling_processor(processor)
                    return False
                rollback.callback(route.stop_profiling_export)
            rollback.pop_all()
        self._dedicated_export_active.set()
        return True

    def stop_profiling_export(self) -> None:
        self._dedicated_export_active.clear()
        for route in self._routes:
            route.stop_profiling_export()

    def _create_profiling_processor(
        self, application_exporter: LogRecordExporter, endpoint: str, http_transports: list[BaseHTTPTransport]
    ) -> LogRecordProcessor | None:
        from opentelemetry.exporter.http.transport._requests import RequestsHTTPTransport
        from opentelemetry.exporter.otlp.proto.http._common import _load_session_from_envvar
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter as HttpLogExporter
        from opentelemetry.sdk.environment_variables import _OTEL_PYTHON_EXPORTER_OTLP_HTTP_LOGS_CREDENTIAL_PROVIDER

        exporter_type = type(application_exporter)
        arguments = {**self.arguments.get(exporter_type, {}), "endpoint": endpoint}
        session = None
        if isinstance(application_exporter, HttpLogExporter):
            if arguments.get("session") is not None or arguments.get("_transport") is not None:
                return None
            try:
                session = _load_session_from_envvar(_OTEL_PYTHON_EXPORTER_OTLP_HTTP_LOGS_CREDENTIAL_PROVIDER)
            except Exception:  # noqa: BLE001
                return None
            if session is not None:
                if _shares_http_session(session, http_transports):
                    return None
                arguments["session"] = session

        try:
            exporter = exporter_type(**arguments)
        except Exception:
            if session is not None:
                session.close()
            raise
        if isinstance(exporter, HttpLogExporter):
            transport = _http_transport(exporter)
            if (
                transport is None
                or any(transport is active for active in http_transports)
                or (
                    isinstance(transport, RequestsHTTPTransport)
                    and _shares_http_session(transport._session, http_transports)  # noqa: SLF001
                )
            ):
                # A subclass can use an application-owned transport despite the constructor arguments.
                if session is not None and not _shares_http_session(session, http_transports):
                    session.close()
                return None
            http_transports.append(transport)
        try:
            return self.processor_factory(exporter)
        except Exception:
            exporter.shutdown()
            raise


def _http_transport(exporter: LogRecordExporter) -> BaseHTTPTransport | None:
    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter as HttpLogExporter

    if isinstance(exporter, HttpLogExporter):
        return getattr(getattr(exporter, "_client", None), "_transport", None)
    return None


def _shares_http_session(session: Session, http_transports: list[BaseHTTPTransport]) -> bool:
    from opentelemetry.exporter.http.transport._requests import RequestsHTTPTransport

    # Session.close() also closes its adapters, which can be shared across sessions.
    adapters = {id(adapter) for adapter in session.adapters.values()}
    active_sessions = [
        transport._session  # noqa: SLF001
        for transport in http_transports
        if isinstance(transport, RequestsHTTPTransport)
    ]
    return any(
        session is active_session or any(id(adapter) in adapters for adapter in active_session.adapters.values())
        for active_session in active_sessions
    )


def _shutdown_profiling_processor(processor: LogRecordProcessor) -> None:
    try:
        processor.shutdown()
    except Exception:  # noqa: BLE001
        log_exception(_logger, "Failed to shut down the profiling log processor")
