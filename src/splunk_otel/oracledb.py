#  Copyright Splunk Inc.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.

import logging
from collections.abc import Collection
from importlib.metadata import entry_points
from inspect import signature
from threading import RLock

import wrapt
from opentelemetry import trace
from opentelemetry.instrumentation.dependencies import DependencyConflictError
from opentelemetry.instrumentation.instrumentor import BaseInstrumentor
from opentelemetry.semconv.attributes.db_attributes import DB_QUERY_TEXT

from splunk_otel.env import SPLUNK_ORACLEDB_SQL_TEXT_ENABLED, Env

logger = logging.getLogger(__name__)
_activation_lock = RLock()


class OracleDBInstrumentor(BaseInstrumentor):
    _activation: "_OracleActivation | None" = None

    def instrumentation_dependencies(self) -> Collection[str]:
        return ("oracledb>=26.1",)

    def instrument(self, *, env: Env | None = None, **kwargs):
        with _activation_lock:
            try:
                if kwargs.pop("skip_dep_check", False):
                    if any(
                        entry.module != __name__
                        for entry in entry_points(group="opentelemetry_instrumentor", name="oracledb")
                    ):
                        logger.debug(
                            "Skipping Splunk Oracle instrumentation because another oracledb instrumentor is installed"
                        )
                        return None
                    # The loader checks Splunk's dependencies. Let BaseInstrumentor check the Oracle driver.
                    kwargs["raise_exception_on_conflict"] = True
                    kwargs.setdefault("db_statement_dump", (env or Env()).is_true(SPLUNK_ORACLEDB_SQL_TEXT_ENABLED))
                return super().instrument(**kwargs)
            except DependencyConflictError:
                raise
            except Exception:
                logger.exception("Failed to activate Oracle Database instrumentation")
                return None

    def uninstrument(self, **kwargs):
        with _activation_lock:
            return super().uninstrument(**kwargs)

    def _instrument(self, **kwargs) -> None:
        activation = self._activation
        if activation is not None:
            activation.start(kwargs)
            return

        from oracledb import base_impl
        from oracledb.plugins import opentelemetry

        activation = _OracleActivation(opentelemetry, base_impl)
        # Oracle rejects instrument() while the plugin is active. Build the app's new
        # handler before switching so a failed call leaves the old handler running.
        instrument_wrapper = wrapt.FunctionWrapper(activation.instrument, self._instrument_from_oracle)
        # When the app calls Oracle's uninstrument(), clear Splunk's active flag too.
        uninstrument_wrapper = wrapt.FunctionWrapper(activation.uninstrument, self._uninstrument_from_oracle)
        opentelemetry.instrument = instrument_wrapper
        opentelemetry.uninstrument = uninstrument_wrapper
        try:
            activation.start(kwargs)
        except BaseException:
            opentelemetry.instrument = activation.instrument
            opentelemetry.uninstrument = activation.uninstrument
            raise

        self._activation = activation

    def _uninstrument(self, **kwargs) -> None:
        activation = self._activation
        if activation is not None:
            activation.uninstrument()

    def _instrument_from_oracle(self, wrapped, instance, args, kwargs):
        with _activation_lock:
            activation = self._activation
            if activation is not None and self.is_instrumented_by_opentelemetry:
                options = signature(wrapped).bind(*args, **kwargs)
                options.apply_defaults()
                activation.replace(options.arguments)
                self._is_instrumented_by_opentelemetry = False
                return None
            return wrapped(*args, **kwargs)

    def _uninstrument_from_oracle(self, wrapped, instance, args, kwargs):
        with _activation_lock:
            result = wrapped(*args, **kwargs)
            self._is_instrumented_by_opentelemetry = False
            return result


class _OracleActivation:
    def __init__(self, plugin, driver_impl):
        self.instrument = plugin.instrument
        self.uninstrument = plugin.uninstrument
        self._state = plugin.instrumentation
        self._build_handler = self._state._build_handler  # noqa: SLF001
        self._params_hook_type = self._state.ParamsHook
        self._driver_impl = driver_impl
        self._params_hooks = None

    def start(self, options) -> None:
        if not options.get("db_statement_dump") and not options.get("enhanced_database_reporting"):
            # Oracle can include SQL text for queries with bind parameters even when db_statement_dump is false.
            # Pass a provider whose tracer removes SQL text before the SDK creates the span.
            provider = options.get("tracer_provider")
            if provider is None:
                provider = trace.get_tracer_provider()
            options = {**options, "tracer_provider": _OracleTracerProvider(provider)}
        already_active = self._state._global_handler is not None  # noqa: SLF001
        try:
            self.instrument(**options)
            if self._params_hooks is None:
                self._params_hooks = _OracleParamsHooks(
                    self._driver_impl.REGISTERED_PARAMS_HOOKS, instrumentation_hook_type=self._params_hook_type
                )
                self._driver_impl.REGISTERED_PARAMS_HOOKS = self._params_hooks
        except BaseException:
            if not already_active:
                self.uninstrument()
            raise

    def replace(self, options) -> None:
        # Build the replacement first. An app's provider can raise during setup.
        handler = self._build_handler(**options)
        hook = self._params_hook_type(handler)
        previous_handler = self._state._global_handler  # noqa: SLF001
        previous_hook = self._state._params_hook  # noqa: SLF001
        self._params_hooks.replace(previous_hook, replacement=hook)
        self._state._global_handler = handler  # noqa: SLF001
        self._state._params_hook = hook  # noqa: SLF001
        previous_handler.disable()


class _OracleParamsHooks:
    def __init__(self, hooks, *, instrumentation_hook_type):
        self._hooks = hooks
        self._instrumentation_hook_type = instrumentation_hook_type
        self._lock = RLock()

    def __len__(self):
        return len(self._hooks)

    def __iter__(self):
        return iter(self._hooks)

    def append(self, hook) -> None:
        with self._lock:
            self._hooks.append(hook)

    def remove(self, hook) -> None:
        if isinstance(hook, self._instrumentation_hook_type):
            self.replace(hook, replacement=None)
            return
        with self._lock:
            self._hooks.remove(hook)

    def replace(self, hook, *, replacement) -> None:
        with self._lock:
            # Removing an entry from the list Oracle is walking can skip an app hook.
            hooks = self._hooks.copy()
            hooks.remove(hook)
            if replacement is not None:
                # Oracle runs hooks in registration order. Add the new hook after the app's hooks.
                hooks.append(replacement)
            self._hooks = hooks


class _OracleTracerProvider:
    def __init__(self, provider):
        self._provider = provider

    def get_tracer(self, *args, **kwargs):
        return _OracleTracer(self._provider.get_tracer(*args, **kwargs))


class _OracleTracer(wrapt.ObjectProxy):
    def start_span(self, name, context=None, kind=trace.SpanKind.INTERNAL, attributes=None, **kwargs):
        if attributes and DB_QUERY_TEXT in attributes:
            attributes = {key: value for key, value in attributes.items() if key != DB_QUERY_TEXT}
        return self.__wrapped__.start_span(name, context=context, kind=kind, attributes=attributes, **kwargs)
