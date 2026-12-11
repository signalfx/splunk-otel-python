# Copyright Splunk Inc.
# SPDX-License-Identifier: Apache-2.0

import logging

from opentelemetry import trace
from opentelemetry.instrumentation.version import __version__ as version
from opentelemetry.sdk.environment_variables import OTEL_SERVICE_NAME
from opentelemetry.sdk.resources import Resource

from splunk_otel._logging import log_exception
from splunk_otel.callgraphs.span_processor import CallgraphsSpanProcessor, _DEFAULT_CALLGRAPHS_SAMPLING_INTERVAL_MILLIS
from splunk_otel.env import (
    Env,
    SPLUNK_PROFILER_ENABLED,
    SPLUNK_PROFILER_CALL_STACK_INTERVAL,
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
from splunk_otel.propagator import _configure_callgraphs_propagator, _DEFAULT_CALLGRAPHS_SELECTION_PROBABILITY


_logger = logging.getLogger(__name__)


def configure_environment_profiling(env: Env) -> ProfilingStartupResult:
    continuous_interval = None
    snapshot_interval = None
    if env.is_true(SPLUNK_PROFILER_ENABLED):
        continuous = start_continuous_profiling_from_env(env)
        if continuous is not None:
            _, continuous_interval = continuous
    if env.is_true(SPLUNK_SNAPSHOT_PROFILER_ENABLED):
        snapshot_interval = start_snapshot_profiling_from_env(env)
    _configure_snapshot_selection(env, enabled=snapshot_interval is not None)
    return ProfilingStartupResult(
        continuous_interval_millis=continuous_interval,
        snapshot_interval_millis=snapshot_interval,
    )


def start_continuous_profiling_from_env(env: Env) -> tuple[ProfilingContext, int] | None:
    try:
        interval_millis = env.getint(SPLUNK_PROFILER_CALL_STACK_INTERVAL, _DEFAULT_PROF_CALL_STACK_INTERVAL_MILLIS)
        context = _start_continuous_profiling(
            resource=_mk_resource(env.getval(OTEL_SERVICE_NAME)),
            interval_millis=interval_millis,
            logger=_get_profiling_logger(),
        )
    except Exception:  # noqa: BLE001
        log_exception(_logger, "Failed to configure continuous profiling from environment settings")
        return None
    return context, interval_millis


def start_snapshot_profiling_from_env(env: Env) -> int | None:
    try:
        interval_millis = env.getint(SPLUNK_SNAPSHOT_SAMPLING_INTERVAL, _DEFAULT_CALLGRAPHS_SAMPLING_INTERVAL_MILLIS)
        trace.get_tracer_provider().add_span_processor(
            CallgraphsSpanProcessor(
                _mk_resource(env.getval(OTEL_SERVICE_NAME)),
                _get_profiling_logger(),
                interval_millis,
            )
        )
    except Exception:  # noqa: BLE001
        log_exception(_logger, "Failed to configure snapshot profiling from environment settings")
        return None
    return interval_millis


def _configure_snapshot_selection(env: Env, *, enabled: bool) -> None:
    try:
        selection_probability = None
        if enabled:
            selection_probability = env.getfloat(
                SPLUNK_SNAPSHOT_SELECTION_PROBABILITY, _DEFAULT_CALLGRAPHS_SELECTION_PROBABILITY
            )
        _configure_callgraphs_propagator(selection_probability)
    except Exception:  # noqa: BLE001
        log_exception(_logger, "Failed to configure snapshot selection from environment settings")


def _mk_resource(service_name: str) -> Resource:
    return Resource.create(
        {
            "splunk.distro.version": version,
            "service.name": service_name,
        }
    )
