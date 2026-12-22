"""Run the smoke workload and check the configured OTLP exporter's result."""

import argparse
from contextlib import closing, contextmanager
from contextvars import ContextVar
from http import HTTPStatus
import importlib
from importlib.metadata import version
from pathlib import Path
import runpy
import sqlite3
import sys
from unittest.mock import patch

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter as GrpcSpanExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter as HttpSpanExporter
from opentelemetry.sdk.trace.export import SpanExportResult
from requests import Session


@contextmanager
def require_successful_trace_export():
    results = []
    http_statuses = []
    active_responses: ContextVar[list[int] | None] = ContextVar("active_responses", default=None)
    send_request = Session.send
    export_http = HttpSpanExporter.export

    def observe_http_response(session, request, **kwargs):
        responses = active_responses.get()
        if responses is None:
            return send_request(session, request, **kwargs)

        kwargs["allow_redirects"] = False
        response = send_request(session, request, **kwargs)
        responses.append(response.status_code)
        return response

    def export_http_spans(exporter, spans):
        responses = []
        context_token = active_responses.set(responses)
        try:
            result = export_http(exporter, spans)
        finally:
            active_responses.reset(context_token)
        if spans:
            # The exporter can retry a request before receiving its final response.
            http_statuses.append(responses[-1] if responses else None)
        return result

    def record_result(export):
        def export_spans(exporter, spans):
            result = export(exporter, spans)
            if spans:
                results.append(result)
            return result

        return export_spans

    # A successful force_flush means the queue drained, even if export failed.
    with (
        patch.object(Session, "send", observe_http_response),
        patch.object(GrpcSpanExporter, "export", record_result(GrpcSpanExporter.export)),
        patch.object(HttpSpanExporter, "export", record_result(export_http_spans)),
    ):
        yield
        if not trace.get_tracer_provider().force_flush():
            msg = "Timed out while flushing smoke test spans"
            raise RuntimeError(msg)

    if any(status != HTTPStatus.OK for status in http_statuses):
        msg = f"OTLP HTTP trace export requires a 200 response. Final response codes were {http_statuses}."
        raise RuntimeError(msg)
    if not results or any(result != SpanExportResult.SUCCESS for result in results):
        msg = f"OTLP trace export failed or produced no spans: {results}"
        raise RuntimeError(msg)


def run_sqlite_workload():
    with closing(sqlite3.connect(":memory:")) as connection:
        cursor = connection.cursor()
        for value in range(12):
            cursor.execute("SELECT ?", (value,)).fetchone()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-version")
    parser.add_argument("--trace-loop", type=Path)
    parser.add_argument("--secureapp", action="store_true")
    args = parser.parse_args()

    installed_version = version("splunk-opentelemetry")
    if args.expected_version and installed_version != args.expected_version:
        msg = f"Expected splunk-opentelemetry {args.expected_version}, found {installed_version}"
        raise RuntimeError(msg)
    print("splunk-opentelemetry", installed_version)  # noqa: T201

    if args.secureapp:
        importlib.import_module("splunk_secureapp_opentelemetry_extension")
        print("secureapp-python-agent", version("secureapp-python-agent"))  # noqa: T201

    with require_successful_trace_export():
        if args.trace_loop:
            sys.path.insert(0, str(args.trace_loop.parent))
            runpy.run_path(str(args.trace_loop), run_name="__main__")
        else:
            run_sqlite_workload()
    print("OTLP trace export succeeded.")  # noqa: T201


if __name__ == "__main__":
    main()
