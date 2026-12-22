import logging
import time

from lib import assert_profile_log_routing, assert_snapshot_profile, project_path

PROFILE_PORT = 14317
APPLICATION_LOG = "application log"
APPLICATION_ENDPOINT = "http://127.0.0.1:4317"
PROFILE_ENDPOINT = f"http://127.0.0.1:{PROFILE_PORT}"
CONTINUOUS_INTERVAL = 50
SNAPSHOT_INTERVAL = 17

if __name__ == "__main__":
    from opentelemetry import baggage, trace
    from opentelemetry.logs import LogRecord, get_logger

    get_logger("application").emit(LogRecord(body=APPLICATION_LOG))
    selected_context = baggage.set_baggage("splunk.trace.snapshot.volume", "highest")
    with trace.get_tracer("profile-test").start_as_current_span("profiled-work", context=selected_context):
        time.sleep(0.5)
    # Allow the OpAMP client to send its asynchronous startup report.
    time.sleep(3.5)


class ProfileOtelTest:
    def __init__(self):
        self.effective_config_reports = []

    def environment_variables(self):
        return {
            "OTEL_SERVICE_NAME": __file__,
            "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc",
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": APPLICATION_ENDPOINT,
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": APPLICATION_ENDPOINT,
            "OTEL_METRICS_EXPORTER": "none",
            # Flush both exporters at process exit after the profiling sink starts.
            "OTEL_BLRP_SCHEDULE_DELAY": "60000",
            "SPLUNK_PROFILER_ENABLED": "true",
            "SPLUNK_PROFILER_CALL_STACK_INTERVAL": str(CONTINUOUS_INTERVAL),
            "SPLUNK_SNAPSHOT_PROFILER_ENABLED": "true",
            "SPLUNK_SNAPSHOT_SAMPLING_INTERVAL": str(SNAPSHOT_INTERVAL),
            "SPLUNK_PROFILER_LOGS_ENDPOINT": PROFILE_ENDPOINT,
            "SPLUNK_OPAMP_ENABLED": "true",
            "SPLUNK_OPAMP_ENDPOINT": "http://127.0.0.1:4320/v1/opamp",
            "SPLUNK_OPAMP_POLLING_INTERVAL": "60000",
            "NO_PROXY": "127.0.0.1,localhost",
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

    def on_opamp(self, effective_config, remote_config_status, remote_config_error):
        self.effective_config_reports.append(effective_config)

    def on_stop(self, telemetry, stdout: str, stderr: str, returncode: int):
        from oteltest.telemetry import count_spans, get_attribute, get_logs

        self.profile_sink.stop()
        try:
            assert returncode == 0, stderr
            profiles = self.profile_handler.telemetry
            assert count_spans(telemetry) == 1
            assert_profile_log_routing(telemetry, profiles, application_log=APPLICATION_LOG)
            assert all(
                get_attribute(record.attributes, "profiling.data.format").value.string_value == "pprof-gzip-base64"
                for record in get_logs(profiles)
            )
            assert_snapshot_profile(profiles, sampling_interval=SNAPSHOT_INTERVAL)

            expected_settings = {
                "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": APPLICATION_ENDPOINT,
                "SPLUNK_PROFILER_LOGS_ENDPOINT": PROFILE_ENDPOINT,
                "SPLUNK_PROFILER_ENABLED": "true",
                "SPLUNK_PROFILER_CALL_STACK_INTERVAL": str(CONTINUOUS_INTERVAL),
                "SPLUNK_SNAPSHOT_PROFILER_ENABLED": "true",
                "SPLUNK_SNAPSHOT_PROFILER_SAMPLING_INTERVAL": str(SNAPSHOT_INTERVAL),
            }
            assert len(self.effective_config_reports) == 1, self.effective_config_reports
            (report,) = self.effective_config_reports
            assert {key: report.get(key) for key in expected_settings} == expected_settings, report
        except AssertionError as error:
            # oteltest 0.49 logs AssertionError and exits with status zero.
            message = "Profiling and OpAMP integration test failed"
            raise RuntimeError(message) from error
