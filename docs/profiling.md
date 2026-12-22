# Profiling

This distro supports two profiling modes: **continuous profiling** and **call graph
profiling** (also called snapshot profiling). Both modes collect CPU stack traces and
export them as `pprof` data via the OTel logs exporter, with trace and span IDs
embedded so profiles can be correlated with traces in Splunk APM.

Both modes support environment variables and YAML configuration. You can enable
either mode or both together.

## Continuous profiling

Continuous profiling samples all threads at a fixed interval, regardless of whether
a trace is active. It gives a constant, low-overhead view of where your application
is spending CPU time.

### Enable

```sh
SPLUNK_PROFILER_ENABLED=true \
OTEL_SERVICE_NAME=my-service \
opentelemetry-instrument python app.py
```

### Configuration

| Environment variable                  | Default                                     | Description                                                                          |
|---------------------------------------|---------------------------------------------|--------------------------------------------------------------------------------------|
| `SPLUNK_PROFILER_ENABLED`             | `false`                                     | Set to `true` to enable continuous profiling.                                        |
| `SPLUNK_PROFILER_CALL_STACK_INTERVAL` | `1000`                                      | How often (in milliseconds) to collect a stack sample from all threads.              |
| `SPLUNK_PROFILER_LOGS_ENDPOINT`       | _(uses the application logs exporter)_     | Override the OTLP endpoint for profile logs in both profiling modes.                 |

Use a positive sampling interval for both continuous and snapshot profiling.
If the interval is zero or negative, the agent logs an error and leaves that
profiler disabled.

During automatic startup, `SPLUNK_PROFILER_LOGS_ENDPOINT` configures a dedicated
logger provider for both profiling modes when the distro configures the SDK
logger provider, the profiling logger is enabled, and a built-in OTLP logs
exporter is selected. With only console or custom log exporters, profiles use
the configured application logger. `OTEL_LOGS_EXPORTER=otlp_proto_http` sets
HTTP for profiles, and `OTEL_LOGS_EXPORTER=otlp_proto_grpc` sets gRPC. With
`otlp`, the profiler uses `OTEL_EXPORTER_OTLP_LOGS_PROTOCOL`, then
`OTEL_EXPORTER_OTLP_PROTOCOL`, then defaults to gRPC. The profiler uses standard
OTLP settings, including
headers and TLS options. The HTTP exporter owns a standard session. If an
OTLP/HTTP credential provider is configured or the SDK options supply a custom
session or transport, the distro logs a diagnostic and skips automatic profiling
through the override. Application telemetry uses its configured exporters.

Set the logs exporter and protocol environment variables before the SDK starts.
Changing these variables in an SDK startup hook is unsupported with
`SPLUNK_PROFILER_LOGS_ENDPOINT`. The distro selects the profiling exporter before
the hook runs. If the hook switches application logs to console, the dedicated
profiling exporter can still send profiles to its OTLP endpoint.

For programmatic SDK configuration, `exporter_args_map` entries for the selected
built-in OTLP log exporter class apply to profiling. Settings for custom exporter
classes apply to application logs.

The dedicated profiling exporter supports standalone redaction processors
registered through `log_record_processors`. These processors edit records and
leave export to the profiling provider. With OpenTelemetry 1.46, a custom log
processor's `shutdown()` method must accept the `timeout_millis` keyword argument.

The distro logs a diagnostic and skips automatic profiling through the
endpoint override when the SDK uses a custom `export_log_record_processor`
factory or registers a `SimpleLogRecordProcessor`, `BatchLogRecordProcessor`,
or a subclass of either directly in `log_record_processors`. Application logs
use their configured processors.

A multi-processor or custom wrapper that contains an exporting processor is
unsupported with the endpoint override. If you register one through
`log_record_processors`, profiles can reach the wrapped processor's
destination, such as the application logs endpoint, as well as the dedicated
profiling endpoint.

The dedicated provider batches profiles with `BatchLogRecordProcessor`,
including when application logs use `SimpleLogRecordProcessor`. For OTLP/HTTP,
`max_request_size` limits the size of each serialized request. The exporter
drops a batch that exceeds this limit. If a request with one profile fits,
set `OTEL_BLRP_MAX_EXPORT_BATCH_SIZE=1` to send one profile per request. This
setting applies to all batch log processors in the process.

Calling `force_flush()` on the application logger provider flushes application logs
first and passes the remaining timeout to the profiling provider. The SDK batch
processor can run past that timeout on a slow endpoint. When the application
logger provider shuts down, the distro stops sampling, then drains application
logs before it drains the profiling provider. Manual `start_profiling()` uses
the application logger.

### YAML configuration

When `OTEL_CONFIG_FILE` is set, add the following block to enable continuous CPU
profiling. An empty `cpu_profiler: {}` block uses the default sampling interval
of 1000 milliseconds. Omit `cpu_profiler` to disable continuous profiling.

```yaml
distribution:
  splunk:
    profiling:
      always_on:
        cpu_profiler:
          sampling_interval: 1000
```

`sampling_interval` must be a positive integer in milliseconds. Profiles use the
file's `resource` attributes and a dedicated OTLP HTTP exporter. When no profiling
exporter is configured, profiles go to `http://localhost:4318/v1/logs`.
Profile export does not require a `logger_provider` block.

To configure the profile export endpoint or headers, add `exporter` under
`distribution.splunk.profiling`:

