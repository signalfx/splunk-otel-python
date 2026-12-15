import logging
import time

from lib import assert_profile_log_routing, project_path

PROFILE_PORT = 14317
APPLICATION_LOG = "application log"

if __name__ == "__main__":
    from opentelemetry import baggage, trace
    from opentelemetry._logs import LogRecord, get_logger

    get_logger("application").emit(LogRecord(body=APPLICATION_LOG))
    selected_context = baggage.set_baggage("splunk.trace.snapshot.volume", "highest")
    with trace.get_tracer("profile-test").start_as_current_span("profiled-work", context=selected_context):
        time.sleep(0.5)


class ProfileOtelTest:
    def environment_variables(self):
        return {
            "OTEL_SERVICE_NAME": __file__,
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "http://127.0.0.1:4317",
            # Flush both exporters at process exit after the profiling sink starts.
            "OTEL_BLRP_SCHEDULE_DELAY": "60000",
            "SPLUNK_PROFILER_ENABLED": "true",
            "SPLUNK_PROFILER_CALL_STACK_INTERVAL": "50",
            "SPLUNK_SNAPSHOT_PROFILER_ENABLED": "true",
            "SPLUNK_PROFILER_LOGS_ENDPOINT": f"http://127.0.0.1:{PROFILE_PORT}",
        }

    def requirements(self):
        return (project_path(),)

    def wrapper_command(self):
        return "opentelemetry-instrument"

    def is_http(self):
        return False

    def on_start(self):
        from oteltest.sink import GrpcSink, raise_if_port_in_use
        from oteltest.sink.handler import AccumulatingHandler

        raise_if_port_in_use(PROFILE_PORT)
        self.profile_handler = AccumulatingHandler()
        self.profile_sink = GrpcSink(self.profile_handler, logging.getLogger(__name__), port=PROFILE_PORT)
        self.profile_sink.start()

    def on_stop(self, telemetry, stdout: str, stderr: str, returncode: int):
        from oteltest.telemetry import get_attribute, get_logs

        self.profile_sink.stop()
        try:
            assert returncode == 0, stderr
            profiles = self.profile_handler.telemetry
            assert_profile_log_routing(telemetry, profiles, application_log=APPLICATION_LOG)
            assert all(
                get_attribute(record.attributes, "profiling.data.format").value.string_value == "pprof-gzip-base64"
                for record in get_logs(profiles)
            )
        except AssertionError as error:
            # oteltest 0.49 logs AssertionError and exits with status zero.
            message = "Profiling endpoint routing test failed"
            raise RuntimeError(message) from error
