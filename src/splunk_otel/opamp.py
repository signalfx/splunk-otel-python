# Copyright Splunk Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from threading import TIMEOUT_MAX
from typing import TYPE_CHECKING

from opentelemetry._opamp.agent import OpAMPAgent
from opentelemetry._opamp.callbacks import MessageData, OpAMPCallbacks
from opentelemetry._opamp.client import OpAMPClient
from opentelemetry.environment_variables import (
    OTEL_LOGS_EXPORTER,
    OTEL_METRICS_EXPORTER,
    OTEL_TRACES_EXPORTER,
)
from opentelemetry.sdk.environment_variables import (
    OTEL_EXPORTER_OTLP_ENDPOINT,
    OTEL_EXPORTER_OTLP_LOGS_ENDPOINT,
    OTEL_EXPORTER_OTLP_LOGS_PROTOCOL,
    OTEL_EXPORTER_OTLP_METRICS_ENDPOINT,
    OTEL_EXPORTER_OTLP_METRICS_PROTOCOL,
    OTEL_EXPORTER_OTLP_PROTOCOL,
    OTEL_EXPORTER_OTLP_TRACES_ENDPOINT,
    OTEL_EXPORTER_OTLP_TRACES_PROTOCOL,
)

from splunk_otel.callgraphs.span_processor import _DEFAULT_CALLGRAPHS_SAMPLING_INTERVAL_MILLIS
from splunk_otel.env import (
    SPLUNK_OPAMP_ENABLED,
    SPLUNK_OPAMP_ENDPOINT,
    SPLUNK_OPAMP_POLLING_INTERVAL,
    SPLUNK_PROFILER_CALL_STACK_INTERVAL,
    SPLUNK_PROFILER_ENABLED,
    SPLUNK_PROFILER_LOGS_ENDPOINT,
    SPLUNK_SNAPSHOT_PROFILER_ENABLED,
    SPLUNK_SNAPSHOT_SAMPLING_INTERVAL,
)
from splunk_otel.profile import _DEFAULT_PROF_CALL_STACK_INTERVAL_MILLIS

if TYPE_CHECKING:
    from opentelemetry.sdk.resources import Resource

    from splunk_otel.env import Env
    from splunk_otel.profile import ProfilingStartupResult

logger = logging.getLogger(__name__)

_CONFIG_FILENAME = "environment"
_CONFIG_CONTENT_TYPE = "text/plain; format=properties; vendor=splunk; v=1.0.0"
_DEFAULT_OPAMP_ENDPOINT = "http://localhost:4320/v1/opamp"
_DEFAULT_OPAMP_POLLING_INTERVAL_MS = 30000
_DEFAULT_GRPC_ENDPOINT = "http://localhost:4317"
_DEFAULT_HTTP_ENDPOINT = "http://localhost:4318/"
_OTLP_PROTOCOL_HTTP_PROTOBUF = "http/protobuf"
_OTLP_EXPORTER = "otlp"
_OTLP_PROTO_HTTP_EXPORTER = "otlp_proto_http"
_IDENTIFYING_RESOURCE_ATTRIBUTES = frozenset(("service.name", "service.namespace", "service.instance.id"))

_SPLUNK_PROFILER_MEMORY_ENABLED = "SPLUNK_PROFILER_MEMORY_ENABLED"
_SPLUNK_SNAPSHOT_PROFILER_SAMPLING_INTERVAL = "SPLUNK_SNAPSHOT_PROFILER_SAMPLING_INTERVAL"
_OTEL_CONFIG_FILE = "OTEL_CONFIG_FILE"
_OTEL_EXPERIMENTAL_CONFIG_FILE = "OTEL_EXPERIMENTAL_CONFIG_FILE"


@dataclass(frozen=True)
class EffectiveConfigReport:
    filename: str
    content_type: str
    body: str


_SIGNAL_ENV_VARS = {
    "traces": {
        "endpoint": OTEL_EXPORTER_OTLP_TRACES_ENDPOINT,
        "protocol": OTEL_EXPORTER_OTLP_TRACES_PROTOCOL,
        "exporter": OTEL_TRACES_EXPORTER,
    },
    "metrics": {
        "endpoint": OTEL_EXPORTER_OTLP_METRICS_ENDPOINT,
        "protocol": OTEL_EXPORTER_OTLP_METRICS_PROTOCOL,
        "exporter": OTEL_METRICS_EXPORTER,
    },
    "logs": {
        "endpoint": OTEL_EXPORTER_OTLP_LOGS_ENDPOINT,
        "protocol": OTEL_EXPORTER_OTLP_LOGS_PROTOCOL,
        "exporter": OTEL_LOGS_EXPORTER,
    },
}


