# Oracle Database instrumentation

## Automatic instrumentation

When you run `opentelemetry-instrument` with `oracledb` 26.1 or later, the
Splunk distribution starts Oracle's built-in OpenTelemetry plugin. Set
`OTEL_PYTHON_DISABLED_INSTRUMENTATIONS=oracledb` to skip startup activation.
If you already installed a package that registers an `oracledb` instrumentor,
Splunk leaves startup activation to that package.

If your application calls Oracle's `instrument()` after startup, its first
successful call replaces the startup settings. The application settings apply
to connections and pools created after that call. Connections and pools created
before that call stop producing Oracle telemetry when the settings change. If
the options fail to load, startup instrumentation stays active.
Use the disable setting above if your application calls
`instrument_connection()` to instrument selected connections.

## Programmatic instrumentation

To enable Oracle instrumentation from application code, configure the OpenTelemetry
SDK and call `OracleDBInstrumentor().instrument()` before creating connections or
pools. This example uses the Splunk SDK configuration.

```python
from splunk_otel import init_splunk_otel
from splunk_otel.oracledb import OracleDBInstrumentor

init_splunk_otel()
OracleDBInstrumentor().instrument()
```

Pass Oracle plugin options such as `tracer_provider`, `meter_provider`, or
`request_hook` to `instrument()`. Call `OracleDBInstrumentor().uninstrument()`
to disable instrumentation that this instrumentor activated.

## SQL text in spans

The Splunk instrumentor omits SQL text from Oracle spans by default. To include
it with automatic instrumentation, set `SPLUNK_ORACLEDB_SQL_TEXT_ENABLED=true`.

```sh
SPLUNK_ORACLEDB_SQL_TEXT_ENABLED=true opentelemetry-instrument python app.py
```

For programmatic instrumentation, pass `db_statement_dump=True` to
`OracleDBInstrumentor().instrument()`. Both options send SQL text as written,
including any inline literals. `enhanced_database_reporting=True` can also
include bind values.
