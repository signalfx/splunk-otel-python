"""Run the smoke workload and check the configured OTLP exporter's result."""

import argparse
from contextlib import closing, contextmanager, ExitStack
from contextvars import ContextVar
from http import HTTPStatus
import importlib
from importlib.metadata import version
import os
from pathlib import Path
import runpy
import sqlite3
import sys
from typing import TYPE_CHECKING
from unittest.mock import patch

from google.protobuf.message import DecodeError
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter as GrpcSpanExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter as HttpSpanExporter
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse
from opentelemetry.proto.collector.trace.v1.trace_service_pb2_grpc import TraceServiceStub
from opentelemetry.sdk.trace.export import SpanExportResult
from requests import Response, Session

if TYPE_CHECKING:
    from collections.abc import Callable


def _check_rejected_spans(response: ExportTraceServiceResponse):
    if rejected_spans := response.partial_success.rejected_spans:
        msg = f"The OTLP receiver rejected {rejected_spans} span(s)."
        raise RuntimeError(msg)


def _check_splunk_ingest_receipt(response: Response, submitted_spans: int):
    try:
        receipt = response.json()
    except ValueError as error:
        msg = "Could not decode the Splunk ingest receipt."
        raise RuntimeError(msg) from error
    if not isinstance(receipt, dict) or receipt.keys() != {"valid"}:
        msg = "Splunk ingest returned an unexpected trace receipt."
        raise RuntimeError(msg)
    accepted_spans = receipt["valid"]
    if not isinstance(accepted_spans, int) or isinstance(accepted_spans, bool):
        msg = "Splunk ingest returned an invalid accepted span count."
        raise TypeError(msg)
    if accepted_spans != submitted_spans:
        msg = f"Splunk ingest accepted {accepted_spans} of {submitted_spans} spans."
        raise RuntimeError(msg)


def _check_http_response(response: Response, submitted_spans: int):
    if response.status_code != HTTPStatus.OK:
        msg = f"OTLP HTTP trace export requires a 200 response. Received {response.status_code}."
        raise RuntimeError(msg)
    content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    realm = os.environ.get("SPLUNK_REALM", "").strip().lower()
    splunk_url = f"https://ingest.{realm}.observability.splunkcloud.com/v2/trace/otlp"
    # Splunk direct ingest returns a JSON receipt with its accepted span count.
    if realm and content_type == "application/json" and response.url == splunk_url:
        _check_splunk_ingest_receipt(response, submitted_spans)
        return
    if content_type != "application/x-protobuf":
        msg = "OTLP HTTP trace export requires an application/x-protobuf response."
        raise RuntimeError(msg)
    try:
        reply = ExportTraceServiceResponse.FromString(response.content)
    except DecodeError as error:
        msg = "Could not decode the OTLP HTTP trace response."
        raise RuntimeError(msg) from error
    _check_rejected_spans(reply)


@contextmanager
def _capture_http_exports(exports):
    active_http_responses: ContextVar[list[Response] | None] = ContextVar("active_http_responses", default=None)
    send_request = Session.send
    export_http = HttpSpanExporter.export

    def observe_http_response(session, request, **kwargs):
        http_responses = active_http_responses.get()
        if http_responses is None:
            return send_request(session, request, **kwargs)

        kwargs["allow_redirects"] = False
        response = send_request(session, request, **kwargs)
        http_responses.append(response)
        return response

    def export_http_spans(exporter, spans):
        http_responses = []
        context_token = active_http_responses.set(http_responses)
        try:
            result = export_http(exporter, spans)
        finally:
            active_http_responses.reset(context_token)
        if spans:
            response = http_responses[-1] if http_responses else None
            exports.append((result, response, len(spans)))
        return result

    with (
        patch.object(Session, "send", observe_http_response),
        patch.object(HttpSpanExporter, "export", export_http_spans),
    ):
        yield


@contextmanager
def _capture_grpc_exports(exports):
    capture_grpc_stub: ContextVar[Callable[[TraceServiceStub], None] | None] = ContextVar(
        "capture_grpc_stub", default=None
    )
    export_grpc = GrpcSpanExporter.export
    initialize_stub = TraceServiceStub.__init__

    def initialize_trace_stub(stub, channel):
        initialize_stub(stub, channel)
        capture = capture_grpc_stub.get()
        if capture is not None:
            capture(stub)

    def export_grpc_spans(exporter, spans):
        grpc_responses = []
        with ExitStack() as patches:

            def capture(stub):
                export = stub.Export

                def observe_grpc_response(*args, **kwargs):
                    response = export(*args, **kwargs)
                    grpc_responses.append(response)
                    return response

                patches.enter_context(patch.object(stub, "Export", observe_grpc_response))

            # The SDK creates the first stub before the workload starts.
            stub = exporter._client  # noqa: SLF001
            if stub is not None:
                capture(stub)
            context_token = capture_grpc_stub.set(capture)
            try:
                result = export_grpc(exporter, spans)
            finally:
                capture_grpc_stub.reset(context_token)
        if spans:
            response = grpc_responses[-1] if grpc_responses else None
            exports.append((result, response, len(spans)))
        return result

    with (
        patch.object(TraceServiceStub, "__init__", initialize_trace_stub),
        patch.object(GrpcSpanExporter, "export", export_grpc_spans),
    ):
        yield


@contextmanager
def require_successful_trace_export():
    exports = []
    # A successful force_flush means the queue drained, even if export failed.
    with _capture_http_exports(exports), _capture_grpc_exports(exports):
        yield
        if not trace.get_tracer_provider().force_flush():
            msg = "Timed out while flushing smoke test spans"
            raise RuntimeError(msg)

    if not exports:
        msg = "The smoke workload exported no spans."
        raise RuntimeError(msg)
    for result, response, submitted_spans in exports:
        if isinstance(response, Response):
            _check_http_response(response, submitted_spans)
        elif response is not None:
            _check_rejected_spans(response)
        if result != SpanExportResult.SUCCESS:
            msg = f"The OTLP trace exporter reported {result}."
            raise RuntimeError(msg)
        if response is None:
            msg = "The OTLP trace exporter produced no response."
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
