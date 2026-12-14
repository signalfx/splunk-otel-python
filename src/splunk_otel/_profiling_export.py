# Copyright Splunk Inc.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from inspect import signature
from threading import Lock
from typing import TYPE_CHECKING

from opentelemetry import metrics, trace
from opentelemetry._logs import get_logger_provider
from opentelemetry.sdk._logs import LoggerProvider, LogRecordProcessor

from splunk_otel._logging import log_exception
from splunk_otel.profile import _SCOPE_NAME, _ProfilingLogRecord

if TYPE_CHECKING:
    from collections.abc import Iterable

    from opentelemetry._logs import SeverityNumber
    from opentelemetry.context import Context
    from opentelemetry.sdk._configuration import ExporterArgsMap, _ConfigurationExporterLogRecordProcessorT
    from opentelemetry.sdk._logs import ReadWriteLogRecord
    from opentelemetry.sdk._logs.export import LogRecordExporter
    from opentelemetry.sdk.util.instrumentation import InstrumentationScope
    from requests import Session


_logger = logging.getLogger(__name__)


class _LogExportRoute(LogRecordProcessor):
    def __init__(self, processor: LogRecordProcessor, *, profiling: bool) -> None:
        self._processor: LogRecordProcessor | None = processor
        self._profiling = profiling
        self._lock = Lock()

    def on_emit(self, log_record: ReadWriteLogRecord) -> None:
        processor = self._processor
        if processor is not None and isinstance(log_record, _ProfilingLogRecord) == self._profiling:
            processor.on_emit(log_record)

    def enabled(
        self,
        *,
        context: Context | None = None,
        instrumentation_scope: InstrumentationScope | None = None,
        severity_number: SeverityNumber | None = None,
        event_name: str | None = None,
    ) -> bool:
        if self._profiling and (instrumentation_scope is None or instrumentation_scope.name != _SCOPE_NAME):
            return False
        processor = self._processor
        return processor is not None and processor.enabled(
            context=context,
            instrumentation_scope=instrumentation_scope,
            severity_number=severity_number,
            event_name=event_name,
        )

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        processor = self._processor
        return processor is None or processor.force_flush(timeout_millis)

    def shutdown(self) -> None:
        with self._lock:
            processor = self._processor
            self._processor = None
        if processor is not None:
            processor.shutdown()


@dataclass
class _SDKLogExporters:
    arguments: ExporterArgsMap
    processor_factory: _ConfigurationExporterLogRecordProcessorT
    _application_routes: list[tuple[_LogExportRoute, LogRecordExporter]] = field(default_factory=list, init=False)
    _profiling_route: _LogExportRoute | None = field(default=None, init=False)

    def create_application_processor(self, exporter: LogRecordExporter) -> LogRecordProcessor:
        route = _LogExportRoute(self.processor_factory(exporter), profiling=False)
        self._application_routes.append((route, exporter))
        return route

    def start_profiling_export(self, endpoint: str) -> bool:
        provider = get_logger_provider()
        if not isinstance(provider, LoggerProvider):
            return False

        from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter as GrpcLogExporter
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter as HttpLogExporter

        # A provider installed before SDK configuration can keep control.
        registered = getattr(provider._multi_log_record_processor, "_log_record_processors", ())  # noqa: SLF001
        application_exporter = next(
            (
                exporter
                for route, exporter in self._application_routes
                if isinstance(exporter, (HttpLogExporter, GrpcLogExporter))
                and any(processor is route for processor in registered)
            ),
            None,
        )
        if application_exporter is None:
            return False

        exporter_type = HttpLogExporter if isinstance(application_exporter, HttpLogExporter) else GrpcLogExporter
        parameters = signature(exporter_type).parameters
        options = {
            key: value for key, value in self.arguments.get(type(application_exporter), {}).items() if key in parameters
        }
        options["endpoint"] = endpoint
        exporter = self._create_http_exporter(options) if exporter_type is HttpLogExporter else exporter_type(**options)
        if exporter is None:
            return False
        try:
            processor = self.processor_factory(exporter)
        except Exception:
            exporter.shutdown()
            raise
        self._profiling_route = _LogExportRoute(processor, profiling=True)
        try:
            provider.add_log_record_processor(self._profiling_route)
        except Exception:
            self.stop_profiling_export()
            raise
        return True

    def stop_profiling_export(self) -> None:
        if self._profiling_route is not None:
            route = self._profiling_route
            self._profiling_route = None
            try:
                route.shutdown()
            except Exception:  # noqa: BLE001
                log_exception(_logger, "Failed to shut down the profiling log processor")

    def _create_http_exporter(self, options: dict) -> LogRecordExporter | None:
        from opentelemetry.exporter.otlp.proto.http._common import _load_session_from_envvar
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
        from opentelemetry.sdk.environment_variables import _OTEL_PYTHON_EXPORTER_OTLP_HTTP_LOGS_CREDENTIAL_PROVIDER
        from requests import Session

        if options.get("session") is not None or options.get("_transport") is not None:
            return None
        session = _load_session_from_envvar(_OTEL_PYTHON_EXPORTER_OTLP_HTTP_LOGS_CREDENTIAL_PROVIDER)
        if session is None:
            session = Session()
        else:
            exporters = [exporter for _, exporter in self._application_routes]
            exporters.extend(_sdk_span_and_metric_exporters())
            if _session_is_in_use(session, exporters):
                return None
        options["session"] = session
        try:
            return OTLPLogExporter(**options)
        except Exception:
            session.close()
            raise


def _sdk_span_and_metric_exporters() -> Iterable[object]:
    # A credential provider can return the same session for different signals.
    span_processor = getattr(trace.get_tracer_provider(), "_active_span_processor", None)
    for processor in getattr(span_processor, "_span_processors", ()):
        yield getattr(processor, "span_exporter", None)
    for reader in getattr(metrics.get_meter_provider(), "_metric_readers", ()):
        yield getattr(reader, "_exporter", None)


def _session_is_in_use(session: Session, exporters: Iterable[object]) -> bool:
    from opentelemetry.exporter.http.transport._requests import RequestsHTTPTransport

    # Session.close() closes its adapters, which can be shared across sessions.
    adapters = {id(adapter) for adapter in session.adapters.values()}
    for exporter in exporters:
        transport = getattr(getattr(exporter, "_client", None), "_transport", None)
        if isinstance(transport, RequestsHTTPTransport):
            active_session = transport._session  # noqa: SLF001
            if session is active_session or any(
                id(adapter) in adapters for adapter in active_session.adapters.values()
            ):
                return True
    return False
