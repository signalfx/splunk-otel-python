# Changelog

## Unreleased

## 2.16.0

- Add CPython 3.15 support to the Python package and the standard and SecureApp auto-instrumentation images.

## 2.15.0

### Important for SecureApp users — Upgrade both packages together to avoid breaking auto-instrumentation

If you have SecureApp 26.11.0 installed, upgrading Splunk OTel Python alone to
2.15.0 can leave that version of SecureApp installed. Its startup hook fails
with OpenTelemetry 1.46.2 before OpenTelemetry loads its auto-instrumentations.
The application can still start, and `pip check` can still pass.

Upgrade both packages with the `[secureapp]` extra.

```bash
python -m pip install --upgrade 'splunk-opentelemetry[secureapp]==2.15.0'
python -m pip check
```

For compatibility details, see [Upgrade with SecureApp](docs/secureapp.md#upgrade-with-secureapp).

### Changes

- Upgrade OpenTelemetry dependencies to [1.46.2](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.46.2) / [0.67b2](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.67b2).
- Support OpAMP with declarative configuration and report effective settings as YAML.
- Report which profilers started and their sampling intervals in the first environment-based OpAMP report.
- Reject zero and negative profiler sampling intervals and contain profiler errors so application code can continue.
- Use `SPLUNK_PROFILER_LOGS_ENDPOINT` to send profiles from automatic profiling through a separate, supported OTLP exporter. OpAMP reports the profiling and application logs endpoints separately.
- Custom log processors must accept the `timeout_millis` keyword argument in `shutdown()` with OpenTelemetry 1.46.
- Upgrade Cisco SecureApp to 26.12.0.
- Require grpcio 1.86.1 and urllib3 2.8.1 or later in operator images to fix CVE-2026-149818 and CVE-2026-141412 through CVE-2026-141415.

## 2.14.0 - 2026-11-16
- Upgrade OpenTelemetry dependencies to [1.45.2](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.45.2) / [0.66b2](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.66b2)
- Upgrade the OpAMP client to 0.6b0
- Support continuous profiling and call graph profiling with declarative configuration
- Require jsonschema 4.26.0 or later and wrapt 2.5.2 or later

## 2.13.3 - 2026-10-29
- Require Requests 2.33.0 or later to prevent installing vulnerable versions
- Require wrapt 2.5.1 or later
- Add PostgreSQL query-to-trace correlation
- Bundle dependencies for each CPython minor version from 3.10 through 3.14 in the standard and SecureApp auto-instrumentation images on AMD64 and ARM64
- Load declarative-configuration dependencies only when file configuration is used
- Sign and verify the standard and SecureApp auto-instrumentation images during release publishing
- Accept PyPI package availability on the final release-publishing retry

## 2.13.2 - 2026-10-13
- Upgrade the OpAMP client to 0.4b0 and remove the direct `requests` dependency workaround

## 2.13.1 - 2026-10-06
- Upgrade OpenTelemetry dependencies to [1.45.1](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.45.1) / [0.66b1](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.66b1)

## 2.13.0 - 2026-10-05
- Add experimental declarative SDK configuration support through `OTEL_CONFIG_FILE`
- Publish the standard and SecureApp operator Docker images for AMD64 and ARM64
- Upgrade OpenTelemetry dependencies to [1.45.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.45.0) / [0.66b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.66b0)
- Upgrade the SecureApp Python agent to 26.10.0
- Add `requests` as a direct dependency for OpAMP initialization

## 2.12.1 - 2026-08-04
- Stop bundling the retired `opentelemetry-instrumentation-elasticsearch` package in the operator Docker images

## 2.12.0 - 2026-07-13
- Add provisional OpAMP support for reporting Python agent status and settings
- Upgrade Otel dependencies to [1.44.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.44.0) / [0.65b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.65b0)

## 2.11.0 - 2026-06-09
- Upgrade Otel dependencies to [1.42.1](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.42.1) / [0.63b1](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.63b1)
- Drop Python 3.9 support to match upstream OpenTelemetry Python requirements
- Remove the temporary `wrapt<2.0.0` restriction now that the upstream DBAPI regression is fixed
- Add a SecureApp variant of the Python auto-instrumentation Docker image
- Add a `secureapp` extra for installing the Cisco SecureApp Python agent and document collector routing for SecureApp dependency logs
- Respect `OTEL_PYTHON_DISABLED_INSTRUMENTATIONS=logging` when configuring logging instrumentation from the distro

## 2.10.1 - 2026-04-23
- Restrict `wrapt` to `<2.0.0` to fix `TypeError: 'TracedCursorProxy' object is not iterable` when using DB instrumentation on fresh installs ([upstream issue](https://github.com/open-telemetry/opentelemetry-python-contrib/issues/4462))

## 2.10.0 - 2026-04-21
- Upgrade Otel dependencies to [1.41.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.41.0) / [0.62b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.62b0)
- Upgrade `protobuf` minimum version to 6.33.5 to address CVE-2026-0994
- Add support for snapshot profiling
- Add `opentelemetry-instrumentation-logging` as a direct dependency; the logging handler has migrated from the SDK to contrib and is now explicitly instrumented by the distro

## 2.9.0 - 2026-01-07
- Upgrade Otel dependencies to [1.39.1](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.39.1) / [0.60b1](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.60b1)

## 2.8.0 - 2025-10-27
- Upgrade Otel dependencies to [1.38.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.38.0) / [0.59b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.59b0)

## 2.7.0 - 2025-08-20
- Upgrade Otel dependencies to [1.36.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.36.0) / [0.57b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.57b0)

## 2.6.0 - 2025-07-30
- Bump versions of some dependencies to address security issues

## 2.5.0 - 2025-07-16
- Upgrade Otel dependencies to [1.35.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.35.0) / [0.56b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.56b0)

## 2.4.0 - 2025-05-29
- Upgrade Otel dependencies to [1.33.1](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.33.1) / [0.54b1](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.54b1)
- Fix profiling bug where line number could be None [#627](https://github.com/signalfx/splunk-otel-python/pull/627/)

## 2.3.0 - 2025-04-29
- Upgrade Otel dependencies to [1.32.1](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.32.1) / [0.53b1](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.53b1)

## 2.2.0 - 2025-04-03
- Upgrade Otel dependencies to [1.31.1](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.31.1) / [0.52b1](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.52b1)

## 2.1.0 - 2025-02-18
- Upgrade Otel dependencies to [1.30.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.30.0) / [0.51b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.51b0)

## 2.0.0 - 2025-01-28
- See [VERSION_2_RELEASE_NOTES.md](VERSION_2_RELEASE_NOTES.md)

## 1.20.0 - 2024-08-08
- Upgrade Otel dependencies to [1.26.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.26.0) / [0.47b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.47b0)

## 1.19.1 - 2024-05-29
- Fixed an issue with metrics exporting in a lambda environment

## 1.19.0 - 2024-05-01

- Profiling: fix access to context in case of `NonRecordingSpan`.
- Upgraded Otel dependencies to [1.24.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.24.0) / [0.45b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.45b0)

## 1.18.0 - 2024-03-06
- Upgraded Otel dependencies to [1.23.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.23.0) / [0.44b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.44b0)

- Changed the return type of start_tracing from sdk.TracerProvider to api.TracerProvider
- Profiling: fix the reported frame count when exporting stacktraces.

## 1.17.0 - 2024-01-22
- Dependencies bump, removed Jaeger

### Breaking Changes

- Removed support for Jaeger as it has been removed from otel python as well

## 1.16.0 - 2023-12-04
- Upgraded Otel dependencies to [1.21.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.21.0) / [0.42b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.42b0)
- Fix trace and span id formatting for profiling
  [#372](https://github.com/signalfx/splunk-otel-python/pull/372)

## 1.15.0 - 2023-11-15

- Add support for CPU profiling
  [#327](https://github.com/signalfx/splunk-otel-python/pull/327)

## 1.14.1 - 2023-10-03
- Dependencies bump, updating cryptography to 41.0.3

## 1.14.0 - 2023-10-02
- Added support for metrics autoinstrumentation

## 1.13.0 - 2023-09-28
- Upgraded Otel dependencies to [1.20.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.20.0) and [0.41b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.41b0)

## 1.12.0 - 2023-07-17
- Upgraded Otel dependencies to [1.19.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.19.0) and [0.40b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.40b0)

## 1.11.0 - 2023-05-24
- Upgraded Otel dependencies to [1.18.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.18.0) and [0.39b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.39b0)

## 1.10.0 - 2023-05-01
- Upgraded Otel dependencies to [1.17.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.17.0) and [0.38b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.38b0).
- Pinned flake8 at ~3.7 to match OTel requirements
## 1.9.0 - 2023-02-13

- Upgraded Otel dependencies to [1.15.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.15.0) and [0.36b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.36b0).  This removes support for Python 3.6.

## 1.8.0 - 2022-08-10

- Upgraded Otel dependencies to [1.12.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.12.0) and [0.33b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.33b0)
- Vendored in githubrelease package

## 1.7.0 - 2022-07-14

- Upgraded Otel dependencies to [1.12.0rc2](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.12.0rc2) and [0.32b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.32b0)

## 1.6.0 - 2022-04-27

- Upgraded Otel dependencies to [1.11.1](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.11.1) and [0.30b1](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.30b1)
  [#226](https://github.com/signalfx/splunk-otel-python/pull/226)


## 1.5.0 - 2022-03-14

- Upgraded Otel dependencies to [1.10.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.10.0) and [0.29b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.29b0)
  [#212](https://github.com/signalfx/splunk-otel-python/pull/212)

## 1.4.1 - 2022-01-31

## 1.4.0 - 2022-01-27

### General

- Upgraded Otel dependencies to [1.9.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.9.0) and [0.28b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.28b0)
  [#200](https://github.com/signalfx/splunk-otel-python/pull/200)
- Add support for OTEL_TRACE_ENABLED to splunk-py-trace command.
  [#199](https://github.com/signalfx/splunk-otel-python/pull/199)

## 1.3.0 - 2021-12-20

### General

- Upgraded Otel dependencies to [1.8.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.8.0) and [0.27b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.27b0)
  [#190](https://github.com/signalfx/splunk-otel-python/pull/190)

## 1.2.0 - 2021-11-12

### General

- Upgraded Otel dependencies to [1.7.1](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.7.1) and [0.26b1](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.26b1)
  [#177](https://github.com/signalfx/splunk-otel-python/pull/177)

## 1.1.0 - 2021-10-20

### General

- `start_tracing()` now returns a `TracerProvider`
  [#160](https://github.com/signalfx/splunk-otel-python/pull/160)
- Upgraded Otel dependencies to [1.6.2](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.6.2) and [0.25.0b2](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.25b2)
  [#161](https://github.com/signalfx/splunk-otel-python/pull/161)

## 1.0.0 - 2021-09-20

### General

- Changed default for `OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT` to `12000`.
  [#135](https://github.com/signalfx/splunk-otel-python/pull/135)

### Breaking Changes

- `propagators.ServerTimingResponsePropagator`, `version.format_version_info` and `distro.SplunkDistro`
  are not longer available as part of the public API.
  [#143](https://github.com/signalfx/splunk-otel-python/pull/143)

## 0.17.0 - 2021-08-29

### General

- Upgraded Otel dependencies to [1.5.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.5.0) and [0.24.0b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.24b0)
  [#116](https://github.com/signalfx/splunk-otel-python/pull/116)

### Breaking Changes

- SPLUNK_SERVICE_NAME and SPLUNK_MAX_ATTR_LENGTH env vars were removed.
  Use `OTEL_SERVICE_NAME` and `OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT` instead.
  [#116](https://github.com/signalfx/splunk-otel-python/pull/116)

## 1.0.0rc4 - 2021-08-04

### General

- Upgraded Otel dependencies to [1.4.1](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.4.1) and [0.23.0b2](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.23b2)
  [#113](https://github.com/signalfx/splunk-otel-python/pull/113)

## 0.16.0 - 2021-08-04

### General

- Upgraded Otel dependencies to [1.4.1](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.4.1) and [0.23.0b2](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.23b2)
  [#113](https://github.com/signalfx/splunk-otel-python/pull/113)

## 1.0.0rc3 - 2021-06-08

### Enhancements

- Pin exact Otel deps until 1.0
  [#88](https://github.com/signalfx/splunk-otel-python/pull/88)

## 1.0.0-rc2 - 2021-06-03

### General

- Upgrade OpenTelemetry Python to [1.3.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.3.0) and [0.22b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.22b0)
  [#85](https://github.com/signalfx/splunk-otel-python/pull/85)

## 1.0.0-rc1 - 2021-06-01

### Breaking Changes

- Added `splunk-py-trace` and `splunk-py-trace-bootstrap` commands as replacements for `splunk-py-trace` and `splunk-py-trace-bootstrap` respectively.
  [#79](https://github.com/signalfx/splunk-otel-python/pull/79)
- Renamed `options.Options` to `options._Options` to make it private.
  [#74](https://github.com/signalfx/splunk-otel-python/pull/74)
- Deprecated `splunk-py-trace` and `splunk-py-trace-bootstrap` commands.
  [#79](https://github.com/signalfx/splunk-otel-python/pull/79)

### Enhancements

- Log trace correlation is enabled by default. Can be disabled by setting
  `OTEL_PYTHON_LOG_CORRELATION` env var to `false`.
  [#77](https://github.com/signalfx/splunk-otel-python/pull/77)

## 0.14.0 - 05-20-2021

### Breaking Changes

- Renamed `exporters` argument `span_exporter_factories` for `start_tracing()` function.
  [#71](https://github.com/signalfx/splunk-otel-python/pull/71)

## 0.13.0 - 05-17-2021

### Breaking Changes

- Removed support for `SPLK_` prefixed env var.
  [#65](https://github.com/signalfx/splunk-otel-python/pull/65)
- Removed `opentelemetry-propagator-b3` as a depedency. It can be installed direclty or by using
  the new `b3` extras options e.g, `pip install splunk-opentelemetry[b3]`.
  [#58](https://github.com/signalfx/splunk-otel-python/pull/58)
- Removed Jaeger Thrift Exporter as a dependency. Users must chose the exporter they want to install
  when installing splunk-opentelemetry.
  [#60](https://github.com/signalfx/splunk-otel-python/pull/60)
- Changed default trace propagators to W3C trace context and W3C baggage.
  [#58](https://github.com/signalfx/splunk-otel-python/pull/58)
- `telemetry.auto.version` will now correctly refer to `opentelemetry-instrumentation` version being used.
  [#67](https://github.com/signalfx/splunk-otel-python/pull/67)
- Deprecated support for `SPLUNK_SERVICE_NAME` environment variable.
  Please use `OTEL_SERVICE_NAME=<my-service-name>` instead.
  [#57](https://github.com/signalfx/splunk-otel-python/pull/57)

### Enhancements

- Added `resource_attributes` config option to the `splunk_otel.start_tracing()` function.
  [#57](https://github.com/signalfx/splunk-otel-python/pull/57)
- Added support for `OTEL_SERVICE_NAME`.
  [#64](https://github.com/signalfx/splunk-otel-python/pull/64)
- Added support for OTLP gRPC span exporter and `OTEL_TRACES_EXPORTER` environment variable.
  [#60](https://github.com/signalfx/splunk-otel-python/pull/60)

## 0.12.0 - 04-21-2021

### Enhancements

- Added support trace response headers.
  [#44](https://github.com/signalfx/splunk-otel-python/pull/44)

## 0.11.0 - 03-29-2021

### Breaking Changes

- `start_tracing()` was moved from `splunk_otel.tracing` to `splunk_otel`.
  [#34](https://github.com/signalfx/splunk-otel-python/pull/34)
- Removed support for `--exporters` CLI flag from `splunk-py-trace-bootstrap` command.
  [#34](https://github.com/signalfx/splunk-otel-python/pull/34)

### Enchancements

- Added support for `--access-token` and `--service-name` to `splunk-py-trace` command.
  [#34](https://github.com/signalfx/splunk-otel-python/pull/34)
- Updated splunk-py-trace and splunk-py-trace-bootstrap commands.
  Both commands now delegate to opentelemetry-instrument and opentelemetry-bootstrap commands.
  [#34](https://github.com/signalfx/splunk-otel-python/pull/34)
- Allow all compatible versions for stable packages (API, SDK, exporters, propagators)
  and lock to exact version for unstable ones (instrumentations).
  ([#35](https://github.com/signalfx/splunk-otel-python/pull/35))

## 0.10.0 - 03-27-2021

### General

- Upgraded OpenTelemetry to [1.0](https://github.com/open-telemetry/opentelemetry-python/releases/tag/v1.0.0) and [0.19b0](https://github.com/open-telemetry/opentelemetry-python-contrib/releases/tag/v0.19b0)
  ([#34](https://github.com/signalfx/splunk-otel-python/pull/34))

### Breaking Changes

- `SPLUNK_MAX_ATTR_LENGTH` properly supported now. This env var was documented
  but due to a regression was not working anymore. This version adds proper
  support for it.
  ([#34](https://github.com/signalfx/splunk-otel-python/pull/34))
- `SPLUNK_TRACE_EXPORTER_URL` was replaced with `OTEL_EXPORTER_JAEGER_ENDPOINT`.
  ([#26](https://github.com/signalfx/splunk-otel-python/pull/26))

### Enchancements
- `start_tracing()` now accepts `access_token` and `max_attr_length` options.
  ([#31](https://github.com/signalfx/splunk-otel-python/pull/31))
- `start_tracing()` now accepts an argument called `endpoint` instead of `url`.
  ([#29](https://github.com/signalfx/splunk-otel-python/pull/29))

## 0.9.0 - 03-13-2021

### Breaking Changes

- Changed environment variable prefix from `SPLK_` to `SPLUNK_`. All environment
  variables must be updated for the library to continue to work.