class _SplunkCallbacks(OpAMPCallbacks):
    def on_connect_failed(
        self,
        _agent: OpAMPAgent,
        _client: OpAMPClient,
        error: Exception,
    ) -> None:
        logger.warning("Connection to OpAMP server failed", exc_info=error)

    def on_error(
        self,
        _agent: OpAMPAgent,
        _client: OpAMPClient,
        error_response,
    ) -> None:
        logger.warning("OpAMP server returned error: %s", error_response)

    def on_message(
        self,
        _agent: OpAMPAgent,
        _client: OpAMPClient,
        message: MessageData,
    ) -> None:
        logger.debug(
            "ServerToAgent message received: remote_config=%s",
            message.remote_config is not None,
        )


def start_opamp(resource: Resource, *, env: Env, profiling: ProfilingStartupResult) -> None:
    if not env.is_true(SPLUNK_OPAMP_ENABLED):
        logger.debug("OpAMP disabled (%s is not true)", SPLUNK_OPAMP_ENABLED)
        return

    endpoint = env.getval(SPLUNK_OPAMP_ENDPOINT, _DEFAULT_OPAMP_ENDPOINT)
    polling_interval_ms = env.getint(
        SPLUNK_OPAMP_POLLING_INTERVAL,
        _DEFAULT_OPAMP_POLLING_INTERVAL_MS,
    )
    if polling_interval_ms <= 0:
        logger.warning(
            "Invalid non-positive value for %s; using default %d ms",
            SPLUNK_OPAMP_POLLING_INTERVAL,
            _DEFAULT_OPAMP_POLLING_INTERVAL_MS,
        )
        polling_interval_ms = _DEFAULT_OPAMP_POLLING_INTERVAL_MS

    _start_opamp(
        resource,
        endpoint=endpoint,
        polling_interval_ms=polling_interval_ms,
        build_report=lambda: build_effective_config_report(env, profiling),
    )


def _start_opamp(
    resource: Resource,
    *,
    endpoint: str,
    polling_interval_ms: int,
    build_report: Callable[[], EffectiveConfigReport],
) -> None:
    try:
        client = _build_client(endpoint, resource.attributes)
        _start_agent(polling_interval_ms, build_report(), client)
        logger.info("OpAMP client started: %s", _sanitize_endpoint_for_reporting(endpoint))
    except Exception:
        logger.exception("Failed to start OpAMP client")


def build_effective_config_report(env: Env, profiling: ProfilingStartupResult) -> EffectiveConfigReport:
    continuous_interval = profiling.continuous_interval_millis
    snapshot_interval = profiling.snapshot_interval_millis
    values = (
        (
            OTEL_EXPORTER_OTLP_TRACES_ENDPOINT,
            _sanitize_endpoint_for_reporting(_get_signal_endpoint(env, "traces")),
        ),
        (
            OTEL_EXPORTER_OTLP_METRICS_ENDPOINT,
            _sanitize_endpoint_for_reporting(_get_signal_endpoint(env, "metrics")),
        ),
        (
            OTEL_EXPORTER_OTLP_LOGS_ENDPOINT,
            _sanitize_endpoint_for_reporting(_get_signal_endpoint(env, "logs")),
        ),
        (
            SPLUNK_PROFILER_ENABLED,
            _bool_to_str(value=continuous_interval is not None),
        ),
        (_SPLUNK_PROFILER_MEMORY_ENABLED, "false"),
        (
            SPLUNK_SNAPSHOT_PROFILER_ENABLED,
            _bool_to_str(value=snapshot_interval is not None),
        ),
        (
            _SPLUNK_SNAPSHOT_PROFILER_SAMPLING_INTERVAL,
            _reported_sampling_interval(
                env,
                SPLUNK_SNAPSHOT_SAMPLING_INTERVAL,
                _DEFAULT_CALLGRAPHS_SAMPLING_INTERVAL_MILLIS,
                applied_interval=snapshot_interval,
            ),
        ),
        (
            SPLUNK_PROFILER_CALL_STACK_INTERVAL,
            _reported_sampling_interval(
                env,
                SPLUNK_PROFILER_CALL_STACK_INTERVAL,
                _DEFAULT_PROF_CALL_STACK_INTERVAL_MILLIS,
                applied_interval=continuous_interval,
            ),
        ),
        (_OTEL_CONFIG_FILE, "null"),
        (_OTEL_EXPERIMENTAL_CONFIG_FILE, "null"),
    )
    if profile_endpoint := _sanitize_endpoint_for_reporting(profiling.profiling_exporter_endpoint or ""):
        values += ((SPLUNK_PROFILER_LOGS_ENDPOINT, profile_endpoint),)
    return EffectiveConfigReport(
        filename=_CONFIG_FILENAME,
        content_type=_CONFIG_CONTENT_TYPE,
        body="\n".join(f"{key}={value}" for key, value in values),
    )