```yaml
distribution:
  splunk:
    profiling:
      exporter:
        otlp_log_http:
          endpoint: http://localhost:4318/v1/logs
          headers:
            - name: X-SF-TOKEN
              value: ${SPLUNK_ACCESS_TOKEN}
      always_on:
        cpu_profiler:
          sampling_interval: 1000
```

The dedicated exporter receives only profile logs. Application logs continue
through `logger_provider`. An empty `otlp_log_http: {}` block uses
`http://localhost:4318/v1/logs`. The block accepts the standard OTLP HTTP log
exporter settings, including `headers`, `timeout` (in milliseconds), and
`compression`. The profiling thread stops and its exporter flushes at process exit.

`SPLUNK_PROFILER_ENABLED`, `SPLUNK_PROFILER_CALL_STACK_INTERVAL`, and
`SPLUNK_PROFILER_LOGS_ENDPOINT` do not control profiling when `OTEL_CONFIG_FILE`
is set. To use environment values, reference them explicitly in the YAML file.

### How it works

A background thread fires at each `SPLUNK_PROFILER_CALL_STACK_INTERVAL` tick, collects
stack traces from every thread in the process (excluding the profiler thread itself),
and emits a `pprof` log record. If a thread is currently executing a span, that span's
`trace_id` and `span_id` are embedded as labels in the `pprof` sample, enabling
trace-to-profile correlation in the UI.

---

## Call graph profiling

Call graph profiling (also called snapshot profiling) only collects stacks for traces that
have been selected for profiling. It samples at 10ms intervals (vs. 1000ms for continuous profiling),
capturing a high-resolution picture of what the selected request was doing. This lets you
navigate from a specific slow trace in Splunk APM to its call graph, rather
than inferring behavior from low-frequency aggregated samples over a long time interval.

### Enable

```sh
SPLUNK_SNAPSHOT_PROFILER_ENABLED=true \
OTEL_SERVICE_NAME=my-service \
opentelemetry-instrument python app.py
```

### Configuration

| Environment variable                    | Default                                     | Description                                                                                   |
|-----------------------------------------|---------------------------------------------|-----------------------------------------------------------------------------------------------|
| `SPLUNK_SNAPSHOT_PROFILER_ENABLED`      | `false`                                     | Set to `true` to enable call graph profiling.                                                 |
| `SPLUNK_SNAPSHOT_SELECTION_PROBABILITY` | `0.01`                                      | Fraction of traces to profile, as a float between `0.0` and `1.0`. `0.01` means 1% of traces. |
| `SPLUNK_SNAPSHOT_SAMPLING_INTERVAL`     | `10`                                        | How often (in milliseconds) to collect a stack sample during an active profiled trace.        |
| `SPLUNK_PROFILER_LOGS_ENDPOINT`         | _(uses the application logs exporter)_     | Override the OTLP endpoint for profile logs in both profiling modes.                         |

### YAML configuration

When `OTEL_CONFIG_FILE` is set, add `callgraphs` to enable call graph profiling.
An empty `callgraphs: {}` block uses a 10 millisecond sampling interval and a
selection probability of `0.01` (1%). A `callgraphs:` block with no value also
uses these defaults. Omit `callgraphs` to disable this mode.

```yaml
propagator:
  composite:
    - tracecontext: {}
    - baggage: {}
distribution:
  splunk:
    profiling:
      callgraphs:
        sampling_interval: 10
        selection_probability: 0.01
```

Call graph profiling creates a tracer provider if none is configured. The provider
supplies span start/end callbacks so the profiler can track selected traces and
link stack samples to trace/span IDs. The default provider does not export traces.
Add trace processors and exporters under `tracer_provider` to send the corresponding
traces to Splunk APM and view their call graphs.

Configure `tracecontext` and `baggage` propagators to read incoming trace IDs and
profiling decisions from other services.
An incoming `highest` or `off` decision takes priority over local selection.

`sampling_interval` must be a positive integer in milliseconds.
`selection_probability` must be greater than `0` and less than or equal to `1`.
The `SPLUNK_SNAPSHOT_*` environment settings do not control this mode when
`OTEL_CONFIG_FILE` is set. Reference environment values explicitly in the file
if needed.

Call graphs use the same [dedicated profiling exporter](#yaml-configuration)
and file resource as continuous profiling. Profile export does not require a
`logger_provider` section. If both `always_on.cpu_profiler` and `callgraphs` are
present, both modes run and share one profiling exporter. Both samplers stop
before that exporter flushes at process exit.

### How it works

A trace is selected for profiling in one of two ways: the distro randomly selects it
based on `SPLUNK_SNAPSHOT_SELECTION_PROBABILITY`, or an upstream service has already
selected it and propagated that decision via baggage. In the latter case this service
profiles the request regardless of the local probability setting. Either way, the
decision propagates to downstream services so the entire trace is profiled consistently.
For each selected trace, the profiler collects stack traces from the active thread at the
interval set by `SPLUNK_SNAPSHOT_SAMPLING_INTERVAL`, filtering out threads not executing spans
from that trace. The profiler continues running for up to 60 seconds after the last selected
span ends, then pauses until the next selected trace arrives.

---

## Troubleshooting

### A selected trace has no call graph data

In asynchronous or event-driven environments, a selected trace may have no call stack
data even when the request completed successfully. This is expected and typically occurs
when the application is waiting for an external operation, such as an HTTP or gRPC call
to a remote service, or when the request logic executes entirely between two sampling
intervals. In both cases no user code is actively running when the profiler fires, so
no stack is captured.

This reflects the limitations of sampling-based profiling and does not indicate a
misconfiguration.
