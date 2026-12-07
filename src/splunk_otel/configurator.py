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
from typing import TYPE_CHECKING

from opentelemetry import trace
from opentelemetry.instrumentation.propagators import set_global_response_propagator
from opentelemetry.sdk._configuration import _OTelSDKConfigurator
from opentelemetry.sdk.environment_variables import OTEL_CONFIG_FILE
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider as SDKTracerProvider

from splunk_otel.__about__ import __version__ as version
from splunk_otel._environment_profiling import configure_environment_profiling
from splunk_otel.distro import _DEFAULT_SERVICE_NAME, _DISTRO_NAME
from splunk_otel.env import SPLUNK_TRACE_RESPONSE_HEADER_ENABLED, Env
from splunk_otel.opamp import start_opamp
from splunk_otel.propagator import ServerTimingResponsePropagator
from splunk_otel.runtime import (
    _SERVER_TIMING_DEFAULT_ENABLED,
    configure_logging_instrumentation,
    configure_postgresql_trace_context_propagation,
)

if TYPE_CHECKING:
    from opentelemetry.configuration.models import OpenTelemetryConfiguration, Resource as ResourceConfig

_logger = logging.getLogger(__name__)

_DECLARATIVE_SERVICE_NAME_WARNING = """The service.name attribute is not set, which may make your service difficult to identify.
Set your service name in the resource.attributes section of the OpenTelemetry configuration file."""


class SplunkConfigurator(_OTelSDKConfigurator):
    def _configure(self, **kwargs):
        env = Env()
        config_file = env.getval(OTEL_CONFIG_FILE)
        if config_file:
            _configure_declarative(config_file, env, **kwargs)
            return

        super()._configure(**kwargs)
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
        profiling = configure_environment_profiling(env)
        if resource is not None:
            start_opamp(resource, env=env, profiling=profiling)


def _configure_declarative(config_file: str, env: Env, /, **kwargs) -> None:
    from opentelemetry.configuration import load_config_file
    from opentelemetry.configuration._logger_provider import configure_logger_provider
    from opentelemetry.configuration._meter_provider import configure_meter_provider
    from opentelemetry.configuration._propagator import configure_propagator
    from opentelemetry.configuration._tracer_provider import configure_tracer_provider
    from opentelemetry.configuration.instrumentation import configure_instrumentation
    from splunk_otel._declarative_profiling import _configure_declarative_profiling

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
    configure_tracer_provider(config.tracer_provider, resource)
    configure_meter_provider(config.meter_provider, resource)
    configure_logger_provider(config.logger_provider, resource)
    configure_propagator(config.propagator)
    configure_instrumentation(config.instrumentation_development)
    profiling = _configure_declarative_profiling(config.distribution, resource)
    _configure_server_timing_and_logging(env, server_timing_enabled=_declarative_server_timing_enabled(config))

    from splunk_otel._declarative_opamp import configure_declarative_opamp

    configure_declarative_opamp(resource, config_file=config_file, config=config, profiling=profiling)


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
