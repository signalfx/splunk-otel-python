# OpAMP

Splunk OTel Python provides OpAMP support. When enabled, the OpAMP client
connects to the configured endpoint and reports the Python agent's status and
settings. Agents connected to Splunk Observability Cloud appear on the Fleet
Management page.

OpAMP support is provisional. Remote configuration is not supported yet.
The first environment-based report shows which profilers started. For each
profiler that started, it reports the applied sampling interval. If a
profiler is disabled or fails to start, it reports the configured interval
when valid and the default when the setting is missing or invalid.
When a profiler starts with a dedicated exporter, the environment-based report
includes `SPLUNK_PROFILER_LOGS_ENDPOINT` alongside the application logs endpoint
in `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT`.
The YAML report lists active OTLP exporter endpoints, including the dedicated
profiling exporter, and omits disabled profilers.

## Default connection

```text
Python process -> Splunk OpenTelemetry Collector -> Splunk Observability Cloud
```

The default OpAMP endpoint is `http://localhost:4320/v1/opamp`. The Collector
must listen on that address and forward the messages to Splunk Observability
Cloud. See [Fleet Management setup](https://help.splunk.com/en/splunk-observability-cloud/manage-data/manage-otel-agents-and-collectors/manage-opentelemetry-agents-and-collectors/set-up-opentelemetry-fleet-management-for-inventory-management#configure-opamp-for-agents).

## Enable OpAMP with environment variables

```sh
SPLUNK_OPAMP_ENABLED=true \
opentelemetry-instrument python app.py
```

## Settings

| Environment variable               | Default                            | Description                    |
|------------------------------------|------------------------------------|--------------------------------|
| `SPLUNK_OPAMP_ENABLED`             | `false`                            | Set to `true` to enable OpAMP. |
| `SPLUNK_OPAMP_ENDPOINT`            | `http://localhost:4320/v1/opamp`   | OpAMP endpoint.                |
| `SPLUNK_OPAMP_POLLING_INTERVAL`    | `30000`                            | Report interval, in milliseconds. |

## Enable OpAMP with declarative config

Add the `opamp/development` block under `distribution.splunk` in the YAML file
selected by `OTEL_CONFIG_FILE`.

```yaml
file_format: "1.0"
distribution:
  splunk:
    opamp/development: {}
```

This enables OpAMP with the default local Collector endpoint. Set `endpoint`
inside the block if your Collector uses a different address. Set
`polling_interval` to override the default of `30000` milliseconds.

OpAMP reports a filtered set of effective settings. It removes credentials,
query strings, and fragments from reported exporter endpoints and omits headers.

## Troubleshooting

Open **Data Management > Fleet Management > Instrumentation** in Splunk
Observability Cloud. If OpAMP is enabled, the Python agent should show `Connected`.

If it does not:

- When using the default endpoint, check that the collector listens on port `4320`.
- Check the collector endpoint and access token.
- Check the application logs for `Connection to OpAMP server failed`.
