"""Opt-in Sentry instrumentation for workers and web requests."""

from ipaddress import ip_address
from pathlib import Path

from abx_plugins.plugins.base.utils import load_config

CONFIG_PATH = Path(__file__).with_name("config.json")


def enter_operation(name, config, *, attributes):
    """Initialize optional telemetry only for an enabled host operation."""
    from contextlib import nullcontext

    resolved = load_config(
        CONFIG_PATH,
        global_config=config,
        environ={},
        hydrate_binaries=False,
        hydrate_user_agent=False,
    )
    if not resolved.SENTRY_ENABLED:
        return nullcontext()
    from .runtime import enter_operation as operation
    from .runtime import initialize

    initialize(resolved)
    return operation(name, attributes=attributes)


def get_subprocess_env(config):
    """Propagate tracing only after this machine has enabled Sentry."""
    resolved = load_config(
        CONFIG_PATH,
        global_config=config,
        environ={},
        hydrate_binaries=False,
        hydrate_user_agent=False,
    )
    if not resolved.SENTRY_ENABLED:
        return {}
    from .runtime import get_subprocess_env as prepare
    from .runtime import initialize

    initialize(resolved)
    return prepare(resolved)


def register_eventbus(bus, config):
    """ArchiveBox offers the bus; this plugin decides whether to attach tracing."""
    resolved = load_config(
        CONFIG_PATH,
        global_config=config,
        environ={},
        hydrate_binaries=False,
        hydrate_user_agent=False,
    )
    if not resolved.SENTRY_ENABLED:
        return
    from .runtime import OtelTracingMiddleware, initialize, register_hook_reporting

    provider = initialize(resolved)
    assert provider is not None
    bus.middlewares.append(OtelTracingMiddleware(tracer=provider.get_tracer("abxbus")))
    register_hook_reporting(bus, resolved)


def wrap_asgi(application, config):
    """Own request tracing through response delivery, including cancellation."""
    resolved = load_config(
        CONFIG_PATH,
        global_config=config,
        environ={},
        hydrate_binaries=False,
        hydrate_user_agent=False,
    )
    if not resolved.SENTRY_ENABLED:
        return application
    from .runtime import initialize

    # The managed Sentry SDK can be outside the web worker's Python environment.
    provider = initialize(resolved)
    from opentelemetry.instrumentation.asgi import OpenTelemetryMiddleware

    def server_request_hook(span, scope):
        from sentry_sdk import get_global_scope

        # The host supplies its already registered Process identity. It is
        # constant for this worker; never look up database rows in the exporter.
        attributes = scope.get("archivebox.process", {})
        span.set_attributes(attributes)
        get_global_scope().set_attributes(attributes)
        if resolved.SENTRY_SEND_DEFAULT_PII:
            # X-Forwarded-For describes the original client, whereas scope.client
            # is the proxy socket used by the host's authentication trust checks.
            # Change telemetry only, and never put request identity on global scope.
            forwarded = next(
                (
                    value
                    for key, value in scope.get("headers", ())
                    if key.lower() == b"x-forwarded-for"
                ),
                b"",
            )
            try:
                address = str(
                    ip_address(forwarded.decode("latin-1").split(",", 1)[0].strip()),
                )
            except ValueError:
                # An unknown/malformed first hop is not the later proxy's identity.
                pass
            else:
                span.set_attribute("client.address", address)
                span.set_attribute("user.ip_address", address)

    return OpenTelemetryMiddleware(
        application,
        tracer_provider=provider,
        server_request_hook=server_request_hook,
        # Resolved Django routes replace this low-cardinality initial name.
        default_span_details=lambda scope: (scope.get("method", scope["type"]), {}),
        # The server span covers transport waits without a child per body chunk.
        exclude_spans=["receive", "send"],
    )
