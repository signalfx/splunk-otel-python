#  Copyright Splunk Inc.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeVar

from opentelemetry import trace
from opentelemetry._logs import get_logger_provider
from opentelemetry.instrumentation.propagators import set_global_response_propagator
from opentelemetry.sdk._configuration import _OTelSDKConfigurator
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk.environment_variables import OTEL_CONFIG_FILE
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider as SDKTracerProvider

from splunk_otel.__about__ import __version__ as version
from splunk_otel.environment_profiling import configure_environment_profiling
from splunk_otel.error_logging import log_exception
from splunk_otel.profiling_export import _ProfileLoggingHook, _ProfilingExport, _profiling_protocol
from splunk_otel.distro import _DEFAULT_SERVICE_NAME, _DISTRO_NAME
from splunk_otel.env import (
    SPLUNK_PROFILER_ENABLED,
    SPLUNK_PROFILER_LOGS_ENDPOINT,
    SPLUNK_SNAPSHOT_PROFILER_ENABLED,
    SPLUNK_TRACE_RESPONSE_HEADER_ENABLED,
    Env,
)
from splunk_otel.opamp import start_opamp
from splunk_otel.propagator import ServerTimingResponsePropagator
from splunk_otel.runtime import (
    _SERVER_TIMING_DEFAULT_ENABLED,
    configure_logging_instrumentation,
    configure_postgresql_trace_context_propagation,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from opentelemetry.configuration.models import OpenTelemetryConfiguration, Resource as ResourceConfig
    from opentelemetry.sdk.metrics import MeterProvider

_logger = logging.getLogger(__name__)

_DECLARATIVE_SERVICE_NAME_WARNING = """The service.name attribute is not set, which may make your service difficult to identify.
Set your service name in the resource.attributes section of the OpenTelemetry configuration file."""

_Provider = TypeVar("_Provider", bound="SDKTracerProvider | MeterProvider | LoggerProvider")


@dataclass(frozen=True)
class _DeclarativeProviders:
    tracer: SDKTracerProvider | None
    meter: MeterProvider | None
    logger: LoggerProvider | None


class SplunkConfigurator(_OTelSDKConfigurator):
    def _configure(self, **kwargs):
        env = Env()
        config_file = env.getval(OTEL_CONFIG_FILE)
        if config_file:
            _configure_declarative(config_file, env, **kwargs)
            return

        endpoint = env.getval(SPLUNK_PROFILER_LOGS_ENDPOINT)
        protocol = None
        if endpoint and (env.is_true(SPLUNK_PROFILER_ENABLED) or env.is_true(SPLUNK_SNAPSHOT_PROFILER_ENABLED)):
            protocol = _profiling_protocol(kwargs.get("log_exporter_names") or ())

        profiling_export = None
        stop_sampling = None
        if protocol is not None:
            processors = tuple(kwargs.get("log_record_processors") or ())
            profiling_export = _ProfilingExport(
                arguments=kwargs.get("exporter_args_map") or {},
                log_record_processors=processors,
                protocol=protocol,
                export_log_record_processor=kwargs.get("export_log_record_processor"),
            )
            # Stop sampling before the SDK shuts down the shared log processors.
            stop_sampling = _ProfileLoggingHook(on_shutdown=profiling_export.lifecycle.stop_sampling)
            kwargs["log_record_processors"] = (stop_sampling, *processors)
        super()._configure(**kwargs)
        if profiling_export is not None:
            application_provider = get_logger_provider()
            # The SDK keeps any global provider installed before configuration.
            if not isinstance(application_provider, LoggerProvider) or stop_sampling not in getattr(
                application_provider._multi_log_record_processor,  # noqa: SLF001
                "_log_record_processors",
                (),
            ):
                profiling_export = None
            else:
                # Drain the profiling provider after the application exporters.
                application_provider.add_log_record_processor(
                    _ProfileLoggingHook(
                        on_force_flush=profiling_export.lifecycle.force_flush,
                        on_shutdown=profiling_export.lifecycle.close_provider,
                    )
                )
        _configure_server_timing_and_logging(
            env,
            server_timing_enabled=env.is_true(
                SPLUNK_TRACE_RESPONSE_HEADER_ENABLED,
                str(_SERVER_TIMING_DEFAULT_ENABLED),
            ),
        )
        configure_postgresql_trace_context_propagation(env)
        tracer_provider = trace.get_tracer_provider()
        resource = tracer_provider.resource if isinstance(tracer_provider, SDKTracerProvider) else None
        # Profiling startup errors need the log handler installed above.
        profiling = configure_environment_profiling(
            env, profiling_endpoint=endpoint if protocol is not None else None, profiling_export=profiling_export
        )
        if resource is not None:
            start_opamp(resource, env=env, profiling=profiling)


def _configure_declarative(config_file: str, env: Env, /, **kwargs) -> None:
    from opentelemetry.configuration import load_config_file
    from opentelemetry.configuration._propagator import configure_propagator
    from opentelemetry.configuration.instrumentation import configure_instrumentation
    from splunk_otel.declarative_profiling import _configure_declarative_profiling

    if kwargs:
        _logger.warning(
            "%s is set; ignoring configurator kwargs: %s",
            OTEL_CONFIG_FILE,
            sorted(kwargs),
        )

    config = load_config_file(config_file)
    if config.disabled:
        _logger.warning("Declarative configuration has disabled=true; skipping SDK setup.")
        return

    resource = _create_declarative_resource(config.resource)
    providers = _configure_declarative_providers(config, resource)
    configure_propagator(config.propagator)
    configure_instrumentation(config.instrumentation_development)
    profiling = _configure_declarative_profiling(config.distribution, resource)
    _configure_server_timing_and_logging(env, server_timing_enabled=_declarative_server_timing_enabled(config))

    from splunk_otel.declarative_opamp import configure_declarative_opamp

    configure_declarative_opamp(
        resource, config_file=config_file, config=config, providers=providers, profiling=profiling
    )


def _configure_declarative_providers(config: OpenTelemetryConfiguration, resource: Resource) -> _DeclarativeProviders:
    from opentelemetry import metrics
    from opentelemetry._logs import get_logger_provider, set_logger_provider
    from opentelemetry.configuration._logger_provider import create_logger_provider
    from opentelemetry.configuration._meter_provider import create_meter_provider
    from opentelemetry.configuration._tracer_provider import create_tracer_provider

    tracer_provider = None
    if config.tracer_provider is not None:
        tracer_provider = _install_provider(
            create_tracer_provider(config.tracer_provider, resource),
            trace.set_tracer_provider,
            trace.get_tracer_provider,
        )
    meter_provider = None
    if config.meter_provider is not None:
        meter_provider = _install_provider(
            create_meter_provider(config.meter_provider, resource),
            metrics.set_meter_provider,
            metrics.get_meter_provider,
        )
    logger_provider = None
    if config.logger_provider is not None:
        logger_provider = _install_provider(
            create_logger_provider(config.logger_provider, resource), set_logger_provider, get_logger_provider
        )
    return _DeclarativeProviders(tracer=tracer_provider, meter=meter_provider, logger=logger_provider)


def _install_provider(
    provider: _Provider, set_provider: Callable[[_Provider], None], get_provider: Callable[[], object]
) -> _Provider | None:
    set_provider(provider)
    if get_provider() is provider:
        return provider

    # The SDK keeps the existing global provider. Shut down the unused one.
    try:
        provider.shutdown()
    except Exception:  # noqa: BLE001
        log_exception(_logger, "Failed to shut down an unused declarative provider")
    return None


def _configure_server_timing_and_logging(env: Env, *, server_timing_enabled: bool) -> None:
    if server_timing_enabled:
        set_global_response_propagator(ServerTimingResponsePropagator())
    configure_logging_instrumentation(env)


def _declarative_server_timing_enabled(config: OpenTelemetryConfiguration) -> bool:
    match config.distribution:
        case {
            "splunk": {
                "instrumentations": {
                    "http": {
                        "trace_response_header_enabled": bool(enabled),
                    },
                },
            },
        }:
            return enabled
        case _:
            return _SERVER_TIMING_DEFAULT_ENABLED


def _create_declarative_resource(resource_config: ResourceConfig | None) -> Resource:
    from opentelemetry.configuration._resource import create_resource

    resource = create_resource(resource_config)
    attributes = {
        "telemetry.distro.name": _DISTRO_NAME,
        "telemetry.distro.version": version,
    }
    service_name = resource.attributes.get("service.name")
    if not service_name or str(service_name).startswith("unknown_service"):
        _logger.warning(_DECLARATIVE_SERVICE_NAME_WARNING)
        attributes["service.name"] = _DEFAULT_SERVICE_NAME
    return resource.merge(Resource(attributes))
