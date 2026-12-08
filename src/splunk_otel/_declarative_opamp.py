# Copyright Splunk Inc.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
import re
from threading import TIMEOUT_MAX
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

import yaml
from opentelemetry import metrics, trace
from opentelemetry._logs import get_logger_provider
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import (
    BatchLogRecordProcessor,
    SimpleLogRecordProcessor,
)
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
from requests import PreparedRequest
from requests.exceptions import RequestException

from splunk_otel.opamp import (
    _DEFAULT_OPAMP_ENDPOINT,
    _DEFAULT_OPAMP_POLLING_INTERVAL_MS,
    EffectiveConfigReport,
    _sanitize_endpoint_for_reporting,
    _start_opamp,
)

if TYPE_CHECKING:
    from opentelemetry.configuration.models import OpenTelemetryConfiguration
    from opentelemetry.sdk.resources import Resource

    from splunk_otel.profile import ProfilingStartupResult

_logger = logging.getLogger(__name__)
_YAML_CONTENT_TYPE = "application/yaml; vendor=splunk; v=1.0.0"
_NETWORK_ADDRESS = re.compile(r"(?:[\w.-]+|\[[\w:.%~-]+\])(?::[0-9]+)?")
_GRPC_RESOLVER_SCHEMES = frozenset(("dns", "ipv4", "ipv6", "passthrough", "unix", "unix-abstract", "vsock", "xds"))


def configure_declarative_opamp(
    resource: Resource,
    *,
    config_file: str,
    config: OpenTelemetryConfiguration,
    profiling: ProfilingStartupResult,
) -> None:
    splunk_config = (config.distribution or {}).get("splunk") or {}
    settings = splunk_config.get("opamp/development")
    if settings is None:
        return
    if not isinstance(settings, dict):
        _logger.warning("distribution.splunk.opamp/development must be a mapping")
        return

    endpoint = settings.get("endpoint", _DEFAULT_OPAMP_ENDPOINT)
    if not isinstance(endpoint, str) or not endpoint.strip():
        _logger.warning("distribution.splunk.opamp/development.endpoint must be a nonempty string")
        return
    polling_interval = settings.get("polling_interval", _DEFAULT_OPAMP_POLLING_INTERVAL_MS)
    if type(polling_interval) is not int or polling_interval <= 0:
        _logger.warning("distribution.splunk.opamp/development.polling_interval must be a positive integer")
        return
    if polling_interval > TIMEOUT_MAX * 1000:
        _logger.warning("distribution.splunk.opamp/development.polling_interval exceeds the platform timeout limit")
        return

    _start_opamp(
        resource,
        endpoint=endpoint,
        polling_interval_ms=polling_interval,
        build_report=lambda: _build_declarative_report(config_file, config, profiling),
    )


def _build_declarative_report(
    config_file: str,
    config: OpenTelemetryConfiguration,
    profiling: ProfilingStartupResult,
) -> EffectiveConfigReport:
    report: dict[str, object] = {"otel_config_file": config_file}
    # A provider omitted from the file can still be installed by application code.
    if config.tracer_provider is not None and (span_processors := _span_processor_report()):
        report["tracer_provider"] = {"processors": span_processors}
    if config.meter_provider is not None and (metric_readers := _metric_reader_report()):
        report["meter_provider"] = {"readers": metric_readers}
    if config.logger_provider is not None and (log_processors := _log_processor_report()):
        report["logger_provider"] = {"processors": log_processors}

    profiling_report: dict[str, object] = {}
    if profiling.continuous_interval_millis is not None:
        profiling_report["always_on"] = {"cpu_profiler": {"sampling_interval": profiling.continuous_interval_millis}}
    if profiling.snapshot_interval_millis is not None:
        profiling_report["callgraphs"] = {
            "sampling_interval": profiling.snapshot_interval_millis,
            "selection_probability": profiling.snapshot_selection_probability,
        }
    if profiling_report:
        if profiling.profiling_exporter_endpoint and (
            endpoint := _http_endpoint_for_reporting(profiling.profiling_exporter_endpoint)
        ):
            profiling_report["exporter"] = {"otlp_log_http": {"endpoint": endpoint}}
        report["distribution"] = {"splunk": {"profiling": profiling_report}}

    return EffectiveConfigReport(config_file, _YAML_CONTENT_TYPE, yaml.safe_dump(report, sort_keys=False))