def _reported_sampling_interval(env: Env, key: str, default: int, *, applied_interval: int | None) -> int:
    # OpAMP builds the first report after profiler setup. An applied interval
    # of None means the profiler was disabled or setup failed.
    if applied_interval is not None:
        return applied_interval

    # Reporting does not need to log the raw value of an invalid environment setting.
    try:
        configured_interval = int(env.getval(key, str(default)))
    except ValueError:
        return default
    if 0 < configured_interval <= TIMEOUT_MAX * 1000:
        return configured_interval
    return default


def _build_client(
    endpoint: str,
    resource_attributes: Mapping[str, object],
    client_factory=OpAMPClient,
):
    identifying_attributes = {}
    non_identifying_attributes = {}
    for key, value in resource_attributes.items():
        encoded_value = _encode_resource_attribute(key, value)
        if encoded_value is None:
            continue
        if key in _IDENTIFYING_RESOURCE_ATTRIBUTES:
            identifying_attributes[key] = encoded_value
        else:
            non_identifying_attributes[key] = encoded_value

    return client_factory(
        endpoint=endpoint,
        headers={},
        agent_identifying_attributes=identifying_attributes,
        agent_non_identifying_attributes=non_identifying_attributes,
    )


def _encode_resource_attribute(
    key: str,
    value: object,
) -> str | bool | int | float | bytes | None:
    if isinstance(value, (str, bool, int, float, bytes)):
        return value
    if isinstance(value, Sequence):
        # opentelemetry-opamp-client 0.3b0 cannot encode sequence values.
        try:
            return json.dumps(value, separators=(",", ":"))
        except (TypeError, ValueError):
            pass

    logger.warning(
        "Skipping OpAMP resource attribute %s with unsupported type %s",
        key,
        type(value).__name__,
    )
    return None


def _start_agent(
    polling_interval_ms: int,
    effective_config_report: EffectiveConfigReport,
    client,
    agent_factory=OpAMPAgent,
):
    client.update_effective_config(
        {effective_config_report.filename: effective_config_report.body},
        content_type=effective_config_report.content_type,
    )
    agent = agent_factory(
        interval=polling_interval_ms / 1000,
        callbacks=_SplunkCallbacks(),
        client=client,
    )
    agent.start()
    return agent


def _get_signal_endpoint(env: Env, signal: str) -> str:
    signal_env_vars = _SIGNAL_ENV_VARS[signal]
    endpoint = env.getval(signal_env_vars["endpoint"])
    if endpoint:
        return endpoint

    base_endpoint = env.getval(OTEL_EXPORTER_OTLP_ENDPOINT)
    if _uses_http_protobuf(env, signal):
        return _append_signal_path(base_endpoint or _DEFAULT_HTTP_ENDPOINT, signal)

    return base_endpoint or _DEFAULT_GRPC_ENDPOINT


def _sanitize_endpoint_for_reporting(endpoint: str) -> str:
    sanitized_endpoint = endpoint.split("#", 1)[0].split("?", 1)[0]
    if sanitized_endpoint.startswith("//"):
        prefix = "//"
        authority_and_path = sanitized_endpoint[2:]
    else:
        scheme, separator, authority_and_path = sanitized_endpoint.partition("://")
        if not separator:
            return sanitized_endpoint
        prefix = f"{scheme}{separator}"

    authority, separator, path = authority_and_path.partition("/")
    if "@" not in authority:
        return sanitized_endpoint
    return f"{prefix}{authority.rsplit('@', 1)[-1]}{separator}{path}"


def _uses_http_protobuf(env: Env, signal: str) -> bool:
    signal_env_vars = _SIGNAL_ENV_VARS[signal]
    protocol = env.getval(signal_env_vars["protocol"]) or env.getval(OTEL_EXPORTER_OTLP_PROTOCOL)
    if protocol:
        return protocol.strip() == _OTLP_PROTOCOL_HTTP_PROTOBUF

    exporter = env.getval(signal_env_vars["exporter"], _OTLP_EXPORTER).strip()
    return exporter == _OTLP_PROTO_HTTP_EXPORTER


def _append_signal_path(endpoint: str, signal: str) -> str:
    signal_path = f"v1/{signal}"
    if endpoint.endswith(signal_path):
        return endpoint
    if not endpoint.endswith("/"):
        endpoint += "/"
    return endpoint + signal_path


def _bool_to_str(*, value: bool) -> str:
    return "true" if value else "false"
