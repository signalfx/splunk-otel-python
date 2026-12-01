from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from os import environ
from threading import Event

from lib import project_path

SQL_TEXT_SETTING = "SPLUNK_ORACLEDB_SQL_TEXT_ENABLED"
QUERIES = {
    "parameterized-query": ("select :value, 'inline literal' from dual", {"value": 7}),
    "literal-query": ("select 'inline literal' from dual", {}),
}

if __name__ == "__main__":
    import oracledb
    from opentelemetry import trace
    from oracledb.plugins.opentelemetry import instrument

    def connect():
        # Thin mode rejects missing credentials before attempting a network connection.
        with suppress(oracledb.DatabaseError):
            oracledb.connect()

    callbacks = []

    def capture_operation_callback(params):
        callbacks.append(params.operation_callback)

    oracledb.register_params_hook(capture_operation_callback)
    try:
        connect()
    finally:
        oracledb.unregister_params_hook(capture_operation_callback)

    (operation_callback,) = callbacks
    tracer = trace.get_tracer(__name__)
    for span_name, (statement, parameters) in QUERIES.items():
        with tracer.start_as_current_span(span_name):
            # Use the installed driver callback so the test can run without a database.
            complete = operation_callback("execute", {"statement": statement, "parameters": parameters})
            complete(None)

    class FailingMeterProvider:
        def get_meter(self, *args, **kwargs):
            msg = "meter unavailable"
            raise RuntimeError(msg)

    try:
        instrument(meter_provider=FailingMeterProvider())
    except RuntimeError as error:
        if str(error) != "meter unavailable":
            raise
    else:
        msg = "Oracle accepted the failing meter provider"
        raise RuntimeError(msg)

    with tracer.start_as_current_span("after-rejected-configuration"):
        connect()

    operations = []
    first_hook_entered = Event()
    resume_connection = Event()

    def pause_in_first_hook(_params):
        first_hook_entered.set()
        if not resume_connection.wait(timeout=10):
            msg = "Timed out waiting for Oracle reconfiguration"
            raise TimeoutError(msg)

    def application_operation_callback(name, _arguments):
        operations.append(name)

    def set_application_callback(params):
        params.set(operation_callback=application_operation_callback)

    oracledb.register_params_hook(pause_in_first_hook)
    oracledb.register_params_hook(set_application_callback)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            connection = executor.submit(connect)
            try:
                if not first_hook_entered.wait(timeout=10):
                    msg = "Oracle connect() never reached the first application hook"
                    raise RuntimeError(msg)
                instrument(require_parent_span=True)
            finally:
                resume_connection.set()
            connection.result(timeout=10)
        if operations.count("connect") != 1:
            msg = "The connection opened during reconfiguration skipped the application callback"
            raise RuntimeError(msg)

        connect()
        with tracer.start_as_current_span("application"):
            connect()
    finally:
        oracledb.unregister_params_hook(set_application_callback)
        oracledb.unregister_params_hook(pause_in_first_hook)

    if operations.count("connect") != 3:
        msg = f"Expected the application callback on all three connections, received {operations}"
        raise RuntimeError(msg)


class OracleDBStartupOtelTest:
    def __init__(self):
        self.sql_text_setting = environ.get(SQL_TEXT_SETTING, "")

    def requirements(self):
        version = environ.get("ORACLEDB_TEST_VERSION", "26.1.0")
        return (project_path(), f"oracledb=={version}")

    def environment_variables(self):
        return {"OTEL_SERVICE_NAME": "oracledb-startup-test", SQL_TEXT_SETTING: self.sql_text_setting}

    def wrapper_command(self):
        return "opentelemetry-instrument"

    def on_start(self):
        return None

    def on_stop(self, telemetry, stdout: str, stderr: str, returncode: int) -> None:
        from opentelemetry.proto.trace.v1.trace_pb2 import Span
        from oteltest.telemetry import extract_leaves

        if returncode != 0:
            msg = f"Oracle startup test exited with {returncode}.\nstdout: {stdout}\nstderr: {stderr}"
            raise RuntimeError(msg)

        scopes = list(extract_leaves(telemetry, "trace_requests", "pbreq", "resource_spans", "scope_spans"))
        oracle_spans = [
            span for scope in scopes if scope.scope.name == "oracledb.plugins.opentelemetry" for span in scope.spans
        ]
        parents = {
            span.name: span.span_id for scope in scopes if scope.scope.name == "__main__" for span in scope.spans
        }
        connect_spans = [
            span for span in oracle_spans if span.name == "oracledb.connect" and span.kind == Span.SPAN_KIND_CLIENT
        ]
        if {span.parent_span_id for span in connect_spans} != {
            b"",
            parents["after-rejected-configuration"],
            parents["application"],
        } or len(connect_spans) != 3:
            msg = f"Expected three Oracle connection spans, received {connect_spans}"
            raise RuntimeError(msg)

        for span_name, (statement, _parameters) in QUERIES.items():
            query_spans = [span for span in oracle_spans if span.parent_span_id == parents[span_name]]
            if len(query_spans) != 1 or query_spans[0].kind != Span.SPAN_KIND_CLIENT:
                msg = f"Expected one Oracle query span for {span_name}, received {query_spans}"
                raise RuntimeError(msg)
            attributes = {attribute.key: attribute.value for attribute in query_spans[0].attributes}
            sql_text = attributes.get("db.query.text")
            actual = sql_text.string_value if sql_text is not None else None
            expected = statement if self.sql_text_setting.strip().lower() == "true" else None
            if actual != expected:
                msg = f"Expected SQL text {expected!r} for {span_name}, received {actual!r}"
                raise RuntimeError(msg)
            if any(key.startswith("db.query.parameter.") for key in attributes):
                msg = f"Oracle query span for {span_name} included bind values"
                raise RuntimeError(msg)