# The pinned SDK has no public API for checking provider state or reading installed exporters.
def _span_processor_report() -> list[dict]:
    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider) or provider._disabled:  # noqa: SLF001
        return []
    report = []
    for processor in getattr(provider._active_span_processor, "_span_processors", ()):  # noqa: SLF001
        if isinstance(processor, (BatchSpanProcessor, SimpleSpanProcessor)) and (
            exporter := _exporter_report(processor.span_exporter)
        ):
            kind = "batch" if isinstance(processor, BatchSpanProcessor) else "simple"
            report.append({kind: {"exporter": exporter}})
    return report


def _metric_reader_report() -> list[dict]:
    provider = metrics.get_meter_provider()
    if not isinstance(provider, MeterProvider) or provider._disabled:  # noqa: SLF001
        return []
    return [
        {"periodic": {"exporter": exporter}}
        for reader in provider._metric_readers  # noqa: SLF001
        if isinstance(reader, PeriodicExportingMetricReader) and (exporter := _exporter_report(reader._exporter))  # noqa: SLF001
    ]


def _log_processor_report() -> list[dict]:
    provider = get_logger_provider()
    if not isinstance(provider, LoggerProvider) or provider._disabled:  # noqa: SLF001
        return []
    report = []
    for processor in getattr(provider._multi_log_record_processor, "_log_record_processors", ()):  # noqa: SLF001
        if isinstance(processor, BatchLogRecordProcessor):
            kind, exporter_instance = "batch", processor._batch_processor._exporter  # noqa: SLF001
        elif isinstance(processor, SimpleLogRecordProcessor):
            kind, exporter_instance = "simple", processor._exporter  # noqa: SLF001
        else:
            continue
        if exporter := _exporter_report(exporter_instance):
            report.append({kind: {"exporter": exporter}})
    return report


def _exporter_report(exporter: object) -> dict[str, dict[str, str]] | None:
    exporter_module = type(exporter).__module__
    if exporter_module.startswith("opentelemetry.exporter.otlp.proto.http."):
        protocol = "otlp_http"
    elif exporter_module.startswith("opentelemetry.exporter.otlp.proto.grpc."):
        protocol = "otlp_grpc"
    else:
        return None
    endpoint = getattr(exporter, "_endpoint", None)
    if not isinstance(endpoint, str) or not endpoint:
        return None
    if protocol == "otlp_http":
        reported_endpoint = _http_endpoint_for_reporting(endpoint)
    else:
        reported_endpoint = _grpc_endpoint_for_reporting(endpoint, insecure=getattr(exporter, "_insecure", False))
    return {protocol: {"endpoint": reported_endpoint}} if reported_endpoint is not None else None


def _http_endpoint_for_reporting(endpoint: str) -> str | None:
    address = endpoint.split("#", 1)[0].split("?", 1)[0]
    if "\\" in address or any(not character.isprintable() for character in address):
        return None
    try:
        parts = urlsplit(address)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            return None
        authority = parts.netloc.rsplit("@", 1)[-1]
        request = PreparedRequest()
        request.prepare_url(urlunsplit((parts.scheme, authority, parts.path, "", "")), params=None)
        normalized = urlsplit(request.url or "")
        if _NETWORK_ADDRESS.fullmatch(normalized.netloc):
            return urlunsplit((normalized.scheme, normalized.netloc, normalized.path, "", ""))
    except (RequestException, ValueError):
        # Never include the original value when its authority cannot be parsed.
        return None
    return None


def _grpc_endpoint_for_reporting(endpoint: str, *, insecure: bool) -> str | None:
    resolver = endpoint.partition(":")[0]
    if resolver not in _GRPC_RESOLVER_SCHEMES and _NETWORK_ADDRESS.fullmatch(endpoint):
        # The gRPC exporter stores the address and the channel security separately.
        scheme = "http" if insecure else "https"
        return f"{scheme}://{endpoint}"
    sanitized = _sanitize_endpoint_for_reporting(endpoint)
    if "@" in sanitized and resolver not in {"unix", "unix-abstract"}:
        return None
    return sanitized
