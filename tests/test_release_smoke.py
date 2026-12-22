import os
from pathlib import Path
import subprocess

import pytest


SMOKE_DIR = Path(__file__).parent / "smoke"

pytestmark = pytest.mark.skipif(os.name == "nt", reason="The release smoke scripts require Bash")


@pytest.mark.parametrize(
    ("config_file", "endpoint", "token_expected"),
    [
        ("", "", True),
        ("", "http://127.0.0.1:4318/v1/traces", False),
        ("explicit.yaml", "", True),
        ("explicit.yaml", "http://127.0.0.1:4318/v1/traces", True),
    ],
)
def test_package_smoke_passes_token_for_default_ingest_and_yaml(tmp_path, config_file, endpoint, token_expected):
    python = tmp_path / "python"
    python.write_text(
        """#!/usr/bin/env bash
if [[ "$1 $2" == "-m venv" ]]; then
    mkdir -p "$3/bin"
    ln -s "$0" "$3/bin/python"
    ln -s "$0" "$3/bin/opentelemetry-instrument"
elif [[ "$1" == "-c" ]]; then
    echo 2.15.0
elif [[ "$0" == */opentelemetry-instrument ]]; then
    printf 'token present: %s\n' "${SPLUNK_ACCESS_TOKEN:+yes}"
fi
"""
    )
    python.chmod(0o755)
    environment = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "SPLUNK_ACCESS_TOKEN": "dummy-token",
        "SPLUNK_REALM": "us1",
        "OTEL_CONFIG_FILE": config_file,
        "OTEL_EXPORTER_OTLP_ENDPOINT": "",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": endpoint,
    }

    output = subprocess.check_output(
        ["bash", str(SMOKE_DIR / "smoke-test-package.sh"), "--pypi", "2.15.0"], env=environment, text=True
    )

    assert ("token present: yes\n" in output) == token_expected
    assert ("traces in APM in us1" in output) == (not endpoint and not config_file)


@pytest.mark.parametrize(
    ("endpoint", "token"),
    [
        ("", "dummy-token"),
        ("http://127.0.0.1:4317", ""),
        ("http://127.0.0.1:4317", "dummy-token"),
    ],
)
def test_docker_smoke_passes_token_for_default_ingest_and_protocol_for_custom_endpoint(tmp_path, endpoint, token):
    docker = tmp_path / "docker"
    docker.write_text(
        """#!/usr/bin/env bash
if [[ "$1 $2" == "volume create" ]]; then echo smoke-volume; fi
if [[ "$1" == "run" && "$3" == "-i" ]]; then
    printf 'container argument: %s\n' "$@"
    printf 'token present: %s\n' "${SPLUNK_ACCESS_TOKEN:+yes}"
fi
"""
    )
    docker.chmod(0o755)
    environment = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "SPLUNK_ACCESS_TOKEN": token,
        "SPLUNK_REALM": "us1",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": endpoint,
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "grpc",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
    }

    output = subprocess.check_output(
        ["bash", str(SMOKE_DIR / "smoke-test-docker-image.sh"), "--image", "example:image"], env=environment, text=True
    )

    assert ("container argument: SPLUNK_ACCESS_TOKEN\n" in output) == (not endpoint)
    assert ("token present: yes\n" in output) == (not endpoint)
    for variable in (
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
        "OTEL_EXPORTER_OTLP_PROTOCOL",
    ):
        assert (f"container argument: {variable}\n" in output) == bool(endpoint)
    assert ("traces in APM in us1" in output) == (not endpoint)
