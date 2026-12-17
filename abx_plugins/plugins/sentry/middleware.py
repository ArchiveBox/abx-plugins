"""Opt-in Sentry initialization through the host's native Django app registry."""

from pathlib import Path

from django.utils.deprecation import MiddlewareMixin


CONFIG_PATH = Path(__file__).with_name("config.json")


class RequestAttributesMiddleware(MiddlewareMixin):
    streaming_safe = True

    @staticmethod
    def _set_attributes(request):
        from opentelemetry.trace import get_current_span
        from sentry_sdk import get_client, get_isolation_scope

        attributes = {}
        # Replay views already resolved this object. Inspect loaded fields only:
        # monitoring must not fetch deferred columns or a related Crawl.
        snapshot = request.__dict__.get("archivebox_snapshot")
        if snapshot is not None:
            fields = vars(snapshot)
            for field, key in (
                ("id", "snapshot.id"),
                ("crawl_id", "crawl.id"),
                ("url", "snapshot.url"),
                ("title", "snapshot.title"),
            ):
                if fields.get(field) is not None:
                    attributes[key] = str(fields[field])
        if get_client().options["send_default_pii"]:
            user = getattr(request, "user", None)
            if user is not None and user.is_authenticated:
                attributes["user.id"] = str(user.pk)
                attributes["user.name"] = user.get_username()
                if getattr(user, "email", None):
                    attributes["user.email"] = user.email
        get_current_span().set_attributes(attributes)
        get_isolation_scope().set_attributes(attributes)

    def process_view(self, request, view_func, view_args, view_kwargs):
        from opentelemetry.trace import get_current_span

        span = get_current_span()
        if span.is_recording() and request.resolver_match is not None:
            route = request.resolver_match.route
            span.set_attribute("http.route", route)
            span.update_name(f"{request.method} {route}")
        # Child SQL and deferred threads inherit identity before the view runs.
        self._set_attributes(request)

    def process_exception(self, request, exception):
        self._set_attributes(request)

    def process_response(self, request, response):
        # API authentication and replay resolution may happen inside the view.
        self._set_attributes(request)
        return response
