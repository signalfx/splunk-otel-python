# Copyright Splunk Inc.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from opentelemetry import trace
from opentelemetry.instrumentation.version import __version__ as version
from opentelemetry.sdk.environment_variables import OTEL_SERVICE_NAME
from opentelemetry.sdk.resources import Resource

from splunk_otel.error_logging import log_exception
from splunk_otel.profiling_export import _ProfileLogging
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
    from opentelemetry._logs import Logger

    from splunk_otel.profiling_export import _ProfilingExport


_logger = logging.getLogger(__name__)


def configure_environment_profiling(
    env: Env, *, profiling_endpoint: str | None = None, profiling_export: _ProfilingExport | None = None
) -> ProfilingStartupResult:
    profiling = _start_environment_profilers(
        env, profiling_endpoint=profiling_endpoint, profiling_export=profiling_export
    )
    if profiling.snapshot_interval_millis is None:
        try:
            _set_global_snapshot_selector(None)
        except Exception:  # noqa: BLE001
            log_exception(_logger, "Failed to clear snapshot selection")
    return profiling


def _start_environment_profilers(
    env: Env, *, profiling_endpoint: str | None, profiling_export: _ProfilingExport | None
) -> ProfilingStartupResult:
    continuous_enabled = env.is_true(SPLUNK_PROFILER_ENABLED)
    snapshot_enabled = env.is_true(SPLUNK_SNAPSHOT_PROFILER_ENABLED)
    if not (continuous_enabled or snapshot_enabled):
        return ProfilingStartupResult()

    override_requested = bool(env.getval(SPLUNK_PROFILER_LOGS_ENDPOINT))
    profile_provider = None
    try:
        resource = _mk_resource(env.getval(OTEL_SERVICE_NAME))
        logger = _get_profiling_logger()
        if override_requested and (not logger.enabled() or (profiling_endpoint and profiling_export is None)):
            _logger.warning("SPLUNK_PROFILER_LOGS_ENDPOINT requires an enabled SDK profiling logger")
            return ProfilingStartupResult()
        if profiling_endpoint and profiling_export is not None:
            profile_provider = profiling_export.create_profiling_provider(profiling_endpoint, resource)
            if profile_provider is None:
                return ProfilingStartupResult()
            logger = _get_profiling_logger(profile_provider)
    except Exception:  # noqa: BLE001
        if profile_provider is not None:
            _ProfileLogging(profile_provider, ()).shutdown()
        log_exception(
            _logger,
            "Failed to configure SPLUNK_PROFILER_LOGS_ENDPOINT"
            if override_requested
            else "Failed to configure profiling logs",
        )
        return ProfilingStartupResult()

    continuous = (
        start_continuous_profiling_from_env(env, resource=resource, logger=logger) if continuous_enabled else None
    )
    snapshot = _start_snapshot_from_env(env, resource, logger) if snapshot_enabled else None
    if profile_provider is not None and profiling_export is not None:
        stop_samplers = []
        if continuous is not None:
            stop_samplers.append(continuous[0].stop)
        if snapshot is not None:
            stop_samplers.append(snapshot[0].shutdown)
        profile_logging = _ProfileLogging(profile_provider, tuple(stop_samplers))
        if not stop_samplers or not profiling_export.lifecycle.attach(profile_logging):
            profile_logging.shutdown()
            return ProfilingStartupResult()
    return ProfilingStartupResult(
        continuous_interval_millis=continuous[1] if continuous is not None else None,
        snapshot_interval_millis=snapshot[1] if snapshot is not None else None,
        profiling_exporter_endpoint=profiling_endpoint,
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


def _mk_resource(service_name: str) -> Resource:
    return Resource.create(
        {
            "splunk.distro.version": version,
            "service.name": service_name,
        }
    )
